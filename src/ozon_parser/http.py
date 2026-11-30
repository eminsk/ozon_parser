"""
Resilient HTTP Transport Layer for Ozon SDK Pro (Sync & Async), aligned with `avito-sdk` architecture.

Features:
- Native TLS/HTTP2 impersonation via `curl_cffi` (`[tls]`) prioritizing verified Safari iOS profiles
  (`safari184_ios`, `safari180_ios`, `safari172_ios`) with Chrome fallbacks (`chrome136`, `chrome131`, `chrome124`).
- Never overwrites `User-Agent`, `sec-ch-ua*`, or `Accept-Language` during native `curl_cffi` impersonation;
  aligns `User-Agent`, `sec-ch-ua*`, and `impersonate` automatically when browser cookies/fingerprint are loaded.
- Thread-local session isolation (`threading.local` + generation counter) for safe concurrency on No-GIL/PyPy.
- Forced IPv4 routing + Windows 8.3 CA bundle handling (`get_ca_bundle()`) with `curl: (77)` recovery.
- Multi-proxy LRU `ProxyPool` with 6-format normalization, per-proxy pacing, exponential WAF cooldown & failover.
- MobileProxy IP rotation (`MobileProxySpace`) with session/cookie reset & cooldown reset.
- Direct-IP anti-abuse guard + `[browser]` session fallback applying captured cookies back onto transport.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import functools
import logging
import os
from pathlib import Path
import random
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import urlparse

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore[assignment]

try:
    import h2 as _h2  # noqa: F401
    HTTP2_AVAILABLE = True
except ImportError:  # pragma: no cover
    HTTP2_AVAILABLE = False

try:
    import requests as std_requests
except ImportError:  # pragma: no cover
    std_requests = None  # type: ignore[assignment]

try:
    from curl_cffi import requests as cffi_requests
    CURL_CFFI_AVAILABLE = True
except ImportError:  # pragma: no cover
    cffi_requests = None
    CURL_CFFI_AVAILABLE = False

from ozon_parser.config import OZON_BASE_URL
from ozon_parser.cookies import (
    build_sec_ch_ua_headers,
    infer_impersonate_from_ua,
    parse_cookie_header,
)
from ozon_parser.endpoints import extract_ozon_redirect_base, rewrite_ozon_url
from ozon_parser.exceptions import (
    OzonAntiBotError,
    OzonNetworkError,
    OzonNotFoundError,
    OzonRateLimitError,
    OzonValidationError,
)
from ozon_parser.proxy_pool import (
    DEFAULT_IMPERSONATE_POOL,
    ProxyPool,
    ProxySlot,
    has_masked_proxy_password,
    is_safari_impersonate,
    mask_proxy_url,
    normalize_proxy_url,
    parse_proxy_list,
    pick_safari_ios_impersonate,
)

logger = logging.getLogger("ozon_parser.http")

_CURLOPT_IPRESOLVE = 113
_CURL_IPRESOLVE_V4 = 1
_CURLOPT_CONNECTTIMEOUT_MS = 156

DEFAULT_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS: Dict[str, str] = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": f"{OZON_BASE_URL}/",
    "x-o3-app-name": "dweb_client",
    "x-o3-app-version": "release_1-0-0",
}

_ANTIBOT_MARKERS = (
    "fab_challenge",
    "fab_cp_",
    "fab_chlg_",
    "captchaurl",
    "challengeurl",
    "__cf_bm",
    "checking your browser",
    "access denied",
    "ddos-guard",
    "доступ ограничен",
    "captcha",
    "antibot",
)

_FALLBACK_CFFI_PROFILES: Tuple[str, ...] = ("safari184_ios", "chrome131", "chrome124")


def _normalize_ca_path(path: str) -> str:
    """Normalize CA bundle path using Windows 8.3 short paths when non-ASCII chars exist."""
    if sys.platform == "win32" and not all(ord(c) < 128 for c in path):
        try:
            import ctypes

            buf = ctypes.create_unicode_buffer(1024)
            if ctypes.windll.kernel32.GetShortPathNameW(path, buf, 1024) > 0:
                short_path = buf.value
                if short_path and os.path.isfile(short_path) and all(ord(c) < 128 for c in short_path):
                    return short_path
        except Exception:
            pass
    return path


def get_ca_bundle() -> Union[str, bool]:
    """Locate valid CA certificate bundle, guarding against PyInstaller/`_MEIPASS` & Windows curl(77)."""
    for env_var in ("SSL_CERT_FILE", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE"):
        path = os.environ.get(env_var)
        if path and os.path.isfile(path):
            return _normalize_ca_path(path)
    try:
        import certifi

        cert_path = certifi.where()
        if cert_path and os.path.isfile(cert_path):
            return _normalize_ca_path(cert_path)
    except Exception:
        pass
    if hasattr(sys, "_MEIPASS"):
        mei_path = os.path.join(getattr(sys, "_MEIPASS"), "certifi", "cacert.pem")
        if os.path.isfile(mei_path):
            return _normalize_ca_path(mei_path)
    return True


def _is_curl_77_error(err_msg: str) -> bool:
    low = err_msg.lower()
    return "(77)" in low or "certificate verify locations" in low or "trust anchors" in low


def _classify_antibot_kind(resp: "HttpResponse") -> str:
    low = (resp.text or "")[:3000].lower()
    if "captchaurl" in low or "fab_cp_" in low or "captcha.html" in low:
        return "captcha"
    if "challengeurl" in low or "fab_chlg_" in low or "challenge.html" in low:
        return "challenge"
    return "blocked"


def _merge_headers_ci(base: Dict[str, str], overrides: Dict[str, str]) -> Dict[str, str]:
    merged = dict(base)
    for k, v in overrides.items():
        if v is None:
            continue
        k_low = str(k).lower()
        for existing in [ek for ek in merged if str(ek).lower() == k_low]:
            del merged[existing]
        merged[str(k)] = str(v)
    return merged


@dataclass
class HttpResponse:
    """Normalized HTTP response wrapper independent of transport backend."""

    status_code: int
    text: str
    content: bytes
    headers: Dict[str, str]

    def json(self) -> Any:
        import json

        return json.loads(self.text)


class BaseOzonTransport:
    """Shared transport configuration, ProxyPool wiring, header builder, and error classification."""

    def __init__(
        self,
        *,
        proxy: Optional[str] = None,
        proxies: Optional[Union[str, Path, Sequence[str], ProxyPool]] = None,
        proxy_change_url: Optional[str] = None,
        proxy_min_interval: Optional[float] = None,
        proxy_cooldown: float = 60.0,
        direct_min_interval: float = 1.5,
        cookies: Optional[Union[str, Dict[str, str]]] = None,
        user_agent: Optional[str] = None,
        fingerprint: Optional[Dict[str, Any]] = None,
        timeout: float = 15.0,
        max_retries: int = 3,
        force_ipv4: bool = True,
        impersonate: str = "auto",
        use_browser_fallback: bool = False,
        browser_headless: bool = True,
        verify: Union[str, bool, None] = None,
    ) -> None:
        raw_proxy = proxy.strip() if proxy and proxy.strip() else None
        self.proxy_change_url = (
            proxy_change_url.strip() if proxy_change_url and proxy_change_url.strip() else None
        )

        if raw_proxy and has_masked_proxy_password(raw_proxy):
            raise OzonValidationError(
                "Proxy password is masked ('***'). Enter the full proxy password before making requests."
            )
        if proxies is not None and not isinstance(proxies, ProxyPool):
            if has_masked_proxy_password(proxies):
                raise OzonValidationError(
                    "Proxy list contains masked passwords ('***'). Enter full proxy credentials."
                )

        self.proxy_pool: Optional[ProxyPool] = None
        if isinstance(proxies, ProxyPool):
            self.proxy_pool = proxies
            self.proxy = self.proxy_pool.slots[0].url if self.proxy_pool.slots else None
        else:
            combined_entries: List[str] = []
            if raw_proxy:
                combined_entries.extend(parse_proxy_list(raw_proxy, normalize=True))
            if proxies is not None:
                for entry in parse_proxy_list(proxies, normalize=True):
                    if entry not in combined_entries:
                        combined_entries.append(entry)

            if len(combined_entries) > 1 or proxies is not None:
                if combined_entries:
                    self.proxy_pool = ProxyPool(
                        combined_entries,
                        change_url=self.proxy_change_url,
                        min_interval=proxy_min_interval,
                        cooldown_seconds=proxy_cooldown,
                        impersonate_pool=DEFAULT_IMPERSONATE_POOL,
                    )
                    self.proxy = self.proxy_pool.slots[0].url
                else:
                    self.proxy = None
            elif len(combined_entries) == 1:
                entry = combined_entries[0]
                if "|" in entry:
                    p_url, inline_change = entry.split("|", 1)
                    self.proxy = normalize_proxy_url(p_url)
                    if not self.proxy_change_url and inline_change.strip():
                        self.proxy_change_url = inline_change.strip()
                else:
                    self.proxy = normalize_proxy_url(entry)
            else:
                self.proxy = None

        if isinstance(cookies, dict):
            self.cookies_dict = {str(k): str(v) for k, v in cookies.items() if k and v is not None}
        else:
            self.cookies_dict = parse_cookie_header(cookies)
        self.user_agent: Optional[str] = user_agent.strip() if user_agent and user_agent.strip() else None
        self.fingerprint: Dict[str, Any] = dict(fingerprint) if isinstance(fingerprint, dict) else {}
        fp_base = self.fingerprint.get("base_url") if isinstance(self.fingerprint, dict) else None
        self.storefront_base_url: Optional[str] = (
            str(fp_base).strip().rstrip("/") if isinstance(fp_base, str) and fp_base.strip() else None
        )
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.force_ipv4 = bool(force_ipv4)
        self.direct_min_interval = max(0.0, float(direct_min_interval))
        self.impersonate_mode = (impersonate or "auto").strip() or "auto"
        self._auto_impersonate = self.impersonate_mode.lower() in ("auto", "safari_ios", "ios")
        self._using_fp_impersonate = False
        self._tls_idx = 0
        self.impersonate = (
            pick_safari_ios_impersonate() if self._auto_impersonate else self.impersonate_mode
        )
        self._sync_profile_from_fingerprint()
        self.verify: Union[str, bool] = get_ca_bundle() if verify is None else verify
        self.use_browser_fallback = bool(use_browser_fallback)
        self.browser_headless = bool(browser_headless)
        self.ip_rotations: int = 0
        self._direct_lock = threading.Lock()
        self._last_direct_ts: float = 0.0

    def _sync_profile_from_fingerprint(self) -> None:
        """Align active TLS profile, base_url, and User-Agent with explicit browser session / fingerprint."""
        fp_base = self.fingerprint.get("base_url") if isinstance(self.fingerprint, dict) else None
        if isinstance(fp_base, str) and fp_base.strip():
            self.storefront_base_url = fp_base.strip().rstrip("/")
        fp_imp = self.fingerprint.get("impersonate") if isinstance(self.fingerprint, dict) else None
        if isinstance(fp_imp, str) and fp_imp.strip():
            self.impersonate = fp_imp.strip()
            self._using_fp_impersonate = True
        else:
            self._using_fp_impersonate = False
            if self._auto_impersonate:
                if self.user_agent:
                    inferred = infer_impersonate_from_ua(self.user_agent)
                    if inferred:
                        self.impersonate = inferred
                        return
                if not is_safari_impersonate(self.impersonate):
                    self.impersonate = pick_safari_ios_impersonate()
            else:
                self.impersonate = self.impersonate_mode

        fp_headers = self.fingerprint.get("headers") if isinstance(self.fingerprint, dict) else None
        if not self.user_agent and isinstance(fp_headers, dict):
            for hk, hv in fp_headers.items():
                if str(hk).lower() == "user-agent" and hv:
                    self.user_agent = str(hv).strip()
                    break

    @property
    def has_proxy_pool(self) -> bool:
        return self.proxy_pool is not None and len(self.proxy_pool) > 0

    def _next_impersonate(self, slot: Optional[ProxySlot] = None) -> str:
        if not self._auto_impersonate or self._using_fp_impersonate:
            return self.impersonate
        pool = DEFAULT_IMPERSONATE_POOL or ("safari184_ios", "chrome136", "chrome131")
        self._tls_idx = (self._tls_idx + 1) % len(pool)
        chosen = pool[self._tls_idx]
        if chosen == self.impersonate and len(pool) > 1:
            self._tls_idx = (self._tls_idx + 1) % len(pool)
            chosen = pool[self._tls_idx]
        self.impersonate = chosen
        if slot is not None:
            slot.impersonate = chosen
        return chosen

    def _effective_impersonate(self, slot: Optional[ProxySlot] = None) -> str:
        if self._using_fp_impersonate or not self._auto_impersonate:
            return self.impersonate
        if slot is not None and slot.impersonate:
            return slot.impersonate
        return self.impersonate

    def build_headers(
        self,
        extra: Optional[Dict[str, str]] = None,
        *,
        impersonate: Optional[str] = None,
        url: Optional[str] = None,
    ) -> Dict[str, str]:
        """
        Build clean headers matching `avito-sdk` TLS parity:
        - When `curl_cffi` runs without custom `user_agent`/`fingerprint`, send minimal contextual
          headers (`Accept`, `Referer`) so `curl_cffi` preserves exact native Safari iOS / Chrome HTTP2 headers.
        - When explicit browser `user_agent`/`fingerprint` is provided (e.g., from Chrome/Edge session capture),
          emit matching `User-Agent`, Chromium `sec-ch-ua*` client hints, same-host `Referer`, and composer headers.
        """
        fp_headers = (
            self.fingerprint.get("headers")
            if isinstance(self.fingerprint, dict) and isinstance(self.fingerprint.get("headers"), dict)
            else {}
        )
        has_custom_profile = bool(self.user_agent or fp_headers)
        active_imp = impersonate or self.impersonate
        active_origin = (self.storefront_base_url or OZON_BASE_URL).rstrip("/")
        if url:
            parsed_u = urlparse(url)
            if parsed_u.netloc:
                active_origin = f"{parsed_u.scheme or 'https'}://{parsed_u.netloc}"

        if CURL_CFFI_AVAILABLE and not has_custom_profile:
            headers: Dict[str, str] = {
                "Accept": "application/json, text/plain, */*",
                "Referer": f"{active_origin}/",
            }
            if not is_safari_impersonate(active_imp):
                headers["x-o3-app-name"] = "dweb_client"
                headers["x-o3-app-version"] = "release_1-0-0"
        elif has_custom_profile:
            headers = dict(DEFAULT_HEADERS)
            headers["Referer"] = f"{active_origin}/"
            if fp_headers:
                headers = _merge_headers_ci(headers, {str(k): str(v) for k, v in fp_headers.items()})
            if self.user_agent:
                headers["User-Agent"] = self.user_agent
                ch_hints = build_sec_ch_ua_headers(self.user_agent)
                if ch_hints:
                    headers = _merge_headers_ci(headers, ch_hints)
            if url and "/api/" in url:
                headers.setdefault("sec-fetch-dest", "empty")
                headers.setdefault("sec-fetch-mode", "cors")
                headers.setdefault("sec-fetch-site", "same-origin")
        else:
            headers = dict(DEFAULT_HEADERS)
            headers["Referer"] = f"{active_origin}/"
            headers["User-Agent"] = DEFAULT_DESKTOP_UA
            headers = _merge_headers_ci(headers, build_sec_ch_ua_headers(DEFAULT_DESKTOP_UA))

        if extra:
            headers = _merge_headers_ci(headers, extra)
        return headers

    def _resolve_storefront_redirect(self, data: Any, req_url: str) -> Optional[str]:
        """Follow Ozon cross-domain redirects (`ozon.ru` -> `ozon.by` / `ozon.kz`) automatically."""
        redir_base = extract_ozon_redirect_base(data)
        if not redir_base:
            return None
        parsed_u = urlparse(req_url)
        cur_origin = f"{parsed_u.scheme or 'https'}://{parsed_u.netloc}".lower() if parsed_u.netloc else ""
        if redir_base.lower() == cur_origin:
            return None
        self.storefront_base_url = redir_base
        rewritten = rewrite_ozon_url(req_url, redir_base)
        return rewritten if rewritten != req_url else None

    def _looks_blocked(self, resp: HttpResponse) -> bool:
        if resp.status_code in (403, 439, 498):
            return True
        if resp.headers.get("ozon-antibot"):
            return True
        ct = resp.headers.get("content-type", "").lower()
        if "text/html" in ct or "application/json" in ct:
            low = resp.text[:4000].lower()
            if any(m in low for m in _ANTIBOT_MARKERS):
                return True
        return False

    def _raise_for_status(self, resp: HttpResponse, url: str) -> None:
        code = resp.status_code
        if code == 404:
            raise OzonNotFoundError(f"Resource not found (404): {url}")
        if code == 429:
            raise OzonRateLimitError(f"Ozon rate limit HTTP 429 at {url}")
        if self._looks_blocked(resp):
            kind = _classify_antibot_kind(resp)
            raise OzonAntiBotError(
                f"HTTP {code} Ozon anti-bot ({kind}) at {url}. "
                'Provide valid browser cookies, a residential/mobile RU proxy, or install "ozon-sdk-pro[tls]" / "[browser]".',
                status_code=code,
                url=url,
            )
        if code >= 500:
            raise OzonNetworkError(f"Ozon upstream error HTTP {code} at {url}")
        if code >= 400:
            raise OzonNetworkError(f"HTTP error {code} at {url}")

    def _backoff(self, attempt: int) -> float:
        return min(8.0, (0.6 * (2 ** attempt)) + random.uniform(0.15, 0.55))

    def _direct_wait_seconds(self) -> float:
        if self.direct_min_interval <= 0:
            return 0.0
        with self._direct_lock:
            now = time.monotonic()
            if self._last_direct_ts <= 0:
                self._last_direct_ts = now
                return 0.0
            target = self._last_direct_ts + self.direct_min_interval + random.uniform(0.1, 0.4)
            if target > now:
                wait = target - now
                self._last_direct_ts = target
                return wait
            self._last_direct_ts = now
            return 0.0

    def _cffi_kwargs(
        self,
        *,
        proxy: Optional[str] = None,
        impersonate: Optional[str] = None,
    ) -> Dict[str, Any]:
        curl_opts: Dict[int, Any] = {
            _CURLOPT_CONNECTTIMEOUT_MS: min(7000, max(2000, int(self.timeout * 1000)))
        }
        if self.force_ipv4:
            curl_opts[_CURLOPT_IPRESOLVE] = _CURL_IPRESOLVE_V4
        active_proxy = proxy if proxy is not None else self.proxy
        proxies = {"http": active_proxy, "https": active_proxy} if active_proxy else None
        return {
            "impersonate": impersonate or self.impersonate,
            "timeout": self.timeout,
            "proxies": proxies,
            "curl_options": curl_opts,
            "verify": self.verify,
        }


class SyncOzonTransport(BaseOzonTransport):
    """Thread-safe synchronous HTTP transport with Safari iOS / Chrome TLS, ProxyPool, and fingerprint sync."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._lock = threading.RLock()
        self._thread_local = threading.local()
        self._session_generation: int = 0
        self._cffi_sessions: Dict[Tuple[Optional[str], str], Any] = {}
        self._httpx_clients: Dict[Optional[str], Any] = {}
        self._requests_sessions: Dict[Optional[str], Any] = {}
        self._get_or_create_client(self.proxy, self.impersonate)

    def _tl_buckets(self) -> Tuple[Dict[Tuple[Optional[str], str], Any], Dict[Optional[str], Any], Dict[Optional[str], Any]]:
        gen = getattr(self._thread_local, "generation", -1)
        if gen != self._session_generation or not hasattr(self._thread_local, "cffi"):
            for attr in ("cffi", "httpx", "req"):
                old_map = getattr(self._thread_local, attr, None)
                if isinstance(old_map, dict):
                    for obj in list(old_map.values()):
                        if obj is not None:
                            try:
                                obj.close()
                            except Exception:
                                pass
                    old_map.clear()
            self._thread_local.cffi = {}
            self._thread_local.httpx = {}
            self._thread_local.req = {}
            self._thread_local.generation = self._session_generation
        return self._thread_local.cffi, self._thread_local.httpx, self._thread_local.req

    @property
    def _cffi_session(self) -> Any:
        cffi_map, _, _ = self._tl_buckets()
        return cffi_map.get((self.proxy, self.impersonate)) or self._cffi_sessions.get((self.proxy, self.impersonate))

    @property
    def _httpx_client(self) -> Any:
        _, httpx_map, _ = self._tl_buckets()
        return httpx_map.get(self.proxy) or self._httpx_clients.get(self.proxy)

    @property
    def _requests_session(self) -> Any:
        _, _, req_map = self._tl_buckets()
        return req_map.get(self.proxy) or self._requests_sessions.get(self.proxy)

    def _init_clients(self) -> None:
        self._get_or_create_client(self.proxy, self.impersonate)

    def apply_fingerprint(
        self,
        fingerprint: Optional[Dict[str, Any]] = None,
        user_agent: Optional[str] = None,
        cookies: Optional[Union[str, Dict[str, str]]] = None,
    ) -> None:
        """Apply captured cookies, User-Agent, and TLS fingerprint and recycle active HTTP sessions."""
        with self._lock:
            if fingerprint is not None:
                self.fingerprint = dict(fingerprint) if isinstance(fingerprint, dict) else {}
            if user_agent is not None:
                self.user_agent = user_agent.strip() or None
            if cookies:
                parsed = cookies if isinstance(cookies, dict) else parse_cookie_header(cookies)
                self.cookies_dict.update(parsed)
            self._sync_profile_from_fingerprint()
            self._recycle_all_sessions()

    def _recycle_all_sessions(self) -> None:
        with self._lock:
            self._session_generation += 1
            self.close()
            self._init_clients()

    def _create_cffi_session(self, proxy: Optional[str], impersonate: str) -> Any:
        assert cffi_requests is not None
        candidates = [impersonate] + [p for p in _FALLBACK_CFFI_PROFILES if p != impersonate]
        last_exc: Optional[Exception] = None
        for profile in candidates:
            try:
                sess = cffi_requests.Session(**self._cffi_kwargs(proxy=proxy, impersonate=profile))
                if self.cookies_dict:
                    sess.cookies.update(self.cookies_dict)
                return sess
            except Exception as exc:
                last_exc = exc
                msg = str(exc).lower()
                if "impersonat" not in msg and "browser" not in msg and "not support" not in msg:
                    raise
        raise last_exc or RuntimeError("Failed to create curl_cffi session")

    def _get_or_create_client(self, proxy: Optional[str], impersonate: str) -> Tuple[str, Any]:
        cffi_map, httpx_map, req_map = self._tl_buckets()
        if CURL_CFFI_AVAILABLE and cffi_requests is not None:
            key = (proxy, impersonate)
            sess = cffi_map.get(key)
            if sess is None:
                sess = self._create_cffi_session(proxy, impersonate)
                cffi_map[key] = sess
                with self._lock:
                    self._cffi_sessions[key] = sess
            elif self.cookies_dict:
                sess.cookies.update(self.cookies_dict)
            return "cffi", sess
        if httpx is not None:  # pragma: no cover
            client = httpx_map.get(proxy)
            if client is None:
                transport = httpx.HTTPTransport(local_address="0.0.0.0") if self.force_ipv4 else None
                client = httpx.Client(
                    http2=HTTP2_AVAILABLE,
                    timeout=httpx.Timeout(self.timeout),
                    proxy=proxy,
                    transport=transport,
                    cookies=self.cookies_dict or None,
                    follow_redirects=True,
                    verify=self.verify,
                )
                httpx_map[proxy] = client
                with self._lock:
                    self._httpx_clients[proxy] = client
            return "httpx", client
        if std_requests is not None:  # pragma: no cover
            sess = req_map.get(proxy)
            if sess is None:
                sess = std_requests.Session()
                sess.verify = self.verify
                if self.cookies_dict:
                    sess.cookies.update(self.cookies_dict)
                if proxy:
                    sess.proxies.update({"http": proxy, "https": proxy})
                req_map[proxy] = sess
                with self._lock:
                    self._requests_sessions[proxy] = sess
            return "requests", sess
        raise RuntimeError("Install `httpx` or `requests` to perform HTTP requests")

    def _close_proxy_session(self, proxy: Optional[str]) -> None:
        """Close and evict all cached sessions bound to `proxy` so cookies/sockets are discarded."""
        cffi_map, httpx_map, req_map = self._tl_buckets()
        for mp in (cffi_map, self._cffi_sessions):
            for key in [k for k in list(mp) if k[0] == proxy]:
                obj = mp.pop(key, None)
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:
                        pass
        for mp in (httpx_map, req_map, self._httpx_clients, self._requests_sessions):
            obj = mp.pop(proxy, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass

    def _raw_get(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        *,
        proxy: Optional[str] = None,
        impersonate: Optional[str] = None,
    ) -> HttpResponse:
        target_url = rewrite_ozon_url(url, self.storefront_base_url)
        target_proxy = self.proxy if proxy is None else proxy
        target_imp = self.impersonate if impersonate is None else impersonate
        for ssl_retry in range(2):
            kind, client = self._get_or_create_client(target_proxy, target_imp)
            req_headers = self.build_headers(headers, impersonate=target_imp, url=target_url)
            try:
                if kind == "cffi":
                    r = client.get(target_url, params=params, headers=req_headers)
                elif kind == "httpx":
                    r = client.get(target_url, params=params, headers=req_headers)
                else:
                    r = client.get(target_url, params=params, headers=req_headers, timeout=self.timeout)
                return HttpResponse(
                    status_code=r.status_code,
                    text=r.text,
                    content=r.content,
                    headers={k.lower(): v for k, v in r.headers.items()},
                )
            except Exception as exc:
                if ssl_retry == 0 and _is_curl_77_error(str(exc)) and self.verify is not False:
                    logger.warning("curl(77) CA bundle error detected — switching transport verify=False for compatibility.")
                    self.verify = False
                    self._close_proxy_session(target_proxy)
                    continue
                raise
        raise OzonNetworkError(f"Request failed for {url}")  # pragma: no cover

    def rotate_proxy(
        self,
        change_url: Optional[str] = None,
        proxy_url: Optional[str] = None,
    ) -> bool:
        """Trigger proxy IP rotation URL, discard stale sockets/cookies, and rotate TLS."""
        target_change = (change_url or self.proxy_change_url or "").strip()
        if not target_change:
            return False
        target_proxy = self.proxy if proxy_url is None else proxy_url
        with self._lock:
            try:
                if httpx is not None:
                    with httpx.Client(timeout=8.0) as c:
                        resp = c.get(target_change)
                        status_code = resp.status_code
                elif std_requests is not None:
                    status_code = std_requests.get(target_change, timeout=8.0).status_code
                else:
                    return False
                if status_code < 400:
                    self.ip_rotations += 1
                    self._close_proxy_session(target_proxy)
                    if self.proxy_pool is not None:
                        self.proxy_pool.reset_cooldowns()
                    self._next_impersonate()
                    self._init_clients()
                logger.info(f"Proxy IP rotation requested: HTTP {status_code}")
                time.sleep(2.0)
                return status_code < 400
            except Exception as exc:
                logger.warning(f"Proxy rotation failed: {exc}")
                return False

    def _browser_fallback_fetch(self, url: str, *, proxy: Optional[str] = None) -> Any:
        from ozon_parser.browser import fetch_composer_json_via_browser

        return fetch_composer_json_via_browser(
            url,
            headless=self.browser_headless,
            proxy=proxy,
        )

    def get_json(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        *,
        _follow_redirect: bool = True,
    ) -> Any:
        """Fetch JSON payload with ProxyPool failover, domain redirect resolution & bounded direct-IP safety."""
        req_url = rewrite_ozon_url(url, self.storefront_base_url)
        if self.has_proxy_pool and self.proxy_pool is not None:
            return self._get_json_with_pool(
                req_url, params=params, headers=headers, _follow_redirect=_follow_redirect
            )

        has_single_proxy = bool(self.proxy)
        can_rotate = bool(self.proxy_change_url)
        direct_mode = not has_single_proxy and not can_rotate
        max_attempts = 2 if direct_mode and self.max_retries > 1 else self.max_retries

        last_exc: Optional[Exception] = None
        for attempt in range(max_attempts):
            if direct_mode:
                wait = self._direct_wait_seconds()
                if wait > 0:
                    time.sleep(wait)
            try:
                resp = self._raw_get(
                    req_url,
                    params=params,
                    headers=headers,
                    proxy=self.proxy,
                    impersonate=self.impersonate,
                )
                is_blocked = resp.status_code in (403, 429, 439, 498) or self._looks_blocked(resp)
                if is_blocked:
                    if can_rotate and attempt + 1 < max_attempts:
                        self.rotate_proxy(self.proxy_change_url, self.proxy)
                        time.sleep(self._backoff(attempt))
                        continue
                    if attempt + 1 < max_attempts:
                        self._close_proxy_session(self.proxy)
                        self._next_impersonate()
                        time.sleep(self._backoff(attempt))
                        continue
                if resp.status_code in (500, 502, 503, 504) and attempt + 1 < max_attempts:
                    time.sleep(self._backoff(attempt))
                    continue

                self._raise_for_status(resp, req_url)
                try:
                    data = resp.json()
                except Exception:
                    return resp.text
                if _follow_redirect:
                    next_url = self._resolve_storefront_redirect(data, req_url)
                    if next_url:
                        logger.info(f"Ozon domain redirect resolved -> {self.storefront_base_url}")
                        return self.get_json(next_url, params=params, headers=headers, _follow_redirect=False)
                return data
            except OzonAntiBotError:
                if self.use_browser_fallback:
                    return self._browser_fallback_fetch(req_url, proxy=self.proxy)
                raise
            except (OzonNotFoundError, OzonRateLimitError):
                raise
            except OzonNetworkError as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    time.sleep(self._backoff(attempt))
                    continue
                raise
            except Exception as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    self._close_proxy_session(self.proxy)
                    self._next_impersonate()
                    time.sleep(self._backoff(attempt))
                    continue
                raise OzonNetworkError(f"Request failed for {url}: {exc}") from exc
        raise OzonNetworkError(f"Request failed for {url}: {last_exc}")

    def _get_json_with_pool(
        self,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        _follow_redirect: bool = True,
    ) -> Any:
        assert self.proxy_pool is not None
        tried: Set[str] = set()
        attempts_budget = max(self.max_retries, len(self.proxy_pool) + 1)
        last_exc: Optional[Exception] = None
        last_proxy_used: Optional[str] = self.proxy

        for attempt in range(attempts_budget):
            slot = self.proxy_pool.acquire_sync(exclude=tried if tried else None)
            if slot is None:
                break
            tried.add(slot.url)
            last_proxy_used = slot.url
            imp = self._effective_impersonate(slot)

            try:
                resp = self._raw_get(
                    url,
                    params=params,
                    headers=headers,
                    proxy=slot.url,
                    impersonate=imp,
                )
                if resp.status_code == 404:
                    self.proxy_pool.mark_success(slot)
                    self._raise_for_status(resp, url)

                if resp.status_code in (403, 429, 439, 498) or self._looks_blocked(resp):
                    self._close_proxy_session(slot.url)
                    self._next_impersonate(slot)
                    slot_change = slot.change_url or self.proxy_change_url
                    if slot_change:
                        rotated = self.rotate_proxy(slot_change, slot.url)
                        if rotated:
                            tried.discard(slot.url)
                            continue
                    self.proxy_pool.mark_blocked(slot, reason=f"HTTP {resp.status_code}")
                    if self.proxy_pool.healthy_count() > 0:
                        continue
                    try:
                        self._raise_for_status(resp, url)
                    except OzonAntiBotError:
                        if self.use_browser_fallback:
                            return self._browser_fallback_fetch(url, proxy=slot.url)
                        raise

                if resp.status_code >= 500:
                    self.proxy_pool.mark_blocked(slot, reason=f"HTTP {resp.status_code}", cooldown_seconds=15.0)
                    last_exc = OzonNetworkError(f"Ozon upstream error HTTP {resp.status_code} at {url}")
                    if attempt + 1 < attempts_budget:
                        time.sleep(self._backoff(attempt))
                        continue
                    raise last_exc

                self._raise_for_status(resp, url)
                self.proxy_pool.mark_success(slot)
                try:
                    data = resp.json()
                except Exception:
                    return resp.text
                if _follow_redirect:
                    next_url = self._resolve_storefront_redirect(data, url)
                    if next_url:
                        logger.info(f"Ozon domain redirect resolved (pool) -> {self.storefront_base_url}")
                        return self._get_json_with_pool(
                            next_url, params=params, headers=headers, _follow_redirect=False
                        )
                return data
            except (OzonNotFoundError, OzonAntiBotError, OzonRateLimitError):
                raise
            except Exception as exc:
                last_exc = exc
                self._close_proxy_session(slot.url)
                self.proxy_pool.mark_blocked(slot, reason=str(exc), cooldown_seconds=30.0)
                if attempt + 1 < attempts_budget and self.proxy_pool.healthy_count() > 0:
                    time.sleep(self._backoff(attempt))
                    continue
                break

        if isinstance(last_exc, OzonErrorBaseTuple):
            raise last_exc  # pragma: no cover
        if self.use_browser_fallback:
            return self._browser_fallback_fetch(url, proxy=last_proxy_used)
        raise last_exc or OzonNetworkError(f"All proxies in pool failed or cooling down for {url}")

    def _tls_name(self) -> str:
        cffi_map, httpx_map, _ = self._tl_buckets()
        if cffi_map or self._cffi_sessions or (CURL_CFFI_AVAILABLE and cffi_requests is not None):
            return "curl_cffi"
        if httpx_map or self._httpx_clients or httpx is not None:
            return "httpx"
        return "requests"

    def ping(self, url: str = f"{OZON_BASE_URL}/api/composer-api.bx/page/json/v2?url=/") -> Dict[str, Any]:
        """Measure latency, ProxyPool health, storefront domain, and anti-bot status against Ozon."""
        slot: Optional[ProxySlot] = None
        target_proxy = self.proxy
        target_imp = self.impersonate
        if self.has_proxy_pool and self.proxy_pool is not None:
            slot = self.proxy_pool.acquire_sync()
            if slot is not None:
                target_proxy = slot.url
                target_imp = self._effective_impersonate(slot)

        active_url = rewrite_ozon_url(url, self.storefront_base_url)
        t0 = time.perf_counter()
        try:
            resp = self._raw_get(active_url, proxy=target_proxy, impersonate=target_imp)
            parsed: Any = None
            has_widgets = False
            is_redirect_stub = False
            if resp.status_code == 200:
                try:
                    parsed = resp.json()
                except Exception:
                    parsed = None
                next_url = self._resolve_storefront_redirect(parsed, active_url)
                if next_url:
                    active_url = next_url
                    resp = self._raw_get(active_url, proxy=target_proxy, impersonate=target_imp)
                    try:
                        parsed = resp.json() if resp.status_code == 200 else None
                    except Exception:
                        parsed = None
                if isinstance(parsed, dict):
                    has_widgets = bool(parsed.get("widgetStates"))
                    is_redirect_stub = bool(extract_ozon_redirect_base(parsed))

            ms = round((time.perf_counter() - t0) * 1000, 1)
            blocked = self._looks_blocked(resp)
            antibot_kind = _classify_antibot_kind(resp) if blocked else ""
            if slot is not None and self.proxy_pool is not None:
                if resp.status_code == 200 and not blocked and not is_redirect_stub:
                    self.proxy_pool.mark_success(slot)
                elif blocked or resp.status_code == 429:
                    self.proxy_pool.mark_blocked(slot, reason=f"ping HTTP {resp.status_code}")
            info: Dict[str, Any] = {
                "ok": resp.status_code == 200 and not blocked and not is_redirect_stub,
                "status_code": resp.status_code,
                "blocked": blocked,
                "antibot_type": antibot_kind,
                "has_widgets": has_widgets,
                "storefront": self.storefront_base_url or OZON_BASE_URL,
                "latency_ms": ms,
                "bytes": len(resp.content),
                "tls": self._tls_name(),
                "impersonate": target_imp,
                "proxy": mask_proxy_url(target_proxy),
                "has_cookies": bool(self.cookies_dict),
                "ip_rotations": self.ip_rotations,
            }
            if self.proxy_pool is not None:
                info["pool_total"] = len(self.proxy_pool)
                info["pool_healthy"] = self.proxy_pool.healthy_count()
            return info
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            if slot is not None and self.proxy_pool is not None:
                self.proxy_pool.mark_blocked(slot, reason=str(exc), cooldown_seconds=30.0)
            info = {
                "ok": False,
                "status_code": 0,
                "blocked": False,
                "antibot_type": "",
                "has_widgets": False,
                "storefront": self.storefront_base_url or OZON_BASE_URL,
                "latency_ms": ms,
                "error": str(exc),
                "tls": self._tls_name(),
                "impersonate": target_imp,
                "proxy": mask_proxy_url(target_proxy),
                "has_cookies": bool(self.cookies_dict),
                "ip_rotations": self.ip_rotations,
            }
            if self.proxy_pool is not None:
                info["pool_total"] = len(self.proxy_pool)
                info["pool_healthy"] = self.proxy_pool.healthy_count()
            return info

    def close(self) -> None:
        with self._lock:
            for attr in ("cffi", "httpx", "req"):
                tl_map = getattr(self._thread_local, attr, None)
                if isinstance(tl_map, dict):
                    for obj in list(tl_map.values()):
                        if obj is not None:
                            try:
                                obj.close()
                            except Exception:
                                pass
                    tl_map.clear()
            for mapping in (self._cffi_sessions, self._httpx_clients, self._requests_sessions):
                for obj in list(mapping.values()):
                    if obj is not None:
                        try:
                            obj.close()
                        except Exception:
                            pass
                mapping.clear()


OzonErrorBaseTuple = (
    OzonAntiBotError,
    OzonNetworkError,
    OzonNotFoundError,
    OzonRateLimitError,
    OzonValidationError,
)


class AsyncOzonTransport(BaseOzonTransport):
    """Asynchronous transport using `curl_cffi.AsyncSession` or `httpx.AsyncClient` with ProxyPool & rotation."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._cffi_sessions: Dict[Tuple[Optional[str], str], Any] = {}
        self._httpx_clients: Dict[Optional[str], Any] = {}

    @property
    def _cffi_session(self) -> Any:
        return self._cffi_sessions.get((self.proxy, self.impersonate))

    @property
    def _httpx_client(self) -> Any:
        return self._httpx_clients.get(self.proxy)

    async def apply_fingerprint(
        self,
        fingerprint: Optional[Dict[str, Any]] = None,
        user_agent: Optional[str] = None,
        cookies: Optional[Union[str, Dict[str, str]]] = None,
    ) -> None:
        """Apply updated cookies, UA, and fingerprint and clear async sessions."""
        if fingerprint is not None:
            self.fingerprint = dict(fingerprint) if isinstance(fingerprint, dict) else {}
        if user_agent is not None:
            self.user_agent = user_agent.strip() or None
        if cookies:
            parsed = cookies if isinstance(cookies, dict) else parse_cookie_header(cookies)
            self.cookies_dict.update(parsed)
        self._sync_profile_from_fingerprint()
        await self.close()

    async def _create_async_cffi_session(self, proxy: Optional[str], impersonate: str) -> Any:
        assert cffi_requests is not None
        candidates = [impersonate] + [p for p in _FALLBACK_CFFI_PROFILES if p != impersonate]
        last_exc: Optional[Exception] = None
        for profile in candidates:
            try:
                sess = cffi_requests.AsyncSession(**self._cffi_kwargs(proxy=proxy, impersonate=profile))
                if self.cookies_dict:
                    sess.cookies.update(self.cookies_dict)
                return sess
            except Exception as exc:
                last_exc = exc
                msg = str(exc).lower()
                if "impersonat" not in msg and "browser" not in msg and "not support" not in msg:
                    raise
        raise last_exc or RuntimeError("Failed to create async curl_cffi session")

    async def _ensure_client(
        self,
        proxy: Optional[str] = None,
        impersonate: Optional[str] = None,
    ) -> Tuple[str, Any]:
        target_proxy = self.proxy if proxy is None else proxy
        target_imp = self.impersonate if impersonate is None else impersonate

        if CURL_CFFI_AVAILABLE and cffi_requests is not None:
            key = (target_proxy, target_imp)
            sess = self._cffi_sessions.get(key)
            if sess is None:
                sess = await self._create_async_cffi_session(target_proxy, target_imp)
                self._cffi_sessions[key] = sess
            return "cffi", sess
        if httpx is not None:  # pragma: no cover
            client = self._httpx_clients.get(target_proxy)
            if client is None:
                transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0") if self.force_ipv4 else None
                client = httpx.AsyncClient(
                    http2=HTTP2_AVAILABLE,
                    timeout=httpx.Timeout(self.timeout),
                    proxy=target_proxy,
                    transport=transport,
                    cookies=self.cookies_dict or None,
                    follow_redirects=True,
                    verify=self.verify,
                )
                self._httpx_clients[target_proxy] = client
            return "httpx", client
        raise RuntimeError("Install `httpx` or `curl-cffi` to use AsyncOzonClient")

    async def _close_proxy_session_async(self, proxy: Optional[str]) -> None:
        for key in [k for k in list(self._cffi_sessions) if k[0] == proxy]:
            obj = self._cffi_sessions.pop(key, None)
            if obj is not None:
                try:
                    await obj.close()
                except Exception:
                    pass
        obj = self._httpx_clients.pop(proxy, None)
        if obj is not None:
            try:
                await obj.aclose()
            except Exception:
                pass

    async def rotate_proxy(
        self,
        change_url: Optional[str] = None,
        proxy_url: Optional[str] = None,
    ) -> bool:
        """Async MobileProxy IP rotation with session/cookie reset and TLS rotation."""
        target_change = (change_url or self.proxy_change_url or "").strip()
        if not target_change:
            return False
        target_proxy = self.proxy if proxy_url is None else proxy_url
        try:
            if httpx is not None:
                async with httpx.AsyncClient(timeout=8.0) as c:
                    status_code = (await c.get(target_change)).status_code
            elif CURL_CFFI_AVAILABLE and cffi_requests is not None:
                async with cffi_requests.AsyncSession(timeout=8.0) as c:
                    status_code = (await c.get(target_change)).status_code
            else:
                return False
            if status_code < 400:
                self.ip_rotations += 1
                await self._close_proxy_session_async(target_proxy)
                if self.proxy_pool is not None:
                    self.proxy_pool.reset_cooldowns()
                self._next_impersonate()
            await asyncio.sleep(2.0)
            return status_code < 400
        except Exception as exc:
            logger.warning(f"Async proxy rotation failed: {exc}")
            return False

    async def _raw_get(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        *,
        proxy: Optional[str] = None,
        impersonate: Optional[str] = None,
    ) -> HttpResponse:
        target_url = rewrite_ozon_url(url, self.storefront_base_url)
        target_proxy = self.proxy if proxy is None else proxy
        target_imp = self.impersonate if impersonate is None else impersonate
        for ssl_retry in range(2):
            _, client = await self._ensure_client(proxy=target_proxy, impersonate=target_imp)
            req_headers = self.build_headers(headers, impersonate=target_imp, url=target_url)
            try:
                r = await client.get(target_url, params=params, headers=req_headers)
                return HttpResponse(
                    status_code=r.status_code,
                    text=r.text,
                    content=r.content,
                    headers={k.lower(): v for k, v in r.headers.items()},
                )
            except Exception as exc:
                if ssl_retry == 0 and _is_curl_77_error(str(exc)) and self.verify is not False:
                    logger.warning("Async curl(77) CA error detected — switching transport verify=False.")
                    self.verify = False
                    await self._close_proxy_session_async(target_proxy)
                    continue
                raise
        raise OzonNetworkError(f"Async request failed for {url}")  # pragma: no cover

    async def get_json(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        *,
        _follow_redirect: bool = True,
    ) -> Any:
        """Async fetch JSON payload with ProxyPool failover, domain redirect resolution & bounded retry."""
        req_url = rewrite_ozon_url(url, self.storefront_base_url)
        if self.has_proxy_pool and self.proxy_pool is not None:
            return await self._get_json_with_pool_async(
                req_url, params=params, headers=headers, _follow_redirect=_follow_redirect
            )

        has_single_proxy = bool(self.proxy)
        can_rotate = bool(self.proxy_change_url)
        direct_mode = not has_single_proxy and not can_rotate
        max_attempts = 2 if direct_mode and self.max_retries > 1 else self.max_retries

        last_exc: Optional[Exception] = None
        for attempt in range(max_attempts):
            if direct_mode:
                wait = self._direct_wait_seconds()
                if wait > 0:
                    await asyncio.sleep(wait)
            try:
                resp = await self._raw_get(
                    req_url,
                    params=params,
                    headers=headers,
                    proxy=self.proxy,
                    impersonate=self.impersonate,
                )
                is_blocked = resp.status_code in (403, 429, 439, 498) or self._looks_blocked(resp)
                if is_blocked:
                    if can_rotate and attempt + 1 < max_attempts:
                        await self.rotate_proxy(self.proxy_change_url, self.proxy)
                        await asyncio.sleep(self._backoff(attempt))
                        continue
                    if attempt + 1 < max_attempts:
                        await self._close_proxy_session_async(self.proxy)
                        self._next_impersonate()
                        await asyncio.sleep(self._backoff(attempt))
                        continue
                if resp.status_code in (500, 502, 503, 504) and attempt + 1 < max_attempts:
                    await asyncio.sleep(self._backoff(attempt))
                    continue

                self._raise_for_status(resp, req_url)
                try:
                    data = resp.json()
                except Exception:
                    return resp.text
                if _follow_redirect:
                    next_url = self._resolve_storefront_redirect(data, req_url)
                    if next_url:
                        logger.info(f"Async Ozon domain redirect resolved -> {self.storefront_base_url}")
                        return await self.get_json(next_url, params=params, headers=headers, _follow_redirect=False)
                return data
            except OzonAntiBotError:
                if self.use_browser_fallback:
                    from ozon_parser.browser import fetch_composer_json_via_browser

                    call = functools.partial(
                        fetch_composer_json_via_browser,
                        req_url,
                        headless=self.browser_headless,
                        proxy=self.proxy,
                    )
                    if hasattr(asyncio, "to_thread"):
                        return await asyncio.to_thread(call)
                    return await asyncio.get_running_loop().run_in_executor(None, call)
                raise
            except (OzonNotFoundError, OzonRateLimitError):
                raise
            except OzonNetworkError as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    await asyncio.sleep(self._backoff(attempt))
                    continue
                raise
            except Exception as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    await self._close_proxy_session_async(self.proxy)
                    self._next_impersonate()
                    await asyncio.sleep(self._backoff(attempt))
                    continue
                raise OzonNetworkError(f"Async request failed for {url}: {exc}") from exc
        raise OzonNetworkError(f"Async request failed for {url}: {last_exc}")

    async def _get_json_with_pool_async(
        self,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        _follow_redirect: bool = True,
    ) -> Any:
        assert self.proxy_pool is not None
        tried: Set[str] = set()
        attempts_budget = max(self.max_retries, len(self.proxy_pool) + 1)
        last_exc: Optional[Exception] = None

        for attempt in range(attempts_budget):
            slot = await self.proxy_pool.acquire_async(exclude=tried if tried else None)
            if slot is None:
                break
            tried.add(slot.url)
            imp = self._effective_impersonate(slot)

            try:
                resp = await self._raw_get(
                    url,
                    params=params,
                    headers=headers,
                    proxy=slot.url,
                    impersonate=imp,
                )
                if resp.status_code == 404:
                    self.proxy_pool.mark_success(slot)
                    self._raise_for_status(resp, url)

                if resp.status_code in (403, 429, 439, 498) or self._looks_blocked(resp):
                    await self._close_proxy_session_async(slot.url)
                    self._next_impersonate(slot)
                    slot_change = slot.change_url or self.proxy_change_url
                    if slot_change:
                        rotated = await self.rotate_proxy(slot_change, slot.url)
                        if rotated:
                            tried.discard(slot.url)
                            continue
                    self.proxy_pool.mark_blocked(slot, reason=f"HTTP {resp.status_code}")
                    if self.proxy_pool.healthy_count() > 0:
                        continue
                    self._raise_for_status(resp, url)

                if resp.status_code >= 500:
                    self.proxy_pool.mark_blocked(slot, reason=f"HTTP {resp.status_code}", cooldown_seconds=15.0)
                    last_exc = OzonNetworkError(f"Ozon upstream error HTTP {resp.status_code} at {url}")
                    if attempt + 1 < attempts_budget:
                        await asyncio.sleep(self._backoff(attempt))
                        continue
                    raise last_exc

                self._raise_for_status(resp, url)
                self.proxy_pool.mark_success(slot)
                try:
                    data = resp.json()
                except Exception:
                    return resp.text
                if _follow_redirect:
                    next_url = self._resolve_storefront_redirect(data, url)
                    if next_url:
                        logger.info(f"Async Ozon domain redirect resolved (pool) -> {self.storefront_base_url}")
                        return await self._get_json_with_pool_async(
                            next_url, params=params, headers=headers, _follow_redirect=False
                        )
                return data
            except (OzonNotFoundError, OzonAntiBotError, OzonRateLimitError):
                raise
            except Exception as exc:
                last_exc = exc
                await self._close_proxy_session_async(slot.url)
                self.proxy_pool.mark_blocked(slot, reason=str(exc), cooldown_seconds=30.0)
                if attempt + 1 < attempts_budget and self.proxy_pool.healthy_count() > 0:
                    await asyncio.sleep(self._backoff(attempt))
                    continue
                break

        raise last_exc or OzonNetworkError(f"All proxies in pool failed or cooling down for {url}")

    async def ping(self, url: str = f"{OZON_BASE_URL}/api/composer-api.bx/page/json/v2?url=/") -> Dict[str, Any]:
        slot: Optional[ProxySlot] = None
        target_proxy = self.proxy
        target_imp = self.impersonate
        if self.has_proxy_pool and self.proxy_pool is not None:
            slot = await self.proxy_pool.acquire_async()
            if slot is not None:
                target_proxy = slot.url
                target_imp = self._effective_impersonate(slot)
        active_url = rewrite_ozon_url(url, self.storefront_base_url)
        t0 = time.perf_counter()
        try:
            resp = await self._raw_get(active_url, proxy=target_proxy, impersonate=target_imp)
            parsed: Any = None
            has_widgets = False
            is_redirect_stub = False
            if resp.status_code == 200:
                try:
                    parsed = resp.json()
                except Exception:
                    parsed = None
                next_url = self._resolve_storefront_redirect(parsed, active_url)
                if next_url:
                    active_url = next_url
                    resp = await self._raw_get(active_url, proxy=target_proxy, impersonate=target_imp)
                    try:
                        parsed = resp.json() if resp.status_code == 200 else None
                    except Exception:
                        parsed = None
                if isinstance(parsed, dict):
                    has_widgets = bool(parsed.get("widgetStates"))
                    is_redirect_stub = bool(extract_ozon_redirect_base(parsed))

            ms = round((time.perf_counter() - t0) * 1000, 1)
            blocked = self._looks_blocked(resp)
            if slot is not None and self.proxy_pool is not None:
                if resp.status_code == 200 and not blocked and not is_redirect_stub:
                    self.proxy_pool.mark_success(slot)
                elif blocked or resp.status_code == 429:
                    self.proxy_pool.mark_blocked(slot, reason=f"ping HTTP {resp.status_code}")
            return {
                "ok": resp.status_code == 200 and not blocked and not is_redirect_stub,
                "status_code": resp.status_code,
                "blocked": blocked,
                "antibot_type": _classify_antibot_kind(resp) if blocked else "",
                "has_widgets": has_widgets,
                "storefront": self.storefront_base_url or OZON_BASE_URL,
                "latency_ms": ms,
                "bytes": len(resp.content),
                "proxy": mask_proxy_url(target_proxy),
                "impersonate": target_imp,
                "has_cookies": bool(self.cookies_dict),
                "ip_rotations": self.ip_rotations,
            }
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            return {
                "ok": False,
                "status_code": 0,
                "blocked": False,
                "antibot_type": "",
                "has_widgets": False,
                "storefront": self.storefront_base_url or OZON_BASE_URL,
                "latency_ms": ms,
                "error": str(exc),
                "proxy": mask_proxy_url(target_proxy),
                "impersonate": target_imp,
                "has_cookies": bool(self.cookies_dict),
                "ip_rotations": self.ip_rotations,
            }

    async def close(self) -> None:
        for obj in list(self._cffi_sessions.values()):
            if obj is not None:
                try:
                    await obj.close()
                except Exception:
                    pass
        self._cffi_sessions.clear()
        for obj in list(self._httpx_clients.values()):
            if obj is not None:
                try:
                    await obj.aclose()
                except Exception:
                    pass
        self._httpx_clients.clear()

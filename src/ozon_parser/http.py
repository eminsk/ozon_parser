"""
Resilient HTTP Transport Layer for Ozon SDK Pro (Sync & Async).

Features:
- Multi-profile TLS/HTTP2 impersonation via `curl_cffi` (`[tls]`) with automatic fallback to `httpx[http2]` -> `requests`.
- Auto-rotation across verified TLS profiles (`chrome136`, `chrome131`, `chrome124`, `safari184_ios`).
- Forced IPv4 routing to prevent stalled IPv6 sockets on Windows/VPS.
- Multi-proxy LRU `ProxyPool` with 6-format normalization, per-proxy pacing, exponential WAF cooldown & failover.
- Exponential backoff with jitter + MobileProxy IP rotation (`proxy_change_url`) with full session/cookie reset.
- Direct-IP anti-abuse guard: polite direct pacing and at most 1 retry after session discard + TLS reset on WAF/429.
- Clean Ozon anti-bot classification (`OzonAntiBotError`) + opt-in `[browser]` fallback (`use_browser_fallback=True`).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from pathlib import Path
import random
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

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
    mask_proxy_url,
    normalize_proxy_url,
    parse_proxy_list,
)

logger = logging.getLogger("ozon_parser.http")

_CURLOPT_IPRESOLVE = 113
_CURL_IPRESOLVE_V4 = 1
_CURLOPT_CONNECTTIMEOUT_MS = 156

DEFAULT_HEADERS: Dict[str, str] = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": OZON_BASE_URL,
    "Referer": f"{OZON_BASE_URL}/",
    "x-o3-app-name": "dweb_client",
    "x-o3-app-version": "release_1-0-0",
}

_ANTIBOT_MARKERS = (
    "fab_challenge",
    "__cf_bm",
    "checking your browser",
    "access denied",
    "ddos-guard",
    "доступ ограничен",
    "captcha",
    "antibot",
)

_FALLBACK_CFFI_PROFILES: Tuple[str, ...] = ("chrome131", "chrome124", "chrome110")


def parse_cookie_header(cookie_str: Optional[str]) -> Dict[str, str]:
    """Parse a raw HTTP `Cookie` header string into a dict."""
    if not cookie_str or not cookie_str.strip():
        return {}
    cookies: Dict[str, str] = {}
    for part in cookie_str.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            if k:
                cookies[k] = v.strip()
    return cookies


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
        direct_min_interval: float = 1.0,
        cookies: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout: float = 15.0,
        max_retries: int = 3,
        force_ipv4: bool = True,
        impersonate: str = "auto",
        use_browser_fallback: bool = False,
        browser_headless: bool = True,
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
        else:
            combined_entries: List[str] = []
            if raw_proxy:
                multi = parse_proxy_list(raw_proxy, normalize=True)
                combined_entries.extend(multi)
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

        self.cookies_dict = parse_cookie_header(cookies)
        self.user_agent = user_agent.strip() if user_agent and user_agent.strip() else None
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.force_ipv4 = bool(force_ipv4)
        self.direct_min_interval = max(0.0, float(direct_min_interval))
        self.impersonate_mode = (impersonate or "auto").strip() or "auto"
        self._tls_idx = 0
        self.impersonate = (
            DEFAULT_IMPERSONATE_POOL[0]
            if self.impersonate_mode.lower() == "auto"
            else self.impersonate_mode
        )
        self.use_browser_fallback = bool(use_browser_fallback)
        self.browser_headless = bool(browser_headless)
        self.ip_rotations: int = 0
        self._direct_lock = threading.Lock()
        self._last_direct_ts: float = 0.0

    @property
    def has_proxy_pool(self) -> bool:
        return self.proxy_pool is not None and len(self.proxy_pool) > 0

    def _next_impersonate(self, slot: Optional[ProxySlot] = None) -> str:
        if self.impersonate_mode.lower() != "auto":
            return self.impersonate_mode
        self._tls_idx = (self._tls_idx + 1) % len(DEFAULT_IMPERSONATE_POOL)
        chosen = DEFAULT_IMPERSONATE_POOL[self._tls_idx]
        self.impersonate = chosen
        if slot is not None:
            slot.impersonate = chosen
        return chosen

    def _effective_impersonate(self, slot: Optional[ProxySlot] = None) -> str:
        if self.impersonate_mode.lower() != "auto":
            return self.impersonate_mode
        if slot is not None and slot.impersonate:
            return slot.impersonate
        return self.impersonate

    def build_headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = dict(DEFAULT_HEADERS)
        if self.user_agent:
            headers["User-Agent"] = self.user_agent
        elif not CURL_CFFI_AVAILABLE:
            headers["User-Agent"] = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
            )
        if extra:
            headers.update(extra)
        return headers

    def _looks_blocked(self, resp: HttpResponse) -> bool:
        if resp.status_code in (403, 439, 498):
            return True
        ct = resp.headers.get("content-type", "").lower()
        if "text/html" in ct:
            low = resp.text[:4000].lower()
            return any(m in low for m in _ANTIBOT_MARKERS)
        return False

    def _raise_for_status(self, resp: HttpResponse, url: str) -> None:
        code = resp.status_code
        if code == 404:
            raise OzonNotFoundError(f"Resource not found (404): {url}")
        if code == 429:
            raise OzonRateLimitError(f"Ozon rate limit HTTP 429 at {url}")
        if self._looks_blocked(resp):
            raise OzonAntiBotError(
                f"HTTP {code} Ozon anti-bot challenge at {url}. "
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
            target = self._last_direct_ts + self.direct_min_interval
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
        }


class SyncOzonTransport(BaseOzonTransport):
    """Synchronous HTTP transport for Ozon Composer JSON & HTML endpoints."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._lock = threading.RLock()
        self._cffi_sessions: Dict[Tuple[Optional[str], str], Any] = {}
        self._httpx_clients: Dict[Optional[str], Any] = {}
        self._requests_sessions: Dict[Optional[str], Any] = {}
        # Initialize default primary session eagerly so _tls_name() & legacy attrs stay intact
        self._get_or_create_client(self.proxy, self.impersonate)

    @property
    def _cffi_session(self) -> Any:
        return self._cffi_sessions.get((self.proxy, self.impersonate))

    @property
    def _httpx_client(self) -> Any:
        return self._httpx_clients.get(self.proxy)

    @property
    def _requests_session(self) -> Any:
        return self._requests_sessions.get(self.proxy)

    def _init_clients(self) -> None:
        self._get_or_create_client(self.proxy, self.impersonate)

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
        with self._lock:
            if CURL_CFFI_AVAILABLE and cffi_requests is not None:
                key = (proxy, impersonate)
                sess = self._cffi_sessions.get(key)
                if sess is None:
                    sess = self._create_cffi_session(proxy, impersonate)
                    self._cffi_sessions[key] = sess
                return "cffi", sess
            if httpx is not None:  # pragma: no cover
                client = self._httpx_clients.get(proxy)
                if client is None:
                    transport = httpx.HTTPTransport(local_address="0.0.0.0") if self.force_ipv4 else None
                    client = httpx.Client(
                        http2=HTTP2_AVAILABLE,
                        timeout=httpx.Timeout(self.timeout),
                        proxy=proxy,
                        transport=transport,
                        cookies=self.cookies_dict or None,
                        follow_redirects=True,
                    )
                    self._httpx_clients[proxy] = client
                return "httpx", client
            if std_requests is not None:  # pragma: no cover
                sess = self._requests_sessions.get(proxy)
                if sess is None:
                    sess = std_requests.Session()
                    if self.cookies_dict:
                        sess.cookies.update(self.cookies_dict)
                    if proxy:
                        sess.proxies.update({"http": proxy, "https": proxy})
                    self._requests_sessions[proxy] = sess
                return "requests", sess
            raise RuntimeError("Install `httpx` or `requests` to perform HTTP requests")

    def _close_proxy_session(self, proxy: Optional[str]) -> None:
        """Close and evict all cached sessions bound to `proxy` so cookies/sockets are discarded."""
        with self._lock:
            for key in [k for k in list(self._cffi_sessions) if k[0] == proxy]:
                obj = self._cffi_sessions.pop(key, None)
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:
                        pass
            for mapping in (self._httpx_clients, self._requests_sessions):
                obj = mapping.pop(proxy, None)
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
        target_proxy = self.proxy if proxy is None else proxy
        target_imp = self.impersonate if impersonate is None else impersonate
        kind, client = self._get_or_create_client(target_proxy, target_imp)
        req_headers = self.build_headers(headers)
        if kind == "cffi":
            r = client.get(url, params=params, headers=req_headers)
        elif kind == "httpx":
            r = client.get(url, params=params, headers=req_headers)
        else:
            r = client.get(url, params=params, headers=req_headers, timeout=self.timeout)
        return HttpResponse(
            status_code=r.status_code,
            text=r.text,
            content=r.content,
            headers={k.lower(): v for k, v in r.headers.items()},
        )

    def rotate_proxy(
        self,
        change_url: Optional[str] = None,
        proxy_url: Optional[str] = None,
    ) -> bool:
        """Trigger proxy IP rotation URL, discard old keepalive sockets/cookies, and rotate TLS."""
        target_change = (change_url or self.proxy_change_url or "").strip()
        if not target_change:
            return False
        target_proxy = self.proxy if proxy_url is None else proxy_url
        with self._lock:
            try:
                if httpx is not None:
                    with httpx.Client(timeout=8.0) as c:
                        status_code = c.get(target_change).status_code
                elif std_requests is not None:
                    status_code = std_requests.get(target_change, timeout=8.0).status_code
                else:
                    return False
                if status_code < 400:
                    self.ip_rotations += 1
                    self._close_proxy_session(target_proxy)
                    self._next_impersonate()
                logger.info(f"Proxy IP rotation requested: HTTP {status_code}")
                time.sleep(2.0)
                return status_code < 400
            except Exception as exc:
                logger.warning(f"Proxy rotation failed: {exc}")
                return False

    def get_json(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        """Fetch JSON payload with ProxyPool failover, MobileProxy rotation, and bounded direct-IP safety."""
        if self.has_proxy_pool and self.proxy_pool is not None:
            return self._get_json_with_pool(url, params=params, headers=headers)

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
                    url,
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

                self._raise_for_status(resp, url)
                try:
                    return resp.json()
                except Exception:
                    return resp.text
            except OzonAntiBotError:
                if self.use_browser_fallback:
                    from ozon_parser.browser import fetch_composer_json_via_browser

                    return fetch_composer_json_via_browser(
                        url,
                        headless=self.browser_headless,
                        proxy=self.proxy,
                    )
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
                            from ozon_parser.browser import fetch_composer_json_via_browser

                            return fetch_composer_json_via_browser(
                                url,
                                headless=self.browser_headless,
                                proxy=slot.url,
                            )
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
                    return resp.json()
                except Exception:
                    return resp.text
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
            from ozon_parser.browser import fetch_composer_json_via_browser

            return fetch_composer_json_via_browser(
                url,
                headless=self.browser_headless,
                proxy=last_proxy_used,
            )
        raise last_exc or OzonNetworkError(f"All proxies in pool failed or cooling down for {url}")

    def _tls_name(self) -> str:
        if self._cffi_sessions or (CURL_CFFI_AVAILABLE and cffi_requests is not None):
            return "curl_cffi"
        if self._httpx_clients or httpx is not None:
            return "httpx"
        return "requests"

    def ping(self, url: str = f"{OZON_BASE_URL}/api/composer-api.bx/page/json/v2?url=/") -> Dict[str, Any]:
        """Measure latency, ProxyPool health, and anti-bot status against Ozon."""
        slot: Optional[ProxySlot] = None
        target_proxy = self.proxy
        target_imp = self.impersonate
        if self.has_proxy_pool and self.proxy_pool is not None:
            slot = self.proxy_pool.acquire_sync()
            if slot is not None:
                target_proxy = slot.url
                target_imp = self._effective_impersonate(slot)

        t0 = time.perf_counter()
        try:
            resp = self._raw_get(url, proxy=target_proxy, impersonate=target_imp)
            ms = round((time.perf_counter() - t0) * 1000, 1)
            blocked = self._looks_blocked(resp)
            if slot is not None and self.proxy_pool is not None:
                if resp.status_code == 200 and not blocked:
                    self.proxy_pool.mark_success(slot)
                elif blocked or resp.status_code == 429:
                    self.proxy_pool.mark_blocked(slot, reason=f"ping HTTP {resp.status_code}")
            info: Dict[str, Any] = {
                "ok": resp.status_code == 200 and not blocked,
                "status_code": resp.status_code,
                "blocked": blocked,
                "latency_ms": ms,
                "bytes": len(resp.content),
                "tls": self._tls_name(),
                "impersonate": target_imp,
                "proxy": mask_proxy_url(target_proxy),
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
                "latency_ms": ms,
                "error": str(exc),
                "tls": self._tls_name(),
                "impersonate": target_imp,
                "proxy": mask_proxy_url(target_proxy),
                "ip_rotations": self.ip_rotations,
            }
            if self.proxy_pool is not None:
                info["pool_total"] = len(self.proxy_pool)
                info["pool_healthy"] = self.proxy_pool.healthy_count()
            return info

    def close(self) -> None:
        with self._lock:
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
        _, client = await self._ensure_client(proxy=proxy, impersonate=impersonate)
        req_headers = self.build_headers(headers)
        r = await client.get(url, params=params, headers=req_headers)
        return HttpResponse(
            status_code=r.status_code,
            text=r.text,
            content=r.content,
            headers={k.lower(): v for k, v in r.headers.items()},
        )

    async def get_json(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        """Async fetch JSON payload with ProxyPool failover, rotation, and bounded direct-IP retry."""
        if self.has_proxy_pool and self.proxy_pool is not None:
            return await self._get_json_with_pool_async(url, params=params, headers=headers)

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
                    url,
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

                self._raise_for_status(resp, url)
                try:
                    return resp.json()
                except Exception:
                    return resp.text
            except (OzonNotFoundError, OzonAntiBotError, OzonRateLimitError):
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
                    return resp.json()
                except Exception:
                    return resp.text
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
        t0 = time.perf_counter()
        try:
            resp = await self._raw_get(url, proxy=target_proxy, impersonate=target_imp)
            ms = round((time.perf_counter() - t0) * 1000, 1)
            blocked = self._looks_blocked(resp)
            if slot is not None and self.proxy_pool is not None:
                if resp.status_code == 200 and not blocked:
                    self.proxy_pool.mark_success(slot)
                elif blocked or resp.status_code == 429:
                    self.proxy_pool.mark_blocked(slot, reason=f"ping HTTP {resp.status_code}")
            return {
                "ok": resp.status_code == 200 and not blocked,
                "status_code": resp.status_code,
                "blocked": blocked,
                "latency_ms": ms,
                "bytes": len(resp.content),
                "proxy": mask_proxy_url(target_proxy),
                "impersonate": target_imp,
                "ip_rotations": self.ip_rotations,
            }
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            return {
                "ok": False,
                "status_code": 0,
                "blocked": False,
                "latency_ms": ms,
                "error": str(exc),
                "proxy": mask_proxy_url(target_proxy),
                "impersonate": target_imp,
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

"""
Browser session harvester and fallback for Ozon (`ozon_parser.browser`).

Supports three transparent backends for visible interactive session/cookie capture:
1. Optional `[browser]` extra (`selenium` + `selenium-stealth` with Chrome or Edge fallback)
2. Optional `playwright` if installed
3. Zero-dependency built-in Chromium CDP launcher (`chrome.exe` / `msedge.exe` / `chromium`)
   so GUI cookie capture (`harvest_ozon_session`) works even without installing `[browser]`.

Note: Never attempts automated CAPTCHA/PoW bypass; interactive mode (`headless=False`)
waits cleanly while the user lets the page load or completes any verification in their browser.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import logging
import os
import re
import select
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from ozon_parser.config import OZON_BASE_URL
from ozon_parser.cookies import infer_impersonate_from_ua
from ozon_parser.exceptions import OzonAntiBotError
from ozon_parser.proxy_pool import normalize_proxy_url

logger = logging.getLogger("ozon_parser.browser")

_BLOCKED_INDICATORS = (
    "cloudflare",
    "checking your browser",
    "enable javascript",
    "access denied",
    "ddos-guard",
    "проверка браузера",
    "доступ ограничен",
    "access restricted",
    "captcha.html",
    "challenge.html",
    "fab_cp_",
    "fab_chlg_",
    "ozon-antibot",
    "\"captchaurl\"",
    "\"challengeurl\"",
)


def is_browser_available() -> bool:
    """Return True when optional `selenium` (`[browser]` extra) is installed."""
    try:
        import selenium  # noqa: F401
        return True
    except ImportError:
        return False


def _find_chromium_binary() -> Optional[str]:
    """Locate system Google Chrome, Chromium, or Microsoft Edge executable."""
    env_bin = os.environ.get("OZON_BROWSER_BIN") or os.environ.get("CHROME_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin

    candidates: List[str] = []
    if os.name == "nt":
        for root in (
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ):
            if not root:
                continue
            candidates.extend(
                [
                    os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"),
                    os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"),
                    os.path.join(root, "Chromium", "Application", "chrome.exe"),
                ]
            )
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "chrome"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            ]
        )

    for path in candidates:
        if path and Path(path).is_file():
            return path
    return None


def is_cdp_browser_available() -> bool:
    """Return True when a local Chrome/Edge/Chromium binary is available for CDP capture."""
    return _find_chromium_binary() is not None


def is_session_capture_available() -> bool:
    """Return True when Selenium, Playwright, or local Chrome/Edge CDP capture can run."""
    if is_browser_available() or is_cdp_browser_available():
        return True
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


class _LocalAuthProxyForwarder:
    """
    Lightweight local HTTP proxy tunnel (`127.0.0.1:0` -> upstream `http://user:pass@host:port`)
    so Chromium/Edge `--proxy-server` handles authenticated HTTP proxies seamlessly.
    """

    def __init__(self, proxy_url: str) -> None:
        parsed = urlparse(proxy_url)
        if not parsed.hostname or not parsed.port:
            raise ValueError(f"Invalid upstream proxy URL: {proxy_url!r}")
        self.upstream_host = parsed.hostname
        self.upstream_port = int(parsed.port)
        self.username = unquote(parsed.username or "")
        self.password = unquote(parsed.password or "")
        token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
        self.auth_header = f"Proxy-Authorization: Basic {token}\r\n".encode("ascii")
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self._sock.settimeout(0.5)
        self.port = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "_LocalAuthProxyForwarder":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except Exception:
            pass

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _handle_client(self, client: socket.socket) -> None:
        upstream: Optional[socket.socket] = None
        try:
            client.settimeout(15.0)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = client.recv(4096)
                if not chunk:
                    break
                buf += chunk
            if not buf:
                return
            head, sep, rest = buf.partition(b"\r\n\r\n")
            if not any(line.lower().startswith(b"proxy-authorization:") for line in head.split(b"\r\n")):
                head = head + b"\r\n" + self.auth_header.rstrip(b"\r\n")
            upstream = socket.create_connection((self.upstream_host, self.upstream_port), timeout=15.0)
            upstream.settimeout(None)
            client.settimeout(None)
            upstream.sendall(head + sep + rest)

            sockets = [client, upstream]
            while not self._stop.is_set():
                readable, _, exceptional = select.select(sockets, [], sockets, 1.0)
                if exceptional:
                    break
                for src in readable:
                    dst = upstream if src is client else client
                    data = src.recv(65536)
                    if not data:
                        return
                    dst.sendall(data)
        except Exception:
            pass
        finally:
            for s in (client, upstream):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass


@contextmanager
def _browser_proxy_context(proxy: Optional[str]) -> Iterator[Optional[str]]:
    """Normalize proxy URL and spin up local auth tunnel if HTTP credentials are present."""
    if not proxy or not str(proxy).strip():
        yield None
        return
    norm = normalize_proxy_url(proxy)
    if not norm:
        yield None
        return
    parsed = urlparse(norm)
    scheme = (parsed.scheme or "http").lower()
    if (parsed.username or parsed.password) and scheme in ("http", "https"):
        fwd = _LocalAuthProxyForwarder(norm).start()
        try:
            yield fwd.local_url
        finally:
            fwd.stop()
        return
    if parsed.username or parsed.password:
        # Chromium does not accept user:pass@ inside socks5:// --proxy-server
        host = f"[{parsed.hostname}]" if parsed.hostname and ":" in parsed.hostname else parsed.hostname
        logger.warning("Chromium does not support inline credentials for SOCKS5 proxies; passing host:port only.")
        yield f"{scheme}://{host}:{parsed.port}" if host and parsed.port else None
        return
    yield norm


def _is_page_blocked(url: str, page_source: str) -> bool:
    url_low = (url or "").lower()
    if any(tok in url_low for tok in ("captcha.html", "challenge.html", "/antibot")):
        return True
    src_low = (page_source or "").lower()
    return any(ind in src_low for ind in _BLOCKED_INDICATORS)


def _create_chrome_driver(headless: bool = True, proxy: Optional[str] = None) -> object:
    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options as ChromeOptions
    except ImportError as exc:  # pragma: no cover
        raise OzonAntiBotError(
            'Optional browser fallback requires `selenium`. Install via: uv add "ozon-sdk-pro[browser]"'
        ) from exc

    options = ChromeOptions()
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    options.add_argument("--disable-extensions")
    options.add_argument("--window-size=1920,1080")
    if headless:
        options.add_argument("--headless=new")
    if proxy:
        options.add_argument(f"--proxy-server={proxy}")

    driver = None
    try:
        driver = webdriver.Chrome(options=options)
    except Exception as chrome_exc:
        try:
            from selenium.webdriver.edge.options import Options as EdgeOptions

            edge_opts = EdgeOptions()
            edge_opts.add_argument("--no-sandbox")
            edge_opts.add_argument("--disable-dev-shm-usage")
            edge_opts.add_argument("--disable-blink-features=AutomationControlled")
            edge_opts.add_experimental_option("excludeSwitches", ["enable-automation"])
            edge_opts.add_experimental_option("useAutomationExtension", False)
            edge_opts.add_argument("--window-size=1920,1080")
            if headless:
                edge_opts.add_argument("--headless=new")
            if proxy:
                edge_opts.add_argument(f"--proxy-server={proxy}")
            driver = webdriver.Edge(options=edge_opts)
        except Exception:
            raise chrome_exc

    try:
        from selenium_stealth import stealth  # type: ignore[import-untyped]

        stealth(
            driver,
            languages=["ru-RU", "ru"],
            vendor="Google Inc.",
            platform="Win32",
            webgl_vendor="Intel Inc.",
            renderer="Intel Iris OpenGL Engine",
            fix_hairline=True,
        )
    except Exception:
        pass
    driver.set_page_load_timeout(60)  # type: ignore[attr-defined]
    return driver


# ------------------ Zero-Dependency Chromium CDP Helper ------------------


class _MinimalCDPClient:
    """Minimal RFC-6455 WebSocket client over stdlib `socket` for Chromium CDP."""

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        parsed = urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(handshake)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket handshake failed")
            buf += chunk
        self._msg_id = 0

    def _send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask_key = os.urandom(4)
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            chunk = self._sock.recv(n - len(out))
            if not chunk:
                raise EOFError("CDP socket closed")
            out.extend(chunk)
        return bytes(out)

    def _recv_frame(self) -> str:
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if b2 & 0x80:
                mask = self._recv_exact(4)
                data = bytearray(self._recv_exact(length))
                for i in range(length):
                    data[i] ^= mask[i % 4]
                payload = bytes(data)
            else:
                payload = self._recv_exact(length)
            if opcode == 0x8:
                raise EOFError("CDP WebSocket closed")
            if opcode == 0x9:  # Ping -> Pong
                pong = bytearray([0x8A, 0x80]) + os.urandom(4)
                self._sock.sendall(bytes(pong))
                continue
            if opcode in (0x1, 0x0):
                return payload.decode("utf-8", errors="replace")

    def call(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._msg_id += 1
        target_id = self._msg_id
        self._send_text(json.dumps({"id": target_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            raw = self._recv_frame()
            msg = json.loads(raw)
            if msg.get("id") == target_id:
                return msg
        raise TimeoutError(f"CDP call timed out: {method}")

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass


def _harvest_via_cdp(
    url: str,
    *,
    headless: bool = False,
    proxy: Optional[str] = None,
    wait_seconds: int = 90,
) -> Dict[str, Any]:
    """Open local Chrome/Edge via CDP and capture Ozon cookies + User-Agent cleanly."""
    binary = _find_chromium_binary()
    if not binary:
        raise OzonAntiBotError(
            'Optional browser capture requires `selenium` (`uv add "ozon-sdk-pro[browser]"`) or installed Chrome/Edge.'
        )

    tmpdir = tempfile.mkdtemp(prefix="ozon_cdp_")
    proc: Optional[subprocess.Popen[bytes]] = None
    cdp: Optional[_MinimalCDPClient] = None
    try:
        args = [
            binary,
            "--remote-debugging-port=0",
            f"--user-data-dir={tmpdir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--window-size=1280,900",
        ]
        if headless:
            args.append("--headless=new")
        if proxy:
            args.append(f"--proxy-server={proxy}")
        args.append(url)

        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = Path(tmpdir) / "DevToolsActivePort"
        port = 0
        for _ in range(40):
            if proc.poll() is not None:
                break
            if port_file.is_file():
                lines = port_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                if lines and lines[0].strip().isdigit():
                    port = int(lines[0].strip())
                    break
            time.sleep(0.25)
        if port <= 0:
            raise OzonAntiBotError("Could not attach to Chromium DevTools port.")

        ws_url = None
        for _ in range(25):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=3.0) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                for tgt in targets:
                    if tgt.get("type") == "page" and tgt.get("webSocketDebuggerUrl"):
                        ws_url = str(tgt["webSocketDebuggerUrl"])
                        break
                if ws_url:
                    break
            except Exception:
                time.sleep(0.25)
        if not ws_url:
            raise OzonAntiBotError("Could not locate Chrome/Edge page target for cookie capture.")

        cdp = _MinimalCDPClient(ws_url, timeout=10.0)
        try:
            cdp.call("Network.enable")
        except Exception:
            pass

        last_cookies: List[Dict[str, Any]] = []
        user_agent = ""
        detected_base = OZON_BASE_URL
        deadline = time.time() + max(5, int(wait_seconds))
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                eval_res = cdp.call(
                    "Runtime.evaluate",
                    {
                        "expression": (
                            "JSON.stringify({href: location.href, ua: navigator.userAgent, "
                            "len: (document.body ? document.body.innerText.length : 0), "
                            "html: document.documentElement ? document.documentElement.outerHTML.slice(0, 4000) : ''})"
                        ),
                        "returnByValue": True,
                    },
                )
                raw_val = (((eval_res.get("result") or {}).get("result") or {}).get("value")) or "{}"
                state = json.loads(raw_val)
                user_agent = str(state.get("ua") or user_agent)
                href = str(state.get("href") or "")
                parsed_href = urlparse(href)
                if parsed_href.netloc and "ozon." in parsed_href.netloc.lower():
                    detected_base = f"{parsed_href.scheme or 'https'}://{parsed_href.netloc}"
                cookies_resp = cdp.call("Network.getAllCookies")
                all_c = ((cookies_resp.get("result") or {}).get("cookies")) or []
                ozon_cookies = [c for c in all_c if "ozon" in str(c.get("domain") or "").lower()]
                if ozon_cookies:
                    last_cookies = ozon_cookies
                blocked_now = _is_page_blocked(href, str(state.get("html") or ""))
                if not blocked_now and int(state.get("len") or 0) > 120 and ozon_cookies:
                    break
            except Exception:
                break
            time.sleep(1.5)

        cookie_str = "; ".join(
            f"{c['name']}={c['value']}" for c in last_cookies if c.get("name") and c.get("value")
        )
        return {
            "cookies": cookie_str,
            "user_agent": user_agent,
            "impersonate": infer_impersonate_from_ua(user_agent) or "chrome136",
            "base_url": detected_base,
            "backend": f"cdp:{Path(binary).name}",
            "count": len(last_cookies),
        }
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        shutil.rmtree(tmpdir, ignore_errors=True)


def harvest_ozon_session(
    url: str = OZON_BASE_URL,
    *,
    headless: bool = False,
    proxy: Optional[str] = None,
    wait_seconds: int = 90,
    allow_cdp_fallback: bool = True,
) -> Dict[str, Any]:
    """
    Open Ozon in Chrome/Edge (`headless=False` by default so the user can view or complete
    any browser check) and return `{"cookies": ..., "user_agent": ..., "impersonate": ..., "backend": ...}`.
    """
    with _browser_proxy_context(proxy) as safe_proxy:
        if is_browser_available():
            driver = _create_chrome_driver(headless=headless, proxy=safe_proxy)
            last_cookies: List[Dict[str, Any]] = []
            user_agent = ""
            detected_base = OZON_BASE_URL
            try:
                driver.get(url)  # type: ignore[attr-defined]
                deadline = time.time() + max(5, int(wait_seconds))
                while time.time() < deadline:
                    try:
                        cur_url = str(getattr(driver, "current_url", "") or "")
                        parsed_cur = urlparse(cur_url)
                        if parsed_cur.netloc and "ozon." in parsed_cur.netloc.lower():
                            detected_base = f"{parsed_cur.scheme or 'https'}://{parsed_cur.netloc}"
                        source = str(getattr(driver, "page_source", "") or "")
                        try:
                            cdp_resp = driver.execute_cdp_cmd("Network.getAllCookies", {})  # type: ignore[attr-defined]
                            all_cdp = (cdp_resp or {}).get("cookies") or []
                            cookies = [
                                c for c in all_cdp if "ozon" in str(c.get("domain") or "").lower()
                            ] or list(driver.get_cookies() or [])  # type: ignore[attr-defined]
                        except Exception:
                            cookies = list(driver.get_cookies() or [])  # type: ignore[attr-defined]
                        if cookies:
                            last_cookies = cookies
                        try:
                            ua_val = driver.execute_script("return navigator.userAgent;")  # type: ignore[attr-defined]
                            if ua_val:
                                user_agent = str(ua_val)
                        except Exception:
                            pass
                        if not _is_page_blocked(cur_url, source) and len(source) > 1500 and cookies:
                            break
                    except Exception:
                        break
                    time.sleep(1.5)
                cookie_str = "; ".join(
                    f"{c['name']}={c['value']}" for c in last_cookies if c.get("name") and c.get("value")
                )
                return {
                    "cookies": cookie_str,
                    "user_agent": user_agent,
                    "impersonate": infer_impersonate_from_ua(user_agent) or "chrome136",
                    "base_url": detected_base,
                    "backend": "selenium",
                    "count": len(last_cookies),
                }
            finally:
                try:
                    driver.quit()  # type: ignore[attr-defined]
                except Exception:
                    pass

        if not allow_cdp_fallback:
            raise OzonAntiBotError(
                'Optional browser fallback requires `selenium`. Install via: uv add "ozon-sdk-pro[browser]"'
            )

        return _harvest_via_cdp(
            url,
            headless=headless,
            proxy=safe_proxy,
            wait_seconds=wait_seconds,
        )


def harvest_ozon_cookies(
    url: str = OZON_BASE_URL,
    *,
    headless: bool = False,
    proxy: Optional[str] = None,
    wait_seconds: int = 90,
    allow_cdp_fallback: bool = False,
) -> str:
    """
    Open Ozon in Chrome/Edge, wait for session cookies, and return a serialized `Cookie` header string.
    """
    res = harvest_ozon_session(
        url,
        headless=headless,
        proxy=proxy,
        wait_seconds=wait_seconds,
        allow_cdp_fallback=allow_cdp_fallback,
    )
    return str(res.get("cookies") or "")


def fetch_composer_json_via_browser(
    api_url: str,
    *,
    headless: bool = True,
    proxy: Optional[str] = None,
    timeout: int = 45,
) -> Dict:
    """
    Fetch Ozon composer JSON payload via headless/visible Chrome/Edge when HTTP clients hit JS checks.
    Note: does not bypass interactive CAPTCHAs; raises `OzonAntiBotError` if challenged.
    """
    with _browser_proxy_context(proxy) as safe_proxy:
        driver = _create_chrome_driver(headless=headless, proxy=safe_proxy)
        try:
            driver.get(api_url)  # type: ignore[attr-defined]
            deadline = time.time() + max(5, timeout)
            while time.time() < deadline:
                cur_url = str(getattr(driver, "current_url", "") or "")
                html_content = str(getattr(driver, "page_source", "") or "")
                if _is_page_blocked(cur_url, html_content):
                    time.sleep(2.0)
                    continue
                pre_match = re.search(r"<pre[^>]*>(.*?)</pre>", html_content, re.DOTALL | re.IGNORECASE)
                raw_json = pre_match.group(1).strip() if pre_match else None
                if not raw_json and "{" in html_content and "}" in html_content:
                    raw_json = html_content[html_content.find("{") : html_content.rfind("}") + 1]
                if raw_json:
                    try:
                        data = json.loads(raw_json)
                        if isinstance(data, dict) and "widgetStates" in data:
                            return data
                    except json.JSONDecodeError:
                        pass
                time.sleep(1.5)
            raise OzonAntiBotError(
                "Browser fallback timed out or encountered an interactive anti-bot gate at Ozon.",
                status_code=403,
                url=api_url,
            )
        finally:
            try:
                driver.quit()  # type: ignore[attr-defined]
            except Exception:
                pass


__all__ = [
    "fetch_composer_json_via_browser",
    "harvest_ozon_cookies",
    "harvest_ozon_session",
    "is_browser_available",
    "is_cdp_browser_available",
    "is_session_capture_available",
]

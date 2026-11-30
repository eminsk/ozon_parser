"""
Cookie bundle persistence, browser User-Agent / TLS fingerprint alignment,
and Client-Hints builders for Ozon SDK Pro (`ozon_parser.cookies`).
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

_CHROME_UA_RE = re.compile(r"(?:Chrome|CriOS|Edg)/(\d+)")


def parse_cookie_header(cookie_str: Optional[str]) -> Dict[str, str]:
    """Parse a raw HTTP `Cookie` header string into a dict."""
    if not cookie_str or not str(cookie_str).strip():
        return {}
    cookies: Dict[str, str] = {}
    for part in str(cookie_str).split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            if k:
                cookies[k] = v.strip()
    return cookies


def format_cookie_header(cookies: Optional[Union[str, Dict[str, str]]]) -> str:
    """Serialize cookie dict or header string into a canonical `k=v; ...` header string."""
    if not cookies:
        return ""
    if isinstance(cookies, str):
        parsed = parse_cookie_header(cookies)
        if not parsed:
            return cookies.strip()
        cookies = parsed
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v is not None)


def infer_impersonate_from_ua(user_agent: Optional[str]) -> Optional[str]:
    """Infer closest `curl_cffi` TLS impersonation profile from a captured browser User-Agent."""
    if not user_agent:
        return None
    low = user_agent.lower()
    if "iphone" in low or ("safari/" in low and "chrome" not in low and "crios" not in low and "edg/" not in low):
        return "safari184_ios" if "mobile" in low else "safari184"
    m = _CHROME_UA_RE.search(user_agent)
    if not m:
        return None
    ver = int(m.group(1))
    if ver >= 136:
        return "chrome136"
    if ver >= 131:
        return "chrome131"
    return "chrome124"


def build_sec_ch_ua_headers(user_agent: Optional[str]) -> Dict[str, str]:
    """Derive coherent Chromium `sec-ch-ua*` headers matching a browser User-Agent."""
    if not user_agent:
        return {}
    m = _CHROME_UA_RE.search(user_agent)
    if not m:
        return {}
    ver = m.group(1)
    low = user_agent.lower()
    is_mobile = "mobile" in low or "android" in low
    if "android" in low:
        platform = '"Android"'
    elif "mac os" in low or "macintosh" in low:
        platform = '"macOS"'
    elif "linux" in low:
        platform = '"Linux"'
    else:
        platform = '"Windows"'

    brand = '"Microsoft Edge"' if "edg/" in low else '"Google Chrome"'
    return {
        "sec-ch-ua": f'"Not A(Brand";v="99", {brand};v="{ver}", "Chromium";v="{ver}"',
        "sec-ch-ua-mobile": "?1" if is_mobile else "?0",
        "sec-ch-ua-platform": platform,
    }


def extract_cookies_bundle(
    data: Any,
) -> Tuple[Dict[str, str], Optional[str], Optional[Dict[str, Any]]]:
    """
    Extract `(cookies_dict, user_agent, fingerprint)` from flat `{name: val}` JSON
    or a structured bundle (`{"cookies": {...}, "user_agent": ..., "fingerprint": ...}`).
    """
    if not isinstance(data, dict):
        return {}, None, None

    if isinstance(data.get("cookies"), dict):
        raw_cookies = data["cookies"]
        fp = data.get("fingerprint") if isinstance(data.get("fingerprint"), dict) else None
        fp_headers = fp.get("headers", {}) if fp else {}
        ua = data.get("user_agent") or (
            fp_headers.get("user-agent") or fp_headers.get("User-Agent")
            if isinstance(fp_headers, dict)
            else None
        )
        cookies = {str(k): str(v) for k, v in raw_cookies.items() if k and v is not None}
        return cookies, (str(ua) if ua else None), fp

    if isinstance(data.get("cookies"), str):
        cookies = parse_cookie_header(data["cookies"])
        fp = data.get("fingerprint") if isinstance(data.get("fingerprint"), dict) else None
        ua = data.get("user_agent")
        return cookies, (str(ua) if ua else None), fp

    cookies = {
        str(k): str(v)
        for k, v in data.items()
        if k and v is not None and not isinstance(v, (dict, list))
    }
    return cookies, None, None


def load_own_cookies_bundle(
    path: Union[str, Path] = "storage/own_cookies.json",
    *,
    max_age_seconds: Optional[float] = None,
) -> Tuple[Dict[str, str], Optional[str], Optional[Dict[str, Any]]]:
    """Load saved browser session bundle (`own_cookies.json`) safely if present."""
    p = Path(path)
    if not p.is_file():
        return {}, None, None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}, None, None
    if max_age_seconds is not None and isinstance(data, dict):
        saved_at = data.get("saved_at")
        if isinstance(saved_at, (int, float)) and (time.time() - float(saved_at)) > max_age_seconds:
            return {}, None, None
    return extract_cookies_bundle(data)


def save_own_cookies_bundle(
    path: Union[str, Path],
    *,
    cookies: Union[str, Dict[str, str]],
    user_agent: Optional[str] = None,
    fingerprint: Optional[Dict[str, Any]] = None,
) -> Path:
    """Persist structured browser session bundle (`cookies`, `user_agent`, `fingerprint`)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    cookies_dict = parse_cookie_header(cookies) if isinstance(cookies, str) else {
        str(k): str(v) for k, v in cookies.items() if k and v is not None
    }
    fp = dict(fingerprint) if isinstance(fingerprint, dict) else {}
    if not fp.get("impersonate") and user_agent:
        inferred = infer_impersonate_from_ua(user_agent)
        if inferred:
            fp["impersonate"] = inferred
    payload = {
        "cookies": cookies_dict,
        "user_agent": user_agent or "",
        "fingerprint": fp,
        "saved_at": time.time(),
    }
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


__all__ = [
    "build_sec_ch_ua_headers",
    "extract_cookies_bundle",
    "format_cookie_header",
    "infer_impersonate_from_ua",
    "load_own_cookies_bundle",
    "parse_cookie_header",
    "save_own_cookies_bundle",
]

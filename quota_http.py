"""Read an account's usage over plain HTTP, without opening the Settings page in Chromium.

muse.ai serves the numbers through the Next.js server action `fetchSubscriptionAction`. Its id
changes with some of their deploys, so a stale id is looked up again in the site's own scripts.

Adapted from HadesDev99/muse2api (MIT).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from proxy import request_proxy_context

log = logging.getLogger("muse2api")

_SITE = "https://muse.ai/"
_ACTION_RE = re.compile(
    r'createServerReference\)\("([a-f0-9]{20,80})"[^)]{0,200}"fetchSubscriptionAction"')
_DISCOVER_COOLDOWN = 300.0
_lock = threading.Lock()
_action_id = "40b8543b16fd341fb0eabb78dda06647b09e0e8472"
_discovered_at: float | None = None


def _percent(value) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        return None
    return int(value) if float(value).is_integer() else float(value)


def parse_subscription(payload: str) -> dict | None:
    """Quota dict (same keys as the Settings-page reader) from a Flight response, or None."""
    sub = None
    for line in (payload or "").splitlines():
        _, sep, data = line.partition(":")
        if not sep or '"subscription"' not in data:
            continue
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("subscription"), dict):
            sub = obj["subscription"]
            break
    if sub is None:
        return None
    usage = sub.get("usage") if isinstance(sub.get("usage"), dict) else {}
    used = _percent(usage.get("percentUsed"))
    if used is None:
        return None
    tier = sub.get("tier") if isinstance(sub.get("tier"), dict) else {}
    out: dict = {"source": "http", "found": True, "weekly_used_pct": used}
    plan = str(sub.get("usageRowLabel") or tier.get("name") or "").strip()
    if plan:
        out["plan"] = plan
    resets_at = usage.get("resetsAt")
    if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool) and resets_at > 0:
        out["weekly_reset_at"] = int(resets_at)
        out["weekly_reset"] = time.strftime("%b %d", time.localtime(int(resets_at)))
    shown = re.search(r"resets?\s+on\s+(.+)$", str(sub.get("statusSubtitle") or "").strip(), re.I)
    if shown:
        out["weekly_reset"] = shown.group(1).strip()
    topup = str(sub.get("topupRowValueLabel") or "")
    match = re.search(r"(\d+(?:\.\d+)?)\s*%", topup)
    extra = _percent(float(match.group(1))) if match else None
    if extra is not None:
        out["extra_used_pct"] = extra
    left = re.search(r"\(([^)]+)\)", topup)
    if left:
        out["extra_left"] = left.group(1).strip()
    if topup:
        out["extra_expires"] = "never"
    return out


def _discover_action_id(headers: dict, proxy_options: dict) -> str | None:
    """Find the current action id in muse.ai's scripts; at most once per cooldown."""
    import requests
    global _discovered_at
    with _lock:
        now = time.monotonic()
        if _discovered_at is not None and now - _discovered_at < _DISCOVER_COOLDOWN:
            return None
        _discovered_at = now

    def get(url: str, timeout: float) -> str:
        try:
            resp = requests.get(url, headers=headers, timeout=timeout, **proxy_options)
            return resp.text if resp.status_code == 200 else ""
        except requests.RequestException:
            return ""

    # Only the site's own relative scripts: the request carries the account's cookies.
    scripts = sorted({p for p in re.findall(r'(?:src|href)="(/[^"/][^"]*\.js[^"]*)"', get(_SITE, 12))})
    with ThreadPoolExecutor(max_workers=6) as pool:
        for text in pool.map(lambda p: get(_SITE.rstrip("/") + p, 8), scripts):
            found = _ACTION_RE.search(text)
            if found:
                return found.group(1)
    return None


def fetch_quota(engine, cookies: dict, expires: dict | None, proxy: dict | None,
                account_id: str | None = None, timeout: float = 12.0) -> dict:
    """Current usage of one account. Raises MuseGenerationError when Muse gives no numbers."""
    import requests
    from engine import MuseAuthError, MuseGenerationError, MuseProxyError
    from store import EPHEMERAL_AUTH_COOKIES
    global _action_id
    cookies, expires = dict(cookies or {}), dict(expires or {})
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items() if v and k not in EPHEMERAL_AUTH_COOKIES),
    }
    with request_proxy_context(proxy) as proxy_options:
        def call(action: str):
            try:
                resp = requests.post(_SITE, data='[{"includeAgreement":true}]', headers={
                    **headers,
                    "Accept": "text/x-component",
                    "Content-Type": "text/plain;charset=UTF-8",
                    "Next-Action": action,
                    "Origin": "https://muse.ai",
                    "Referer": _SITE,
                    "Sec-Fetch-Dest": "empty",
                    "Sec-Fetch-Mode": "cors",
                    "Sec-Fetch-Site": "same-origin",
                }, timeout=timeout, allow_redirects=False, **proxy_options)
            except requests.RequestException as exc:
                if proxy:
                    raise MuseProxyError(
                        f"账号代理请求失败 ({type(exc).__name__})；请检查代理连接或认证，未回退直连") from None
                raise MuseGenerationError(f"额度接口网络请求失败 ({type(exc).__name__})") from None
            if proxy and resp.status_code == 407:
                raise MuseProxyError("账号代理认证失败 (HTTP 407)，请检查代理用户名和密码")
            if resp.status_code == 401:
                raise MuseAuthError("会话认证失败 (额度接口 HTTP 401)，请在官网确认登录后重新导入 cookie")
            return resp, parse_subscription(resp.text) if resp.status_code == 200 else None

        with _lock:
            action = _action_id
        resp, quota = call(action)
        if not quota:
            fresh = _discover_action_id(headers, proxy_options)
            if fresh and fresh != action:
                resp, quota = call(fresh)
                if quota:
                    with _lock:
                        _action_id = fresh
                    log.info("额度接口的 action id 已更新")
        if engine._harvest_response_cookies(resp, cookies, expires, ignore_deletions=True):
            engine._report_rotated_cookies(account_id, cookies, expires)
    if not quota:
        raise MuseGenerationError(f"额度接口未返回有效用量 (HTTP {resp.status_code})")
    return quota

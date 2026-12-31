"""Direct Noise transport for muse.ai: chat, images and video without Chromium.

Talks to the account's Muse VM through wss://hatch.metaaivm.com/v1/noise, the same encrypted
channel the web page uses. Credentials come from GET /api/session + POST /api/hatch/token with the
account's own cookies. Protocol primitives live in noise_protocol.py.

Rules that protect an account's quota:
  * NoiseFallbackError is raised only while the prompt has certainly not been accepted, so the
    engine may run the same job through Chromium.
  * Once the prompt is out, every failure is a MuseGenerationError (or a subclass). The engine
    never submits it again on the same account.

Adapted from HadesDev99/muse2api (MIT). Error texts follow this repo: store.py and app.py match
on them to decide cooldowns and account rotation.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.parse
import uuid

import websocket

from noise_protocol import (
    CipherState, NoiseXX, _pb_bytes, _pb_parse, _pb_varint,
    decode_service_response, encode_http_request, encode_transport_frames,
)
from proxy import HTTPProxyRelay, request_proxy_context

log = logging.getLogger("muse2api.noise")

_USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/135.0.0.0 Safari/537.36")
_GATEWAY = "wss://hatch.metaaivm.com/v1/noise"
_MIB = 1024 * 1024
_INLINE_TOTAL_BYTES = 8 * _MIB      # Muse's cap for images embedded in one message
_FS_WRITE_CHUNK = 512 * 1024
_VIDEO_EXTS = (".mp4", ".webm", ".mov")
_IMAGE_EXTS = (".webp", ".png", ".jpg", ".jpeg", ".gif")

# A dead or misbehaving socket. TimeoutError, socket.timeout and NoiseStreamReset are OSErrors;
# ValueError covers failed decryption and malformed frames. MuseGenerationError is a RuntimeError
# and must never match here.
_LINK_ERRORS = (websocket.WebSocketException, OSError, ValueError, IndexError)
_TIMEOUTS = (TimeoutError, websocket.WebSocketTimeoutException)

_BUILTIN_PROMPT_RE = re.compile(
    r"内置通道|built[-\s]?in\s+(?:video|channel)|"
    r"(?:chuyển\s*sang|dùng|sử\s*dụng|bật)\s*kênh\s*(?:tích\s*hợp|nội\s*bộ)[^.!?\n]{0,60}"
    r"(?:\?|không|chọn|xác\s*nhận|musegate)",
    re.I,
)
_BUILTIN_REPLY = "Use the built-in Muse video channel for this generation only."
_UNDISPLAYABLE_RE = re.compile(
    r"This message couldn['’]t be displayed|Message formatting couldn['’]t load|"
    r"\bScheduled\s+task\b|\bView\s+scheduled\s+task\b", re.I)
_WORKSPACE_PATH_RE = re.compile(
    r"(?:sandbox://|https?://[^\s)\"']+/(?:media|fs)/raw/)?workspace/[^\s)\"'>]+")


class NoiseFallbackError(Exception):
    """The prompt was not submitted; the engine may use Chromium for this job."""


class NoiseStreamReset(ConnectionError):
    """The gateway reset one request stream."""


# ---------------------------------------------------------------------------
# VM routing / token cache and warm connections, keyed by (account, proxy server)
# ---------------------------------------------------------------------------
_CACHE_TTL_SEC = 900.0          # both the VM id and the gateway token are refreshed after 15 min
_CONN_IDLE_TTL_SEC = 180.0
_CONN_POOL_MAX = 64
_CACHE_LOCK = threading.Lock()
_VM_CACHE: dict[tuple[str, str], dict] = {}
_TOKEN_CACHE: dict[tuple[str, str], dict] = {}
_CONN_POOL: dict[tuple[str, str], dict] = {}


def _fresh_locked(cache: dict, key: tuple[str, str]) -> dict | None:
    entry = cache.get(key)
    if entry and time.monotonic() - entry["ts"] < _CACHE_TTL_SEC:
        return entry
    cache.pop(key, None)
    return None


def seed_session_vm(account_id: str | None, proxy: dict | None, vm_id: str | None,
                    endpoint_url: str | None = None):
    """Remember the VM a session renewal just reported, saving a second /api/session call."""
    if not account_id or not vm_id:
        return
    key = (account_id, (proxy or {}).get("server") or "")
    with _CACHE_LOCK:
        old = _VM_CACHE.get(key)
        if old and old["vm_id"] != vm_id:
            _TOKEN_CACHE.pop(key, None)
        _VM_CACHE[key] = {"vm_id": vm_id, "ts": time.monotonic(),
                          "endpoint_url": endpoint_url or f"wss://{vm_id}.metaaivm.com/"}


def _close_conn(entry: dict | None):
    for key in ("ws", "relay"):
        obj = (entry or {}).get(key)
        if obj is not None:
            try:
                obj.close()
            except Exception:  # noqa: BLE001
                pass


def _prune_pool_locked() -> list[dict]:
    now = time.monotonic()
    dropped = [_CONN_POOL.pop(k) for k in
               [k for k, v in _CONN_POOL.items() if now - v["ts"] >= _CONN_IDLE_TTL_SEC]]
    while len(_CONN_POOL) > _CONN_POOL_MAX:
        dropped.append(_CONN_POOL.pop(min(_CONN_POOL, key=lambda k: _CONN_POOL[k]["ts"])))
    return dropped


def _checkout_conn(key: tuple[str, str]) -> dict | None:
    with _CACHE_LOCK:
        dropped = _prune_pool_locked()
        entry = _CONN_POOL.pop(key, None)
    for old in dropped:
        _close_conn(old)
    return entry


def _checkin_conn(key: tuple[str, str], entry: dict):
    entry["ts"] = time.monotonic()
    with _CACHE_LOCK:
        dropped = [_CONN_POOL.pop(key, None)]
        _CONN_POOL[key] = entry
        dropped += _prune_pool_locked()
    for old in dropped:
        _close_conn(old)


def forget_account(account_id: str | None = None):
    """Drop cached tokens, VM ids and warm sockets (all accounts when no id is given)."""
    with _CACHE_LOCK:
        for cache in (_VM_CACHE, _TOKEN_CACHE):
            for key in [k for k in cache if not account_id or k[0] == account_id]:
                cache.pop(key)
        conns = [_CONN_POOL.pop(k) for k in
                 [k for k in _CONN_POOL if not account_id or k[0] == account_id]]
    for entry in conns:
        _close_conn(entry)


def warm_connection_count() -> int:
    with _CACHE_LOCK:
        dropped = _prune_pool_locked()
        count = len(_CONN_POOL)
    for old in dropped:
        _close_conn(old)
    return count


# ---------------------------------------------------------------------------
# Reading Muse's chat events
# ---------------------------------------------------------------------------
def _normalize_workspace_path(raw: str) -> str:
    s = (raw or "").strip()
    if s.startswith("sandbox://"):
        s = s[len("sandbox://"):]
    elif "/media/raw/" in s:
        s = s.split("/media/raw/", 1)[1]
    elif "/fs/raw/" in s:
        s = s.split("/fs/raw/", 1)[1]
    s = s.split("?", 1)[0].lstrip("/")
    if not s.startswith("workspace/") or ".." in s.split("/"):
        return ""
    return s


def _media_candidates(events: list[dict], expect: str) -> list[dict]:
    """Ordered {path, mime, w, h} of the media these events present, strictly of type `expect`."""
    wanted, other = ((_VIDEO_EXTS, _IMAGE_EXTS) if expect == "video" else (_IMAGE_EXTS, _VIDEO_EXTS))
    found: list[dict] = []
    seen: set[str] = set()

    def add(raw: str, mime: str = "", w=0, h=0) -> bool:
        path = _normalize_workspace_path(raw)
        low = path.lower()
        if not path or path in seen:
            return False
        # The caller's own uploads are never output.
        if low.startswith(("workspace/user/media_library/", "workspace/user/files/")):
            return False
        if low.endswith(other) or not (low.endswith(wanted) or mime.lower().startswith(expect + "/")):
            return False
        seen.add(path)
        try:
            w, h = int(w or 0), int(h or 0)
        except (TypeError, ValueError):
            w = h = 0
        found.append({"path": path, "mime": mime, "w": w, "h": h})
        return True

    def scan_text(text: str, mime: str = "", w=0, h=0):
        for match in _WORKSPACE_PATH_RE.findall(text):
            add(match, mime, w, h)

    def walk(obj, inherited: str = ""):
        if isinstance(obj, dict):
            mime = str(obj.get("mime") or obj.get("mime_type") or obj.get("content_type") or inherited)
            w = obj.get("width") or obj.get("w") or 0
            h = obj.get("height") or obj.get("h") or 0
            primary = False
            for k in ("path", "workspace_path", "file_path", "video_path", "src", "url"):
                if isinstance(obj.get(k), str):
                    primary = add(obj[k], mime, w, h) or primary
            if isinstance(obj.get("variants"), dict):
                for name, val in obj["variants"].items():
                    if primary and str(name).lower() in ("thumbnail", "preview", "poster"):
                        continue
                    if isinstance(val, str):
                        add(val, mime, w, h)
            skip = {"poster", "poster_url", "thumbnail", "thumbnail_url", "preview", "variants"}
            skip |= {"image", "images"} if expect == "video" else {"video", "videos"}
            for k, val in obj.items():
                if k in skip:
                    continue
                if isinstance(val, (dict, list)):
                    walk(val, mime)
                elif isinstance(val, str) and "workspace/" in val:
                    scan_text(val, mime, w, h)
        elif isinstance(obj, list):
            for item in obj:
                walk(item, inherited)
        elif isinstance(obj, str) and "workspace/" in obj:
            scan_text(obj, inherited)

    for ev in events:
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        if ev.get("event_name") == "delta.presentation" and isinstance(payload.get("data"), dict):
            walk(payload["data"])
            for k in ("video_path", "image_path", "path", "fallback_text"):
                if isinstance(payload.get(k), str):
                    walk(payload[k])
        elif ev.get("event_name") == "message.assistant":
            walk(str(ev.get("display_text") or payload.get("display_text") or payload.get("content") or ""))
            for res in ev.get("resources") or payload.get("resources") or []:
                walk(res)
    return found


def _is_commentary(obj) -> bool:
    """Internal narration, not part of the answer."""
    meta = obj.get("metadata") if isinstance(obj, dict) else None
    return isinstance(meta, dict) and (
        meta.get("message_kind") == "commentary" or meta.get("recipient") == "commentary")


def _error_signals(events: list[dict], limit: int = 4000) -> str:
    """Tool output and error strings from the turn, without user text or commentary."""
    parts: list[str] = []

    def walk(val):
        if sum(map(len, parts)) >= limit:
            return
        if isinstance(val, dict):
            if val.get("role") == "user" or _is_commentary(val):
                return
            for k in ("error", "error_message", "reason", "stderr", "detail", "display_text",
                      "message", "text", "output", "content"):
                if k in val:
                    walk(val[k])
            if isinstance(val.get("transcript"), dict):
                walk(val["transcript"].get("messages"))
        elif isinstance(val, list):
            for item in val:
                walk(item)
        elif isinstance(val, str) and val.strip():
            parts.append(val.strip())

    for ev in events or ():
        if (not isinstance(ev, dict) or str(ev.get("event_name") or "").startswith("message.user")
                or _is_commentary(ev) or _is_commentary(ev.get("payload"))):
            continue
        walk(ev.get("payload"))
        walk(ev.get("display_text"))
    return "\n".join(parts)[:limit]


def _done_text(payload: dict) -> str:
    """Assistant text of a delta.message_done payload."""
    transcript = payload.get("transcript")
    if isinstance(transcript, dict):
        parts = [str(c["text"]) for m in transcript.get("messages") or []
                 if isinstance(m, dict) and not _is_commentary(m)
                 for c in m.get("content") or []
                 if isinstance(c, dict) and c.get("type") == "text" and c.get("text")]
        if parts:
            return "".join(parts).strip()
    return str(payload.get("display_text") or payload.get("content") or "").strip()


def _event_text(ev: dict) -> str:
    payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    return str(ev.get("display_text") or payload.get("display_text") or "").strip()


def _status_text(payload: dict) -> str:
    """What the agent says it is doing, without the generic "is working" filler."""
    text = str(payload.get("activity_text") or "").strip()
    if (text.lower() in {"is working", "is responding", "working", "responding", "thinking"}
            or str(payload.get("activity_code") or "").strip().lower() in {"online", "idle"}):
        return ""
    return text


def _root_turn_state(payload: dict) -> str:
    """'done' / 'running' / '' from a task.status payload; sub-agents never end the turn."""
    agent, root = str(payload.get("agent_id") or ""), str(payload.get("root_agent_id") or "")
    status = str(payload.get("status") or "").lower()
    if status == "running":
        return "running"
    if agent and root and agent != root:
        return ""
    if status in ("completed", "failed", "idle") and not int(payload.get("active_subagent_count") or 0):
        return "done"
    return ""


def _unsent_tail(sent: str, full: str) -> str:
    """The part of `full` still missing for a client that already received `sent`.

    Streamed and stored text may differ in whitespace only; when they really diverge there is
    nothing safe to append, because sent text cannot be taken back.
    """
    if full.startswith(sent):
        return full[len(sent):]
    known, matched = "".join(sent.split()), 0
    for pos, ch in enumerate(full):
        if matched == len(known):
            return full[pos:]
        if ch.isspace():
            continue
        if ch != known[matched]:
            return ""
        matched += 1
    return ""


def _raise_text_only_failure(engine, text: str, events: list[dict], expect: str):
    """The turn ended without media: raise the most specific error its text or tool output supports."""
    from engine import (MuseGenerationError, MuseModelRefusalError, MuseQuotaExhaustedError,
                        MuseServiceBusyError)
    from store import Store
    for probe in (text, _error_signals(events)):
        if not probe:
            continue
        clean = engine._clean_model_text(probe)
        if engine._media_quota_exhausted(probe):
            if engine._media_quota_weekly(probe):
                raise MuseQuotaExhaustedError(f"视频周额度已耗尽（恢复时间未知）: {clean}")
            raise MuseQuotaExhaustedError(f"账号视频/媒体额度已耗尽: {clean}")
        if Store.is_region_video_reason(probe):
            raise MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {clean}")
        if engine._media_service_busy(probe):
            raise MuseServiceBusyError(
                f"Muse 媒体服务暂时不可用（上游过载/503），本次未生成媒体: {clean}")
        refusal = engine._media_refusal_text(probe, expect)
        if refusal:
            raise MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {refusal}")
    if not text:
        raise MuseGenerationError("Muse 已结束本轮，但没有返回任何内容")
    clean = engine._clean_model_text(text)
    if _UNDISPLAYABLE_RE.search(text or ""):
        raise MuseGenerationError(f"单账号返回异常或触发风控拦截（已切换账号重试）: {clean}")
    if engine._media_status_pending(text):
        raise MuseGenerationError(f"模型宣称成品已生成但未出现媒体附件，终止等待并重试: {clean}")
    raise MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {clean}")


class NoiseClient:
    """One account's Noise session. Used by a single thread for a single job."""

    # A turn that ended without media can still be publishing it; wait this long while the VM
    # reports itself idle before giving up. Quitting early would burn quota on a second account.
    IDLE_GIVE_UP_SEC = {"image": 60.0, "video": 180.0}
    # Media is sometimes presented moments after the turn is reported complete.
    SETTLE_SEC = 2.5

    def __init__(self, engine, cookies: dict, expires: dict | None = None,
                 account_id: str | None = None, proxy: dict | None = None):
        self.engine = engine
        self.cookies = dict(cookies or {})
        self.expires = dict(expires or {})
        self.account_id = account_id
        self.proxy = dict(proxy) if proxy else None
        self.ws = None
        self._relay: HTTPProxyRelay | None = None
        self.send_cs: CipherState | None = None
        self.recv_cs: CipherState | None = None
        self._stream_id = 0
        self._assemblies: dict[int, tuple[int, dict[int, bytes]]] = {}

    # ------------------------------------------------------------------ credentials
    def _cache_key(self) -> tuple[str, str]:
        aid = self.account_id or hashlib.sha256(
            (self.cookies.get("hatch_sess") or "").encode()).hexdigest()[:12]
        return aid, (self.proxy or {}).get("server") or ""

    def _renew_session(self) -> dict:
        """GET /api/session through the engine's own renewal (One-Tap healing, rotation, VM wake)."""
        from engine import (MuseAuthError, MuseGenerationError, MuseProxyError,
                            MuseSessionUnavailable)
        try:
            res = self.engine.renew_session_http(
                self.cookies, self.expires, wake_vm=True,
                **({"proxy": self.proxy} if self.proxy else {}))
        except (MuseAuthError, MuseProxyError, MuseSessionUnavailable):
            raise
        except MuseGenerationError as exc:
            raise NoiseFallbackError(str(exc)) from None
        if res.get("cookies"):
            self.cookies = dict(res["cookies"])
            self.expires = dict(res.get("cookies_exp") or {})
            self.engine._report_rotated_cookies(self.account_id, self.cookies, self.expires)
        if str(res.get("vm_state") or "").upper() == "DISABLED":
            raise MuseGenerationError("该账号的 Muse 工作区 VM 已被停用，无法生成或对话")
        vm_id = res.get("vm_id")
        if not vm_id:
            raise NoiseFallbackError("/api/session 未返回 vm_id")
        entry = {"vm_id": vm_id, "ts": time.monotonic(),
                 "endpoint_url": res.get("endpoint_url") or f"wss://{vm_id}.metaaivm.com/"}
        with _CACHE_LOCK:
            _VM_CACHE[self._cache_key()] = entry
        return entry

    def _request_token(self, vm: dict):
        import requests
        from engine import MuseProxyError
        from store import EPHEMERAL_AUTH_COOKIES
        headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Content-Type": "application/json",
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/thread/new",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items()
                                if v and k not in EPHEMERAL_AUTH_COOKIES),
        }
        with request_proxy_context(self.proxy) as proxy_options:
            try:
                resp = requests.post(
                    "https://muse.ai/api/hatch/token", headers=headers,
                    json={"vmAddress": vm["endpoint_url"], "vmName": vm["vm_id"]},
                    timeout=15, allow_redirects=False, **proxy_options)
            except requests.RequestException as exc:
                # The exception text can contain the proxy URL with its credentials.
                if self.proxy:
                    raise MuseProxyError(
                        f"账号代理请求失败 ({type(exc).__name__})；请检查代理连接或认证，未回退直连") from None
                raise NoiseFallbackError(
                    f"/api/hatch/token 网络请求失败 ({type(exc).__name__})") from None
        if self.proxy and resp.status_code == 407:
            raise MuseProxyError("账号代理认证失败 (HTTP 407)，请检查代理用户名和密码")
        return resp

    def _credentials(self) -> dict:
        from engine import MuseAuthError
        key = self._cache_key()
        with _CACHE_LOCK:
            vm = _fresh_locked(_VM_CACHE, key)
            token = _fresh_locked(_TOKEN_CACHE, key)
        if vm and token:
            return {**vm, **token}
        seeded = vm is not None
        vm = vm or self._renew_session()
        resp = self._request_token(vm)
        if resp.status_code != 200 and seeded:
            # The remembered VM or cookie may be out of date: renew for real, then ask once more.
            vm = self._renew_session()
            resp = self._request_token(vm)
        if resp.status_code == 401:
            raise MuseAuthError("会话认证失败 (/api/hatch/token HTTP 401)，请在官网确认登录后重新导入 cookie")
        if resp.status_code != 200:
            raise NoiseFallbackError(f"/api/hatch/token HTTP {resp.status_code}")
        if self.engine._harvest_response_cookies(resp, self.cookies, self.expires, ignore_deletions=True):
            self.engine._report_rotated_cookies(self.account_id, self.cookies, self.expires)
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not body.get("token"):
            raise NoiseFallbackError("/api/hatch/token 未返回有效 token")
        token = {"token": str(body["token"]), "notary_token": str(body.get("notary_token") or ""),
                 "ts": time.monotonic()}
        with _CACHE_LOCK:
            _TOKEN_CACHE[key] = token
        return {**vm, **token}

    # ------------------------------------------------------------------ connection
    def _open_ws(self, creds: dict):
        from engine import MuseProxyError
        params = {"vm_id": creds["vm_id"], "auth_token": creds["token"]}
        if creds.get("notary_token"):
            params["notary_token"] = creds["notary_token"]
        params.update(app_id="hatch-web", app_version="2", request_id=str(uuid.uuid4()))
        options: dict = {"timeout": 25, "origin": "https://muse.ai",
                         "header": [f"User-Agent: {_USER_AGENT}", "Accept-Language: en-US,en;q=0.9"]}
        if self.proxy:
            # The relay speaks HTTP CONNECT locally for both HTTP and SOCKS5 upstreams, keeps the
            # credentials out of websocket-client's errors, and never falls back to a direct route.
            self._relay = HTTPProxyRelay(self.proxy)
            relay = urllib.parse.urlsplit(self._relay.url)
            options.update(http_proxy_host=relay.hostname, http_proxy_port=relay.port,
                           proxy_type="http")
        try:
            self.ws = websocket.create_connection(
                f"{_GATEWAY}?{urllib.parse.urlencode(params)}", **options)
        except Exception as exc:  # noqa: BLE001
            self.close()
            if isinstance(exc, websocket.WebSocketProxyException):
                raise MuseProxyError(
                    f"账号代理连接 Noise 网关失败 ({type(exc).__name__})；未回退直连") from None
            status = getattr(exc, "status_code", None)
            raise NoiseFallbackError(
                f"Noise 网关连接失败 ({type(exc).__name__}{f' HTTP {status}' if status else ''})") from None
        try:
            noise = NoiseXX()
            self.ws.send_binary(noise.write_msg1(_pb_bytes(1, os.urandom(32))))
            noise.read_msg2(self._recv_raw())
            self.ws.send_binary(noise.write_msg3(b""))
            self.send_cs, self.recv_cs = noise.split()
        except Exception as exc:  # noqa: BLE001
            self.close()
            raise NoiseFallbackError(f"Noise 握手失败 ({type(exc).__name__})") from None

    def connect(self, reuse: bool = True):
        self._assemblies.clear()
        if reuse:
            entry = _checkout_conn(self._cache_key())
            if entry:
                self.ws, self._relay = entry["ws"], entry["relay"]
                self.send_cs, self.recv_cs = entry["send_cs"], entry["recv_cs"]
                self._stream_id = entry["stream_id"]
                # The gateway drops idle sockets silently; one cheap round trip proves this one
                # works, so a prompt is never written into a dead connection.
                if self._vm_idle() is not None:
                    return
                self.close()
        self._stream_id = 0
        for attempt in range(3):
            creds = self._credentials()
            try:
                self._open_ws(creds)
                return
            except NoiseFallbackError:
                if attempt == 2:
                    raise
                # First suspect an expired token, then a VM that is still waking up.
                with _CACHE_LOCK:
                    _TOKEN_CACHE.pop(self._cache_key(), None)
                    if attempt:
                        _VM_CACHE.pop(self._cache_key(), None)
                if attempt:
                    time.sleep(3.0)

    def verify(self):
        """Prove the session, token and gateway all work, and leave a warm connection behind."""
        try:
            forget_account(self._cache_key()[0])
            self._renew_session()
            self.connect(reuse=False)
            if self._vm_idle() is None:
                raise NoiseFallbackError("Muse 工作区 VM 未响应 /health")
            self.release()
        finally:
            self.close()

    def _reconnect(self):
        """Resume a submitted turn on a new socket. Never raises an error that allows a resubmit."""
        from engine import MuseGenerationError, MuseSessionUnavailable
        self.close()
        try:
            self.connect(reuse=False)
        except (NoiseFallbackError, MuseSessionUnavailable) as exc:
            raise MuseGenerationError(f"重连 Muse 会话失败: {exc}") from None

    def release(self):
        """Keep a clean connection warm for this account's next job."""
        if self.ws is None or self._assemblies:
            self.close()
            return
        entry = {"ws": self.ws, "relay": self._relay, "send_cs": self.send_cs,
                 "recv_cs": self.recv_cs, "stream_id": self._stream_id}
        self.ws = self._relay = self.send_cs = self.recv_cs = None
        _checkin_conn(self._cache_key(), entry)

    def close(self):
        entry = {"ws": self.ws, "relay": self._relay}
        self.ws = self._relay = None
        self._assemblies.clear()
        _close_conn(entry)

    # ------------------------------------------------------------------ framing
    def _recv_raw(self) -> bytes:
        raw = self.ws.recv()
        if isinstance(raw, str):
            raw = raw.encode("latin-1")
        if not raw:
            raise websocket.WebSocketConnectionClosedException("gateway closed the connection")
        return raw

    def _recv_frame(self, timeout: float) -> dict:
        """Next decoded service response; multi-chunk payloads are reassembled first."""
        if self.ws is None:
            raise websocket.WebSocketConnectionClosedException("not connected")
        self.ws.settimeout(timeout)
        while True:
            chunk_id = index = 0
            total, payload = 1, b""
            for field, wire, value in _pb_parse(self.recv_cs.decrypt_with_ad(b"", self._recv_raw())):
                if field == 1 and wire == 0:
                    chunk_id = value
                elif field == 2 and wire == 0:
                    index = value
                elif field == 3 and wire == 0:
                    total = value
                elif field == 4 and wire == 2:
                    payload = value
            if total <= 1:
                return decode_service_response(payload)
            if index >= total:
                continue
            parts = self._assemblies.setdefault(chunk_id, (total, {}))[1]
            parts[index] = payload
            if len(parts) == total:
                del self._assemblies[chunk_id]
                return decode_service_response(b"".join(parts[i] for i in range(total)))

    def _send(self, service_request: bytes):
        if self.ws is None:
            raise websocket.WebSocketConnectionClosedException("not connected")
        for frame in encode_transport_frames(service_request):
            self.ws.send_binary(self.send_cs.encrypt_with_ad(b"", frame))

    def _send_request(self, verb: str, path: str, body: bytes = b"") -> int:
        self._stream_id += 1
        headers = [("Content-Type", "application/json")] if verb != "GET" else []
        headers += [("x-request-id", str(uuid.uuid4())), ("x-app-id", "hatch-web"),
                    ("Accept-Language", "en-US")]
        self._send(encode_http_request(self._stream_id, verb, path, headers, body=body))
        return self._stream_id

    def _send_reset(self, stream_id: int):
        try:
            reset = _pb_varint(1, 0) + _pb_bytes(2, b"done")
            self._send(_pb_bytes(2, _pb_varint(1, stream_id) + _pb_bytes(5, reset)))
        except _LINK_ERRORS:
            pass

    def _response_chunks(self, stream_id: int, deadline: float):
        """Yield (status, headers, data) of one response; returns when its body ends."""
        status, headers = 0, []
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("Noise request timed out")
            frame = self._recv_frame(max(1.0, min(45.0, left)))
            if frame["stream_id"] != stream_id:
                continue
            if frame["kind"] == "response":
                part = frame["response"]
                status, headers, data = part["status"], part["headers"], part["body"]
            elif frame["kind"] == "body_chunk":
                part = frame["body_chunk"]
                data = part["data"]
            elif frame["kind"] == "reset":
                raise NoiseStreamReset(f"stream reset: {frame['reset']}")
            else:
                continue
            yield status, headers, data
            if part["end_body"]:
                return

    def request(self, verb: str, path: str, json_body: dict | None = None,
                timeout: float = 30.0) -> tuple[int, bytes]:
        body = json.dumps(json_body).encode() if json_body is not None else b""
        stream_id = self._send_request(verb, path, body)
        status, data = 0, bytearray()
        for status, _, piece in self._response_chunks(stream_id, time.monotonic() + timeout):
            data += piece
        return status, bytes(data)

    def _get_json(self, path: str, timeout: float) -> tuple[int, dict]:
        status, body = self.request("GET", path, timeout=timeout)
        try:
            parsed = json.loads(body.decode("utf-8", "replace")) if status == 200 else {}
        except ValueError:
            parsed = {}
        return status, parsed if isinstance(parsed, dict) else {}

    # ------------------------------------------------------------------ Muse VM API
    def _history(self, session_id: str, limit: int = 25, timeout: float = 20.0) -> tuple[int, list[dict]]:
        status, parsed = self._get_json(
            f"/chat/history?limit={limit}&session_id={urllib.parse.quote(session_id)}", timeout)
        events = (parsed.get("result") or {}).get("chat_events") if isinstance(parsed.get("result"), dict) else []
        return status, [e for e in events or [] if isinstance(e, dict)]

    def _vm_idle(self) -> bool | None:
        """True when /health shows no running turn, sub-agent, tool or publication; None if unknown."""
        try:
            status, health = self._get_json("/health", 8.0)
            if status != 200 or health.get("active_turn_count") is None:
                return None
            work = health.get("runtime_work") if isinstance(health.get("runtime_work"), dict) else {}
            children = work.get("active_children") if isinstance(work.get("active_children"), dict) else {}
            busy = [health.get("video_publication_in_flight"), health.get("root_turn_active"),
                    work.get("items")]
            busy += [int(health.get(k) or 0) for k in (
                "active_turn_count", "active_subagent_count", "active_runtime_work_count",
                "active_delivery_count", "active_suspend_blocking_runtime_work")]
            busy += [int(work.get(k) or 0) for k in ("active_count", "active_internal", "active_user_facing")]
            busy += [int(children.get(k) or 0) for k in ("subagent", "tool_call", "tracked_subprocess")]
            return not any(busy)
        except (*_LINK_ERRORS, TypeError):
            return None

    def _cancel_turn(self, session_id: str):
        """Best effort: stop the VM from finishing (and billing) work nobody waits for."""
        if self.ws is None:
            return
        try:
            self.request("POST", "/chat/cancel", {"session_id": session_id}, timeout=5.0)
        except _LINK_ERRORS:
            self.close()

    def _submit(self, items: list[dict], session_id: str) -> str:
        """POST the prompt exactly once and return the session id Muse confirmed."""
        from engine import MuseDeliveryError
        for attempt in range(2):
            try:
                status, body = self.request(
                    "POST", "/chat/stream", {"items": items, "session_id": session_id}, timeout=30.0)
                if status in (200, 201, 202):
                    try:
                        ack = json.loads(body.decode("utf-8", "replace").strip().splitlines()[0])
                        return str(ack.get("session_id") or session_id)
                    except (ValueError, IndexError, AttributeError):
                        return session_id
                if status < 500:
                    raise NoiseFallbackError(f"Muse 拒绝接收提示词 (/chat/stream HTTP {status})")
                reason = f"HTTP {status}"
            except _LINK_ERRORS as exc:
                reason = type(exc).__name__
                self.close()
            # No clear answer (often a warm socket that died): ask Muse before sending again.
            accepted = self._was_accepted(session_id)
            if accepted:
                return session_id
            if accepted is None:
                raise MuseDeliveryError(f"提示词未确认送达后端（{reason}），终止等待并重试")
            if attempt or reason.startswith("HTTP"):
                raise NoiseFallbackError(f"提示词未被 Muse 接收（{reason}）")
        raise NoiseFallbackError("提示词未被 Muse 接收")

    def _was_accepted(self, session_id: str) -> bool | None:
        """Whether Muse stored this session's prompt; None when it cannot be determined."""
        try:
            if self.ws is None:
                self.connect(reuse=False)
            for _ in range(2):
                status, events = self._history(session_id, limit=5, timeout=10.0)
                if events:
                    return True
                if status not in (200, 404):
                    return None
                time.sleep(1.5)
            return False
        except Exception:  # noqa: BLE001 - any doubt means "unknown"
            return None

    def _subscribe(self, session_id: str, timeout: float = 15.0) -> tuple[int, str] | None:
        """Open the live event stream. Returns (stream id, buffered text), or None to poll instead."""
        stream_id = self._send_request(
            "POST", "/chat/subscribe", json.dumps({"session_id": session_id}).encode())
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                frame = self._recv_frame(max(1.0, deadline - time.monotonic()))
            except _TIMEOUTS:
                break
            if frame["stream_id"] != stream_id:
                continue
            if frame["kind"] == "response":
                resp = frame["response"]
                if resp["status"] == 200 and not resp["end_body"]:
                    return stream_id, resp["body"].decode("utf-8", "replace")
                if resp["end_body"]:
                    return None
                break
            if frame["kind"] == "reset":
                return None
        self._send_reset(stream_id)
        return None

    # ------------------------------------------------------------------ files
    def _upload(self, rel_path: str, data: bytes, deadline: float):
        from engine import MuseGenerationError
        for offset in range(0, max(1, len(data)), _FS_WRITE_CHUNK):
            if time.monotonic() >= deadline:
                raise MuseGenerationError("任务准备超时，已停止发送")
            status, _ = self.request("POST", "/fs/write", {
                "path": rel_path,
                "data_base64": base64.b64encode(data[offset:offset + _FS_WRITE_CHUNK]).decode("ascii"),
                "overwrite": offset == 0, "append": offset > 0, "create_parent": True,
            }, timeout=60.0)
            if status != 200:
                raise MuseGenerationError(f"上传参考素材失败 (HTTP {status})，已停止生成")

    def _prepare_items(self, prompt: str, refs: list[str], uploaded: list[str],
                       deadline: float) -> tuple[list[dict], set[str]]:
        """Message items for the prompt and its references, plus hashes of every uploaded file."""
        from engine import REFERENCE_MIME_EXT
        items: list[dict] = []
        hashes: set[str] = set()
        if refs:
            files = self.engine._load_references(refs)
            with tempfile.TemporaryDirectory(prefix="muse2api-noise-") as tmp:
                files, original_hashes = self.engine._fit_images_to_inline_budget(files, tmp)
            hashes |= original_hashes
            inline = 0
            for index, data, mime in files:
                hashes.add(hashlib.sha256(data).hexdigest())
                ext = REFERENCE_MIME_EXT.get(mime, ".bin")
                name = f"reference_{index}{ext}"
                if mime.startswith("image/") and inline + len(data) <= _INLINE_TOTAL_BYTES:
                    inline += len(data)
                    items.append({"type": "image", "mime_type": mime, "filename": name,
                                  "data_base64": base64.b64encode(data).decode("ascii")})
                    continue
                rel_path = f"user/files/ref_{uuid.uuid4().hex[:12]}_{index}{ext}"
                uploaded.append(rel_path)
                self._upload(rel_path, data, deadline)
                items.append({"type": "file_ref", "mime_type": mime, "path": rel_path, "filename": name})
        items.append({"type": "text", "text": prompt})
        return items, hashes

    def _fetch_file(self, path: str, dest: str, timeout: float) -> tuple[int, str, int, str]:
        """Stream a workspace file to disk. Returns (status, content type, size, sha256)."""
        stream_id = self._send_request("GET", "/fs/raw/" + urllib.parse.quote(path, safe="/"))
        status, headers, size, digest = 0, [], 0, hashlib.sha256()
        with open(dest, "wb") as f:
            for status, headers, data in self._response_chunks(stream_id, time.monotonic() + timeout):
                f.write(data)
                digest.update(data)
                size += len(data)
        ctype = next((v for k, v in headers if k.lower() == "content-type"), "")
        return status, ctype.split(";", 1)[0].strip(), size, digest.hexdigest()

    def _download(self, cand: dict, expect: str, upload_hashes: set[str], deadline: float) -> dict | None:
        """Save one presented file into the media folder; None when it is not the result."""
        media_dir = self.engine.cfg.media_dir
        os.makedirs(media_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".noise_dl_", dir=media_dir)
        os.close(fd)
        try:
            for attempt in range(3):
                try:
                    status, ctype, size, digest = self._fetch_file(
                        cand["path"], tmp, min(180.0, max(30.0, deadline - time.monotonic())))
                    break
                except _LINK_ERRORS:
                    if attempt == 2:
                        raise
                    self._reconnect()
            if status != 200 or not size:
                return None
            if digest in upload_hashes:
                log.warning("Noise 命中的文件是本次上传的参考素材，忽略并继续等待: %s", cand["path"])
                return None
            mime = cand.get("mime") or ctype
            ext = self.engine._pick_ext(mime, cand["path"], expect)
            kind = "video" if ext in _VIDEO_EXTS else "image"
            if expect == "video" and kind != "video":
                return None
            name = f"{uuid.uuid4().hex}{ext}"
            dst = os.path.join(media_dir, name)
            os.chmod(tmp, 0o644)
            os.replace(tmp, dst)
            return {"path": dst, "filename": name, "size": size, "ext": ext, "mime": mime,
                    "kind": kind, "via": "noise", "w": cand["w"], "h": cand["h"]}
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # ------------------------------------------------------------------ live events
    def _read_events(self, stream: dict, timeout: float) -> list[dict] | None:
        """Events that arrived on a subscription within `timeout`; None once the stream is over."""
        if stream["ended"]:
            return None
        try:
            frame = self._recv_frame(timeout)
        except _TIMEOUTS:
            return []
        if frame["stream_id"] == stream["id"]:
            if frame["kind"] == "body_chunk":
                stream["buf"] += frame["body_chunk"]["data"].decode("utf-8", "replace")
                stream["ended"] = frame["body_chunk"]["end_body"]
            elif frame["kind"] == "reset":
                stream["ended"] = True
        return self._parse_events(stream)

    @staticmethod
    def _parse_events(stream: dict) -> list[dict]:
        events = []
        if stream["ended"]:
            stream["buf"] += "\n"
        while "\n" in stream["buf"]:
            line, stream["buf"] = stream["buf"].split("\n", 1)
            try:
                obj = json.loads(line) if line.strip() else None
            except ValueError:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("payload"), dict):
                events.append({"event": str(obj.get("event") or ""), "payload": obj["payload"]})
        return events

    @staticmethod
    def _pause(seconds: float, stop_event=None):
        if stop_event is not None:
            stop_event.wait(seconds)
        else:
            time.sleep(seconds)

    # ------------------------------------------------------------------ images and video
    def generate(self, prompt: str, expect: str = "image", timeout: float = 240.0,
                 on_progress=None, reference_images: list[str] | None = None,
                 stop_event=None) -> dict:
        from engine import MuseGenerationError
        deadline = time.monotonic() + max(1.0, float(timeout))
        uploaded: list[str] = []
        session_id = ""
        finished = False
        best_progress = 0

        def progress(value: int):
            nonlocal best_progress
            if on_progress and value > best_progress:
                best_progress = value
                try:
                    on_progress(value)
                except Exception:  # noqa: BLE001 - progress is cosmetic
                    pass

        def check_stop():
            if stop_event is not None and stop_event.is_set():
                raise MuseGenerationError("客户端已断开连接，终止生成任务")

        try:
            try:
                self.connect()
                items, hashes = self._prepare_items(
                    prompt, list(reference_images or ()), uploaded, deadline)
            except _LINK_ERRORS as exc:
                raise NoiseFallbackError(f"Noise 连接在发送前中断 ({type(exc).__name__})") from None
            if time.monotonic() >= deadline:
                raise MuseGenerationError("任务准备超时，已停止发送")
            check_stop()
            session_id = self._submit(items, str(uuid.uuid4()))
            progress(20)
            try:
                result = self._await_media(session_id, expect, hashes, deadline, progress,
                                           check_stop, stop_event)
            except _LINK_ERRORS as exc:
                raise MuseGenerationError(f"与 Muse 会话的连接中断 ({type(exc).__name__})") from None
            finished = True
            return result
        finally:
            if session_id and not finished:
                self._cancel_turn(session_id)
            self._finish(uploaded, reusable=finished)

    def _finish(self, uploaded: list[str], reusable: bool):
        for rel_path in uploaded:
            if self.ws is None:
                break
            try:
                self.request("POST", "/fs/delete", {"path": rel_path, "recursive": False}, timeout=10.0)
            except _LINK_ERRORS:
                self.close()
        if reusable:
            self.release()
        else:
            self.close()

    def _await_media(self, session_id: str, expect: str, hashes: set[str], deadline: float,
                     progress, check_stop, stop_event) -> dict:
        """Follow the live stream, then the stored history, until the requested media appears."""
        from engine import MuseGenerationError
        engine = self.engine
        seen: set[str] = set()
        text = ""               # latest assistant text of this turn
        builtin_sent = 0

        def take(events: list[dict]) -> dict | None:
            for cand in _media_candidates(events, expect):
                if cand["path"] in seen:
                    continue
                seen.add(cand["path"])
                progress(85)
                out = self._download(cand, expect, hashes, deadline)
                if out:
                    return out
            return None

        def wants_builtin(reply: str) -> bool:
            return (expect == "video" and builtin_sent < 2 and bool(_BUILTIN_PROMPT_RE.search(reply))
                    and not engine._media_quota_exhausted(reply)
                    and not engine._media_service_busy(reply)
                    and not engine._media_status_pending(reply))

        def answer_builtin():
            nonlocal builtin_sent, text
            builtin_sent += 1
            text = ""
            log.info("【Noise 视频通道】助手询问生成通道，已自动选择内置通道")
            self.request("POST", "/chat/stream", {
                "session_id": session_id, "items": [{"type": "text", "text": _BUILTIN_REPLY}]}, timeout=20.0)

        # --- phase 1: live stream, no polling
        opened = self._subscribe(session_id, min(15.0, max(3.0, deadline - time.monotonic())))
        stream = {"id": opened[0], "buf": opened[1], "ended": False} if opened else None
        events = self._parse_events(stream) if stream else None
        done_at = None
        last_event = time.monotonic()
        while events is not None and time.monotonic() < deadline:
            check_stop()
            presented: list[dict] = []
            for ev in events:
                last_event = time.monotonic()
                name, payload = ev["event"], ev["payload"]
                if name == "delta.presentation":
                    presented.append({"event_name": name, "payload": payload})
                elif name == "agent.status":
                    code = str(payload.get("activity_code") or "").lower()
                    if code in ("working", "responding", "making_something"):
                        progress(60 if code == "making_something" else 40)
                elif name == "delta.message_done" and not _is_commentary(payload):
                    reply = _done_text(payload)
                    if reply:
                        text = reply
                        presented.append({"event_name": "message.assistant", "display_text": reply,
                                          "payload": payload})
                elif name == "task.status":
                    state = _root_turn_state(payload)
                    done_at = time.monotonic() if state == "done" else None if state == "running" else done_at
            if any(c["path"] not in seen for c in _media_candidates(presented, expect)):
                # Downloads share the socket, so end the event stream first.
                self._send_reset(stream["id"])
                stream = None
                out = take(presented)
                if out:
                    return out
                break
            quiet = time.monotonic() - last_event
            if done_at is not None and time.monotonic() - done_at >= self.SETTLE_SEC:
                break
            if quiet >= 25.0:
                log.info("Noise 事件流 25 秒无新事件，改为轮询会话记录 %s", session_id[:8])
                break
            wait = 1.0 if stop_event is not None or done_at is not None else 5.0
            try:
                events = self._read_events(stream, max(0.5, min(wait, deadline - time.monotonic())))
            except _LINK_ERRORS as exc:
                log.warning("Noise 事件流中断（%s），重连并轮询会话记录 %s", type(exc).__name__, session_id[:8])
                self._reconnect()
                stream = None
                break
        if stream and not stream["ended"]:
            self._send_reset(stream["id"])

        # --- phase 2: stored history; also decides that a finished turn produced nothing
        idle_since = None
        stable, last_seen, reconnects = 0, "", 0
        started = time.monotonic()
        while time.monotonic() < deadline:
            check_stop()
            try:
                status, history = self._history(session_id, timeout=min(20.0, max(5.0, deadline - time.monotonic())))
                reconnects = 0
                out = take(history)
                if out:
                    return out
                idle = self._vm_idle() if status == 200 else None
            except _LINK_ERRORS as exc:
                reconnects += 1
                if reconnects > 3:
                    raise
                log.warning("Noise 轮询中断（%s），第 %d 次重连会话 %s", type(exc).__name__, reconnects, session_id[:8])
                self._pause(1.5, stop_event)
                self._reconnect()
                continue
            if status == 404 and time.monotonic() - started > 30.0:
                raise MuseGenerationError("Muse 未建立生成会话 (404)")
            if time.monotonic() - started > (30.0 if expect == "video" else 12.0):
                progress(60)
            replies = [e for e in history if e.get("event_name") == "message.assistant"
                       and not _is_commentary(e) and not _is_commentary(e.get("payload")) and _event_text(e)]
            if replies:
                progress(40)
                text = _event_text(replies[-1])
            stable = stable + 1 if text and text == last_seen else 0
            last_seen = text
            if idle is not True:
                # Unknown health must not end the job early; only the deadline may.
                idle_since = None
            else:
                idle_since = idle_since or time.monotonic()
                waited_long = time.monotonic() - idle_since >= self.IDLE_GIVE_UP_SEC[expect]
                if stable and wants_builtin(text):
                    answer_builtin()
                    idle_since, last_seen = None, ""
                elif waited_long or (stable and not engine._media_status_pending(text)):
                    _raise_text_only_failure(engine, text, history, expect)
            self._pause(min(2.0, max(0.1, deadline - time.monotonic())), stop_event)
        raise MuseGenerationError("等待生成超时，未出现新的生成结果")

    # ------------------------------------------------------------------ chat
    def chat_stream(self, prompt: str, timeout: float = 300.0, stop_event=None,
                    reference_images: list[str] | None = None, emit_events: bool = False):
        """Yield the reply as it is written.

        Plain text pieces by default. With emit_events: ("text", str), ("reasoning", str) for the
        agent's narration, and ("media", {filename, kind, mime, size}) for files it presented.
        """
        from engine import MuseGenerationError
        deadline = time.monotonic() + max(1.0, float(timeout))
        uploaded: list[str] = []
        session_id = ""
        finished = False
        try:
            try:
                self.connect()
                items, hashes = self._prepare_items(
                    prompt, list(reference_images or ()), uploaded, deadline)
            except _LINK_ERRORS as exc:
                raise NoiseFallbackError(f"Noise 连接在发送前中断 ({type(exc).__name__})") from None
            session_id = self._submit(items, str(uuid.uuid4()))
            try:
                for kind, value in self._follow_chat(session_id, hashes, deadline, stop_event, emit_events):
                    if emit_events:
                        yield kind, value
                    elif kind == "text":
                        yield value
            except _LINK_ERRORS as exc:
                raise MuseGenerationError(f"与 Muse 会话的连接中断 ({type(exc).__name__})") from None
            finished = not (stop_event is not None and stop_event.is_set())
        finally:
            if session_id and not finished:
                self._cancel_turn(session_id)
            self._finish(uploaded, reusable=finished)

    def _follow_chat(self, session_id: str, hashes: set[str], deadline: float, stop_event,
                     want_extras: bool):
        from engine import MuseGenerationError
        sent = ""                       # everything yielded as answer text so far
        bodies: dict[str, str] = {}     # per message: text already streamed
        hidden: set[str] = set()        # user echoes and commentary
        narrated: set[str] = set()
        presented: list[dict] = []
        status_line = ""
        current = ""
        complete = False                # the turn ended while we were listening

        def stopped() -> bool:
            return stop_event is not None and stop_event.is_set()

        opened = self._subscribe(session_id, min(15.0, max(3.0, deadline - time.monotonic())))
        stream = {"id": opened[0], "buf": opened[1], "ended": False} if opened else None
        events = self._parse_events(stream) if stream else None
        last_event = time.monotonic()
        message_open = False
        while events is not None and not complete and time.monotonic() < deadline:
            if stopped():
                return
            for ev in events:
                last_event = time.monotonic()
                name, payload = ev["event"], ev["payload"]
                mid = str(payload.get("message_id") or "")
                commentary = _is_commentary(payload)
                if name == "delta.presentation":
                    presented.append({"event_name": name, "payload": payload})
                elif name == "agent.status":
                    line = _status_text(payload)
                    if line and line != status_line:
                        status_line = line
                        yield "reasoning", line + "\n"
                elif name == "delta.message_start":
                    if commentary or str(payload.get("role") or "").strip().lower() == "user":
                        hidden.add(mid)
                    else:
                        message_open = True
                elif name == "delta.text_append":
                    piece = payload.get("text")
                    if not isinstance(piece, str) or not piece:
                        continue
                    if commentary or (mid and mid in hidden):
                        if commentary:
                            hidden.add(mid)
                            narrated.add(mid)
                            yield "reasoning", piece
                        continue
                    if sent and mid != current:
                        piece = "\n\n" + piece
                    current, message_open = mid, True
                    bodies[mid] = bodies.get(mid, "") + payload["text"]
                    sent += piece
                    yield "text", piece
                elif name in ("delta.message_done", "message.assistant"):
                    if commentary or (mid and mid in hidden):
                        if commentary and mid not in narrated and _done_text(payload):
                            narrated.add(mid)
                            yield "reasoning", _done_text(payload)
                        continue
                    message_open = False
                    full = _done_text(payload)
                    presented.append({"event_name": "message.assistant", "display_text": full,
                                      "payload": payload})
                    # Covers replies that arrive whole and pieces lost before we subscribed.
                    rest = full if mid not in bodies else _unsent_tail(bodies[mid], full)
                    if rest and not (mid not in bodies and full in sent):
                        if sent and mid != current:
                            rest = "\n\n" + rest
                        current = mid
                        bodies[mid] = full
                        sent += rest
                        yield "text", rest
                elif name == "task.status" and _root_turn_state(payload) == "done":
                    complete = True
            if complete:
                break
            quiet = time.monotonic() - last_event
            if quiet >= 25.0 or (sent and not message_open and quiet >= 10.0):
                break       # let the stored history decide whether the turn is over
            try:
                events = self._read_events(
                    stream, max(0.3, min(1.0 if stop_event is not None else 5.0, deadline - time.monotonic())))
            except _LINK_ERRORS as exc:
                log.warning("Noise 对话事件流中断（%s），重连并轮询会话记录 %s", type(exc).__name__, session_id[:8])
                self._reconnect()
                stream = None
                break
        if stream and not stream["ended"]:
            self._send_reset(stream["id"])

        # No stream, a broken one, or one that ended without saying so: read the stored reply.
        stable = reconnects = 0
        silent_since = time.monotonic()
        while not (complete and sent):
            if stopped():
                return
            left = deadline - time.monotonic()
            if left <= 0:
                raise MuseGenerationError("等待助手回复超时")
            try:
                _, history = self._history(session_id, timeout=min(15.0, max(5.0, left)))
                replies = [e for e in history if e.get("event_name") == "message.assistant"
                           and not _is_commentary(e) and not _is_commentary(e.get("payload")) and _event_text(e)]
                rest = _unsent_tail(sent, "\n\n".join(map(_event_text, replies)))
                presented += [e for e in history if e not in presented]
                idle = self._vm_idle()
                reconnects = 0
            except _LINK_ERRORS:
                reconnects += 1
                if reconnects > 2:
                    raise
                self._pause(1.0, stop_event)
                self._reconnect()
                continue
            if rest.strip():
                stable, sent, silent_since = 0, sent + rest, time.monotonic()
                yield "text", rest
            elif idle is False:
                stable, silent_since = 0, time.monotonic()
            elif sent:
                # Without a health answer rely on Muse's own "text is final" flag, for longer.
                final = idle or all(e.get("display_text_ready") for e in replies)
                stable = stable + 1 if final else 0
                if stable >= (2 if idle else 12):
                    break
            elif idle and time.monotonic() - silent_since >= 30.0:
                raise MuseGenerationError("Muse 已结束本轮，但没有返回任何文字")
            self._pause(0.5, stop_event)

        if want_extras:
            yield from self._chat_media(session_id, presented, sent, hashes, deadline, stopped, stop_event)

    def _chat_media(self, session_id: str, presented: list[dict], sent: str, hashes: set[str],
                    deadline: float, stopped, stop_event):
        """Files the reply shows. A reply that only announces them gets time to publish them."""
        def candidates(events):
            return [(kind, c) for kind in ("video", "image") for c in _media_candidates(events, kind)]

        found = candidates(presented)
        idle = 0
        while (not found and self.engine._media_progress_pending(sent) and idle < 3
               and time.monotonic() < deadline and not stopped()):
            try:
                found = candidates(self._history(session_id, timeout=10.0)[1])
                idle = 0 if self._vm_idle() is False else idle + 1
            except _LINK_ERRORS:
                return
            if not found:
                self._pause(2.0, stop_event)
        for kind, cand in found:
            if stopped() or time.monotonic() >= deadline:
                return
            try:
                out = self._download(cand, kind, hashes, deadline)
            except Exception as exc:  # noqa: BLE001 - the text answer is already delivered
                log.warning("对话附带的媒体取回失败: %s", type(exc).__name__)
                return
            if out:
                yield "media", {k: out[k] for k in ("filename", "kind", "mime", "size")}

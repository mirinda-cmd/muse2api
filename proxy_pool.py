"""Persistent inventory of operator-provided network routes and their transport health."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import logging
import os
import threading
import time
import uuid

import requests

from proxy import normalize_server, public_proxy, request_proxy_context, split_proxy_url
from store import _write

log = logging.getLogger(__name__)
CHECK_INTERVAL = 300
MAX_BACKOFF = 600
PROBE_ATTEMPTS = 2  # one dropped connection must not take an account out of service
MAX_PROXIES = 10000
PROBE_URL = "https://example.com/"
PUBLIC_FIELDS = ("id", "name", "enabled", "status", "checked_at", "next_check_at",
                 "consecutive_failures", "latency_ms", "error")


class ProxyPoolError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def canonical_route(value: dict) -> dict:
    try:
        parsed = split_proxy_url(value)
        server = normalize_server(parsed["server"])
        username = parsed.get("username") or ""
        password = parsed.get("password") or ""
        if not isinstance(username, str) or not isinstance(password, str):
            raise ValueError
        if ":" in username or any(ord(c) < 32 for c in username + password):
            raise ValueError
        user_bytes, pass_bytes = username.encode("latin-1"), password.encode("latin-1")
        if server.startswith("socks5") and max(len(user_bytes), len(pass_bytes)) > 255:
            raise ValueError
        return {"server": server, "username": username, "password": password}
    except (KeyError, TypeError, AttributeError, ValueError, UnicodeError):
        raise ProxyPoolError("代理地址、用户名或密码格式有误，请逐行检查") from None


def _key(route: dict) -> tuple[str, str, str]:
    return route["server"], route.get("username", ""), route.get("password", "")


def _probe(route: dict) -> tuple[bool, int, str]:
    for _ in range(PROBE_ATTEMPTS):
        result = _probe_once(route)
        if result[0]:
            break
    return result


def _probe_once(route: dict) -> tuple[bool, int, str]:
    started = time.monotonic()
    try:
        with request_proxy_context(route) as options, requests.Session() as session:
            session.trust_env = False
            with session.get(PROBE_URL, **options, timeout=(5, 5), stream=True,
                             allow_redirects=False) as response:
                ok = 200 <= response.status_code < 300
                reason = "" if ok else f"通过代理访问测试网站失败 (HTTP {response.status_code})"
    except (requests.RequestException, OSError, ValueError):
        ok, reason = False, "无法连接代理，或用户名、密码有误"
    return ok, int((time.monotonic() - started) * 1000), reason


class ProxyPoolManager:
    def __init__(self, cfg):
        self.path = os.path.join(cfg.data_dir, "proxies.json")
        self._lock = threading.RLock()
        self._testing: set[str] = set()
        self._entries = self._load()
        self._index = {_key(entry["proxy"]): pid for pid, entry in self._entries.items()}

    def _load(self) -> dict[str, dict]:
        if not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, encoding="utf-8") as file:
                records = json.load(file)
            if not isinstance(records, list) or len(records) > MAX_PROXIES:
                raise ValueError
            entries = {}
            routes = set()
            for item in records:
                if not isinstance(item, dict):
                    raise ValueError
                route = canonical_route(item["proxy"])
                pid = item["id"]
                key = _key(route)
                if not isinstance(pid, str) or not pid or pid in entries or key in routes:
                    raise ValueError
                if (type(item["enabled"]) is not bool or item["status"] not in
                        ("unchecked", "healthy", "quarantined")):
                    raise ValueError
                for field in ("version", "consecutive_failures", "next_check_at"):
                    if type(item[field]) is not int or item[field] < 0:
                        raise ValueError
                for field in ("checked_at", "latency_ms"):
                    if item[field] is not None and (type(item[field]) is not int or item[field] < 0):
                        raise ValueError
                if not isinstance(item["name"], str) or not isinstance(item["error"], str):
                    raise ValueError
                entries[pid] = {field: item[field] for field in (*PUBLIC_FIELDS, "version")}
                entries[pid]["proxy"] = route
                routes.add(key)
            if os.name != "nt":
                os.chmod(self.path, 0o600)
            return entries
        except (ValueError, KeyError, TypeError, OSError):
            raise ProxyPoolError("无法读取已保存的代理数据，请检查数据文件", 500) from None

    def _commit(self, entries: dict[str, dict]):
        _write(self.path, list(entries.values()))
        self._entries = entries
        self._index = {_key(entry["proxy"]): pid for pid, entry in entries.items()}

    def _public(self, entry: dict) -> dict:
        row = {key: entry[key] for key in PUBLIC_FIELDS}
        row["proxy"] = public_proxy(entry["proxy"])
        if not entry["enabled"]:
            row["status"] = "disabled"
        row["testing"] = entry["id"] in self._testing
        return deepcopy(row)

    def add(self, proxies: list[dict]) -> list[dict]:
        routes = [canonical_route(route) for route in proxies]
        if not routes:
            raise ProxyPoolError("请输入代理")
        with self._lock:
            updated = dict(self._entries)
            index = {_key(item["proxy"]): item for item in updated.values()}
            selected = {}
            for route in routes:
                key = _key(route)
                if key not in index:
                    if len(updated) >= MAX_PROXIES:
                        raise ProxyPoolError("代理数量已达上限")
                    entry = {"id": uuid.uuid4().hex[:16], "name": "", "proxy": route,
                             "enabled": True, "status": "unchecked", "version": 0,
                             "checked_at": None, "next_check_at": 0,
                             "consecutive_failures": 0, "latency_ms": None, "error": ""}
                    index[key] = entry
                    updated[entry["id"]] = entry
                entry = index[key]
                selected[entry["id"]] = None
            if len(updated) != len(self._entries):
                self._commit(updated)
            return [self._public(self._entries[pid]) for pid in selected]

    def list_public(self) -> list[dict]:
        with self._lock:
            return [self._public(entry) for entry in self._entries.values()]

    def get(self, pid: str) -> dict | None:
        with self._lock:
            return deepcopy(self._entries.get(pid))

    def update(self, pid: str, *, enabled=None, name=None) -> dict:
        with self._lock:
            previous = self._entries.get(pid)
            if previous is None:
                raise ProxyPoolError("代理已不存在，请刷新列表", 404)
            entry = deepcopy(previous)
            if name is not None:
                entry["name"] = str(name).strip()[:128]
            if enabled is not None and bool(enabled) != entry["enabled"]:
                entry.update(enabled=bool(enabled), status="unchecked", checked_at=None,
                             next_check_at=0, consecutive_failures=0, latency_ms=None, error="")
            if entry != previous:
                entry["version"] += 1
                self._commit({**self._entries, pid: entry})
            return self._public(entry)

    def delete(self, pid: str) -> bool:
        with self._lock:
            if pid not in self._entries:
                return False
            self._commit({key: value for key, value in self._entries.items() if key != pid})
            return True

    def route_id(self, proxy: dict | None) -> str | None:
        if not proxy:
            return None
        try:
            key = _key(canonical_route(proxy))
        except ProxyPoolError:
            return None
        with self._lock:
            return self._index.get(key)

    def state_for_route(self, proxy: dict | None) -> str | None:
        with self._lock:
            entry = self._entries.get(self.route_id(proxy))
            if entry is None:
                return None
            return entry["status"] if entry["enabled"] else "disabled"

    def test(self, pid: str) -> dict:
        with self._lock:
            entry = self._entries.get(pid)
            if entry is None:
                raise ProxyPoolError("代理已不存在，请刷新列表", 404)
            if not entry["enabled"]:
                raise ProxyPoolError("代理已禁用，启用后才能检测", 409)
            if pid in self._testing:
                raise ProxyPoolError("正在检测此代理，请稍候", 409)
            self._testing.add(pid)
            version, route = entry["version"], deepcopy(entry["proxy"])
        try:
            ok, elapsed, reason = _probe(route)
            with self._lock:
                current = self._entries.get(pid)
                if current is None or current["version"] != version:
                    raise ProxyPoolError("检测期间代理被修改，请重新检测", 409)
                failures = 0 if ok else current["consecutive_failures"] + 1
                delay = CHECK_INTERVAL if ok else min(MAX_BACKOFF, 30 * 2 ** min(failures - 1, 10))
                now = int(time.time())
                updated = {**current, "status": "healthy" if ok else "quarantined",
                           "checked_at": now, "next_check_at": now + delay,
                           "consecutive_failures": failures, "latency_ms": elapsed, "error": reason}
                self._commit({**self._entries, pid: updated})
                self._testing.discard(pid)
                return self._public(updated)
        finally:
            with self._lock:
                self._testing.discard(pid)

    def sweep_due(self) -> list[dict]:
        with self._lock:
            now = time.time()
            due = sorted((entry for entry in self._entries.values()
                          if entry["enabled"] and entry["id"] not in self._testing
                          and entry["next_check_at"] <= now),
                         key=lambda entry: entry["next_check_at"])
            due_ids = [entry["id"] for entry in due[:32]]
        # Limit work per periodic sweep, including large inventories.
        def check(pid):
            try:
                return self.test(pid)
            except ProxyPoolError:
                return None
            except OSError:
                log.warning("Unable to persist proxy health")
                return None
        if not due_ids:
            return []
        with ThreadPoolExecutor(max_workers=4) as workers:
            return [result for result in workers.map(check, due_ids) if result is not None]

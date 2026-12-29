"""Local browser windows the user signs in to; the login is stored only when they ask for it."""
from __future__ import annotations

import collections
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import websocket

from proxy import HTTPProxyRelay, normalize_server


class GuidedLoginError(RuntimeError):
    status_code = 400
    code = 'guided_login_error'


class GuidedLoginUnavailable(GuidedLoginError):
    status_code = 503
    code = 'guided_login_unavailable'


class GuidedLoginNotFound(GuidedLoginError):
    status_code = 404
    code = 'guided_login_not_found'


class GuidedLoginConflict(GuidedLoginError):
    status_code = 409
    code = 'guided_login_conflict'


def _desktop_available():
    if sys.platform.startswith('linux'):
        return bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))
    return sys.platform in ('darwin', 'win32')


def _stop_browser(proc):
    if os.name == 'posix':
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    elif proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        if os.name == 'posix':
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()
        proc.wait(timeout=2)


@dataclass
class _Session:
    id: str
    label: str
    account_id: str | None
    created_at: float
    expires_at: float
    deadline: float
    profile: str | None = None
    relay: HTTPProxyRelay | None = None
    proc: subprocess.Popen | None = None
    state: str = 'browser_open'

    def public(self):
        return {'session_id': self.id, 'account_id': self.account_id,
                'label': self.label, 'created_at': self.created_at,
                'expires_at': self.expires_at, 'status': self.state}


class GuidedLoginManager:
    """Open a fresh local browser for the person to operate."""

    def __init__(self, cfg, *, max_sessions=4, ttl=1200, start_reaper=True):
        self.cfg = cfg
        self.max_sessions = max(1, min(int(max_sessions), 16))
        self.ttl = max(1, min(int(ttl), 1800))
        self._lock = threading.RLock()
        self._sessions = {}
        self._terminal = collections.OrderedDict()
        self._closing = threading.Event()
        self._thread = None
        if start_reaper:
            self._thread = threading.Thread(target=self._reap, daemon=True,
                                            name='guided-login-cleanup')
            self._thread.start()

    def _reap(self):
        while not self._closing.wait(1):
            self.expire()

    @staticmethod
    def _route(proxy):
        if proxy is None:
            return None
        try:
            server = normalize_server(proxy['server'])
            username, password = proxy.get('username', ''), proxy.get('password', '')
            if not isinstance(username, str) or not isinstance(password, str):
                raise ValueError
            return {'server': server, 'username': username, 'password': password}
        except (TypeError, ValueError, AttributeError, KeyError):
            raise GuidedLoginError('该账号的代理配置无效') from None

    def _cleanup(self, session, state):
        session.state = state
        if session.proc is not None:
            try:
                _stop_browser(session.proc)
                session.proc = None
            except (OSError, subprocess.SubprocessError):
                session.state = 'cleanup_pending'
                return False
        if session.relay is not None:
            try:
                session.relay.close()
                session.relay = None
            except (OSError, RuntimeError):
                session.state = 'cleanup_pending'
                return False
        if session.profile is not None:
            try:
                shutil.rmtree(session.profile)
                session.profile = None
            except FileNotFoundError:
                session.profile = None
            except OSError:
                session.state = 'cleanup_pending'
                return False
        self._sessions.pop(session.id, None)
        self._terminal[session.id] = session.public()
        while len(self._terminal) > 64:
            self._terminal.popitem(last=False)
        return True

    def expire(self):
        with self._lock:
            now = time.monotonic()
            for session in list(self._sessions.values()):
                if session.state == 'cleanup_pending':
                    self._cleanup(session, 'closed')
                elif now >= session.deadline:
                    self._cleanup(session, 'expired')
                elif session.proc is not None and session.proc.poll() is not None:
                    self._cleanup(session, 'closed')

    def start(self, label, account_id=None, proxy=None):
        if not isinstance(label, str) or not label.strip() or len(label) > 200:
            raise GuidedLoginError('账号标签需为 1–200 个字符')
        if account_id is not None and not isinstance(account_id, str):
            raise GuidedLoginError('账号 ID 无效')
        route = self._route(proxy)
        with self._lock:
            self.expire()
            if self._closing.is_set() or not _desktop_available():
                raise GuidedLoginUnavailable('运行本程序的电脑没有桌面环境，无法打开浏览器窗口')
            if len(self._sessions) >= self.max_sessions:
                raise GuidedLoginConflict('打开的登录窗口过多，请先关闭一个')
            if account_id is not None and any(s.account_id == account_id for s in self._sessions.values()):
                raise GuidedLoginConflict('该账号已经打开了登录窗口，请先关闭它')
            executable = shutil.which(self.cfg.chromium)
            if executable is None:
                raise GuidedLoginUnavailable('没有找到可用的浏览器')
            try:
                site = urlsplit(self.cfg.site_url)
                if (site.scheme != 'https' or site.hostname not in ('muse.ai', 'www.muse.ai')
                        or site.username is not None or site.password is not None
                        or site.port not in (None, 443)):
                    raise ValueError
            except (TypeError, ValueError):
                raise GuidedLoginUnavailable('设置中的登录网址不受支持') from None
            now = time.time()
            session = _Session(uuid.uuid4().hex, label.strip(), account_id, now,
                               now + self.ttl, time.monotonic() + self.ttl)
            self._sessions[session.id] = session
            try:
                os.makedirs(self.cfg.profile_root, mode=0o700, exist_ok=True)
                session.profile = tempfile.mkdtemp(prefix='guided-', dir=self.cfg.profile_root)
                args = [executable, f'--user-data-dir={session.profile}', '--no-first-run',
                        '--no-default-browser-check', '--disable-background-mode',
                        '--disable-sync', '--new-window',
                        # Loopback only, random port; read_cookies() is its only user.
                        '--remote-debugging-port=0']
                if route is not None:
                    session.relay = HTTPProxyRelay(route)
                    args += [f'--proxy-server={session.relay.url}', '--disable-quic',
                             '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']
                args.append(self.cfg.site_url)
                session.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL,
                                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                start_new_session=(os.name == 'posix'))
                if session.proc.poll() is not None:
                    raise OSError('Browser exited during launch')
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                self._cleanup(session, 'failed')
                raise GuidedLoginUnavailable('无法打开浏览器窗口，请重试') from None
            return session.public()

    def status(self, session_id):
        with self._lock:
            self.expire()
            if session_id in self._sessions:
                return self._sessions[session_id].public()
            if session_id in self._terminal:
                return dict(self._terminal[session_id])
            raise GuidedLoginNotFound('登录窗口已关闭')

    def has_sessions(self):
        return bool(self._sessions)

    def read_cookies(self, session_id):
        """Cookies of the login site in an open window, including HttpOnly ones: (values, expiry times)."""
        with self._lock:
            if self.status(session_id)['status'] != 'browser_open':
                raise GuidedLoginConflict('登录窗口已关闭，请重新打开')
            profile = self._sessions[session_id].profile
        try:
            port, path = Path(profile, 'DevToolsActivePort').read_text().split('\n')[:2]
            browser = websocket.create_connection(f'ws://127.0.0.1:{int(port)}{path}', timeout=10, suppress_origin=True)
            try:
                browser.send(json.dumps({'id': 1, 'method': 'Storage.getCookies'}))
                found = json.loads(browser.recv())['result']['cookies']
            finally:
                browser.close()
        except (OSError, ValueError, KeyError, websocket.WebSocketException):
            raise GuidedLoginConflict('暂时无法读取登录窗口，请等几秒后重试') from None
        host = urlsplit(self.cfg.site_url).hostname
        mine = [c for c in found if ('.' + host).endswith('.' + c['domain'].lstrip('.'))]
        return ({c['name']: c['value'] for c in mine},
                {c['name']: int(c['expires']) for c in mine if c.get('expires', -1) > 0})

    def finish(self, session_id, account_id):
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                session.account_id = account_id
                self._cleanup(session, 'saved')
            return self.status(session_id)

    def cancel(self, session_id):
        with self._lock:
            self.expire()
            session = self._sessions.get(session_id)
            if session is not None:
                self._cleanup(session, 'cancelled')
            return self.status(session_id)

    def close(self):
        self._closing.set()
        with self._lock:
            for session in list(self._sessions.values()):
                self._cleanup(session, 'closed')
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        with self._lock:
            for session in list(self._sessions.values()):
                self._cleanup(session, 'closed')
            if self._sessions:
                raise GuidedLoginUnavailable('浏览器窗口未能完全清理')

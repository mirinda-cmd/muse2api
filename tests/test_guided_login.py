"""Offline lifecycle tests: no browser, proxy connection or live account."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from guided_login import (GuidedLoginConflict, GuidedLoginManager,
                          GuidedLoginNotFound, GuidedLoginUnavailable)


class GuidedLoginTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = SimpleNamespace(chromium='fixture-browser', profile_root=self.temp.name,
                                   site_url='https://muse.ai/')
        self.desktop = self.enterContext(patch('guided_login._desktop_available', return_value=True))
        self.enterContext(patch('guided_login.shutil.which', return_value='/fixture/browser'))
        self.spawn = self.enterContext(patch('guided_login.subprocess.Popen'))
        self.spawn.side_effect = self.browser
        self.stop = self.enterContext(patch('guided_login._stop_browser'))
        self.relay = self.enterContext(patch('guided_login.HTTPProxyRelay'))
        self.relay.return_value.url = 'http://127.0.0.1:12345'
        self.manager = GuidedLoginManager(self.cfg, max_sessions=2, ttl=30, start_reaper=False)
        self.addCleanup(self.manager.close)

    @staticmethod
    def browser(*args, **kwargs):
        proc = Mock()
        proc.poll.return_value = None
        return proc

    def test_distinct_profiles_and_redacted_route(self):
        route = {'server': 'socks5h://fixture.example:1080', 'username': 'fixture-user',
                 'password': 'fixture-secret'}
        first = self.manager.start('A', 'a', route)
        route['password'] = 'changed'
        second = self.manager.start('B', 'b')
        self.assertNotEqual(first['session_id'], second['session_id'])
        self.assertEqual(len(list(Path(self.temp.name).iterdir())), 2)
        self.relay.assert_called_once_with({'server': 'socks5h://fixture.example:1080',
                                            'username': 'fixture-user', 'password': 'fixture-secret'})
        commands = str(self.spawn.call_args_list)
        self.assertIn('--proxy-server=http://127.0.0.1:12345', commands)
        self.assertNotIn('fixture-secret', commands)
        self.assertNotIn('fixture-user', commands)
        self.assertIn('--remote-debugging-port=0', commands)
        self.assertNotIn('remote-allow-origins', commands)
        self.assertNotIn('remote-debugging-address', commands)
        self.assertNotIn('fixture-secret', str(self.manager.status(first['session_id'])))
        self.assertNotIn(self.temp.name, str(first))
        with self.assertRaises(GuidedLoginConflict):
            self.manager.start('C', 'c')
        self.assertEqual(self.manager.cancel(first['session_id'])['status'], 'cancelled')
        self.relay.return_value.close.assert_called_once()
        self.assertEqual(len(list(Path(self.temp.name).iterdir())), 1)

    def test_expire_duplicate_account_and_closed(self):
        with patch('guided_login.time.monotonic', return_value=100):
            first = self.manager.start('A', 'a')
            with self.assertRaises(GuidedLoginConflict):
                self.manager.start('Again', 'a')
        with patch('guided_login.time.monotonic', return_value=131):
            self.manager.expire()
            self.assertEqual(self.manager.status(first['session_id'])['status'], 'expired')
            self.assertEqual(list(Path(self.temp.name).iterdir()), [])
        self.manager.close()
        with self.assertRaises(GuidedLoginUnavailable):
            self.manager.start('A')

    def test_partial_launch_failure_and_safe_error(self):
        self.spawn.side_effect = OSError('fixture-secret')
        with self.assertRaises(GuidedLoginUnavailable) as ctx:
            self.manager.start('A', proxy={'server': 'http://fixture.example:80'})
        self.assertNotIn('fixture-secret', str(ctx.exception))
        self.relay.return_value.close.assert_called_once()
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])

    def test_headless_and_wrong_site_do_not_launch(self):
        self.desktop.return_value = False
        with self.assertRaises(GuidedLoginUnavailable):
            self.manager.start('A')
        self.desktop.return_value = True
        self.cfg.site_url = 'https://muse.ai.example/'
        with self.assertRaises(GuidedLoginUnavailable):
            self.manager.start('A')
        self.spawn.assert_not_called()
        with self.assertRaises(GuidedLoginNotFound):
            self.manager.status('unknown')

    def window_cookies(self, cookies):
        browser = Mock()
        browser.recv.return_value = json.dumps({'id': 1, 'result': {'cookies': cookies}})
        return patch('guided_login.websocket.create_connection', return_value=browser)

    def test_reads_only_the_login_site_from_its_own_window(self):
        first = self.manager.start('A', 'a')
        sid = first['session_id']
        with self.assertRaises(GuidedLoginConflict):     # the browser has not written its port yet
            self.manager.read_cookies(sid)
        profile = next(Path(self.temp.name).iterdir())
        (profile / 'DevToolsActivePort').write_text('45678\n/devtools/browser/fixture')
        cookie = lambda name, domain, expires=-1: {'name': name, 'value': 'v-' + name, 'domain': domain, 'expires': expires}
        with self.window_cookies([cookie('hatch_sess', 'muse.ai', 1900000000.5), cookie('datr', '.muse.ai'),
                                  cookie('other', '.facebook.com'), cookie('evil', 'notmuse.ai'),
                                  cookie('sub', 'x.muse.ai')]) as connect:
            values, expires = self.manager.read_cookies(sid)
        self.assertEqual(connect.call_args.args[0], 'ws://127.0.0.1:45678/devtools/browser/fixture')
        self.assertEqual(values, {'hatch_sess': 'v-hatch_sess', 'datr': 'v-datr'})
        self.assertEqual(expires, {'hatch_sess': 1900000000})
        self.assertEqual(self.manager.finish(sid, 'a')['status'], 'saved')
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])
        self.assertFalse(self.manager.has_sessions())
        with self.assertRaises(GuidedLoginConflict):
            self.manager.read_cookies(sid)

    def test_cleanup_retry(self):
        first = self.manager.start('A')
        self.stop.side_effect = OSError('fixture failure')
        self.assertEqual(self.manager.cancel(first['session_id'])['status'], 'cleanup_pending')
        self.assertEqual(len(list(Path(self.temp.name).iterdir())), 1)
        self.stop.side_effect = None
        self.manager.expire()
        self.assertEqual(self.manager.status(first['session_id'])['status'], 'closed')
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])


if __name__ == '__main__':
    unittest.main()

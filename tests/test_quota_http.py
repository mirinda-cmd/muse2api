"""Usage read over HTTP instead of the Settings page. Offline: requests are stubbed."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_HOME = tempfile.TemporaryDirectory()
os.environ.update(MUSE2API_HOME=_HOME.name, MUSE2API_PROFILE_ROOT=_HOME.name, MUSE2API_KEY="test-key",
                  MUSE2API_TRANSPORT="noise")
import app  # noqa: E402
import quota_http  # noqa: E402

# Response shape recorded by HadesDev99/muse2api (MIT).
FLIGHT = (
    '0:{"a":"$@1","q":"","i":false}\n'
    '1:{"success":true,"subscription":{"subscriptionType":"FREE",'
    '"tier":{"tierId":"hatch_free","name":"Muse Free","isPaid":false},'
    '"usage":{"state":"METERED","percentUsed":0,"resetsAt":1798566242,"quotaStatus":"SUFFICIENT"},'
    '"statusSubtitle":"Weekly limit resets on Dec 29","usageRowLabel":"Free plan",'
    '"topupRowLabel":"Additional tokens","topupRowValueLabel":"31% used (685M tokens left)"}}\n')
COOKIES = {"hatch_sess": "s", "hatch_native_auth_csrf": "never-sent"}


def reply(status=200, text=FLIGHT):
    return SimpleNamespace(status_code=status, text=text, cookies={}, headers={}, raw=None)


class QuotaTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("_action_id", "aa" * 20), ("_discovered_at", None)):
            p = patch.object(quota_http, name, value)
            p.start()
            self.addCleanup(p.stop)

    def fetch(self, **kw):
        return quota_http.fetch_quota(app.engine, COOKIES, None, kw.pop("proxy", None), **kw)

    def test_parse(self):
        quota = quota_http.parse_subscription(FLIGHT)
        self.assertEqual((quota["plan"], quota["weekly_used_pct"], quota["weekly_reset"], quota["weekly_reset_at"]),
                         ("Free plan", 0, "Dec 29", 1798566242))
        self.assertEqual((quota["extra_used_pct"], quota["extra_left"]), (31, "685M tokens left"))
        for bad in ("", "nonsense", '1:{"subscription":null}', FLIGHT.replace('"percentUsed":0', '"percentUsed":"?"'),
                    FLIGHT.replace('"percentUsed":0', '"percentUsed":-4')):
            self.assertIsNone(quota_http.parse_subscription(bad), bad[:40])

    def test_cookies_go_out_without_login_leftovers(self):
        with patch("requests.post", return_value=reply()) as post:
            self.assertEqual(self.fetch()["weekly_used_pct"], 0)
        self.assertEqual(post.call_args.kwargs["headers"]["Cookie"], "hatch_sess=s")

    def test_changed_action_id_is_found_again(self):
        fresh, seen, urls = "bb" * 20, [], []

        def post(url, headers, **kw):
            seen.append(headers["Next-Action"])
            return reply() if headers["Next-Action"] == fresh else reply(404, "")

        def get(url, **kw):
            urls.append(url)
            if url == "https://muse.ai/":
                return reply(text='<script src="/_next/a.js"></script><script src="//evil.test/x.js"></script>'
                                  '<script src="https://evil.test/y.js"></script>')
            return reply(text=f'createServerReference)("{fresh}",t.callServer,void 0,t.f,"fetchSubscriptionAction")')
        with patch("requests.post", side_effect=post), patch("requests.get", side_effect=get):
            self.fetch()
            self.fetch()
        self.assertEqual(seen, ["aa" * 20, fresh, fresh])       # the new id is remembered
        self.assertEqual(urls, ["https://muse.ai/", "https://muse.ai/_next/a.js"])  # cookies stay on muse.ai

    def test_failures(self):
        import requests
        for response, error in ((reply(401, ""), app.MuseAuthError), (reply(500, ""), app.MuseGenerationError)):
            with patch("requests.post", return_value=response), patch("requests.get", return_value=reply(404, "")), \
                    self.assertRaises(error):
                self.fetch()
        proxy = {"server": "http://127.0.0.1:9"}
        with patch("requests.post", side_effect=requests.ConnectionError("x")), self.assertRaises(app.MuseProxyError):
            self.fetch(proxy=proxy)

    def test_exact_reset_time_drives_the_weekly_cooldown(self):
        import time
        app.store.accounts = []
        acc = app.store.add_account({"hatch_sess": "x"}, "a")
        reset = int(time.time()) + 3 * 86400
        app.store.update_account(acc["id"], quota={"weekly_reset_at": reset, "weekly_reset": "Jan 01"})
        self.assertEqual(app.store.mark_video_cooldown(acc["id"], "[MUSE_ERR:QUOTA_7D]"), reset)


if __name__ == "__main__":
    unittest.main()

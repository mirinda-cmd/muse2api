"""Settings changed in the admin page: applied at once, saved, restorable. Offline."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
_HOME = tempfile.TemporaryDirectory()
os.environ.update(MUSE2API_HOME=_HOME.name, MUSE2API_PROFILE_ROOT=_HOME.name, MUSE2API_KEY="test-key",
                  MUSE2API_CONCURRENCY="4", MUSE2API_REPOSITORY="")
import app  # noqa: E402
from asgi_client import request  # noqa: E402

FILE = Path(app.CFG.runtime_settings_file)


class SettingsTests(unittest.TestCase):
    def put(self, body, **kw):
        return request(app.app, "PUT", "/admin/settings", body, **kw)

    def tearDown(self):
        self.put({k: None for k in app.RuntimeSettings.model_fields})

    def test_change_applies_at_once_and_is_saved(self):
        out = self.put({"max_concurrency": 9, "transport": "browser", "busy_retries": 0, "video_hedge": False}).json()
        self.assertEqual(out["overridden"], ["busy_retries", "max_concurrency", "transport", "video_hedge"])
        self.assertEqual((app.GEN_LOCK.limit, app.CFG.max_concurrency, app.BUSY_RETRIES, app.VIDEO_HEDGE), (9, 9, 0, False))
        self.assertFalse(app.engine.uses_noise({"hatch_sess": "x"}))
        self.assertEqual(json.loads(FILE.read_text())["max_concurrency"], 9)
        self.put({"chat_timeout": 77})                      # untouched fields stay as they are
        self.assertEqual((app.CFG.max_concurrency, app.CFG.chat_timeout), (9, 77))
        out = self.put({"max_concurrency": None}).json()    # back to the environment value
        self.assertEqual((out["settings"]["max_concurrency"], app.GEN_LOCK.limit), (4, 4))
        self.assertNotIn("max_concurrency", out["overridden"])

    def test_bad_values_change_nothing(self):
        before = request(app.app, "GET", "/admin/settings").json()
        for body in ({"max_concurrency": 0}, {"transport": "carrier-pigeon"}, {"api_key": "x"},
                     {"chat_timeout": 60, "image_timeout": 1}):
            self.assertEqual(self.put(body).status, 422, body)
        self.assertEqual(request(app.app, "GET", "/admin/settings").json(), before)
        self.assertEqual(self.put({"max_concurrency": 2}, key="wrong").status, 401)

    def test_saved_file_survives_restart_and_single_bad_entries(self):
        FILE.write_text(json.dumps({"max_concurrency": 6, "image_timeout": "soon", "gone": 1, "tool_protocol": True}))
        self.assertEqual(app._load_settings(), {"max_concurrency": 6, "tool_protocol": True})
        FILE.write_text("{oops")
        self.assertEqual(app._load_settings(), {})

    def test_failed_save_keeps_the_running_values(self):
        with patch.object(app, "write_json", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.put({"max_concurrency": 11})
        self.assertEqual((app.GEN_LOCK.limit, app.SETTING_OVERRIDES), (4, {}))


class StatusTests(unittest.TestCase):
    def test_pool_numbers(self):
        import time
        now = int(time.time())
        app.store.accounts = []
        for label, extra in (("idle", {"quota": {"weekly_used_pct": 20}}), ("busy", {"quota": {"weekly_used_pct": 60}}),
                             ("cooling", {"video_cooldown_until": now + 999}), ("dead", {"ok": False}), ("off", {"enabled": False})):
            app.store.update_account(app.store.add_account({"hatch_sess": label}, label)["id"], **extra)
        app.ACCOUNT_POOL.busy_accounts.add(app.store.accounts[1]["id"])
        self.addCleanup(app.ACCOUNT_POOL.busy_accounts.clear)
        pool = request(app.app, "GET", "/admin/status").json()["pool"]
        self.assertEqual({k: pool[k] for k in ("usable", "busy", "idle", "video_ready", "video_idle", "video_cooling",
                                               "weekly_used_pct_avg", "quota_known")},
                         {"usable": 3, "busy": 1, "idle": 2, "video_ready": 2, "video_idle": 1, "video_cooling": 1,
                          "weekly_used_pct_avg": 40.0, "quota_known": 2})
        ready = request(app.app, "GET", "/readyz", key="").json()
        self.assertEqual((ready["status"], ready["accounts"], ready["idle_accounts"]), ("ready", 4, 2))

    def test_media_is_never_run_as_a_page(self):
        media = Path(app.CFG.media_dir)
        for name, disposition in (("a.webp", "inline"), ("b.mp4", "inline"), ("c.html", "attachment"),
                                  ("d.svg", "attachment"), ("e", "attachment")):
            (media / name).write_bytes(b"<script>1</script>")
            out = request(app.app, "GET", f"/v1/media/{name}", key="")
            self.assertTrue(out.headers["content-disposition"].startswith(disposition), (name, out.headers))
            self.assertEqual(out.headers["x-content-type-options"], "nosniff")
            self.assertIn("sandbox", out.headers["content-security-policy"])
        self.assertNotIn("html", request(app.app, "GET", "/v1/media/c.html").headers["content-type"])

    def test_image_task_content(self):
        (Path(app.CFG.media_dir) / "x.png").write_bytes(b"png")
        task = app.store.create_task("image", "p")
        path = f"/v1/images/tasks/{task['id']}/content"
        self.assertEqual(request(app.app, "GET", path).status, 404)
        app.store.update_task(task["id"], status="completed", result={"filename": "x.png"})
        out = request(app.app, "GET", path)
        self.assertEqual((out.status, out.headers["content-type"], out.body), (200, "image/png", b"png"))
        self.assertEqual(request(app.app, "GET", path, key="").status, 401)

    def test_updates_follow_the_clone_origin(self):
        for url, slug in (("git@github.com:me/fork.git", "me/fork"), ("https://github.com/me/fork", "me/fork"),
                          ("https://x-access-token:t@github.com/me/fork.git", "me/fork"), ("https://gitlab.com/me/fork", "")):
            with tempfile.TemporaryDirectory() as base:
                (Path(base) / ".git").mkdir()
                (Path(base) / ".git" / "config").write_text(
                    f'[remote "upstream"]\n\turl = https://github.com/up/stream\n[remote "origin"]\n\turl = {url}\n\tfetch = x\n')
                with patch.object(app, "BASE_DIR", base):
                    self.assertEqual(app._origin_slug(), slug)


if __name__ == "__main__":
    unittest.main()

"""HTTP API -> account pool -> encrypted Noise connection -> local fake Muse VM. Chromium must never start."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
_HOME = tempfile.TemporaryDirectory()
os.environ.update(MUSE2API_HOME=_HOME.name, MUSE2API_PROFILE_ROOT=_HOME.name, MUSE2API_KEY="test-key",
                  MUSE2API_TRANSPORT="auto", MUSE2API_PUBLIC_BASE="")
import app  # noqa: E402
import noise_client as nc  # noqa: E402
from asgi_client import request  # noqa: E402
from fake_muse_vm import TURN_DONE, FakeVM, append, done, presentation  # noqa: E402

IMAGE = "workspace/imagine_media/out.webp"
CLIP = "workspace/imagine_media/clip.mp4"
MP4 = b"\0\0\0\x18ftypmp42" + bytes(5000)


class NoiseApiTests(unittest.TestCase):
    def setUp(self):
        self.vm = FakeVM()
        self.vm.files.update({IMAGE: ("image/webp", b"RIFFx"), CLIP: ("video/mp4", MP4)})
        self.addCleanup(self.vm.close)
        self.addCleanup(nc.forget_account)
        app.store.accounts, app.store.tasks = [], {}
        app.store.add_account({"hatch_sess": "x"}, "a")
        session = {"ok": True, "cookies": {"hatch_sess": "x"}, "cookies_exp": {}, "vm_id": "vm1", "vm_state": "RUNNING"}
        token = SimpleNamespace(status_code=200, json=lambda: {"token": "t", "notary_token": "n"}, cookies=[], raw=None)
        self.browser = patch.object(app.engine, "start", side_effect=AssertionError("Chromium started")).start()
        for target, name, value in ((nc, "_GATEWAY", self.vm.url),
                                    (app.engine, "renew_session_http", lambda *_a, **_k: dict(session)),
                                    (nc.NoiseClient, "_request_token", lambda *_: token),
                                    (nc.NoiseClient, "_pause", staticmethod(lambda s, e=None: time.sleep(min(s, 0.05)))),
                                    (nc.NoiseClient, "SETTLE_SEC", 0.3)):
            patch.object(target, name, value).start()
        self.addCleanup(patch.stopall)

    def tearDown(self):
        self.browser.assert_not_called()
        self.assertFalse(app.GEN_LOCK.locked() or app.ACCOUNT_POOL.busy_accounts)

    def post(self, path, payload, **headers):
        return request(app.app, "POST", path, payload, **headers)

    def test_streamed_chat_with_reasoning_and_an_image(self):
        self.vm.events = [(0, "agent.status", {"activity_text": "Drawing"}), (0, *append("Đây ")), (0, *append("nè")),
                          (0, *done("Đây nè")), (0, *presentation(IMAGE)), (0, *TURN_DONE)]
        out = self.post("/v1/chat/completions", {"stream": True, "messages": [{"role": "user", "content": "vẽ mèo"}]})
        deltas = [e["choices"][0]["delta"] for e in out.events()]
        text = "".join(d.get("content") or "" for d in deltas)
        self.assertRegex(text, r"^Đây nè\n\n!\[图片\]\(http://gw\.test/v1/media/[\w.-]+\.webp\)$")
        self.assertTrue(any(d.get("reasoning_content") for d in deltas))
        name = text.rsplit("/", 1)[1].rstrip(")")
        self.assertEqual(request(app.app, "GET", f"/v1/media/{name}", key="").body, b"RIFFx")
        self.assertEqual(app.engine.transport_stats()["jobs"]["browser"], 0)

    def test_image_and_video(self):
        self.vm.events = [(0, *presentation(IMAGE)), (0, *TURN_DONE)]
        out = self.post("/v1/images/generations", {"prompt": "a cat"})
        self.assertEqual((out.status, out.json()["data"][0]["bytes"]), (200, 5), out.text)
        self.vm.events = [(0, *presentation(CLIP, "video")), (0, *TURN_DONE)]
        started = self.post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "muse_generate_video", "arguments": {"prompt": "a cat", "duration": 5}}}).json()
        task = json.loads(started["result"]["content"][0]["text"])["id"]
        deadline = time.monotonic() + 15
        while app.store.get_task(task)["status"] not in ("completed", "failed") and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(app.store.get_task(task)["status"], "completed", app.store.get_task(task).get("error"))
        self.assertEqual(request(app.app, "GET", f"/v1/videos/{task}/content").body, MP4)
        self.assertEqual(len(self.vm.prompts), 2)
        end = time.monotonic() + 3          # the worker frees its account just after reporting success
        while app.ACCOUNT_POOL.busy_accounts and time.monotonic() < end:
            time.sleep(0.02)

    def test_tool_call_for_claude_code(self):
        def answer(prompt):
            nonce = prompt.split('"_nonce":"')[1].split('"')[0]
            return json.dumps({"mode": "op", "_nonce": nonce, "ops": [{"name": "read_file", "args": {"path": "a.py"}}]})
        real = nc.NoiseClient._submit

        def submit(client, items, *rest):
            text = answer(items[-1]["text"])
            self.vm.events = [(0, *append(text)), (0, *done(text)), (0, *TURN_DONE)]
            return real(client, items, *rest)
        with patch.object(nc.NoiseClient, "_submit", submit):
            out = self.post("/v1/messages", {
                "messages": [{"role": "user", "content": "read a.py"}],
                "tools": [{"name": "read_file", "input_schema": {"type": "object", "required": ["path"],
                                                                "properties": {"path": {"type": "string"}}}}],
            }, X_Muse2api_Tool_Protocol="1")
        self.assertEqual((out.status, out.json()["stop_reason"]), (200, "tool_use"), out.text)
        self.assertEqual(out.json()["content"][0]["input"], {"path": "a.py"})


if __name__ == "__main__":
    unittest.main()

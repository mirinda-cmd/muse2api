"""Direct Noise transport, end to end against a local fake Muse VM. No account or network needed.

python -m pytest tests/test_noise_client.py
"""
import base64
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
HOME = tempfile.TemporaryDirectory(prefix="m2a-noise-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name, MUSE2API_KEY="test-only")

import noise_client as nc  # noqa: E402
import noise_protocol as np  # noqa: E402
from config import Config  # noqa: E402
from engine import (MuseAuthError, MuseDeliveryError, MuseEngine, MuseGenerationError,  # noqa: E402
                    MuseModelRefusalError, MuseProxyError, MuseQuotaExhaustedError,
                    MuseServiceBusyError, MuseSessionUnavailable)
from fake_muse_vm import TURN_DONE, FakeVM, append, done, presentation, reply  # noqa: E402
from store import Store  # noqa: E402

COOKIES = {"hatch_sess": "fixture"}
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
OUT = "workspace/imagine_media/out.webp"
CLIP = "workspace/imagine_media/clip.mp4"


def token_reply(status=200):
    return SimpleNamespace(status_code=status, json=lambda: {"token": "tok", "notary_token": "not"},
                           cookies=[], raw=None)


class ProtocolTests(unittest.TestCase):
    def test_x25519_matches_rfc7748(self):
        nine = (9).to_bytes(32, "little")
        self.assertEqual(np.x25519_dh(nine, nine).hex(),
                         "422c8e7a6227d7bca1350b3e2bb7279f7897b87bb6854b783c60e80311ae3079")

    def test_aes_gcm_rejects_tampering(self):
        key, nonce = bytes(32), bytes(12)
        ct = np.aes_gcm_encrypt(key, nonce, b"ad", b"hello")
        self.assertEqual(np.aes_gcm_decrypt(key, nonce, b"ad", ct), b"hello")
        for bad_ad, bad_ct in ((b"no", ct), (b"ad", ct[:-1] + bytes([ct[-1] ^ 1])), (b"ad", b"")):
            with self.assertRaises(ValueError):
                np.aes_gcm_decrypt(key, nonce, bad_ad, bad_ct)

    def test_candidates_are_strictly_typed_and_never_the_uploads(self):
        events = [{"event_name": "delta.presentation", "payload": {"data": {
            "images": [{"path": "sandbox://workspace/a/full.webp", "mime": "image/webp", "width": 2048, "height": 1152,
                        "variants": {"thumbnail": "sandbox://workspace/a/thumb.webp"}},
                       {"path": "sandbox://workspace/user/files/ref.png", "mime": "image/png"},
                       {"path": "sandbox://workspace/../etc/passwd.png", "mime": "image/png"}],
            "videos": [{"path": "sandbox://workspace/a/c.mp4", "poster": "sandbox://workspace/a/p.jpg",
                        "mime": "video/mp4"}]}}}]
        images = nc._media_candidates(events, "image")
        self.assertEqual([(c["path"], c["w"], c["h"]) for c in images], [("workspace/a/full.webp", 2048, 1152)])
        self.assertEqual([c["path"] for c in nc._media_candidates(events, "video")], ["workspace/a/c.mp4"])
        poster_only = [{"event_name": "message.assistant", "display_text": "see workspace/a/p.jpg"}]
        self.assertEqual(nc._media_candidates(poster_only, "video"), [])

    def test_unsent_tail(self):
        self.assertEqual(nc._unsent_tail("", "abc"), "abc")
        self.assertEqual(nc._unsent_tail("ab", "abc"), "c")
        self.assertEqual(nc._unsent_tail("a\n\n\nb", "a\n\nb c"), " c")
        self.assertEqual(nc._unsent_tail("abc", "abc"), "")
        self.assertEqual(nc._unsent_tail("xyz", "abc"), "")


class TransportCase(unittest.TestCase):
    transport = "auto"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="m2a-noise-case-")
        self.addCleanup(self.tmp.cleanup)
        self.vm = FakeVM()
        self.addCleanup(self.vm.close)
        self.addCleanup(nc.forget_account)
        cfg = Config(base_dir=self.tmp.name, profile_root=self.tmp.name)
        cfg.transport = self.transport
        self.engine = MuseEngine(cfg)
        self.renewals = 0

        def renew(cookies, expires=None, **_):
            self.renewals += 1
            return {"cookies": dict(cookies), "cookies_exp": {}, "vm_id": "vm1", "vm_state": "RUNNING"}

        for p in (patch.object(nc, "_GATEWAY", self.vm.url),
                  patch.object(self.engine, "renew_session_http", side_effect=renew),
                  patch.object(nc.NoiseClient, "_request_token", lambda *_: token_reply()),
                  patch.object(nc.NoiseClient, "_pause", staticmethod(lambda s, e=None: time.sleep(min(s, 0.05)))),
                  patch.object(nc.NoiseClient, "SETTLE_SEC", 0.3),
                  patch.object(nc.NoiseClient, "IDLE_GIVE_UP_SEC", {"image": 0.5, "video": 0.5})):
            p.start()
            self.addCleanup(p.stop)
        self.start = patch.object(self.engine, "start").start()
        self.addCleanup(patch.stopall)

    def generate(self, expect="image", timeout=20, **kw):
        return self.engine.generate(COOKIES, "a cat", expect=expect, timeout=timeout, account_id="acc", **kw)

    def chat(self, **kw):
        return list(self.engine.chat_stream(COOKIES, "hi", timeout=20, account_id="acc", **kw))


class MediaTests(TransportCase):
    def test_image_with_reference_and_connection_reuse(self):
        big = os.urandom(200_000)
        self.vm.files[OUT] = ("image/webp", big)
        self.vm.events = [(0, "agent.status", {"activity_code": "working"}), (0, *presentation(OUT, width=2048, height=1152))]
        progress = []
        ref = "data:image/png;base64," + base64.b64encode(PNG).decode()
        res = self.generate(reference_images=[ref], on_progress=progress.append)
        self.assertEqual((res["via"], res["kind"], res["ext"], res["size"], res["w"]), ("noise", "image", ".webp", 200_000, 2048))
        self.assertEqual(Path(res["path"]).read_bytes(), big)
        self.assertEqual(progress, [20, 40, 85])
        items = self.vm.prompts[0]["items"]
        self.assertEqual([i["type"] for i in items], ["image", "text"])
        self.assertEqual(base64.b64decode(items[0]["data_base64"]), PNG)
        self.generate()
        self.assertEqual((self.vm.connections, self.renewals, len(self.vm.prompts)), (1, 1, 2))
        self.start.assert_not_called()
        self.assertEqual(self.engine.transport_stats()["jobs"], {"noise": 2, "browser": 0, "fallback": 0})
        leftovers = [f for f in os.listdir(self.engine.cfg.media_dir) if f.startswith(".noise_dl_")]
        self.assertEqual(leftovers, [])

    def test_video_waits_past_progress_notes_and_posters(self):
        self.vm.files[CLIP] = ("video/mp4", b"\0\0\0\x18ftypmp42" + bytes(5000))
        self.vm.events = [(0, *done("Mình đang tạo video cho bạn, xong mình sẽ gửi ngay.")), (0, *TURN_DONE)]
        self.vm.idle = False

        def publish():
            time.sleep(3.2)
            self.vm.history = [reply("Mình đang tạo video cho bạn, xong mình sẽ gửi ngay."),
                               {"event_name": "delta.presentation", "payload": {"data": {
                                   "images": [{"path": "sandbox://workspace/imagine_media/poster.jpg"}],
                                   "videos": [{"path": f"sandbox://{CLIP}", "mime": "video/mp4"}]}}}]
        threading.Thread(target=publish, daemon=True).start()
        res = self.generate("video")
        self.assertEqual((res["kind"], res["ext"], res["size"]), ("video", ".mp4", 5012))
        self.assertEqual(len(self.vm.prompts), 1)

    def test_uploaded_reference_is_never_returned_as_the_result(self):
        self.vm.files["workspace/imagine_media/copy.png"] = ("image/png", PNG)
        self.vm.files[OUT] = ("image/webp", b"RIFFreal")
        self.vm.events = [(0, *presentation("workspace/imagine_media/copy.png"))]
        self.vm.history = [reply("x"), {"event_name": presentation(OUT)[0], "payload": presentation(OUT)[1]}]
        res = self.generate(reference_images=["data:image/png;base64," + base64.b64encode(PNG).decode()])
        self.assertEqual(Path(res["path"]).read_bytes(), b"RIFFreal")

    def test_large_reference_is_uploaded_in_chunks_and_removed(self):
        self.vm.files[OUT] = ("image/webp", b"RIFFx")
        self.vm.events = [(0, *presentation(OUT))]
        audio = b"ID3" + os.urandom(1_300_000)
        self.generate(reference_images=["data:audio/mpeg;base64," + base64.b64encode(audio).decode()])
        (path, data), = self.vm.written.items()
        self.assertEqual(data, audio)
        self.assertEqual(self.vm.prompts[0]["items"][0], {"type": "file_ref", "mime_type": "audio/mpeg",
                                                          "path": path, "filename": "reference_1.mp3"})
        self.assertEqual((self.vm.count("/fs/write"), self.vm.count("/fs/delete")), (3, 1))

    def test_lost_acknowledgement_does_not_submit_twice(self):
        self.vm.files[OUT] = ("image/webp", b"RIFFx")
        self.vm.events = [(0, *presentation(OUT))]
        self.vm.drop_on = {"ack"}
        self.assertEqual(self.generate()["size"], 5)
        self.assertEqual((len(self.vm.prompts), self.vm.connections), (1, 2))
        self.start.assert_not_called()

    def test_interrupted_stream_and_download_recover(self):
        data = os.urandom(150_000)
        self.vm.files[OUT] = ("image/webp", data)
        self.vm.events = [(0, "agent.status", {"activity_code": "working"}), (0, "DROP", {})]
        self.vm.history = [{"event_name": presentation(OUT)[0], "payload": presentation(OUT)[1]}]
        self.vm.drop_on = {"download"}
        self.assertEqual(Path(self.generate()["path"]).read_bytes(), data)
        self.assertEqual(len(self.vm.prompts), 1)

    def test_text_only_answers_become_the_right_error(self):
        store = Store
        cases = [
            ("Tài khoản đã hết hạn mức video trong 7 ngày qua.", MuseQuotaExhaustedError, "视频周额度已耗尽"),
            ("滚动 24 小时额度已用完，无法生成。", MuseQuotaExhaustedError, "账号视频/媒体额度已耗尽"),
            ("[MUSE_ERR:QUOTA_7D] nope", MuseQuotaExhaustedError, "视频周额度已耗尽"),
            ("Khu vực của bạn hiện không hỗ trợ tạo video.", MuseModelRefusalError, "模型未生成媒体"),
            ("视频服务那边暂时过载了（503）", MuseServiceBusyError, "Muse 媒体服务暂时不可用"),
            ("Bạn muốn video theo phong cách nào?", MuseModelRefusalError, "模型未生成媒体"),
            ("视频已生成。", MuseGenerationError, "模型宣称成品已生成"),
        ]
        for text, kind, prefix in cases:
            with self.subTest(text=text):
                self.vm.events = [(0, *done(text)), (0, *TURN_DONE)]
                self.vm.history = [reply(text)]
                with self.assertRaises(kind) as ctx:
                    self.generate("video")
                self.assertTrue(str(ctx.exception).startswith(prefix), str(ctx.exception))
                self.assertIs(type(ctx.exception), kind)
                self.assertEqual(store.is_region_video_reason(str(ctx.exception)), "Khu vực" in text)
        self.start.assert_not_called()

    def test_tool_error_is_used_when_the_prose_is_vague_but_the_prompt_never_is(self):
        self.vm.events = [(0, *TURN_DONE)]
        self.vm.history = [reply("Mình không có gì để giao."),
                           {"event_name": "tool.result", "payload": {"error": "video limit for the last 7 days has been reached"}}]
        with self.assertRaises(MuseQuotaExhaustedError):
            self.generate("video")
        self.vm.history = [{"event_name": "message.user", "display_text": "poster: 7-day video quota exceeded"},
                           reply("Mình không có gì để giao.")]
        with self.assertRaises(MuseModelRefusalError):
            self.generate("video")

    def test_builtin_channel_question_is_answered(self):
        self.vm.files[CLIP] = ("video/mp4", b"mp4!")
        self.vm.events = [(0, *done("要改用内置通道生成吗？")), (0, *TURN_DONE)]
        self.vm.history = [reply("要改用内置通道生成吗？")]

        def on_prompt(vm, body):
            if len(vm.prompts) == 2:
                vm.history = [{"event_name": presentation(CLIP, "video")[0], "payload": presentation(CLIP, "video")[1]}]
        self.vm.on_prompt = on_prompt
        self.assertEqual(self.generate("video")["kind"], "video")
        self.assertEqual(self.vm.prompts[1]["items"][0]["text"], nc._BUILTIN_REPLY)
        self.assertEqual(self.vm.prompts[0]["session_id"], self.vm.prompts[1]["session_id"])

    def test_timeout_and_cancel_stop_the_turn(self):
        self.vm.idle = False
        with self.assertRaises(MuseGenerationError) as ctx:
            self.generate("video", timeout=4)
        self.assertIn("等待生成超时", str(ctx.exception))      # app.py books the timeout cooldown on this text
        self.assertEqual(self.vm.count("/chat/cancel"), 1)
        stop = threading.Event()
        threading.Timer(0.5, stop.set).start()
        t0 = time.monotonic()
        with self.assertRaises(MuseGenerationError):
            self.generate("video", stop_event=stop)
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(self.vm.count("/chat/cancel"), 2)
        self.start.assert_not_called()


class FallbackTests(TransportCase):
    def browser(self):
        stack = [patch.object(self.engine, n) for n in ("ensure_page", "reset_thread", "_scroll_bottom", "_clear_attachments")]
        stack.append(patch.object(self.engine, "_generate_attached", return_value={"via": "blob"}))
        for p in stack:
            p.start()

    def test_gateway_down_uses_chromium_then_pauses_noise(self):
        self.browser()
        self.vm.refuse = True
        with patch.object(nc.time, "sleep"):
            for n in range(1, 4):
                self.assertTrue(self.engine.uses_noise(COOKIES))
                self.assertEqual(self.generate()["via"], "blob")
                self.assertEqual(self.start.call_count, n)
        self.assertFalse(self.engine.uses_noise(COOKIES))
        stats = self.engine.transport_stats()
        self.assertEqual(stats["jobs"], {"noise": 0, "browser": 3, "fallback": 3})
        self.assertGreater(stats["noise_paused_sec"], 500)
        self.assertNotIn("tok", stats["last_fallback"]["reason"])

    def test_prompt_refused_by_the_gateway_uses_chromium(self):
        self.browser()
        for status in (404, 502):
            self.vm.stream_status = status
            self.assertEqual(self.generate()["via"], "blob")
        self.assertEqual(self.vm.prompts, [])

    def test_noise_only_mode_never_starts_chromium(self):
        self.engine.cfg.transport = "noise"
        self.vm.stream_status = 404
        with self.assertRaises(MuseGenerationError):
            self.generate()
        with self.assertRaises(MuseGenerationError):
            self.chat()
        self.start.assert_not_called()

    def test_browser_mode_never_uses_noise(self):
        self.browser()
        self.engine.cfg.transport = "browser"
        self.assertEqual(self.generate()["via"], "blob")
        self.assertEqual(self.vm.connections, 0)

    def test_account_errors_do_not_start_chromium(self):
        for exc in (MuseAuthError("401"), MuseProxyError("407")):
            nc.forget_account()
            with patch.object(self.engine, "renew_session_http", side_effect=exc), self.assertRaises(type(exc)):
                self.generate()
        self.start.assert_not_called()

    def test_unassigned_workspace_continues_in_chromium_with_rotated_cookies(self):
        self.browser()
        saved = []
        self.engine.cookie_sink = lambda *a: saved.append(a)
        exc = MuseSessionUnavailable("no workspace", {"hatch_sess": "new"}, {"hatch_sess": 9}, rotated=True)
        with patch.object(self.engine, "renew_session_http", side_effect=exc):
            self.generate()
        self.assertEqual(self.engine.ensure_page.call_args.args[0], {"hatch_sess": "new"})
        self.assertEqual(saved, [("acc", {"hatch_sess": "new"}, {"hatch_sess": 9})])

    def test_losing_the_session_after_submission_is_not_resubmitted(self):
        self.browser()
        self.vm.events = [(0.2, "DROP", {})]
        real = self.engine.renew_session_http.side_effect

        def on_prompt(vm, body):
            nc.forget_account()
            self.engine.renew_session_http.side_effect = MuseSessionUnavailable("gone", {}, {})
        self.vm.on_prompt = on_prompt
        with self.assertRaises(MuseGenerationError) as ctx:
            self.generate()
        self.assertNotIsInstance(ctx.exception, MuseSessionUnavailable)
        self.engine.renew_session_http.side_effect = real
        self.assertEqual((len(self.vm.prompts), self.start.call_count), (1, 0))

    def test_unconfirmed_delivery_rotates_account_instead_of_resending(self):
        self.vm.drop_on = {"ack"}
        self.vm.on_prompt = lambda vm, body: setattr(vm, "refuse", True)
        with patch.object(nc.time, "sleep"), self.assertRaises(MuseDeliveryError):
            self.generate()
        self.assertEqual((len(self.vm.prompts), self.start.call_count), (1, 0))

    def test_stale_token_is_renewed_once(self):
        nc.seed_session_vm("acc", None, "old-vm")
        self.vm.files[OUT] = ("image/webp", b"RIFFx")
        self.vm.events = [(0, *presentation(OUT))]
        replies = [token_reply(401), token_reply()]
        with patch.object(nc.NoiseClient, "_request_token", lambda *_: replies.pop(0)):
            self.assertEqual(self.generate()["size"], 5)
        self.assertEqual((self.renewals, replies), (1, []))
        nc.forget_account()
        with patch.object(nc.NoiseClient, "_request_token", lambda *_: token_reply(401)), \
                self.assertRaises(MuseAuthError):
            self.generate()

    def test_dead_proxy_never_connects_directly(self):
        self.engine.proxy_resolver = lambda _: {"server": "http://127.0.0.1:9", "username": "u", "password": "p4ss"}
        self.browser()
        with patch.object(nc.time, "sleep"):
            try:
                self.generate()
            except MuseProxyError as exc:
                self.assertNotIn("p4ss", str(exc))
        self.assertEqual(self.vm.connections, 0)


class ChatTests(TransportCase):
    def test_streams_text_reasoning_and_media(self):
        self.vm.files[OUT] = ("image/webp", b"RIFFx")
        comm = {"metadata": {"message_kind": "commentary"}}
        self.vm.events = [
            (0, "delta.message_start", {"message_id": "u", "role": "user"}), (0, *append("hi", "u")),
            (0, "agent.status", {"activity_text": "Searching the web", "activity_code": "working"}),
            (0, *append("let me think", "c", **comm)),
            (0, *append("Hello")), (0.05, *append(" world")), (0, *done("Hello world")),
            (0, *append("Second", "m2")), (0, *done("Second", "m2")), (0, *presentation(OUT)), (0, *TURN_DONE)]
        self.assertEqual("".join(self.chat()), "Hello world\n\nSecond")
        events = self.chat(emit_events=True)
        self.assertEqual("".join(v for k, v in events if k == "text"), "Hello world\n\nSecond")
        self.assertEqual("".join(v for k, v in events if k == "reasoning"), "Searching the web\nlet me think")
        media = [v for k, v in events if k == "media"]
        self.assertEqual([(m["kind"], m["size"]) for m in media], [("image", 5)])
        self.assertEqual(self.vm.connections, 1)

    def test_dropped_stream_continues_from_history_without_repeating(self):
        self.vm.events = [(0, *append("Xin chào, ")), (0.1, "DROP", {})]
        self.vm.history = [reply("Xin chào, mình là Muse.")]
        self.assertEqual("".join(self.chat()), "Xin chào, mình là Muse.")
        self.assertEqual(len(self.vm.prompts), 1)

    def test_whole_reply_without_deltas(self):
        self.vm.events = [(0, *done("42")), (0, *TURN_DONE)]
        self.assertEqual(self.chat(), ["42"])

    def test_closing_the_generator_cancels_the_turn(self):
        self.vm.idle = False
        self.vm.events = [(0, *append("a")), (5, *append("b"))]
        stream = self.engine.chat_stream(COOKIES, "hi", timeout=20, account_id="acc", stop_event=threading.Event())
        self.assertEqual(next(stream), "a")
        stream.close()
        self.assertEqual(self.vm.count("/chat/cancel"), 1)

    def test_verify_leaves_a_warm_connection(self):
        self.engine.verify_session(COOKIES, account_id="acc")
        self.assertEqual(nc.warm_connection_count(), 1)
        self.vm.events = [(0, *done("ok")), (0, *TURN_DONE)]
        self.chat()
        self.assertEqual(self.vm.connections, 1)


if __name__ == "__main__":
    unittest.main()

"""Vietnamese replies and explicit error codes. Sentences are written for the test, not recorded."""
import os
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_HOME = tempfile.TemporaryDirectory()
os.environ.update(MUSE2API_HOME=_HOME.name, MUSE2API_PROFILE_ROOT=_HOME.name, MUSE2API_KEY="test-key")
import app  # noqa: E402
import muse_replies as mr  # noqa: E402

CHECKS = {
    "quota": mr.quota_exhausted, "weekly": mr.quota_weekly, "region": mr.region_blocked, "busy": mr.service_busy,
    "working": mr.media_in_progress, "done": mr.media_claimed_done, "refusal": mr.refusal}
SAMPLES = [
    ("Bạn đã hết lượt tạo video hôm nay, vui lòng thử lại sau.", {"quota"}),
    ("Tài khoản không còn lượt tạo video.", {"quota"}),
    ("Hạn mức video trong 7 ngày qua đã hết.", {"quota", "weekly"}),
    ("Bạn đã đạt giới hạn video hàng tuần.", {"quota", "weekly"}),
    ("Đã chạm giới hạn 24 giờ cho video, chờ hạn mức làm mới nhé.", {"quota"}),
    ("Tính năng tạo video chưa được hỗ trợ ở khu vực của bạn.", {"region", "refusal"}),
    ("Quốc gia của bạn hiện không hỗ trợ tạo ảnh.", {"region", "refusal"}),
    ("Dịch vụ tạo video đang quá tải, thử lại sau ít phút.", {"busy"}),
    ("Máy chủ dựng hình gặp sự cố.", {"busy"}),
    ("Mình đang tạo video cho bạn, xong sẽ gửi ngay.", {"working"}),
    ("Video đang được dựng, chờ chút nhé!", {"working"}),
    ("Đã tạo xong video 8 giây cho bạn.", {"working", "done"}),
    ("Đây là video của bạn.", {"working", "done"}),
    ("Xin lỗi, mình không thể tạo video này.", {"refusal"}),
    # about something else entirely
    ("Bạn vẫn còn 3 lượt tạo video hôm nay.", set()),
    ("Bạn còn nhiều lượt lắm, cứ thoải mái.", set()),
    ("Hạn mức của bạn đã được khôi phục.", set()),
    ("Bạn đã hết lượt tạo video chưa?", set()),
    ("Nhân vật đã chạm giới hạn chịu đựng của mình.", set()),
    ("Mình chưa hết hạn mức, tiếp tục nhé.", set()),
    ("Bạn muốn mình tạo video theo phong cách nào?", set()),
    ("Kịch bản này kể về một khu vực bỏ hoang.", set()),
    ("Chào bạn, hôm nay mình giúp gì được?", set()),
    ("[MUSE_ERR:QUOTA_7D] weekly limit", {"quota", "weekly"}),
    ("[MUSE_ERR:QUOTA_24H]", {"quota"}),
    ("[MUSE_ERR:REGION]", {"region", "refusal"}),
    ("[MUSE_ERR:POLICY]", {"refusal"}),
    ("[MUSE_ERR:BUSY]", {"busy"}),
]


class ReplyTests(unittest.TestCase):
    def test_samples(self):
        for text, expected in SAMPLES:
            for form in ("NFC", "NFD"):
                with self.subTest(text, form=form):
                    raw = unicodedata.normalize(form, text)
                    self.assertEqual({name for name, check in CHECKS.items() if check(raw)}, expected)

    def test_video_prompt_demands_a_real_attempt(self):
        """Muse once refused from memory of an earlier region error, without calling its generator."""
        prompt = app.build_video_prompt(app.VideoRequest(prompt="a lantern", duration=5))
        self.assertLess(prompt.index(mr.FRESH_ATTEMPT_INSTRUCTION), prompt.index(mr.ERROR_CODE_INSTRUCTION))
        # Muse quoting this back must not look like a quota, region or outage reply.
        text = mr.FRESH_ATTEMPT_INSTRUCTION
        self.assertEqual([name for name, check in CHECKS.items() if check(text)], [])
        self.assertFalse(app.MuseEngine._media_quota_exhausted(text))
        self.assertFalse(app.MuseEngine._media_service_busy(text))
        self.assertFalse(app.Store.is_region_video_reason(text))
        self.assertEqual(app.MuseEngine._media_refusal_text(text, "video"), "")

    def test_echoed_instruction_is_not_an_error(self):
        self.assertEqual(mr.error_code(mr.ERROR_CODE_INSTRUCTION), "")
        quoted = f"Mình đang tạo video. ({mr.ERROR_CODE_INSTRUCTION})"
        self.assertFalse(app.MuseEngine._media_quota_exhausted(quoted))
        self.assertEqual(mr.strip_widgets("a[[hatch_widget:x|y]]b[[hatch_widget:pres"), "ab")


if __name__ == "__main__":
    unittest.main()

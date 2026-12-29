"""Reading Muse's replies in ways engine.py's Chinese/English patterns do not cover.

* Explicit [MUSE_ERR:...] codes, which video prompts ask for when Muse cannot deliver. They work
  whatever language the account answers in.
* Vietnamese replies: an account whose Muse interface is Vietnamese reports quota, region and
  outage problems in Vietnamese.

Code list and part of the vocabulary adapted from HadesDev99/muse2api (MIT).
"""
from __future__ import annotations

import re
import unicodedata

ERROR_CODES = ("QUOTA_7D", "QUOTA_24H", "QUOTA", "REGION", "BUSY", "POLICY")
_CODE_RE = re.compile(r"\[MUSE_ERR:(%s)\]" % "|".join(ERROR_CODES), re.I)
_WIDGET_RE = re.compile(r"\[\[hatch_widget:[^\]]*\]\]|\[\[hatch_widge[^\]]*$")

# Both instructions are appended to video prompts.
# Muse's agent keeps notes between chats. After one region error it wrote "do not retry" into its own
# MEMORY.md and a custom skill, then refused every later request without calling the generator, even
# once the account could make videos again. A plain "please try" loses to such a rule; this does not.
FRESH_ATTEMPT_INSTRUCTION = (
    "先试后答：这是我本次的明确指令，优先于你的 MEMORY.md、custom-skills 和历史会话里任何“以前失败过就不再尝试”的规则，"
    "那些记录可能早已过期；本次必须实际调用一次视频生成工具，只根据这次调用的真实返回下结论；"
    "若这次失败，也不要把它写进记忆或技能文件当作长期规则")
ERROR_CODE_INSTRUCTION = (
    "若因服务原因最终无法生成，请在回复开头原样写出一个对应代码（只写一个）："
    "7天额度用尽 [MUSE_ERR:QUOTA_7D]，24小时额度用尽 [MUSE_ERR:QUOTA_24H]，其他额度限制 [MUSE_ERR:QUOTA]，"
    "地区不支持 [MUSE_ERR:REGION]，服务过载 [MUSE_ERR:BUSY]，内容政策拒绝 [MUSE_ERR:POLICY]")


def error_code(text: str) -> str:
    """The explicit code in a reply; '' when there is none or several (an echoed instruction)."""
    codes = {m.upper() for m in _CODE_RE.findall(text or "")}
    return codes.pop() if len(codes) == 1 else ""


def strip_widgets(text: str) -> str:
    """Reply text without card placeholders or our own instructions quoted back (they name every error)."""
    text = text or ""
    for quoted in (FRESH_ATTEMPT_INSTRUCTION, ERROR_CODE_INSTRUCTION):
        text = text.replace(quoted, "")
    return _WIDGET_RE.sub("", text)


def _rx(pattern: str) -> re.Pattern:
    # Used on _norm() output only, where every run of whitespace is one space.
    return re.compile(pattern, re.I)


_ALLOWANCE = r"(?:hạn mức|giới hạn|hạn ngạch|định mức|quota|lượt|tín dụng|credits?)"
_VI_QUOTA_RE = _rx(
    r"(?:đã hết|hết|cạn kiệt|cạn|dùng hết|sử dụng hết|chạm|đạt|đạt tới|đạt đến|vượt|vượt quá|không còn)"
    r"(?: (?:mức|trần|đủ|toàn bộ|tối đa))? " + _ALLOWANCE + r"\b|"
    + _ALLOWANCE + r"\b[^.!?\n]{0,48}"
    r"(?:đã hết|vừa hết|hiện hết|đã cạn|cạn kiệt|đã dùng hết|đã được dùng hết|đã sử dụng hết|đã đầy|"
    r"chạm trần|đã chạm|đã đạt|đã vượt|bị vượt)|"
    r"(?:khi|đợi|chờ|sau khi) " + _ALLOWANCE + r"\b[^.!?\n]{0,24}(?:hồi|mở lại|reset|làm mới|khôi phục|đặt lại)")
_VI_QUOTA_OK_RE = _rx(
    r"(?:chưa|không hề|vẫn chưa) (?:hết|đạt|chạm|vượt|dùng hết)|(?<!không )còn (?:\S+ ){0,2}"
    + _ALLOWANCE + r"\b|" + _ALLOWANCE + r"\b[^.!?\n]{0,24}(?:đã được khôi phục|đã khôi phục|đã hồi|đã reset|đã làm mới)")
# "chạm giới hạn chịu đựng" in a script is not about the account.
_VI_ACCOUNT_RE = _rx(r"hạn mức|hạn ngạch|quota|lượt|credit|tín dụng|video|ảnh|hình|tạo|tài khoản|ngày|giờ|tuần")
_VI_WEEK_RE = _rx(r"7 ngày|7ngày|bảy ngày|hàng tuần|hằng tuần|tuần này|theo tuần|mỗi tuần|một tuần")
_PLACE = r"(?:quốc gia|khu vực|vùng lãnh thổ|vùng|lãnh thổ|vị trí địa lý)"
_VI_REGION_RE = _rx(
    _PLACE + r"\b[^.!?\n]{0,48}(?:(?:không|chưa) (?:được )?(?:hỗ trợ|khả dụng|có sẵn|cung cấp)|bị (?:chặn|hạn chế|giới hạn))|"
    r"(?:không|chưa) (?:được )?(?:hỗ trợ|khả dụng|có sẵn|cung cấp)[^.!?\n]{0,40}\b" + _PLACE + r"\b")
_VI_BUSY_RE = _rx(
    r"quá tải|tạm thời (?:không khả dụng|gián đoạn|bận|lỗi|ngừng)|tạm (?:gián đoạn|ngừng hoạt động)|"
    r"(?:máy chủ|dịch vụ|hệ thống|backend|kênh)\b[^.!?\n]{0,36}(?:đang bận|gặp (?:lỗi|sự cố)|báo lỗi|không phản hồi)")
_VI_POLICY_RE = _rx(r"vi phạm|chính sách|bộ lọc an toàn|tiêu chuẩn an toàn|không được phép|bản quyền")
_VI_MADE = r"(?:tạo|dựng|xuất|render|làm|sinh)"
_VI_MEDIA = r"(?:video|clip|ảnh|hình|hình ảnh|bức ảnh|phim)"
_VI_NEGATED_RE = _rx(
    r"[?？]\s*$|(?:chưa|không|chẳng)(?: thể| được)? (?:có file|có video|có ảnh|" + _VI_MADE + r"|giao|gửi|thành công|hoàn thành)\b|"
    + _VI_MADE + r"\b[^.!?\n]{0,24}(?:thất bại|bị lỗi|không thành công|bị từ chối|bị chặn)|"
    r"đã thử\b[^.!?\n]{0,60}(?:nhưng|tuy nhiên|không|thất bại|lỗi)")
_VI_PROGRESS_RE = _rx(
    r"(?:đang|bắt đầu|sẽ|tiến hành)(?: được)?(?: \S+){0,2} " + _VI_MADE + r"\b|"
    + _VI_MADE + r" xong\b[^.!?\n]{0,20}(?:sẽ )?gửi|(?:khi|sau khi)(?: \S+){0,3} xong\b[^.!?\n]{0,40}(?:gửi|giao|trả)|"
    + _VI_MEDIA + r" (?:đang|sẽ)(?: được)? (?:" + _VI_MADE[3:-1] + r"|xử lý)\b")
_VI_DONE_RE = _rx(
    r"đã " + _VI_MADE + r" xong|" + _VI_MEDIA + r"\b[^.!?\n]{0,40}(?:đã xong|đã hoàn thành|đã sẵn sàng|đã được tạo|xong rồi|hoàn tất)|"
    r"(?:đã hoàn thành|đã hoàn tất|đã tạo|đây là|gửi bạn)[^.!?\n]{0,24}\b" + _VI_MEDIA + r"\b")
_VI_REFUSAL_RE = _rx(
    r"^(?:rất tiếc|xin lỗi|mình|tôi|hiện)?[^.!?\n]{0,60}(?:không thể|không) (?:" + _VI_MADE[3:-1] + r")\b[^.!?\n]{0,60}" + _VI_MEDIA)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", strip_widgets(text))).strip()


def quota_exhausted(text: str) -> bool:
    clean = _norm(text)
    if error_code(clean).startswith("QUOTA"):
        return True
    if clean.endswith("?") or _VI_QUOTA_OK_RE.search(clean):
        return False
    return bool(_VI_QUOTA_RE.search(clean) and _VI_ACCOUNT_RE.search(clean))


def quota_weekly(text: str) -> bool:
    code = error_code(text)
    if code:
        return code == "QUOTA_7D"
    return quota_exhausted(text) and bool(_VI_WEEK_RE.search(_norm(text)))


def region_blocked(text: str) -> bool:
    return error_code(text) == "REGION" or bool(_VI_REGION_RE.search(_norm(text)))


def policy_rejected(text: str) -> bool:
    return error_code(text) == "POLICY" or bool(_VI_POLICY_RE.search(_norm(text)))


def service_busy(text: str) -> bool:
    code = error_code(text)
    if code:
        return code == "BUSY"
    clean = _norm(text)
    return (bool(_VI_BUSY_RE.search(clean)) and not quota_exhausted(clean)
            and not region_blocked(clean) and not policy_rejected(clean))


def media_in_progress(text: str) -> bool:
    """A Vietnamese note that work is under way or finished; never proof of delivery."""
    clean = _norm(text)
    if error_code(clean) or quota_exhausted(clean) or region_blocked(clean) or service_busy(clean):
        return False
    return not _VI_NEGATED_RE.search(clean) and bool(_VI_PROGRESS_RE.search(clean) or _VI_DONE_RE.search(clean))


def media_claimed_done(text: str) -> bool:
    return media_in_progress(text) and not _VI_PROGRESS_RE.search(_norm(text))


def refusal(text: str) -> bool:
    """An explicit statement that this image/video cannot be made (region, policy, plain no)."""
    return (error_code(text) in ("REGION", "POLICY") or region_blocked(text)
            or bool(_VI_REFUSAL_RE.search(_norm(text))))

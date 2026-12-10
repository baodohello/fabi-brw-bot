"""Lấy mã OTP 6 chữ số từ Gmail qua IMAP (chỉ đọc, không đánh dấu thư là đã đọc).

Biến môi trường (có thể đặt trong .env):
    GMAIL_USER           địa chỉ Gmail nhận OTP
    GMAIL_APP_PASSWORD   App Password của Gmail (cần bật 2FA + IMAP)
    OTP_SENDER           (tuỳ chọn) chuỗi có trong địa chỉ/tên người gửi, mặc định "ipos"

Dùng:
    from modules.gmail_otp import require_credentials, wait_for_gmail_otp
    code = wait_for_gmail_otp(sent_after=datetime.now(timezone.utc))
"""
from __future__ import annotations

import email
import html
import imaplib
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from email.utils import parsedate_to_datetime

from dotenv import load_dotenv

load_dotenv()  # đọc .env nếu có


# ----------------------------------------------------------------------------
# Cấu hình
# ----------------------------------------------------------------------------
GMAIL_USER = os.getenv("GMAIL_USER", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "")
IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
IMAP_MAILBOX = "INBOX"  # nếu OTP rơi vào Spam, đổi sang "[Gmail]/Spam"

OTP_SENDER = os.getenv("OTP_SENDER", "ipos")
OTP_TIMEOUT_SEC = 300
OTP_POLL_SEC = 5
MAX_MESSAGES = 15  # chỉ xét tối đa N thư mới nhất mỗi lần quét
# Lùi nhẹ để tránh lệch đồng hồ giữa máy local và mail server
CLOCK_SKEW = timedelta(seconds=15)

# 6 chữ số đứng riêng, không dính vào chữ/số khác, không phải mã màu (#333333)
OTP_RE = re.compile(r"(?<![#\w.])(\d{6})(?!\w)")


# ----------------------------------------------------------------------------
# Tiện ích xử lý email
# ----------------------------------------------------------------------------
def require_credentials() -> None:
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        raise RuntimeError(
            "Thiếu GMAIL_USER hoặc GMAIL_APP_PASSWORD. "
            "Hãy đặt hai biến này trong môi trường hoặc file .env trước khi chạy."
        )


def _decode_str(value: object | None) -> str:
    if not value:
        return ""
    decoded: list[str] = []
    for text, enc in decode_header(str(value)):
        if isinstance(text, bytes):
            try:
                decoded.append(text.decode(enc or "utf-8", errors="ignore"))
            except LookupError:  # charset lạ
                decoded.append(text.decode("utf-8", errors="ignore"))
        else:
            decoded.append(text)
    return "".join(decoded)


def _decode_part(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="ignore")
    except LookupError:
        return payload.decode("utf-8", errors="ignore")


def _extract_body(msg: Message) -> str:
    """Ưu tiên text/plain, nếu không có thì dùng text/html."""
    if not msg.is_multipart():  
        return _decode_part(msg)

    plain = ""
    html_body = ""
    for part in msg.walk():
        if "attachment" in str(part.get("Content-Disposition", "")).lower():
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain" and not plain:
            plain = _decode_part(part)
        elif ctype == "text/html" and not html_body:
            html_body = _decode_part(part)
    return plain or html_body


def _to_text(body: str) -> str:
    """Bỏ <style>/<script> (nơi hay chứa mã màu 6 chữ số), bỏ thẻ HTML, giải mã entity."""
    text = re.sub(r"(?is)<(style|script)\b.*?</\1>", " ", body)
    text = re.sub(r"<[^>]+>", " ", text)
    return html.unescape(text)


def _extract_otp(body: str) -> str | None:
    match = OTP_RE.search(_to_text(body))
    return match.group(1) if match else None


# ----------------------------------------------------------------------------
# Lấy OTP từ Gmail qua IMAP
# ----------------------------------------------------------------------------
def _safe_logout(mail: imaplib.IMAP4 | None) -> None:
    if mail is None:
        return
    try:
        mail.logout()
    except Exception:
        pass


def _connect() -> imaplib.IMAP4_SSL:
    mail = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    try:
        mail.login(GMAIL_USER, GMAIL_APP_PASSWORD)
    except imaplib.IMAP4.error as exc:
        _safe_logout(mail)
        # Sai mật khẩu/App Password: dừng ngay, không retry để tránh bị Google khoá
        raise RuntimeError(
            "Đăng nhập Gmail thất bại. Kiểm tra GMAIL_USER, App Password "
            "và đã bật IMAP trong cài đặt Gmail chưa."
        ) from exc
    return mail


def _scan_mailbox(
    mail: imaplib.IMAP4_SSL,
    sender_filter: str,
    threshold: datetime,
    checked: set[bytes],
    exclude: set[str],
) -> str | None:
    """Quét các thư mới, trả về OTP nếu tìm thấy. Không đánh dấu thư là đã đọc."""
    status, _ = mail.select(IMAP_MAILBOX, readonly=True)
    if status != "OK":
        return None

    # Thu hẹp phía server bằng cú pháp tìm kiếm của Gmail
    query = "newer_than:1d"
    if sender_filter:
        query = f"from:{sender_filter} {query}"
    status, data = mail.uid("SEARCH", "X-GM-RAW", f'"{query}"')
    if status != "OK" or not data:
        return None
    raw_uids = data[0]
    if not isinstance(raw_uids, bytes):
        return None

    # Duyệt từ thư mới nhất về cũ hơn
    for uid in reversed(raw_uids.split()[-MAX_MESSAGES:]):
        if uid in checked:
            continue

        # BODY.PEEK[] không làm thư bị đánh dấu \Seen
        status, msg_data = mail.uid("FETCH", uid.decode(), "(BODY.PEEK[])")
        if status != "OK" or not msg_data:
            continue
        item = msg_data[0]
        if not isinstance(item, tuple) or not isinstance(item[1], bytes):
            continue

        checked.add(uid)
        msg = email.message_from_bytes(item[1])

        # 1. Kiểm tra thời gian gửi
        date_header = msg.get("Date")
        if not date_header:
            continue
        try:
            msg_dt = parsedate_to_datetime(str(date_header))
        except (TypeError, ValueError):
            continue
        if msg_dt.tzinfo is None:
            msg_dt = msg_dt.replace(tzinfo=timezone.utc)
        if msg_dt < threshold:
            continue

        # 2. Bắt buộc đúng người gửi (tránh nhặt nhầm OTP của dịch vụ khác)
        from_str = _decode_str(msg.get("From")).lower()
        if sender_filter and sender_filter.lower() not in from_str:
            continue

        # 3. Trích xuất mã 6 chữ số
        code = _extract_otp(_extract_body(msg))
        if code and code not in exclude:  # bỏ qua mã đã dùng cho cửa hàng trước
            return code

    return None


def wait_for_gmail_otp(
    sent_after: datetime,
    sender_filter: str = OTP_SENDER,
    timeout_sec: int = OTP_TIMEOUT_SEC,
    poll_sec: int = OTP_POLL_SEC,
    exclude: set[str] | None = None,
) -> str:
    """
    Polling Gmail qua IMAP tối đa `timeout_sec` giây để lấy mã OTP 6 số
    đến sau mốc `sent_after`. Dùng một kết nối duy nhất, tự kết nối lại khi lỗi mạng.
    """
    require_credentials()
    if sent_after.tzinfo is None:
        sent_after = sent_after.replace(tzinfo=timezone.utc)

    threshold = sent_after - CLOCK_SKEW
    deadline = time.monotonic() + timeout_sec
    checked: set[bytes] = set()
    skip = exclude or set()
    mail: imaplib.IMAP4_SSL | None = None

    print(f"[OTP] Đang chờ email OTP (tối đa {timeout_sec}s)...")
    try:
        while time.monotonic() < deadline:
            try:
                if mail is None:
                    mail = _connect()
                code = _scan_mailbox(mail, sender_filter, threshold, checked, skip)
                if code:
                    return code
            except (imaplib.IMAP4.error, OSError) as exc:
                # Lỗi mạng/IMAP tạm thời -> đóng kết nối và thử lại ở vòng sau.
                # (Lỗi đăng nhập đã được _connect đổi thành RuntimeError nên không bị nuốt.)
                print(f"[OTP] Lỗi tạm thời khi kiểm tra mail: {exc}")
                _safe_logout(mail)
                mail = None
            time.sleep(poll_sec)
    finally:
        _safe_logout(mail)

    raise TimeoutError(
        f"Không nhận được email OTP trong {timeout_sec}s. "
        f"Kiểm tra OTP_SENDER (hiện là '{sender_filter}') có khớp địa chỉ người gửi thật, "
        "và thư không nằm trong Spam."
    )

"""
Tự động lấy OTP từ Gmail (IMAP) và điền vào FABI (iPOS) bằng Playwright.

Script kết nối vào Chrome đang mở sẵn qua CDP, nên cần chạy Chrome với
    --remote-debugging-port=9222
và đã đăng nhập FABI.

Biến môi trường (có thể đặt trong .env):
    GMAIL_USER / GMAIL_APP_PASSWORD / OTP_SENDER   xem modules/gmail_otp.py (phần đọc OTP từ Gmail)
    CDP_URL              (tuỳ chọn) mặc định http://127.0.0.1:9222
    BANK_ACC_NUM_OANH  / BANK_ACC_NAME_OANH    tài khoản nhận tiền OANH (số + tên)
    BANK_ACC_NUM_NUTRI / BANK_ACC_NAME_NUTRI   tài khoản nhận tiền NUTRI (số + tên)
    BANK_ACCOUNT_NUMBER / BANK_ACCOUNT_NAME   (tuỳ chọn) tài khoản mặc định khi chạy KHÔNG có --account

Chạy:
    python fabi_otp_automation.py             # chạy xong thì chờ Enter rồi ngắt kết nối
    python fabi_otp_automation.py --no-wait   # chạy xong tự ngắt kết nối
    python fabi_otp_automation.py --fill-only # chỉ điền số/tên tài khoản, KHÔNG bấm Lưu, KHÔNG gửi OTP
    python fabi_otp_automation.py --only HK   # chỉ chạy cửa hàng tên HK (để chạy lại cửa hàng bị lỗi)
    python fabi_otp_automation.py --account OANH   # chạy ngay một lượt, áp tài khoản OANH cho mọi cửa hàng

Lịch chạy hằng ngày KHÔNG nằm ở đây: đặt trong BANK_JOBS của tasks/run_all.py, file đó gọi main(account).

Chạy thử riêng phần Gmail (không đụng tới FABI):
    python fabi_otp_automation.py --test-otp
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import (
    Browser,
    Locator,
    Page,
    Route,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from modules.discord_logger import DiscordLogger
from modules.gmail_otp import require_credentials, wait_for_gmail_otp

load_dotenv()  # đọc .env nếu có
logger = DiscordLogger( )


# ----------------------------------------------------------------------------
# Cấu hình
# ----------------------------------------------------------------------------
CDP_URL = os.getenv("CDP_URL", "http://127.0.0.1:9222")
FABI_HOST = "fabi.ipos.vn"


@dataclass(frozen=True)
class Store:
    name: str
    url: str  # URL trang chi tiết cửa hàng
    # Để trống = dùng chung BANK_ACCOUNT_NUMBER / BANK_ACCOUNT_NAME
    account_number: str = ""
    account_name: str = ""


# Các cửa hàng cần đổi tài khoản nhận tiền, chạy lần lượt theo thứ tự.
STORES = [
    Store(
        name="HK",
        url="https://fabi.ipos.vn/setting/store/detail/1fbeca99-192e-4766-937a-c35e8f28737a",
    ),
    Store(
        name="TK",
        url="https://fabi.ipos.vn/setting/store/detail/2f202b34-e339-4b89-85de-364b8cc61a18",
    ),
]

# Chỉ dùng cho Cách A. Khớp cả trường hợp URL có query string hoặc có ID phía sau.
# Hãy kiểm tra URL thật của request PUT trong DevTools > Network.
STORE_API_PATTERN = re.compile(r"/api/mdata/v1/store(?:[/?#].*)?$")

# Selector theo HTML thật của hộp thoại (PrimeVue Dialog + InputOtp)
OTP_DIALOG_TITLE = "Xác nhận đổi tài khoản nhận tiền"
SEND_OTP_BUTTON = "Gửi mã"  # aria-label của nút trong hộp thoại
OTP_BOX_SELECTOR = "input.p-inputotp-input"  # 6 ô, mỗi ô 1 chữ số
CONFIRM_BUTTON = "Xác nhận và lưu"
ALREADY_HAVE_CODE_BUTTON = "Đã có mã? Nhập mã"
# Hiện ra khi bấm 'Gửi mã' quá sớm: "Vui lòng chờ 60 giây trước khi gửi lại mã."
COOLDOWN_RE = re.compile(r"Vui lòng chờ\s*\d+\s*giây")
OTP_VALIDITY = timedelta(minutes=5)  # hộp thoại ghi: mã có hiệu lực 5 phút
OTP_RESEND_COOLDOWN_SEC = 62  # hệ thống bắt chờ 60 giây giữa hai lần gửi mã (+2s dự phòng)
UI_TIMEOUT_MS = 15_000 

# Thông tin tài khoản nhận tiền MỚI: đặt trong .env, không ghi cứng trong script
BANK_ACCOUNT_NUMBER = os.getenv("BANK_ACCOUNT_NUMBER", "")
BANK_ACCOUNT_NAME = os.getenv("BANK_ACCOUNT_NAME", "")

# Các tài khoản nhận tiền để luân phiên theo lịch, mỗi tài khoản có một "khoá" (OANH, NUTRI).
# Số + tên lấy từ .env: BANK_ACC_NUM_<KHOÁ> và BANK_ACC_NAME_<KHOÁ>
BANK_ACCOUNTS: dict[str, tuple[str, str]] = {
    "OANH": (os.getenv("BANK_ACC_NUM_OANH", ""), os.getenv("BANK_ACC_NAME_OANH", "")),
    "NUTRI": (os.getenv("BANK_ACC_NUM_NUTRI", ""), os.getenv("BANK_ACC_NAME_NUTRI", "")),
}

RUN_LOG = Path(__file__).resolve().parent / "fabi_runs.log"  # nhật ký các lần chạy

# Mục "Cấu hình VietQr" trên trang cửa hàng (theo HTML thật)
VIETQR_SECTION = "#sd-vietqr"
ACCOUNT_NUMBER_PLACEHOLDER = "Nhập số tài khoản"
ACCOUNT_NAME_PLACEHOLDER = "Nhập tên tài khoản"
# Nút lưu của trang, mở hộp thoại xác nhận OTP (đoán, chưa kiểm tra với HTML thật)
SAVE_BUTTON = "Lưu"
# Nút "Đồng ý" trên khung thông báo VietQr — phải bấm nút này trước, nếu không các ô
# số tài khoản / tên tài khoản vẫn ở trạng thái disabled, không điền được.
VIETQR_AGREE_BUTTON = "Đồng ý"


# ----------------------------------------------------------------------------
# Playwright
# ----------------------------------------------------------------------------
# Trạng thái trong một lần chạy: các cửa hàng dùng chung một hộp thư và một giới hạn gửi mã
_last_otp_sent_at: float | None = None
_used_otps: dict[str, float] = {}  # mã đã gửi lên hệ thống -> thời điểm dùng (monotonic)
USED_OTP_MEMORY_SEC = 15 * 60  # chỉ cần nhớ lâu hơn thời hạn hiệu lực mã (5 phút)


def _recent_used_otps() -> set[str]:
    """Các mã đã dùng gần đây, để không đọc lại đúng email cũ. Mã cũ hơn 15 phút bị quên,
    vì bộ lập lịch chạy nhiều ngày trong một tiến trình."""
    now = time.monotonic()
    for code in [c for c, ts in _used_otps.items() if now - ts > USED_OTP_MEMORY_SEC]:
        del _used_otps[code]
    return set(_used_otps)


def _wait_out_resend_cooldown() -> None:
    """Nếu vừa gửi mã cho cửa hàng trước, chờ hết thời gian chờ gửi lại rồi mới bấm Gửi mã."""
    if _last_otp_sent_at is None:
        return
    remaining = OTP_RESEND_COOLDOWN_SEC - (time.monotonic() - _last_otp_sent_at)
    if remaining > 0:
        print(f"[OTP] Chờ {remaining:.0f}s cho hết thời gian chờ gửi lại mã...")
        time.sleep(remaining)


def _otp_dialog(page: Page) -> Locator:
    return page.get_by_role("dialog").filter(has_text=OTP_DIALOG_TITLE)


def _read_otp_boxes(boxes: Locator) -> str:
    return "".join(boxes.nth(i).input_value() for i in range(boxes.count()))


def _fill_otp_boxes(page: Page, boxes: Locator, otp: str) -> None:
    """Điền mã vào các ô OTP riêng lẻ (mỗi ô 1 chữ số) rồi kiểm tra lại."""
    count = boxes.count()
    if count != len(otp):
        raise RuntimeError(
            f"Hộp thoại có {count} ô OTP nhưng mã nhận được dài {len(otp)} chữ số."
        )

    # Cách 1: gõ phím như người dùng thật, ô OTP tự nhảy sang ô kế tiếp
    boxes.first.click()
    page.keyboard.type(otp, delay=60)
    if _read_otp_boxes(boxes) == otp:
        return

    # Cách 2 (dự phòng): điền từng ô
    for i, digit in enumerate(otp):
        boxes.nth(i).fill(digit)
    if _read_otp_boxes(boxes) != otp:
        raise RuntimeError("Điền mã vào các ô OTP không thành công, hãy kiểm tra giao diện.")


def request_otp(page: Page) -> str:
    """
    Lấy mã OTP cho hộp thoại xác nhận. Xử lý 3 tình huống:
      1. Hộp thoại ở bước gửi mã: bấm 'Gửi mã', chờ email MỚI. Nếu vừa gửi mã cho cửa hàng
         trước thì chờ hết thời gian chờ gửi lại trước khi bấm.
      2. Bấm 'Gửi mã' quá sớm (hệ thống báo phải chờ 60 giây): mã đã được gửi trước đó,
         bấm 'Đã có mã? Nhập mã' rồi lấy email đã gửi trong thời hạn hiệu lực.
      3. Hộp thoại đã ở sẵn bước nhập mã: lấy email đã gửi trong thời hạn hiệu lực.
    Mã đã dùng cho cửa hàng trước (_used_otps) không bao giờ được dùng lại.
    """
    global _last_otp_sent_at
    dialog = _otp_dialog(page)
    try:
        dialog.wait_for(state="visible", timeout=UI_TIMEOUT_MS)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            f"Hộp thoại '{OTP_DIALOG_TITLE}' chưa mở. Hãy thêm bước mở nó "
            "(sửa tài khoản nhận tiền, bấm Lưu) trong edit_store_info()."
        ) from exc

    boxes = dialog.locator(OTP_BOX_SELECTOR).first
    # Mốc dùng khi mã đã được gửi từ trước: tìm các email trong thời hạn hiệu lực
    lookback = datetime.now(timezone.utc) - OTP_VALIDITY

    if boxes.is_visible():
        print("[OTP] Hộp thoại đã ở bước nhập mã, dùng mã đã gửi trước đó.")
        since = lookback
    else:
        _wait_out_resend_cooldown()
        sent_at = datetime.now(timezone.utc)  # đặt ngay TRƯỚC khi bấm gửi
        clicked_at = time.monotonic()
        try:
            dialog.get_by_role("button", name=SEND_OTP_BUTTON, exact=True).click(
                timeout=UI_TIMEOUT_MS
            )
            # Chờ một trong hai: các ô OTP (mã mới đã gửi) hoặc thông báo phải chờ gửi lại
            boxes.or_(dialog.get_by_text(COOLDOWN_RE).first).first.wait_for(
                state="visible", timeout=UI_TIMEOUT_MS
            )
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(
                f"Bấm '{SEND_OTP_BUTTON}' nhưng không thấy ô nhập OTP lẫn thông báo "
                "chờ gửi lại (có thể không bấm được nút, hoặc gửi mã thất bại)."
            ) from exc
        _last_otp_sent_at = clicked_at  # ước lượng thận trọng cho lần gửi kế tiếp

        if boxes.is_visible():
            since = sent_at
        else:
            print("[OTP] Mã vừa được gửi trước đó (đang chờ gửi lại), dùng mã cũ.")
            try:
                dialog.get_by_role(
                    "button", name=ALREADY_HAVE_CODE_BUTTON, exact=True
                ).click(timeout=UI_TIMEOUT_MS)
                boxes.wait_for(state="visible", timeout=UI_TIMEOUT_MS)
            except PlaywrightTimeoutError as exc:
                raise RuntimeError(
                    f"Không bấm được nút '{ALREADY_HAVE_CODE_BUTTON}' hoặc các ô OTP "
                    "không hiện ra. Kiểm tra lại ALREADY_HAVE_CODE_BUTTON."
                ) from exc
            since = lookback

    otp = wait_for_gmail_otp(sent_after=since, exclude=_recent_used_otps())
    print(f"[OTP] Đã lấy được mã {otp[:2]}**** ({len(otp)} chữ số)")
    return otp


def request_and_fill_otp(page: Page) -> str:
    """Lấy OTP từ Gmail (gửi mới hoặc dùng mã đã gửi), điền vào 6 ô rồi bấm 'Xác nhận và lưu'."""
    otp = request_otp(page)
    dialog = _otp_dialog(page)
    _fill_otp_boxes(page, dialog.locator(OTP_BOX_SELECTOR), otp)
    dialog.get_by_role("button", name=CONFIRM_BUTTON, exact=True).click(
        timeout=UI_TIMEOUT_MS
    )
    _used_otps[otp] = time.monotonic()  # đã gửi lên hệ thống: không dùng lại
    try:
        dialog.wait_for(state="hidden", timeout=UI_TIMEOUT_MS)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            f"Hộp thoại vẫn chưa đóng sau khi bấm '{CONFIRM_BUTTON}'. "
            "Xem màn hình: mã có thể sai/hết hạn, hoặc đã lưu nhưng hộp thoại ở lại."
        ) from exc
    return otp


def attach_otp_to_store_put(page: Page, otp: str) -> None:
    """
    Cách A: tự gắn `bank_otp` vào request PUT /api/mdata/v1/store nếu UI chưa điền.
    OTP phải được lấy TRƯỚC (bằng request_otp), handler không chờ email để
    không chặn request hay làm treo luồng sự kiện của Playwright.
    Gọi hàm này ngay trước bước bấm Lưu.
    """

    def handler(route: Route) -> None:
        try:
            request = route.request
            if request.method != "PUT":
                route.continue_()
                return

            try:
                payload = json.loads(request.post_data or "{}")
            except json.JSONDecodeError:
                route.continue_()
                return

            # Request không phải object JSON, hoặc UI đã tự điền bank_otp -> cho đi qua
            if not isinstance(payload, dict) or payload.get("bank_otp"):
                route.continue_()
                return

            payload["bank_otp"] = otp
            # Bỏ content-length cũ vì body đã đổi
            headers = {
                k: v for k, v in request.headers.items() if k.lower() != "content-length"
            }
            headers["content-type"] = "application/json"
            route.continue_(
                post_data=json.dumps(payload, ensure_ascii=False),
                headers=headers,
            )
        except Exception as exc:
            # Luôn kết thúc route, nếu không request sẽ treo
            print(f"[ROUTE] Lỗi khi xử lý request, huỷ request: {exc}")
            route.abort()

    page.route(STORE_API_PATTERN, handler)


def _pick_fabi_page(browser: Browser) -> Page:
    """Chọn tab đang mở FABI; nếu không có thì lấy tab đầu tiên."""
    pages = [pg for ctx in browser.contexts for pg in ctx.pages]
    if not pages:
        raise RuntimeError("Không tìm thấy tab nào đang mở trong Chrome CDP.")
    for pg in pages:
        if FABI_HOST in pg.url:
            return pg
    return pages[0]


Job = tuple[Store, str, str]  # (cửa hàng, số tài khoản, tên tài khoản)


def _account_for(key: str) -> tuple[str, str]:
    """Số + tên tài khoản ứng với khoá (1, 2) lấy từ .env; báo lỗi rõ ràng nếu thiếu."""
    if key not in BANK_ACCOUNTS:
        raise RuntimeError(f"Không có tài khoản '{key}'. Khoá hợp lệ: {', '.join(BANK_ACCOUNTS)}.")
    number = BANK_ACCOUNTS[key][0].strip()
    name = BANK_ACCOUNTS[key][1].strip()
    if not number or not name:
        raise RuntimeError(f"Thiếu BANK_ACC_NUM_{key} hoặc BANK_ACC_NAME_{key} trong .env.")
    return number, name


def _resolve_jobs(only: str | None = None, account: str | None = None) -> list[Job]:
    """Kiểm tra cấu hình TRƯỚC khi mở trình duyệt; trả về danh sách việc cần làm.

    Khi có `account` (khoá trong BANK_ACCOUNTS), tài khoản đó được áp cho MỌI cửa hàng và bỏ qua
    tài khoản riêng khai trong STORES.
    """
    stores = list(STORES)
    if only:
        stores = [s for s in STORES if s.name.lower() == only.strip().lower()]
        if not stores:
            names = ", ".join(s.name for s in STORES)
            raise RuntimeError(f"Không có cửa hàng '{only}'. Các cửa hàng hiện có: {names}.")

    chosen = _account_for(account) if account is not None else None

    jobs: list[Job] = []
    for store in stores:
        if not store.url.strip():
            raise RuntimeError(
                f"Cửa hàng '{store.name}' chưa có URL. Điền vào STORES ở đầu file "
                "(hoặc dùng --only để chỉ chạy cửa hàng khác)."
            )
        if chosen is not None:
            number, name = chosen
        else:
            number = (store.account_number or BANK_ACCOUNT_NUMBER).strip()
            name = (store.account_name or BANK_ACCOUNT_NAME).strip()
        if not number or not name:
            keys = "|".join(BANK_ACCOUNTS)
            raise RuntimeError(
                "Chưa chọn tài khoản nhận tiền. Hãy chạy với:\n"
                f"    --account {keys}   chạy ngay một lượt với tài khoản đó\n"
                "(số/tên tài khoản lấy từ .env: BANK_ACC_NUM_<KHOÁ> và BANK_ACC_NAME_<KHOÁ>)"
            )
        jobs.append((store, number, name))
    return jobs


def accept_vietqr_notice(page: Page) -> None:
    """Bấm 'Đồng ý' ở khung thông báo VietQr nếu khung đó đang hiện (ô số/tên tài khoản
    bị khoá cho tới khi bấm nút này). An toàn gọi nhiều lần: nếu không thấy nút — đã
    đồng ý từ trước, hoặc giao diện không có khung này — bỏ qua êm, không báo lỗi."""
    section = page.locator(VIETQR_SECTION)
    agree_button = section.get_by_role("button", name=VIETQR_AGREE_BUTTON, exact=True)
    if agree_button.is_visible():
        agree_button.click(timeout=UI_TIMEOUT_MS)
        print("[FORM] Đã bấm 'Đồng ý' ở thông báo VietQr.")


def _normalize(value: str) -> str:
    """Bỏ khoảng trắng thừa và không phân biệt hoa/thường khi so sánh."""
    return " ".join(value.split()).upper()


def _read_current_account(section: Locator) -> tuple[str, str]:
    """Đọc số tài khoản và tên tài khoản đang lưu (ô vẫn đọc được khi đang disabled).
    Chờ tối đa vài giây vì dữ liệu cửa hàng có thể tải sau khi khung đã hiện."""
    number_box = section.get_by_placeholder(ACCOUNT_NUMBER_PLACEHOLDER, exact=True)
    name_box = section.get_by_placeholder(ACCOUNT_NAME_PLACEHOLDER, exact=True)
    number_box.wait_for(state="attached", timeout=UI_TIMEOUT_MS)
    for _ in range(10):
        current_number = number_box.input_value()
        if current_number.strip():
            break
        section.page.wait_for_timeout(500)
    return current_number, name_box.input_value()


def fill_bank_account(page: Page, number: str, name: str) -> bool:
    """Điền số tài khoản và tên tài khoản trong mục Cấu hình VietQr, rồi kiểm tra lại.

    Trả về False (không điền gì) nếu tài khoản đang lưu đã đúng, True nếu đã điền mới."""
    section = page.locator(VIETQR_SECTION)
    try:
        section.wait_for(state="visible", timeout=UI_TIMEOUT_MS)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            f"Không thấy mục VietQr ({VIETQR_SECTION}) trên trang. "
            "Kiểm tra lại URL của cửa hàng trong STORES hoặc tab đang được điều khiển."
        ) from exc

    current_number, current_name = _read_current_account(section)
    if _normalize(current_number) == _normalize(number) and _normalize(current_name) == _normalize(name):
        print(f"[FORM] Tài khoản đang lưu đã đúng (...{number[-4:]}, {current_name}), không cần đổi.")
        return False

    accept_vietqr_notice(page)  # mở khoá các ô trước khi điền

    for placeholder, value in (
        (ACCOUNT_NUMBER_PLACEHOLDER, number),
        (ACCOUNT_NAME_PLACEHOLDER, name),
    ):
        box = section.get_by_placeholder(placeholder, exact=True)
        try:
            box.fill(value, timeout=UI_TIMEOUT_MS)
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(f"Không điền được ô '{placeholder}'.") from exc
        box.blur()  # kích hoạt các kiểm tra khi rời ô nhập
        if box.input_value() != value:
            raise RuntimeError(f"Ô '{placeholder}' không giữ giá trị vừa điền.")
    print("[FORM] Đã điền số tài khoản và tên tài khoản.")
    return True


def open_confirm_dialog(page: Page) -> None:
    """Bấm nút lưu của trang để mở hộp thoại xác nhận đổi tài khoản nhận tiền."""
    try:
        page.get_by_role("button", name=SAVE_BUTTON, exact=True).click(
            timeout=UI_TIMEOUT_MS
        )
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            f"Không bấm được nút '{SAVE_BUTTON}'. Kiểm tra lại SAVE_BUTTON "
            "(chữ trên nút lưu của trang)."
        ) from exc


def edit_store_info(
    page: Page, store: Store, number: str, name: str, fill_only: bool = False
) -> None:
    """Mở trang cửa hàng, đổi tài khoản nhận tiền, rồi xác thực bằng OTP từ Gmail."""
    page.goto(store.url)

    if not fill_bank_account(page, number, name):
        _log(f"[BỎ QUA] {store.name}: tài khoản ...{number[-4:]} đã đúng, không đổi.")
        return
    if fill_only:
        print("[FORM] --fill-only: đã điền xong, dừng trước khi bấm Lưu.")
        return

    open_confirm_dialog(page)
    request_and_fill_otp(page)
    print(f"[OK] Hộp thoại xác nhận đã đóng, cửa hàng {store.name} xong.")


def process_jobs(
    page: Page, jobs: list[Job], fill_only: bool = False
) -> list[tuple[str, str | None]]:
    """Chạy lần lượt từng cửa hàng. Một cửa hàng lỗi không làm dừng các cửa hàng sau."""
    results: list[tuple[str, str | None]] = []
    for i, (store, number, name) in enumerate(jobs, start=1):
        print(f"\n=== [{i}/{len(jobs)}] Cửa hàng {store.name} (tài khoản ...{number[-4:]}) ===")
        try:
            edit_store_info(page, store, number, name, fill_only=fill_only)
            results.append((store.name, None))
            page.wait_for_timeout(5000)  # nghỉ 5 giây trước khi chuyển sang cửa hàng kế tiếp
        except Exception as exc:
            print(f"[LỖI] {store.name}: {exc}")
            results.append((store.name, str(exc)))
    return results


def _log(message: str) -> None:
    """In ra màn hình và ghi thêm vào RUN_LOG (có mốc thời gian) để xem lại các lần chạy tự động."""
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}"
    print(line)
    try:
        with RUN_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass  # không ghi được nhật ký thì vẫn tiếp tục chạy


def _first_line(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[0] if lines else ""


def _print_summary(results: list[tuple[str, str | None]]) -> None:
    _log("Kết quả:")
    for store_name, error in results:
        status = "OK " if error is None else "LỖI"
        _log(f"  {status}  {store_name}" + (f": {_first_line(error)}" if error else ""))


def run(
    wait_at_end: bool = True,
    fill_only: bool = False,
    only: str | None = None,
    account: str | None = None,
) -> int:
    """Trả về 0 nếu mọi cửa hàng thành công, 1 nếu có cửa hàng lỗi."""
    jobs = _resolve_jobs(only, account)  # kiểm tra cấu hình trước khi mở trình duyệt
    if not fill_only:
        require_credentials()  # --fill-only không cần Gmail

    label = f"tài khoản {account}" if account else "tài khoản mặc định"
    _log(f"Bắt đầu: {label}, {len(jobs)} cửa hàng" + (" (--fill-only)" if fill_only else ""))

    results: list[tuple[str, str | None]] = []
    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(CDP_URL)
        except Exception as exc:
            raise RuntimeError(
                f"Không kết nối được Chrome tại {CDP_URL} ({type(exc).__name__}). "
                "Hãy mở Chrome với --remote-debugging-port=9222 và đăng nhập FABI."
            ) from exc
        try:
            page = _pick_fabi_page(browser)
            results = process_jobs(page, jobs, fill_only=fill_only)
            _print_summary(results)
            if wait_at_end:
                input("Nhấn Enter trong terminal này để ngắt kết nối khỏi Chrome...")
        finally:
            try:
                browser.close()  # với CDP: chỉ ngắt kết nối, Chrome vẫn chạy
            except Exception:
                pass
    return 0 if all(error is None for _, error in results) else 1


def main(account: str) -> None:
    """Một lượt đổi tài khoản cho MỌI cửa hàng, dùng khi gọi từ tasks/run_all.py.

    Mọi lỗi chỉ được ghi nhật ký, KHÔNG ném ra ngoài, để vòng lặp lịch của run_all không bị dừng.
    """
    try:
        code = run(wait_at_end=False, account=account)
        _log(f"Xong lượt (tài khoản {account}): " + ("thành công" if code == 0 else "CÓ LỖI, xem các dòng trên"))
    except Exception as exc:
        msg = f"LỖI lượt (tài khoản {account}): {_first_line(str(exc)) or type(exc).__name__}"
        _log(msg)
        logger.log(f"❌ FABI BANK SWITCHER {msg}", "error")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Đổi tài khoản nhận tiền trên FABI kèm OTP từ Gmail.")
    ap.add_argument("--test-otp", action="store_true", help="chỉ thử đọc OTP từ Gmail")
    ap.add_argument("--no-wait", action="store_true", help="xong thì tự ngắt kết nối, không chờ Enter")
    ap.add_argument("--fill-only", action="store_true", help="chỉ điền số/tên tài khoản, không bấm Lưu")
    ap.add_argument("--only", metavar="TÊN", help="chỉ chạy cửa hàng có tên này (không phân biệt hoa thường)")
    ap.add_argument(
        "--account",
        choices=sorted(BANK_ACCOUNTS),
        help="chạy ngay một lượt với tài khoản này (BANK_ACC_NUM_<KHOÁ>/NAME_<KHOÁ> trong .env) cho mọi cửa hàng",
    )
    return ap.parse_args(argv)


if __name__ == "__main__":
    args = _parse_args(sys.argv[1:])
    try:
        if args.test_otp:
            require_credentials()
            print("Hãy yêu cầu gửi OTP ngay bây giờ (script sẽ chờ tối đa 120s)...")
            found = wait_for_gmail_otp(sent_after=datetime.now(timezone.utc), timeout_sec=120)
            print(f"Đọc được mã {found[:2]}**** ({len(found)} chữ số)")
        else:
            sys.exit(
                run(
                    wait_at_end=not args.no_wait,
                    fill_only=args.fill_only,
                    only=args.only,
                    account=args.account,
                )
            )
    except (RuntimeError, TimeoutError) as exc:
        # Lỗi cấu hình / kết nối đã có thông báo rõ ràng, không cần in traceback
        logger.log(f"[LỖI] {exc}", 'error')
        sys.exit(f"[LỖI] {exc}")
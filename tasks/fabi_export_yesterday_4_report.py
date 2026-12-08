"""Tác vụ tự động xuất 4 báo cáo trên iPOS FABI mỗi ngày.

Dùng chung Chrome/profile với bot đổi tài khoản ngân hàng (cổng CDP 9222), chạy trên tab chọn
bởi TAB_INDEX (mặc định: tab thứ ba). Đăng nhập FABI lấy từ profile của Chrome.
"""

import os
import time
import schedule
from datetime import datetime, timedelta
from playwright.sync_api import sync_playwright
from dotenv import load_dotenv
import pytz
from modules.discord_logger import DiscordLogger

load_dotenv()
logger = DiscordLogger()
VN_TZ = pytz.timezone("Asia/Ho_Chi_Minh")  # Múi giờ Việt Nam
FILE_DOWNLOAD_DIR = "./downloads"
FABI_BASE = "https://fabi.ipos.vn"

CDP_URL = os.getenv("REPORT_CDP_URL", "http://127.0.0.1:9222")
TAB_INDEX = 2  # tab sẽ dùng: 0 = tab đầu tiên, 1 = tab thứ hai, 2 = tab thứ ba


def get_target_date() -> datetime:
    return datetime.now(VN_TZ) - timedelta(days=1)


def get_date_formats(date=None) -> dict[str, str]:
    # Không đặt get_target_date() làm giá trị mặc định của tham số: nó chỉ được tính MỘT lần lúc
    # import, nên tiến trình chạy 24/7 sẽ xuất sai ngày (luôn là ngày hôm qua của lúc khởi động).
    if date is None:
        date = get_target_date()
    single_date = date.strftime("%d/%m/%Y")          # e.g., "26/11/2026"
    range_date = f"{single_date} - {single_date}"         # e.g., "26/11/2026 - 26/11/2026"
    prefix = date.strftime("%Y%m%d")                 # e.g., "20261126"

    return {
        "single": single_date,
        "range": range_date,
        "prefix": prefix,
    }


def get_target_tab(context):
    while len(context.pages) <= TAB_INDEX:
        context.new_page()
    # In danh sách tab để kiểm tra: thứ tự này có thể khác thứ tự nhìn thấy trên màn hình
    print(f"Tabs (đang dùng {TAB_INDEX}):", [(i, pg.url) for i, pg in enumerate(context.pages)])
    return context.pages[TAB_INDEX]


def update_target_date(page, date_value = None):
    """Cập nhật giá trị ngày trên input date picker."""
    if date_value is None:
        date_value = get_date_formats()["range"]  # Mặc định là ngày hôm qua

    date_input = page.locator(
        'input[placeholder*="Chọn thời gian" i], input[placeholder*="chon thoi gian" i]'
    ).first
    date_input.wait_for(state="visible", timeout=15000)

    # Set value via native setter and dispatch input/change events
    date_input.evaluate(
        """(el, val) => {
            el.removeAttribute("readonly");
            el.focus();
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
            setter.call(el, val);
            el.dispatchEvent(new Event("input", { bubbles: true }));
            el.dispatchEvent(new Event("change", { bubbles: true }));
        }""",
        date_value,
    )

def update_target_store(page, store_name):
    store_picker = page.locator('div[role="button"][aria-label="Chọn cửa hàng"]').first
    store_picker.wait_for(state="visible", timeout=10000)
    store_picker.click()
    page.wait_for_timeout(1000)  # Chờ menu dropdown hiển thị
    target_store_option = page.locator(f'div:has-text("{store_name}")').last
    target_store_option.wait_for(state="visible", timeout=10000)
    target_store_option.click()



def perform_download(page,file_download_dir=FILE_DOWNLOAD_DIR, file_name_prefix=None):
    """Click nút xuất báo cáo và chờ sự kiện download."""
    if file_name_prefix is None:
        file_name_prefix = get_date_formats()["prefix"]

    export_btn = page.locator('button:has-text("Xuất báo cáo"), button:has-text("Tiện ích")').first
    export_btn.wait_for(state="visible", timeout=15000)
    export_btn.click()
    page.wait_for_timeout(1000)  # Chờ menu dropdown hiển thị
    export_all_stores = page.locator("a:has-text('Xuất báo cáo tất cả cửa hàng') , a:has-text('Xuất hoá đơn')").first
    export_all_stores.wait_for(state="visible", timeout=10000)

    downloaded_files = []

    def on_download(d):
        downloaded_files.append(d)

    page.on("download", on_download)
    try:
        export_all_stores.click()

        # Chờ 5 giây để các sự kiện download được kích hoạt
        page.wait_for_timeout(30000)
    finally:
        # Gỡ handler để các lần gọi sau (cùng một page) không bị cộng dồn handler cũ
        page.remove_listener("download", on_download)

    for d in downloaded_files:
        print(f"Download event fired: {d.suggested_filename}, URL: {d.url}")
        target_path = f"{file_download_dir}/{file_name_prefix}_{d.suggested_filename}"
        d.save_as(target_path)
        print("Saved:", target_path)

    if not downloaded_files:
        print("No browser download event fired within 5s—check UI notifications or async export queue.")

def export_4_report():
    os.makedirs(FILE_DOWNLOAD_DIR, exist_ok=True)
    # Chốt ngày MỘT lần cho cả lượt chạy, để 4 báo cáo không bị lệch ngày nếu chạy qua nửa đêm
    formats = get_date_formats()
    prefix = formats["prefix"]

    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(CDP_URL)
        except Exception as e:
            raise RuntimeError(
                f"Không kết nối được Chrome tại {CDP_URL} ({type(e).__name__}). "
                "Hãy mở Chrome bằng start_fabi_export_daily_sale_report.bat."
            ) from e

        # Dùng tab TAB_INDEX của Chrome (mở thêm tab nếu chưa đủ)
        context = browser.contexts[0]
        page = get_target_tab(context)

        try:
            page.goto(f"{FABI_BASE}/report/revenue/revenue/shift")
            update_target_date(page, formats["range"])
            perform_download(page, file_name_prefix=prefix)
            page.wait_for_timeout(3000)

            page.goto(f"{FABI_BASE}/report/accounting/revenue/cash-in-cash-out")
            update_target_date(page, formats["range"])
            perform_download(page, file_name_prefix=prefix)
            page.wait_for_timeout(3000)

            page.goto(f"{FABI_BASE}/report/revenue/invoices/sale-by-date")
            update_target_date(page, formats["range"])
            update_target_store(page, "BR-W Trung Kính")
            perform_download(page, file_name_prefix=f"{prefix}_TK")
            page.wait_for_timeout(3000)
            update_target_store(page, "BR-W Dong Da")
            perform_download(page, file_name_prefix=f"{prefix}_HK")
            page.wait_for_timeout(3000)

            return True

        except Exception as e:
            logger.log(
                f"❌ Lỗi khi truy cập trang báo cáo: {e}\n"
                "(Nếu FABI đã bị đăng xuất, hãy đăng nhập lại trong cửa sổ Chrome cổng 9222.)",
                "error",
            )
            return False

def main():
    # Bắt mọi lỗi: nếu để lỗi lọt ra ngoài, vòng lặp schedule bên dưới sẽ dừng hẳn
    # và tác vụ sẽ không bao giờ chạy lại nữa
    try:
        export_4_report()
    except Exception as e:
        logger.log(f"❌ FABI 4 REPORT lỗi: {e}", "error")

if __name__ == "__main__":
    logger.log("🤖 FABI 4 REPORT đã khởi động chế độ trực chiến 24/7...", "info")
    schedule.every().day.at("18:00").do(main)
    main()


    print("⏳ Đang chạy ngầm, hệ thống sẽ tự nổ máy khi đến khung giờ hẹn...")
    while True:
        schedule.run_pending()
        time.sleep(10)
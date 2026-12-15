"""Lấy danh sách đơn ShopeeFood trong một ngày (cả 2 cửa hàng) từ API của Shopee Partner.

Dùng chung Chrome đã đăng nhập Shopee Partner (kết nối qua CDP, cổng 9222): mở MỘT tab mới vào trang
Lịch Sử Đơn Hàng để web tự gọi API gmerchant.deliverynow.vn, mượn header đăng nhập từ request đó, rồi
gọi get_list_with_pagination lần lượt từng trang. Kết quả (mảng các phản hồi, mỗi trang một phản hồi)
lưu ở downloads/shopee/<yyyymmdd>.json, đúng file utils.json_to_misa đọc.

⚠️ CHƯA DÙNG ĐƯỢC (15/12/2026): Shopee chặn request từ trình duyệt tự động, trả HTTP 403
   {"is_login": true, "action_type": 2, "error": 90309999} kể cả khi đã đăng nhập; các header
   x-sap-* là chữ ký Shopee sinh riêng cho từng request. Tạm thời lưu file JSON bằng tay.

Chạy từ thư mục gốc dự án:
    python -m utils.get_spf_inv               -> hôm nay (giờ Việt Nam)
    python -m utils.get_spf_inv 2026-12-15    -> một ngày cụ thể (yyyy-mm-dd)
"""

import json
import os
import sys
from datetime import datetime, timedelta

import pytz
from dotenv import load_dotenv
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

load_dotenv()

VN_TZ = pytz.timezone("Asia/Ho_Chi_Minh")
CDP_URL = os.getenv("REPORT_CDP_URL", "http://127.0.0.1:9222")
HISTORY_URL = "https://partner.shopee.vn/shopee-food/order-management"
API_BASE = "https://gmerchant.deliverynow.vn/api"
LIST_URL = f"{API_BASE}/v5/order/get_list_with_pagination"
RESTAURANT_IDS = [1154864, 1100634]  # 1100634 = BRW1, 1154864 = BRW2 (243A La Thành)
ORDER_FILTER_TYPE = 40               # bộ lọc của trang Lịch Sử Đơn Hàng
PAGE_SIZE = 10
MAX_PAGES = 30
OUTPUT_DIR = "./downloads/shopee"

# Header do trình duyệt tự gắn hoặc không cần gửi lại
SKIP_HEADERS = {"host", "connection", "content-length", "cookie", "accept-encoding", "user-agent"}


def day_range(date: datetime) -> tuple[int, int]:
    """00:00:00 -> 23:59:59 giờ Việt Nam của ngày date, tính bằng giây (unix)."""
    start = VN_TZ.localize(datetime(date.year, date.month, date.day))
    return int(start.timestamp()), int((start + timedelta(days=1)).timestamp()) - 1


def capture_api_headers(page) -> dict[str, str]:
    """Mở trang Lịch Sử Đơn Hàng, chờ web tự gọi API gmerchant, rồi mượn header đăng nhập
    (x-foody-access-token, x-foody-*...)."""
    def is_api_call(request):
        return request.url.startswith(f"{API_BASE}/") and request.method == "POST"

    try:
        with page.expect_request(is_api_call, timeout=30000) as info:
            page.goto(HISTORY_URL)
    except PlaywrightTimeoutError:
        raise RuntimeError(
            f"Trang {page.url.split('?')[0]} không gọi API {API_BASE} trong 30 giây. "
            "Chrome đã đăng nhập Shopee Partner chưa?"
        ) from None

    headers = {
        name: value
        for name, value in info.value.headers.items()
        if name not in SKIP_HEADERS and not name.startswith((":", "sec-"))
    }
    headers["origin"] = "https://partner.shopee.vn"
    return headers


def fetch_page(context, headers: dict, date: datetime, page_num: int) -> dict:
    from_time, to_time = day_range(date)
    body = {
        "page_num": page_num,
        "page_size": PAGE_SIZE,
        "order_filter_type": ORDER_FILTER_TYPE,
        "restaurant_ids": RESTAURANT_IDS,
        "from_time": from_time,
        "to_time": to_time,
    }
    response = context.request.post(LIST_URL, headers=headers, data=json.dumps(body), timeout=60000)
    if not response.ok:
        raise RuntimeError(f"POST {LIST_URL} trả về {response.status}: {response.text()[:300]}")
    data = response.json()
    if data.get("code") != 0:
        raise RuntimeError(f"POST {LIST_URL} trả về lỗi: {json.dumps(data, ensure_ascii=False)[:300]}")
    return data


def fetch_orders(date: datetime) -> list[dict]:
    """Các phản hồi get_list_with_pagination của ngày date, mỗi trang một phản hồi."""
    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(CDP_URL)
        except Exception as e:
            raise RuntimeError(
                f"Không kết nối được Chrome tại {CDP_URL} ({type(e).__name__}). "
                "Hãy mở Chrome bằng start_chrome_cdp.bat và đăng nhập Shopee Partner."
            ) from e

        context = browser.contexts[0]
        page = context.new_page()  # tab mới, đóng lại khi xong
        try:
            headers = capture_api_headers(page)
            pages, collected = [], 0
            for page_num in range(1, MAX_PAGES + 1):
                data = fetch_page(context, headers, date, page_num)
                orders = (data.get("data") or {}).get("orders") or []
                total = (data.get("data") or {}).get("total_count") or 0
                pages.append(data)
                collected += len(orders)
                print(f"Trang {page_num}: {collected}/{total} đơn")
                if not orders or collected >= total:
                    break
            return pages
        finally:
            page.close()


def main(date: datetime | None = None) -> str:
    if date is None:
        date = datetime.now(VN_TZ)
    pages = fetch_orders(date)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    path = os.path.join(OUTPUT_DIR, f"{date:%Y%m%d}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(pages, f, ensure_ascii=False, indent=2)
    count = sum(len((pg.get("data") or {}).get("orders") or []) for pg in pages)
    print(f"Saved: {path}  |  {count} đơn ngày {date:%d/%m/%Y}")
    return path


if __name__ == "__main__":
    target = datetime.strptime(sys.argv[1], "%Y-%m-%d") if len(sys.argv) > 1 else None
    try:
        main(target)
    except RuntimeError as e:
        sys.exit(f"❌ {e}")

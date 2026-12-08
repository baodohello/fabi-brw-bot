"""Tác vụ tự động lấy dữ liệu bán hàng iPOS FABI mỗi ngày bằng API.

Dùng chung profile Chrome (kết nối qua CDP) và chạy trên tab chọn bởi TAB_INDEX (mặc định: tab thứ hai).
Đăng nhập FABI nằm trong profile: lần đầu hãy mở Chrome có cửa sổ và đăng nhập một lần.

Chạy lúc 17:00 hằng ngày. Với MỖI cửa hàng và MỖI phương thức thanh toán (2 x 2 = 4 file):
  1. GET  sale-by-date  -> danh sách giao dịch của ngày hôm nay
  2. POST export-json   -> nhận link file chi tiết các giao dịch đó, rồi tải file về
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

import schedule
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

import pytz
from modules.discord_logger import DiscordLogger

load_dotenv()
logger = DiscordLogger()
VN_TZ = pytz.timezone("Asia/Ho_Chi_Minh")


FILE_DOWNLOAD_DIR = "./downloads/sales_reports"
CONVERT_SCRIPT = Path(__file__).with_name("json_invoice_to_excel.py")  # đặt cùng thư mục
FABI_BASE = "https://fabi.ipos.vn"
API_BASE = "https://posapi.ipos.vn"
CDP_URL = os.getenv("REPORT_CDP_URL", "http://127.0.0.1:9222")
TAB_INDEX = 1  # tab sẽ dùng: 0 = tab đầu tiên, 1 = tab thứ hai, 2 = tab thứ ba

SALE_BY_DATE_URL = f"{API_BASE}/api/reports_v1/v3/pos-cms/report/sale-by-date"
EXPORT_JSON_URL = f"{API_BASE}/api/v1/reports/sales/export-json"

COMPANY_UID = "c916628e-d0a7-4d6f-801c-8b73e1871f0c"
BRAND_UID = "3801d6a8-5609-432f-a144-a8361c9f4a52"
STORE_UID_1 = "2f202b34-e339-4b89-85de-364b8cc61a18"  # Store TK (tạm kho)
STORE_UID_2 = "1fbeca99-192e-4766-937a-c35e8f28737a"  # Store 2 (tạm kho)

PAYMENT_METHOD_ID_QT = "PAYMENT_METHOD-8TGY"
PAYMENT_METHOD_ID_CK = "PAYMENT_METHOD-QJKH"
PER_PAGE = 1000

# Tên người mua trên hóa đơn của từng cửa hàng (hậu tố phải trùng với STORE_UID_)
BUYER_NAME_1 = "Bán cho người tiêu dùng BRW1"
BUYER_NAME_2 = "Bán cho người tiêu dùng BRW2"


def by_suffix(prefix: str) -> dict[str, str]:
    """{phần sau prefix trong tên biến: giá trị}, ví dụ STORE_UID_1 -> {"1": ...}."""
    return {name.removeprefix(prefix): value for name, value in globals().items() if name.startswith(prefix)}


# Hậu tố của tên biến được dùng làm tên file.
STORES = by_suffix("STORE_UID_")                   # 1, 2
BUYER_NAMES = by_suffix("BUYER_NAME_")
PAYMENT_METHODS = by_suffix("PAYMENT_METHOD_ID_")  # QT, CK

# Các header do trình duyệt tự gắn, không được (hoặc không nên) đặt lại trong fetch()
BROWSER_HEADERS = {
    "host", "connection", "content-length", "content-type", "cookie",
    "accept-encoding", "origin", "referer", "user-agent",
}

FETCH_JS = """async ({ url, method, headers, body }) => {
    const res = await fetch(url, {
        method,
        headers,
        body: body === null ? undefined : JSON.stringify(body),
        signal: AbortSignal.timeout(60000),
    });
    return { status: res.status, text: await res.text() };
}"""


def get_target_date() -> datetime:
    return datetime.now(VN_TZ)  # hôm nay, theo giờ Việt Nam


def get_day_range_ms(date: datetime) -> tuple[int, int]:
    """00:00:00.000 -> 23:59:59.999 (giờ Việt Nam), tính bằng mili giây."""
    start = date.replace(hour=0, minute=0, second=0, microsecond=0)
    start_ms = int(start.timestamp()) * 1000
    return start_ms, start_ms + 86_400_000 - 1


def get_target_tab(context):
    while len(context.pages) <= TAB_INDEX:
        context.new_page()
    # In danh sách tab để kiểm tra: thứ tự này có thể khác thứ tự nhìn thấy trên màn hình
    print(f"Tabs (đang dùng {TAB_INDEX}):", [(i, pg.url) for i, pg in enumerate(context.pages)])
    return context.pages[TAB_INDEX]


def capture_api_headers(page) -> dict[str, str]:
    """Mở trang báo cáo để web FABI tự gọi API, rồi mượn header đăng nhập từ request đó.

    Nhờ vậy không phải ghi token vào code hay .env.
    """
    def is_report_call(request):
        return (
            request.url.startswith(f"{API_BASE}/api/")
            and "report" in request.url
            and request.method != "OPTIONS"
            and request.resource_type in ("xhr", "fetch")
        )

    with page.expect_request(is_report_call, timeout=30000) as info:
        page.goto(f"{FABI_BASE}/report/revenue/invoices/sale-by-date")

    return {
        name: value
        for name, value in info.value.headers.items()
        if name not in BROWSER_HEADERS and not name.startswith((":", "sec-"))
    }


def call_api(page, method: str, url: str, headers: dict, body: dict | None = None):
    """Gửi request ngay bên trong tab (cùng phiên đăng nhập) và trả về JSON."""
    if body is not None:
        headers = {**headers, "content-type": "application/json"}

    res = page.evaluate(FETCH_JS, {"url": url, "method": method, "headers": headers, "body": body})

    if not 200 <= res["status"] < 300:
        raise RuntimeError(f"{method} {url.split('?')[0]} trả về {res['status']}: {res['text'][:300]}")
    return json.loads(res["text"])


def find_tran_ids(node) -> list[str]:
    """Tìm mọi giá trị "tran_id" trong JSON trả về, dù nằm ở tầng nào."""
    found = []
    if isinstance(node, dict):
        if node.get("tran_id"):
            found.append(node["tran_id"])
        for value in node.values():
            found += find_tran_ids(value)
    elif isinstance(node, list):
        for value in node:
            found += find_tran_ids(value)
    return found


def download_file(context, link: str, file_name: str) -> str:
    """Tải file từ link S3 trong phản hồi export-json.

    Link đã được ký sẵn nên không gửi kèm header đăng nhập iPOS.
    """
    try:
        response = context.request.get(link, timeout=120000)
    except Exception as e:
        # Không đưa link vào thông báo lỗi: ai có link đều tải được dữ liệu bán hàng
        raise RuntimeError(f"Tải file xuất thất bại ({type(e).__name__})") from None
    if not response.ok:
        raise RuntimeError(f"Tải file xuất thất bại: HTTP {response.status}")

    path = os.path.join(FILE_DOWNLOAD_DIR, file_name)
    with open(path, "wb") as f:
        f.write(response.body())
    print("Saved:", path)
    return path


def convert_to_excel(json_path: str, buyer_name: str):
    """Chạy pos_to_invoice_excel.py, tạo <tên file>_invoices.xlsx cạnh file JSON."""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(CONVERT_SCRIPT), json_path, "--buyer-name", buyer_name],
        capture_output=True, encoding="utf-8", errors="replace", timeout=120,
    )
    print(result.stdout)
    if result.returncode != 0:
        raise RuntimeError(f"Chuyển Excel thất bại: {result.stderr.strip()[-300:]}")


def export_one(context, page, headers, date, store_uid: str, payment_id: str, file_name: str, buyer_name: str):
    """Lấy giao dịch của MỘT cửa hàng + MỘT phương thức thanh toán rồi tải file về."""
    start_ms, end_ms = get_day_range_ms(date)
    common = {
        "company_uid": COMPANY_UID,
        "brand_uid": BRAND_UID,
        "store_uid": store_uid,
        "start_date": start_ms,
        "end_date": end_ms,
        "store_open_at": 0,
    }

    # Request 1: danh sách giao dịch (lật trang nếu có hơn PER_PAGE giao dịch)
    tran_ids: dict[str, None] = {}  # dict để loại trùng mà vẫn giữ thứ tự
    page_no = 1
    while True:
        query = urlencode({
            **common,
            "sort": "dsc",
            "payment_method_id": payment_id,
            "page": page_no,
            "results_per_page": PER_PAGE,
        })
        data = call_api(page, "GET", f"{SALE_BY_DATE_URL}?{query}", headers)

        ids = find_tran_ids(data)
        new_ids = [i for i in ids if i not in tran_ids]
        tran_ids.update(dict.fromkeys(new_ids))
        if len(ids) < PER_PAGE or not new_ids:
            break
        page_no += 1

    if not tran_ids:
        print("Phản hồi sale-by-date:", json.dumps(data, ensure_ascii=False)[:1000])
        print(f"⚠️ {file_name}: không có giao dịch nào ngày {date:%d/%m/%Y}, bỏ qua.")
        return

    # Request 2: xin link file chi tiết của đúng các giao dịch vừa lấy được
    export = call_api(page, "POST", EXPORT_JSON_URL, headers, {**common, "list_tran_id": list(tran_ids)})
    link = (export.get("data") or {}).get("link")
    if not link:
        raise RuntimeError(f"export-json không trả về link: {export.get('message')}")
    path = download_file(context, link, file_name)
    print(f"✅ FABI: đã tải {len(tran_ids)} giao dịch: {file_name}")
    convert_to_excel(path, buyer_name)


def export_sales(context) -> bool:
    os.makedirs(FILE_DOWNLOAD_DIR, exist_ok=True)

    # Chốt ngày MỘT lần cho cả lượt chạy, để các file không bị lệch ngày nếu chạy qua nửa đêm
    date = get_target_date()
    page = get_target_tab(context)
    headers = capture_api_headers(page)

    all_ok = True
    for store_name, store_uid in STORES.items():
        for payment_name, payment_id in PAYMENT_METHODS.items():
            file_name = f"{date:%Y%m%d}_{store_name}_{payment_name}.json"
            try:
                export_one(context, page, headers, date, store_uid, payment_id, file_name, BUYER_NAMES[store_name])
            except Exception as e:  # một file lỗi thì vẫn chạy tiếp các file còn lại
                all_ok = False
                logger.log(f"❌ FABI lỗi khi xuất {file_name}: {e}", "error")
    return all_ok


def main():
    # Bắt mọi lỗi: nếu để lỗi lọt ra ngoài, vòng lặp schedule bên dưới sẽ dừng hẳn
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.connect_over_cdp(CDP_URL)
            except Exception as e:
                raise RuntimeError(
                    f"Không kết nối được Chrome tại {CDP_URL} ({type(e).__name__}). "
                    "Hãy mở Chrome bằng start_fabi_export_sale_report.bat."
                ) from e
            export_sales(browser.contexts[0])
    except Exception as e:
        logger.log(
            f"❌ FABI REPORT lỗi: {e}\n"
            f"(Nếu FABI đã bị đăng xuất, hãy đăng nhập lại trong Chrome tại {CDP_URL}.)",
            "error",
        )


if __name__ == "__main__":
    print("🤖 FABI REPORT đã khởi động chế độ trực chiến 24/7...")
    schedule.every().day.at("17:00").do(main)
    main()

    print("⏳ Đang chạy ngầm, hệ thống sẽ tự nổ máy khi đến khung giờ hẹn...")
    while True:
        schedule.run_pending()
        time.sleep(10)
"""Lấy danh sách mã đơn GrabFood trong một ngày của từng cửa hàng (BRW1, BRW2) từ merchant.grab.com.

Dùng chung Chrome đã đăng nhập Grab Merchant (kết nối qua CDP, cổng 9222), mở MỘT tab mới,
với mỗi cửa hàng: vào trang lịch sử đơn của cửa hàng đó để web tự gọi API, mượn header đăng nhập từ request đó rồi gọi
API daily-pagination ngay trong tab (cùng phiên đăng nhập) để lấy mã đơn, sau đó lấy chi tiết từng đơn
(/food/merchant/v3/orders/<mã đơn>). Kết quả lưu trong downloads/grab/.

Chạy từ thư mục gốc dự án:
    python -m utils.get_gf_inv               -> hôm nay (giờ Việt Nam)
    python -m utils.get_gf_inv 2026-12-15    -> một ngày cụ thể (yyyy-mm-dd)
"""

import json
import os
import sys
from datetime import datetime
from urllib.parse import urlencode

import pytz
from dotenv import load_dotenv
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

load_dotenv()

VN_TZ = pytz.timezone("Asia/Ho_Chi_Minh")
CDP_URL = os.getenv("REPORT_CDP_URL", "http://127.0.0.1:9222")
# Mã cửa hàng Grab (trong link trang lịch sử đơn) của từng cửa hàng
STORES = {
    "BRW1": "5-C8LULVLEL2BCN2",
    "BRW2": "5-C8LULVLTRYUWUA",
}
HISTORY_URL = "https://merchant.grab.com/order/{store_id}/history"
API_BASE = "https://api.grab.com"
REPORT_URL = f"{API_BASE}/delvplatformapi/merchant/v1/reports/daily-pagination"
ORDER_DETAIL_URL = f"{API_BASE}/food/merchant/v3/orders/{{order_id}}"
PAGE_SIZE = 50
MAX_PAGES = 40  # chặn vòng lặp vô hạn nếu API trả về dữ liệu lạ
OUTPUT_DIR = "./downloads/grab"        # JSON gốc từ API
SALES_DIR = "./downloads/grabfood"     # file Excel bán hàng

# Header do trình duyệt tự gắn, không được (hoặc không cần) đặt lại trong fetch()
BROWSER_HEADERS = {
    "host", "connection", "content-length", "cookie", "origin", "referer",
    "user-agent", "accept-encoding", "accept-language",
}

FETCH_JS = """async ({ url, headers }) => {
    const res = await fetch(url, {
        method: "GET",
        headers,
        credentials: "include",
        signal: AbortSignal.timeout(60000),
    });
    return { status: res.status, text: await res.text() };
}"""


def capture_api_headers(page, store_id: str) -> dict[str, str]:
    """Mở trang lịch sử đơn của cửa hàng, chờ web Grab tự gọi api.grab.com, rồi mượn header
    đăng nhập (header này cũng cho API biết đang xem cửa hàng nào)."""
    # Chờ chính request daily-pagination của trang: nó có header "merchantid" (chọn cửa hàng).
    # Các request đầu tiên của trang (vd. merchant-group/setting) không có header này -> API trả 403.
    def is_api_call(request):
        return (
            request.url.startswith(REPORT_URL)
            and request.method != "OPTIONS"
            and "merchantid" in request.headers
        )

    try:
        with page.expect_request(is_api_call, timeout=30000) as info:
            page.goto(HISTORY_URL.format(store_id=store_id))
    except PlaywrightTimeoutError:
        if "weblogin.grab.com" in page.url:
            raise RuntimeError(
                "Chrome chưa đăng nhập Grab Merchant. Hãy đăng nhập một lần trong Chrome cổng 9222."
            ) from None
        raise RuntimeError(f"Trang {page.url.split('?')[0]} không gọi {REPORT_URL} trong 30 giây.") from None

    return {
        name: value
        for name, value in info.value.headers.items()
        if name not in BROWSER_HEADERS and not name.startswith((":", "sec-"))
    }


def build_url(date: datetime, page_index: int) -> str:
    day = f"{date:%Y-%m-%d}"
    params = {
        "states": "",
        "startTime": f"{day}T00:00:00+07:00",
        "endTime": f"{day}T23:59:59+07:00",
        "pageIndex": page_index,
        "pageSize": PAGE_SIZE,
    }
    return f"{REPORT_URL}?{urlencode(params)}"


def fetch_json(page, url: str, headers: dict) -> dict:
    res = page.evaluate(FETCH_JS, {"url": url, "headers": headers})
    if not 200 <= res["status"] < 300:
        raise RuntimeError(f"GET {url.split('?')[0]} trả về {res['status']}: {res['text'][:300]}")
    return json.loads(res["text"])


def find_order_ids(data: dict) -> list[str]:
    """Mã đơn nằm ở statements[].ID, ví dụ "001111512359-C8MWALECTX6XCE"."""
    return [s["ID"] for s in data.get("statements") or [] if s.get("ID")]


def fetch_store_orders(page, store_name: str, store_id: str, date: datetime) -> list[str]:
    headers = capture_api_headers(page, store_id)

    order_ids: list[str] = []
    pages = []
    for page_index in range(MAX_PAGES):
        data = fetch_json(page, build_url(date, page_index), headers)
        pages.append(data)
        new_ids = [i for i in find_order_ids(data) if i not in order_ids]
        print(f"[{store_name}] Trang {page_index}: {len(new_ids)} mã đơn mới")
        order_ids += new_ids
        if not data.get("hasMore") or not new_ids:  # trang cuối
            break

    raw_path = os.path.join(OUTPUT_DIR, f"{date:%Y%m%d}_{store_name}_grab_orders.json")
    with open(raw_path, "w", encoding="utf-8") as f:
        json.dump(pages, f, ensure_ascii=False, indent=2)
    print("Saved:", raw_path)

    details = fetch_order_details(page, store_name, order_ids, headers)
    details_path = os.path.join(OUTPUT_DIR, f"{date:%Y%m%d}_{store_name}_grab_order_details.json")
    with open(details_path, "w", encoding="utf-8") as f:
        json.dump(details, f, ensure_ascii=False, indent=2)
    print("Saved:", details_path)

    write_sales_excel(store_name, date, details)
    return order_ids


# ----------------------------------------------------------------------------
# Excel bán hàng
# ----------------------------------------------------------------------------
ORDER_HEADERS = [
    "STT", "Mã đơn", "Order ID", "Giờ đặt", "Trạng thái", "Thanh toán", "Số món",
    "Tạm tính", "Giảm giá", "Tổng tiền", "Hoa hồng Grab", "Khuyến mãi",
]
ITEM_HEADERS = [
    "STT", "Mã đơn", "Giờ đặt", "Trạng thái", "Tên món",
    "Số lượng", "Đơn giá", "Thành tiền", "Giảm giá", "Sau giảm giá",
]
MONEY_FORMAT = "#,##0"


def _money(display) -> int:
    """'330.000' -> 330000 (Grab dùng dấu chấm phân cách hàng nghìn). Rỗng -> 0."""
    digits = "".join(ch for ch in str(display or "") if ch.isdigit())
    return int(digits) if digits else 0


def split_discount(amounts: list[int], discount: int) -> list[int]:
    """Chia giảm giá của đơn cho các món theo tỉ lệ thành tiền, làm tròn đồng.
    Phần lẻ dồn cho các món có phần dư lớn nhất, nên tổng luôn đúng bằng giảm giá của đơn."""
    total = sum(amounts)
    if not discount or not total:
        return [0] * len(amounts)
    exact = [discount * a / total for a in amounts]
    shares = [int(x) for x in exact]
    by_remainder = sorted(range(len(amounts)), key=lambda i: exact[i] - shares[i], reverse=True)
    for i in by_remainder[: discount - sum(shares)]:
        shares[i] += 1
    return shares


def _vn_time(iso: str | None) -> datetime | None:
    if not iso:
        return None
    utc = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return utc.astimezone(VN_TZ).replace(tzinfo=None)  # Excel không lưu múi giờ


def sort_orders(details: list[dict]) -> list[dict]:
    """Sắp xếp đơn theo giờ đặt (sớm nhất trước). STT/số chứng từ đánh theo thứ tự này."""
    return sorted(details, key=lambda o: (o.get("times") or {}).get("createdAt") or "")


def order_created_at(order: dict) -> datetime | None:
    return _vn_time((order.get("times") or {}).get("createdAt"))


def order_item_lines(order: dict) -> list[dict]:
    """Các dòng món của một đơn: name, qty, unit_price, amount, discount, net (= amount - discount).

    Chỉ lấy tên món, không lấy tên topping. priceInMin là giá MỘT món và đã cộng sẵn giá các topping
    có tính tiền (vd. Tiramisu Latte 65.000 + Oat Milk 10.000 = 75.000; 4 Latte x 57.000 = 228.000).
    Giảm giá của đơn (totalDiscountAmount) được chia cho các món theo tỉ lệ thành tiền."""
    lines = []
    for item in (order.get("itemInfo") or {}).get("items") or []:
        qty = item.get("quantity") or 1
        unit_price = (item.get("fare") or {}).get("priceInMin") or 0
        lines.append({"name": item.get("name"), "qty": qty, "unit_price": unit_price,
                      "amount": unit_price * qty})

    order_discount = _money((order.get("fare") or {}).get("totalDiscountAmountDisplay"))
    for line, discount in zip(lines, split_discount([l["amount"] for l in lines], order_discount)):
        line["discount"] = discount
        line["net"] = line["amount"] - discount
    return lines


def _write_sheet(ws, headers: list[str], rows: list[list], money_cols: set[str]) -> None:
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DDEBF7")
    for row in rows:
        ws.append(row)
    for col, header in enumerate(headers, start=1):
        letter = get_column_letter(col)
        width = max(len(str(c.value or "")) for c in ws[letter])
        ws.column_dimensions[letter].width = min(max(width + 2, 10), 50)
        for cell in ws[letter][1:]:
            if header in money_cols:
                cell.number_format = MONEY_FORMAT
            elif isinstance(cell.value, datetime):
                cell.number_format = "dd/mm/yyyy hh:mm"
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def write_sales_excel(store_name: str, date: datetime, details: list[dict]) -> str | None:
    """Tạo downloads/grabfood/<yyyymmdd>_<cửa hàng>_grabfood_sales.xlsx gồm 2 sheet: Đơn hàng, Chi tiết món."""
    from openpyxl import Workbook

    if not details:
        print(f"[{store_name}] Không có đơn, không tạo file Excel.")
        return None

    order_rows, item_rows = [], []
    for stt, order in enumerate(sort_orders(details), start=1):  # các món cùng đơn có cùng STT
        fare = order.get("fare") or {}
        created = order_created_at(order)
        promos = "; ".join(d.get("discountName", "") for d in order.get("orderLevelDiscounts") or [])
        order_rows.append([
            stt, order.get("displayID"), order.get("orderID"), created, order.get("state"),
            order.get("paymentMethod"), (order.get("itemInfo") or {}).get("count"),
            _money(fare.get("subTotalDisplay")), _money(fare.get("totalDiscountAmountDisplay")),
            _money(fare.get("totalDisplay")), _money(fare.get("mexCommissionDisplay")), promos,
        ])
        for line in order_item_lines(order):
            item_rows.append([
                stt, order.get("displayID"), created, order.get("state"), line["name"],
                line["qty"], line["unit_price"], line["amount"], line["discount"], line["net"],
            ])

    wb = Workbook()
    ws_orders = wb.active
    assert ws_orders is not None  # Workbook() mới luôn có sẵn một sheet
    ws_orders.title = "Đơn hàng"
    _write_sheet(ws_orders, ORDER_HEADERS, order_rows,
                 {"Tạm tính", "Giảm giá", "Tổng tiền", "Hoa hồng Grab"})
    _write_sheet(wb.create_sheet("Chi tiết món"), ITEM_HEADERS, item_rows,
                 {"Đơn giá", "Thành tiền", "Giảm giá", "Sau giảm giá"})

    os.makedirs(SALES_DIR, exist_ok=True)
    path = os.path.join(SALES_DIR, f"{date:%Y%m%d}_{store_name}_grabfood_sales.xlsx")
    wb.save(path)
    print("Saved:", path)
    return path


def fetch_order_details(page, store_name: str, order_ids: list[str], headers: dict) -> list[dict]:
    """Lấy chi tiết từng đơn (món, giá, giảm giá...). Một đơn lỗi thì bỏ qua, chạy tiếp các đơn sau."""
    details = []
    for i, order_id in enumerate(order_ids, start=1):
        try:
            data = fetch_json(page, ORDER_DETAIL_URL.format(order_id=order_id), headers)
        except Exception as e:
            print(f"[{store_name}] ❌ {order_id}: {e}")
            continue
        order = data.get("order") or {}
        details.append(order)
        fare = order.get("fare") or {}
        item_count = (order.get("itemInfo") or {}).get("count")
        print(
            f"[{store_name}] {i}/{len(order_ids)} {order.get('displayID')} {order_id} "
            f"{order.get('state')} | {item_count} món | tổng {fare.get('totalDisplay')}₫"
        )
        page.wait_for_timeout(300)  # nghỉ ngắn giữa các request
    return details


def get_order_ids(date: datetime) -> dict[str, list[str]]:
    """Trả về {tên cửa hàng: [mã đơn]} cho mọi cửa hàng trong STORES."""
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(CDP_URL)
        except Exception as e:
            raise RuntimeError(
                f"Không kết nối được Chrome tại {CDP_URL} ({type(e).__name__}). "
                "Hãy mở Chrome bằng start_chrome_cdp.bat và đăng nhập Grab Merchant."
            ) from e

        page = browser.contexts[0].new_page()  # tab mới, đóng lại khi xong
        try:
            return {
                store_name: fetch_store_orders(page, store_name, store_id, date)
                for store_name, store_id in STORES.items()
            }
        finally:
            page.close()


def main(date: datetime | None = None) -> dict[str, list[str]]:
    if date is None:
        date = datetime.now(VN_TZ)
    results = get_order_ids(date)
    for store_name, order_ids in results.items():
        print(f"\n[{store_name}] {len(order_ids)} mã đơn ngày {date:%d/%m/%Y}:")
        for order_id in order_ids:
            print(order_id)
    return results


if __name__ == "__main__":
    target = datetime.strptime(sys.argv[1], "%Y-%m-%d") if len(sys.argv) > 1 else None
    main(target)

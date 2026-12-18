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
API_WAIT_MS = 30000  # chờ trang lịch sử đơn tự gọi API
ACTION_DELAY_MS = 1000  # nghỉ 1 giây giữa các thao tác / request
LOGIN_HOST = "weblogin.grab.com"
GRAB_USERNAME = os.getenv("GRAB_USERNAME", "")
GRAB_PASSWORD = os.getenv("GRAB_PASSWORD", "")
LOGIN_WAIT_SECONDS = int(os.getenv("GRAB_LOGIN_WAIT_SECONDS", "300"))  # chờ đăng nhập tay nếu tự động không xong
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

    # Chỉ mượn header từ request đã THÀNH CÔNG: khi phiên hết hạn, trang vẫn gọi API một lần bằng
    # token cũ (trả 401) rồi mới chuyển sang trang đăng nhập -> header của lần đó không dùng được.
    captured: dict[str, str] = {}
    failed_status: list[int] = []

    def on_response(response):
        if captured or not is_api_call(response.request):
            return
        if response.ok:
            captured.update(response.request.headers)
        else:
            failed_status.append(response.status)

    url = HISTORY_URL.format(store_id=store_id)
    page.on("response", on_response)
    try:
        page.goto(url)
        waited_ms = 0
        while not captured:
            if LOGIN_HOST in page.url:  # phiên Grab hết hạn -> bị chuyển sang trang đăng nhập
                login_grab(page)
                page.goto(url)  # mở lại trang lịch sử của đúng cửa hàng
                waited_ms = 0
            elif waited_ms >= API_WAIT_MS:
                seen = f" (API trả về {failed_status[-1]})" if failed_status else ""
                raise RuntimeError(
                    f"Trang {page.url.split('?')[0]} không gọi được {REPORT_URL} "
                    f"trong {API_WAIT_MS // 1000} giây{seen}."
                )
            page.wait_for_timeout(500)
            waited_ms += 500
    finally:
        page.remove_listener("response", on_response)

    return {
        name: value
        for name, value in captured.items()
        if name not in BROWSER_HEADERS and not name.startswith((":", "sec-"))
    }


def _click_primary_button(page) -> None:
    """Bấm nút chính (Continue / Log in / Tiếp tục...) đang hiện và bấm được trên trang đăng nhập."""
    button = page.locator("button.dui-btn-primary:visible:enabled, button[type=submit]:visible:enabled").first
    button.wait_for(timeout=10000)
    page.wait_for_timeout(ACTION_DELAY_MS)
    button.click()


def _enter_username(page) -> None:
    """Qua bước chọn tài khoản. Grab có 2 kiểu trang:
    - Trang thường: ô "Enter your username" (#Username) -> điền GRAB_USERNAME rồi Continue.
    - Trang tài khoản đã lưu (/merchant/saved-accounts): "Welcome back, <username>!" + nút Continue.
      Đúng tài khoản trong .env thì bấm Continue; khác thì bấm "Login as another user" rồi điền username."""
    username_box = page.locator("#Username")
    another_user = page.locator("button:has-text('Login as another user')")
    username_box.or_(another_user).first.wait_for(timeout=30000)
    page.wait_for_timeout(ACTION_DELAY_MS)

    if another_user.is_visible():
        welcome = page.locator("text=/Welcome back/i").first.inner_text().strip()
        if GRAB_USERNAME.lower() in welcome.lower():
            print(f"Tài khoản đã lưu: {welcome}")
            _click_primary_button(page)
            return
        print(f"Tài khoản đã lưu khác ({welcome}) -> đăng nhập tài khoản khác.")
        another_user.click()
        username_box.wait_for(timeout=15000)
        page.wait_for_timeout(ACTION_DELAY_MS)

    username_box.fill(GRAB_USERNAME)
    _click_primary_button(page)


def _wait_password_or_logged_in(page, timeout_ms: int = 15000):
    """Sau bước username: trả về ô mật khẩu, hoặc None nếu Grab đã cho vào luôn (không hỏi mật khẩu)."""
    password = page.locator("input[type=password]:visible").first
    for _ in range(timeout_ms // 500):
        if LOGIN_HOST not in page.url:
            return None
        if password.count():
            return password
        page.wait_for_timeout(500)
    raise PlaywrightTimeoutError("Không thấy ô mật khẩu")


def login_grab(page) -> None:
    """Đăng nhập Grab Merchant bằng GRAB_USERNAME / GRAB_PASSWORD trong .env.

    Trang đăng nhập có 2 bước: chọn/nhập username -> Continue -> nhập mật khẩu -> bấm nút đăng nhập.
    Nếu thiếu tài khoản trong .env, hoặc Grab hỏi thêm (OTP, captcha...), thì chờ người dùng tự
    đăng nhập nốt trong tab Chrome (tối đa LOGIN_WAIT_SECONDS)."""
    page.bring_to_front()
    if GRAB_USERNAME and GRAB_PASSWORD:
        print(f"🔐 Phiên Grab Merchant hết hạn, tự đăng nhập tài khoản {GRAB_USERNAME}...")
        try:
            _enter_username(page)
            password = _wait_password_or_logged_in(page)
            if password is not None:
                page.wait_for_timeout(ACTION_DELAY_MS)
                password.fill(GRAB_PASSWORD)
                _click_primary_button(page)
                page.wait_for_url(lambda u: LOGIN_HOST not in u, timeout=20000)
            print("✅ Đã đăng nhập Grab Merchant.")
            page.wait_for_timeout(ACTION_DELAY_MS)
            return
        except PlaywrightTimeoutError:
            print(f"⚠️  Tự đăng nhập chưa xong (đang ở {page.url.split('?')[0]}).")
    else:
        print("⚠️  Thiếu GRAB_USERNAME / GRAB_PASSWORD trong .env.")

    print(f"👉 Hãy đăng nhập Grab Merchant trong tab Chrome (chờ tối đa {LOGIN_WAIT_SECONDS // 60} phút)...")
    try:
        page.wait_for_url(lambda u: LOGIN_HOST not in u, timeout=LOGIN_WAIT_SECONDS * 1000)
    except PlaywrightTimeoutError:
        raise RuntimeError("Chưa đăng nhập được Grab Merchant. Hãy đăng nhập rồi chạy lại.") from None
    print("✅ Đã đăng nhập Grab Merchant.")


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
        page.wait_for_timeout(ACTION_DELAY_MS)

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
        page.wait_for_timeout(ACTION_DELAY_MS)  # nghỉ giữa các request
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
    # Bắt mọi lỗi: nếu để lỗi lọt ra ngoài, vòng lặp schedule trong run_all.py sẽ dừng hẳn
    # và các tác vụ sẽ không bao giờ chạy lại nữa. Giờ chạy được đặt trong tasks/run_all.py
    if date is None:
        date = datetime.now(VN_TZ)
    try:
        results = get_order_ids(date)
    except Exception as e:
        print(f"❌ GRABFOOD lỗi: {e}")
        return {}
    for store_name, order_ids in results.items():
        print(f"\n[{store_name}] {len(order_ids)} mã đơn ngày {date:%d/%m/%Y}:")
        for order_id in order_ids:
            print(order_id)
    return results


if __name__ == "__main__":
    target = datetime.strptime(sys.argv[1], "%Y-%m-%d") if len(sys.argv) > 1 else None
    main(target)

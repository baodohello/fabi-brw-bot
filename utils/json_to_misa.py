"""Chuyển đơn GrabFood và ShopeeFood thành file Excel nhập chứng từ bán hàng vào MISA.

Chạy từ thư mục gốc dự án:
    python -m utils.json_to_misa 2026-12-15                          -> Grab + Shopee, từ BH00000
    python -m utils.json_to_misa 2026-12-15 --start BH25607          -> bắt đầu từ BH25607
    python -m utils.json_to_misa 2026-12-17 --source all --start BH25800          -> chỉ Shopee (grab | shopee | all)

Nguồn dữ liệu:
  * Grab:   downloads/grab/<yyyymmdd>_<cửa hàng>_grab_order_details.json  (do utils.get_gf_inv tải về)
  * Shopee: downloads/shopee/<yyyymmdd>.json  (lưu tay phản hồi API get_list_with_pagination;
            nhiều trang thì lưu thành một mảng JSON các phản hồi)
Kết quả: downloads/grabfood/<yyyymmdd>_<cửa hàng>_misa.xlsx và downloads/shopeefood/<yyyymmdd>_<cửa hàng>_misa.xlsx

* Mỗi đơn = một số chứng từ, mỗi món = một dòng. Số chứng từ tăng dần theo giờ đặt, nối tiếp
  qua các file trong cùng một lần chạy: Grab BRW1, Grab BRW2, Shopee BRW1, Shopee BRW2.
* Chỉ lấy đơn đã hoàn thành (Grab: COMPLETED, Shopee: order_status 7); đơn khác bị bỏ qua và liệt kê.
* Tiền mỗi món = giá đã gồm topping có tính tiền, trừ phần giảm giá của đơn chia theo tỉ lệ thành tiền:
    Grab:   giảm giá = totalDiscountAmount của đơn (như file bán hàng của get_gf_inv)
    Shopee: giảm giá = merchant_discounts (phần quán chịu); khuyến mãi do Shopee chịu không trừ
* Giá sau giảm ĐÃ GỒM VAT 8%: Thành tiền trước thuế = round(giá / 1,08), thuế = giá - Thành tiền.
* Mã hàng lấy từ bảng mã dùng chung utils/misa_item_map.xlsx (cho cả Grab và Shopee)
  theo tên món. Món chưa có được tự thêm vào bảng với mã để trống: điền mã rồi chạy lại.
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytz
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.worksheet import Worksheet

from utils.get_gf_inv import OUTPUT_DIR as GRAB_JSON_DIR
from utils.get_gf_inv import SALES_DIR as GRAB_OUT_DIR
from utils.get_gf_inv import STORES as GRAB_STORES
from utils.get_gf_inv import order_created_at, order_item_lines, split_discount

# ---------------------------------------------------------------------------
# Cấu hình
# ---------------------------------------------------------------------------
VN_TZ = pytz.timezone("Asia/Ho_Chi_Minh")
UTILS_DIR = Path(__file__).resolve().parent
DEFAULT_START_VOUCHER = "BH00000"
VAT_PERCENT = 8
DEFAULT_UNIT = "cốc"
# Bảng mã hàng MISA dùng chung cho Grab và Shopee, tra theo tên món trên app
ITEM_MAP_PATH = UTILS_DIR / "misa_item_map.xlsx"
ITEM_MAP_HEADERS = ["Tên món", "Mã hàng MISA", "Tên hàng MISA", "ĐVT"]

GRAB = {
    "label": "Grab",
    "customer_codes": {"BRW1": "BRW1-GRAPFO1", "BRW2": "BRW2-GRAPFO2"},
    "out_dir": GRAB_OUT_DIR,
}
SHOPEE = {
    "label": "Shopee",
    "customer_codes": {"BRW1": "BRW1-SHOPEE1", "BRW2": "BRW2-SHOPEE2"},
    "out_dir": "./downloads/shopeefood",
    "json_dir": "./downloads/shopee",
    # restaurant_id của ShopeeFood -> cửa hàng
    "stores": {1100634: "BRW1", 1154864: "BRW2"},  # 1154864 = "Brw. - Coffee Shop - 243A La Thành"
    "done_status": 7,
}

# Giá trị cố định trên mọi dòng
FIXED = {
    "Phương thức thanh toán": "Chưa thu tiền",
    "Lập kèm hóa đơn": "Có",
    "Đã lập hóa đơn": "Đã lập",
    "Loại tiền": "VND",
    "Là dòng ghi chú": "không",
    "Hàng khuyến mại": "Không",
    "TK Tiền/Chi phí/Nợ (*)": "131",
    "TK Doanh thu/Có (*)": "5113",
    "% thuế GTGT": VAT_PERCENT,
    "TK thuế GTGT": "33311",
    "HH không TH trên tờ khai thuế GTGT": "Không",
    "Là hóa đơn từ máy tính tiền": "Có",
}

# Đúng thứ tự cột của mẫu nhập MISA (giữ nguyên chữ, kể cả dấu cách cuối "Tên dịch vụ ")
MISA_HEADERS = [
    "Phương thức thanh toán", "Lập kèm hóa đơn", "Đã lập hóa đơn", "Ngày hạch toán (*)",
    "Ngày chứng từ (*)", "Số chứng từ (*)", "Mẫu số HĐ", "Ký hiệu HĐ", "Số hóa đơn", "Ngày hóa đơn",
    "Mã khách hàng", "Tên khách hàng", "Địa chỉ", "Mã số thuế", "Người nộp", "Nộp vào TK",
    "Tên ngân hàng", "Diễn giải/Lý do nộp", "Mã nhân viên bán hàng", "Loại tiền", "Tỷ giá",
    "Mã dịch vụ (*)", "Tên dịch vụ ", "Là dòng ghi chú", "Hàng khuyến mại", "TK Tiền/Chi phí/Nợ (*)",
    "TK Doanh thu/Có (*)", "ĐVT", "Số lượng", "Đơn giá", "Thành tiền", "Thành tiền quy đổi",
    "Tỷ lệ CK (%)", "Tiền chiết khấu", "Tiền chiết khấu quy đổi", "TK chiết khấu", "% thuế GTGT",
    "% thuế suất KHAC", "Tiền thuế GTGT", "Tiền thuế GTGT quy đổi", "TK thuế GTGT",
    "HH không TH trên tờ khai thuế GTGT", "Là hóa đơn từ máy tính tiền",
]
DATE_COLS = {"Ngày hạch toán (*)", "Ngày chứng từ (*)"}
MONEY_COLS = {"Thành tiền", "Tiền thuế GTGT"}


# ---------------------------------------------------------------------------
# Đọc đơn của từng nguồn -> dạng chung
#   {"label": mã đơn, "done": bool, "status": str, "time": datetime (giờ VN),
#    "lines": [{"name", "qty", "net"}]}   net = tiền món sau giảm giá, đã gồm VAT
# ---------------------------------------------------------------------------
def load_grab(date: datetime) -> dict[str, list[dict]]:
    result = {}
    for store_name in GRAB_STORES:
        src = os.path.join(GRAB_JSON_DIR, f"{date:%Y%m%d}_{store_name}_grab_order_details.json")
        if not os.path.exists(src):
            print(f"[Grab {store_name}] Không thấy {src}. Hãy chạy: python -m utils.get_gf_inv {date:%Y-%m-%d}")
            continue
        with open(src, encoding="utf-8") as f:
            orders = json.load(f)
        result[store_name] = [
            {
                "label": o.get("displayID") or o.get("orderID"),
                "done": o.get("state") == "COMPLETED",
                "status": o.get("state"),
                "time": order_created_at(o),
                "lines": order_item_lines(o),
            }
            for o in orders
        ]
    return result


def _shopee_orders_from_file(data) -> list[dict]:
    """Nhận một phản hồi API, một mảng phản hồi (nhiều trang) hoặc một mảng đơn."""
    responses = data if isinstance(data, list) else [data]
    orders, expected = [], None
    for item in responses:
        if isinstance(item, dict) and "data" in item:
            page = item.get("data") or {}
            orders += page.get("orders") or []
            expected = page.get("total_count", expected)
        elif isinstance(item, dict) and "order_items" in item:
            orders.append(item)
    unique = list({o.get("code") or o.get("id"): o for o in orders}.values())
    if expected is not None and len(unique) < expected:
        print(f"⚠️ [Shopee] File có {len(unique)}/{expected} đơn: thiếu trang? "
              "Lưu đủ các trang (mảng JSON các phản hồi) hoặc tăng page_size.")
    return unique


def _shopee_lines(order: dict) -> list[dict]:
    """original_price của món là giá MỘT món, đã cộng giá topping (vd. Nâu Ngậy 50.000 + Size M 6.000 = 56.000).
    Giảm giá quán chịu (merchant_discounts) chia cho các món theo tỉ lệ thành tiền."""
    lines = []
    for item in order.get("order_items") or []:
        qty = item.get("quantity") or 1
        unit_price = item.get("original_price") or 0
        lines.append({"name": (item.get("dish") or {}).get("name") or "", "qty": qty,
                      "amount": unit_price * qty})
    discount = sum(d.get("amount") or 0 for d in order.get("merchant_discounts") or [])
    for line, share in zip(lines, split_discount([l["amount"] for l in lines], discount)):
        line["net"] = line["amount"] - share
    return lines


def load_shopee(date: datetime) -> dict[str, list[dict]]:
    src = os.path.join(SHOPEE["json_dir"], f"{date:%Y%m%d}.json")
    if not os.path.exists(src):
        print(f"[Shopee] Không thấy {src}. Hãy lưu phản hồi API danh sách đơn vào file này.")
        return {}
    with open(src, encoding="utf-8") as f:
        orders = _shopee_orders_from_file(json.load(f))

    result: dict[str, list[dict]] = {}
    for o in orders:
        store_name = SHOPEE["stores"].get(o.get("restaurant_id"))
        if not store_name:
            print(f"⚠️ [Shopee] Bỏ qua đơn {o.get('code')}: restaurant_id {o.get('restaurant_id')} "
                  f"({o.get('restaurant_name')}) chưa có trong SHOPEE['stores'].")
            continue
        order_time = o.get("order_time")
        result.setdefault(store_name, []).append({
            "label": o.get("code"),
            "done": o.get("order_status") == SHOPEE["done_status"],
            "status": f"order_status {o.get('order_status')}",
            "time": datetime.fromtimestamp(order_time, VN_TZ).replace(tzinfo=None) if order_time else None,
            "lines": _shopee_lines(o),
        })
    return result


# ---------------------------------------------------------------------------
# Số chứng từ
# ---------------------------------------------------------------------------
class VoucherNumbers:
    """BH25607 -> BH25607, BH25608, ... (giữ nguyên tiền tố và số chữ số)."""

    def __init__(self, start: str):
        match = re.fullmatch(r"(\D*)(\d+)", start.strip())
        if not match:
            raise ValueError(f"Số chứng từ '{start}' không hợp lệ, cần dạng BH00000.")
        self.prefix, digits = match.groups()
        self.width = len(digits)
        self.next_number = int(digits)

    def format(self, number: int) -> str:
        return f"{self.prefix}{number:0{self.width}d}"

    def take(self) -> str:
        value = self.format(self.next_number)
        self.next_number += 1
        return value

    def peek(self) -> str:
        return self.format(self.next_number)


# ---------------------------------------------------------------------------
# Bảng mã hàng
# ---------------------------------------------------------------------------
def _active_sheet(wb: Workbook) -> Worksheet:
    """Sheet đang chọn của workbook. openpyxl khai báo kiểu Optional, nên kiểm tra một lần ở đây."""
    ws = wb.active
    if not isinstance(ws, Worksheet):
        raise RuntimeError("Workbook không có sheet nào.")
    return ws


def item_key(name: str) -> str:
    """Khoá tra bảng mã: bỏ khoảng trắng thừa, không phân biệt hoa/thường
    (Grab "Tiramisu Latte" và Shopee "Tiramisu latte" là cùng một món)."""
    return " ".join(name.split()).casefold()


def _new_names(missing: set[str], item_map: dict[str, dict]) -> list[str]:
    """Các tên món chưa có trong bảng mã, mỗi món (theo item_key) chỉ một lần."""
    new = {}
    for name in sorted(missing):
        if item_key(name) not in item_map:
            new.setdefault(item_key(name), name)
    return sorted(new.values())


def load_item_map(path: Path) -> dict[str, dict]:
    """{tên món: {code, name, unit}} từ bảng mã (chưa có file -> rỗng)."""
    if not path.exists():
        return {}
    ws = _active_sheet(load_workbook(path))
    mapping = {}
    for row in ws.iter_rows(min_row=2, values_only=True):
        source_name, code, misa_name, unit = (list(row) + [None] * 4)[:4]
        if source_name:
            mapping[item_key(str(source_name))] = {
                "code": str(code).strip() if code else "",
                "name": str(misa_name).strip() if misa_name else "",
                "unit": str(unit).strip() if unit else "",
            }
    return mapping


def add_missing_to_item_map(path: Path, names: list[str]) -> None:
    """Thêm các món chưa có vào cuối bảng mã (mã để trống) để điền tay."""
    if not names:
        return
    if path.exists():
        wb = load_workbook(path)
        ws = _active_sheet(wb)
    else:
        wb = Workbook()
        ws = _active_sheet(wb)
        ws.append(ITEM_MAP_HEADERS)
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for letter, width in zip("ABCD", (40, 18, 45, 8)):
            ws.column_dimensions[letter].width = width
    for name in sorted(names):
        ws.append([name, "", "", DEFAULT_UNIT])
    try:
        wb.save(path)
        print(f"➕ Đã thêm {len(names)} món mới vào {path.name}, hãy điền Mã hàng MISA.")
    except PermissionError:
        print(f"⚠️ Không ghi được {path.name} (đang mở trong Excel?). Món chưa có mã: {sorted(names)}")


# ---------------------------------------------------------------------------
# Dòng MISA
# ---------------------------------------------------------------------------
def split_vat(gross: int) -> tuple[int, int]:
    """Giá đã gồm VAT -> (thành tiền trước thuế, tiền thuế). Vd. 62.000 -> (57.407, 4.593)."""
    net = int((Decimal(gross) * 100 / (100 + VAT_PERCENT)).quantize(Decimal(1), ROUND_HALF_UP))
    return net, gross - net


def build_rows(store_name: str, customer_code: str, orders: list[dict], vouchers: VoucherNumbers,
               item_map: dict[str, dict], missing: set[str]) -> tuple[list[dict], list[str]]:
    customer_desc = f"Bán cho người tiêu dùng {store_name}"
    rows, skipped = [], []
    for order in sorted(orders, key=lambda o: o["time"] or datetime.min):
        if not order["done"]:
            skipped.append(f"{order['label']} ({order['status']})")
            continue
        lines = [line for line in order["lines"] if line["net"] > 0]
        if not lines:
            skipped.append(f"{order['label']} (0đ)")
            continue

        voucher = vouchers.take()
        day = order["time"].replace(hour=0, minute=0, second=0, microsecond=0) if order["time"] else None
        for line in lines:
            name = line["name"].strip()
            mapped = item_map.get(item_key(name), {})
            if not mapped.get("code"):
                missing.add(name)
            amount, vat = split_vat(line["net"])
            unit_price = (Decimal(amount) / line["qty"]).quantize(Decimal("0.01"), ROUND_HALF_UP)
            rows.append({
                **FIXED,
                "Ngày hạch toán (*)": day,
                "Ngày chứng từ (*)": day,
                "Số chứng từ (*)": voucher,
                "Mã khách hàng": customer_code,
                "Tên khách hàng": customer_desc,
                "Diễn giải/Lý do nộp": customer_desc,
                "Mã dịch vụ (*)": mapped.get("code", ""),
                "Tên dịch vụ ": mapped.get("name") or name,
                "ĐVT": mapped.get("unit") or DEFAULT_UNIT,
                "Số lượng": line["qty"],
                "Đơn giá": int(unit_price) if unit_price == unit_price.to_integral() else float(unit_price),
                "Thành tiền": amount,
                "Tiền thuế GTGT": vat,
            })
    return rows, skipped


def write_misa_excel(path: str, rows: list[dict]) -> None:
    wb = Workbook()
    ws = _active_sheet(wb)
    ws.title = "Chứng từ bán hàng"
    ws.append(MISA_HEADERS)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DDEBF7")
    formats = {h: "dd/mm/yyyy" for h in DATE_COLS} | {h: "#,##0" for h in MONEY_COLS}
    formats["Đơn giá"] = "#,##0.##"
    for row in rows:
        ws.append([row.get(h, "") for h in MISA_HEADERS])
        for cell, header in zip(ws[ws.max_row], MISA_HEADERS):
            if header in formats:
                cell.number_format = formats[header]
    ws.freeze_panes = "A2"
    wb.save(path)


# ---------------------------------------------------------------------------
# Chạy
# ---------------------------------------------------------------------------
def export_source(source: dict, orders_by_store: dict[str, list[dict]], date: datetime,
                  vouchers: VoucherNumbers) -> None:
    item_map = load_item_map(ITEM_MAP_PATH)  # đọc lại mỗi nguồn: có món nguồn trước vừa thêm
    missing: set[str] = set()
    os.makedirs(source["out_dir"], exist_ok=True)

    for store_name in sorted(orders_by_store):
        tag = f"[{source['label']} {store_name}]"
        first = vouchers.peek()
        rows, skipped = build_rows(store_name, source["customer_codes"][store_name], orders_by_store[store_name],
                                   vouchers, item_map, missing)
        if skipped:
            print(f"{tag} Bỏ qua {len(skipped)} đơn: {', '.join(skipped)}")
        if not rows:
            print(f"{tag} Không có đơn để xuất MISA.")
            continue

        out = os.path.join(source["out_dir"], f"{date:%Y%m%d}_{store_name}_misa.xlsx")
        try:
            write_misa_excel(out, rows)
        except PermissionError:
            sys.exit(f"❌ Không ghi được {out} (đang mở trong Excel?). Đóng file rồi chạy lại.")
        total = sum(r["Thành tiền"] + r["Tiền thuế GTGT"] for r in rows)
        n_invoices = len({r["Số chứng từ (*)"] for r in rows})
        print(f"{tag} Saved: {out}  |  {n_invoices} đơn, {len(rows)} dòng, chứng từ {first} → "
              f"{vouchers.format(vouchers.next_number - 1)}, tổng gồm VAT {total:,}₫")

    add_missing_to_item_map(ITEM_MAP_PATH, _new_names(missing, item_map))
    if missing:
        print(f"⚠️ [{source['label']}] {len(missing)} món chưa có Mã hàng MISA (cột 'Mã dịch vụ (*)' "
              f"đang trống): điền trong {ITEM_MAP_PATH.name} rồi chạy lại.")


def main(date: datetime, start_voucher: str = DEFAULT_START_VOUCHER, source: str = "all") -> None:
    vouchers = VoucherNumbers(start_voucher)
    if source in ("all", "grab"):
        export_source(GRAB, load_grab(date), date, vouchers)
    if source in ("all", "shopee"):
        export_source(SHOPEE, load_shopee(date), date, vouchers)
    print(f"Số chứng từ kế tiếp: {vouchers.peek()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Tạo file nhập chứng từ MISA từ đơn GrabFood và ShopeeFood.")
    parser.add_argument("date", help="Ngày đơn, dạng yyyy-mm-dd (vd. 2026-12-15)")
    parser.add_argument("--start", default=DEFAULT_START_VOUCHER,
                        help=f"Số chứng từ đầu tiên (mặc định {DEFAULT_START_VOUCHER})")
    parser.add_argument("--source", choices=["all", "grab", "shopee"], default="all",
                        help="Nguồn đơn (mặc định all: Grab rồi Shopee)")
    args = parser.parse_args()
    main(datetime.strptime(args.date, "%Y-%m-%d"), args.start, args.source)

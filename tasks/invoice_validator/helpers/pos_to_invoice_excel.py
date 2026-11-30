#!/usr/bin/env python3
"""Convert a POS sales export (JSON) into the e-invoice import Excel template.

Usage:
    python pos_to_invoice_excel.py sales.json
    python pos_to_invoice_excel.py sales.json -o hoa_don_30112026.xlsx
    python pos_to_invoice_excel.py sales.json --include-invoiced

Requires: pip install openpyxl

Mapping rules
-------------
* One POS bill  -> one invoice (same "Số thứ tự hóa đơn" on every row).
* One bill item -> one row. Paid toppings are folded into the item's amount.
* POS prices include VAT, so VAT is backed out of each line:
      Thành tiền (pre-tax) = gross / (1 + rate)      Tiền thuế GTGT = gross - pre-tax
  Rounding is done per invoice and per VAT rate, so the invoice tax equals
  round(gross * rate / (100 + rate)) - the same figure the POS prints - and the
  rows always add up to the amount the customer paid.
* Đơn giá = Thành tiền / Số lượng (pre-tax unit price).
* Line vouchers are deducted from the line amount.
* Skipped: deleted bills, bills with a total of 0, and bills the POS already
  marked as invoiced (is_sync_vat = 1) unless --include-invoiced is given.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

# --------------------------------------------------------------------------- #
# Settings you may want to edit
# --------------------------------------------------------------------------- #
HEADERS = [
    "Số thứ tự hóa đơn (*)", "Ngày hóa đơn", "Tên đơn vị mua hàng", "Mã số thuế",
    "Địa chỉ", "Người mua hàng", "Email", "Số điện thoại", "Căn cước công dân",
    "Hình thức thanh toán (*)", "Thuế suất GTGT (%)", "Tiền thuế GTGT",
    "Tên hàng hóa/dịch vụ (*)", "ĐVT", "Số lượng", "Đơn giá", "Thành tiền",
]

VN_TZ = timezone(timedelta(hours=7))
DEFAULT_VAT_PERCENT = 8            # used only if a line has no vat_tax_rate
DEFAULT_BUYER_NAME = "Khách lẻ"    # bills without a customer name
REPEAT_BUYER_ON_EVERY_ROW = True   # False = buyer columns only on an invoice's first row

# POS unit_id -> unit shown on the invoice. Empty/unknown ids use DEFAULT_UNIT.
UNIT_MAP = {"COC": "Cốc"}
DEFAULT_UNIT = "Lần"

# Keyword found in the POS payment-method name (upper case) -> invoice payment type.
PAYMENT_KEYWORDS = [
    ("CASH", "TM"), ("TIỀN MẶT", "TM"),
    ("CHUYỂN KHOẢN", "CK"), ("QUẸT THẺ", "CK"), ("FOODAPP", "CK"),
]
DEFAULT_PAYMENT = "TM/CK"          # unknown method, or a bill paid with mixed methods


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def rhu(num: int, den: int) -> int:
    """Integer division rounded half up (non-negative numbers)."""
    return (2 * num + den) // (2 * den)


def clean(text) -> str:
    """Trim, collapse whitespace/newlines and fix JSON-escaped slashes."""
    return " ".join(str(text or "").replace("\\/", "/").split())


def norm_phone(raw) -> str:
    """'84826657868' -> '0826657868'."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if digits.startswith("84") and len(digits) >= 11:
        digits = "0" + digits[2:]
    return digits


def payment_type(bill: dict) -> str:
    found = set()
    for p in bill.get("sale_payment_method", []):
        name = str(p.get("payment_method_name") or "").upper()
        found.add(next((v for k, v in PAYMENT_KEYWORDS if k in name), DEFAULT_PAYMENT))
    return found.pop() if len(found) == 1 else DEFAULT_PAYMENT


def load_bills(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(data, dict):
        data = data.get("data", [data])
    if not isinstance(data, list):
        sys.exit(f"{path}: expected a JSON list of bills")
    return data


def select_bills(bills: list[dict], include_invoiced: bool):
    kept, skipped = [], {}
    for b in bills:
        if b.get("deleted"):
            reason = "deleted"
        elif int(b.get("total_amount") or 0) <= 0:
            reason = "total is 0 (fully voucher/points paid)"
        elif b.get("is_sync_vat") and not include_invoiced:
            reason = "already invoiced in POS (is_sync_vat = 1)"
        elif not any(not s.get("deleted") for s in b.get("sale_detail", [])):
            reason = "no items"
        else:
            kept.append(b)
            continue
        skipped.setdefault(reason, []).append(b["tran_no"])
    kept.sort(key=lambda b: (b["tran_date"], b["tran_no"]))
    return kept, skipped


def bill_lines(bill: dict) -> list[dict]:
    """One dict per item: gross (VAT-inclusive, after voucher) and VAT percent."""
    lines = []
    for s in bill["sale_detail"]:
        if s.get("deleted"):
            continue
        toppings = sum(t.get("amount") or 0 for t in s.get("toppings", []) if not t.get("deleted"))
        gross = int(round(s["amount"] + toppings - (s.get("voucher_amount") or 0)))
        rate = s.get("vat_tax_rate")
        if rate is None:
            rate = bill.get("vat_extra")
        qty = s["quantity"]
        lines.append({
            "name": clean(s["item_name"]),
            "unit": UNIT_MAP.get(s.get("unit_id") or "", DEFAULT_UNIT),
            "qty": int(qty) if float(qty).is_integer() else qty,
            "gross": gross,
            "rate": DEFAULT_VAT_PERCENT if rate is None else int(round(rate * 100)),
        })
    return lines


def split_vat(lines: list[dict]) -> None:
    """Back VAT out of VAT-inclusive amounts; adds 'pretax' and 'tax' to each line."""
    by_rate: dict[int, list[dict]] = {}
    for ln in lines:
        by_rate.setdefault(ln["rate"], []).append(ln)
    for rate, group in by_rate.items():
        gross_total = sum(ln["gross"] for ln in group)
        pretax_total = gross_total - rhu(gross_total * rate, 100 + rate)
        for ln in group:
            ln["pretax"] = rhu(ln["gross"] * 100, 100 + rate)
        # push any rounding difference onto the largest line
        max(group, key=lambda ln: ln["gross"])["pretax"] += pretax_total - sum(ln["pretax"] for ln in group)
        for ln in group:
            ln["tax"] = ln["gross"] - ln["pretax"]


def build_rows(bills: list[dict]):
    rows, warnings = [], []
    for seq, bill in enumerate(bills, start=1):
        lines = bill_lines(bill)
        split_vat(lines)

        gross_sum = sum(ln["gross"] for ln in lines)
        if gross_sum != int(bill["total_amount"]):
            warnings.append(f"bill {bill['tran_no']}: items add up to {gross_sum:,} "
                            f"but the bill total is {int(bill['total_amount']):,}")

        e = bill.get("extra_data") or {}
        buyer = [
            "",                                                    # Tên đơn vị mua hàng
            "",                                                    # Mã số thuế
            clean(e.get("customer_address")),                      # Địa chỉ
            clean(e.get("customer_name")) or DEFAULT_BUYER_NAME,   # Người mua hàng
            clean(e.get("customer_email")),                        # Email
            norm_phone(e.get("customer_phone")),                   # Số điện thoại
            "",                                                    # Căn cước công dân
        ]
        blank_buyer = [""] * len(buyer)
        invoice_date = datetime.fromtimestamp(bill["tran_date"] / 1000, VN_TZ).date()
        pay = payment_type(bill)

        for i, ln in enumerate(lines):
            show_buyer = REPEAT_BUYER_ON_EVERY_ROW or i == 0
            rows.append([
                seq, invoice_date, *(buyer if show_buyer else blank_buyer), pay,
                ln["rate"], ln["tax"], ln["name"], ln["unit"], ln["qty"],
                round(ln["pretax"] / ln["qty"], 2) if ln["qty"] else 0, ln["pretax"],
            ])
    return rows, warnings


# --------------------------------------------------------------------------- #
# Excel output
# --------------------------------------------------------------------------- #
# column index (1-based) -> (width, number format)
COLUMN_STYLE = {
    1: (12, "0"), 2: (13, "dd/mm/yyyy"), 3: (24, "@"), 4: (14, "@"), 5: (34, "@"),
    6: (24, "@"), 7: (22, "@"), 8: (15, "@"), 9: (18, "@"), 10: (14, "@"),
    11: (12, "0"), 12: (14, "#,##0"), 13: (30, "@"), 14: (8, "@"), 15: (10, "0"),
    16: (14, "#,##0.00"), 17: (14, "#,##0"),
}


def write_excel(rows: list[list], path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(HEADERS)
    for row in rows:
        ws.append(row)

    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DDEBF7")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    ws.row_dimensions[1].height = 32

    for col, (width, fmt) in COLUMN_STYLE.items():
        ws.column_dimensions[get_column_letter(col)].width = width
        for r in range(2, ws.max_row + 1):
            cell = ws.cell(row=r, column=col)
            if cell.data_type == "f":          # never let customer text become a formula
                cell.data_type = "s"
            cell.number_format = fmt
            cell.border = border

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    wb.save(path)


# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="POS sales JSON -> e-invoice import Excel")
    ap.add_argument("input", type=Path, help="POS export (JSON, .json or .txt)")
    ap.add_argument("-o", "--output", type=Path,
                    help="output .xlsx (default: <input>_invoices.xlsx)")
    ap.add_argument("--include-invoiced", action="store_true",
                    help="also export bills the POS already marked as invoiced")
    args = ap.parse_args(argv)

    bills = load_bills(args.input)
    kept, skipped = select_bills(bills, args.include_invoiced)
    rows, warnings = build_rows(kept)
    output = args.output or args.input.with_name(args.input.stem + "_invoices.xlsx")
    write_excel(rows, output)

    print(f"Bills read      : {len(bills)}")
    for reason, trans in skipped.items():
        print(f"  skipped {len(trans):>3} : {reason}  {', '.join(trans)}")
    print(f"Invoices written: {len(kept)}  ({len(rows)} rows)")
    print(f"Total pre-tax   : {sum(r[16] for r in rows):,.0f}")
    print(f"Total VAT       : {sum(r[11] for r in rows):,.0f}")
    print(f"Total payable   : {sum(r[16] + r[11] for r in rows):,.0f}")
    for w in warnings:
        print("WARNING:", w)
    print(f"Saved -> {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

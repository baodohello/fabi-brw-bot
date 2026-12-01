#!/usr/bin/env python3
"""Convert a POS sales export (JSON) into the e-invoice import Excel template.

Usage:
    python pos_to_invoice_excel.py sales.json
    python pos_to_invoice_excel.py sales.json -o hoa_don_30112026.xlsx
    python pos_to_invoice_excel.py sales.json --include-invoiced
    python pos_to_invoice_excel.py sales.json --recalc-vat

Requires: pip install openpyxl

Mapping rules
-------------
* One POS bill  -> one invoice (same "Số thứ tự hóa đơn" on every row).
* One bill item -> one row. Paid toppings are added to the drink's price (one row per
  drink); free toppings (0 VND) add nothing. Set MERGE_TOPPINGS_INTO_DRINK = False to
  list every paid topping as its own row instead.
* Invoice date, payment type and the buyer columns are written on the first row of each
  invoice only (see the REPEAT_* settings below).
* POS prices include VAT, so every row is priced before VAT:  Thành tiền = gross / (1 + rate).
* VAT is per invoice, not per item: Thuế suất GTGT and Tiền thuế GTGT are written once, on
  the first row of each invoice.
* Whole VND: the e-invoice system (MISA) keeps Thành tiền and Tiền thuế GTGT as whole VND
  and Đơn giá with 2 decimals, so the file is written that way already (AMOUNT_DECIMALS,
  PRICE_DECIMALS) and what you see in Excel is exactly what MISA will show.
  Tiền thuế GTGT = the VAT contained in the invoice's POS amount, rounded to whole VND
  (the same way the POS does it); the rows' Thành tiền are rounded so that
  sum of Thành tiền + Tiền thuế GTGT = the POS amount paid, to the dong.
  Because of whole-VND rounding the VAT can differ from rate x sum of Thành tiền by < 1 VND,
  and MISA then shows its "Tổng tiền thuế GTGT khác (Tiền hàng - Chiết khấu) * Thuế suất" warning
  (answer "Không" to keep the file's VAT).
* RECALC_VAT_FROM_THANH_TIEN = True (or --recalc-vat) does what MISA does instead:
  Thành tiền = the pre-VAT amount rounded to whole VND, VAT = rate x sum of Thành tiền.
  No MISA warning, but an invoice total can be 1 VND above/below the POS amount
  (listed in the summary at the end).
* Đơn giá = Thành tiền / Số lượng (before VAT).
* Amounts are what the customer pays: promo discounts (e.g. a free upsize), line vouchers
  and bill-level discounts (e.g. a member-points voucher, which the POS splits onto the drinks
  and toppings) are already deducted. If a bill discount was NOT split onto the items, the
  leftover is spread over the rows pro rata and reported in the summary.
* Extra last column "Giờ hóa đơn" = time of the bill (hh:mm:ss, Vietnam time).
* Skipped: deleted bills, bills with a total of 0, and bills the POS already
  marked as invoiced (is_sync_vat = 1) unless --include-invoiced is given.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import cast

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

# --------------------------------------------------------------------------- #
# Settings you may want to edit
# --------------------------------------------------------------------------- #
HEADERS = [
    "Số thứ tự hóa đơn (*)", "Ngày hóa đơn", "Tên đơn vị mua hàng", "Mã số thuế",
    "Địa chỉ", "Người mua hàng", "Email", "Số điện thoại", "Căn cước công dân",
    "Hình thức thanh toán (*)", "Thuế suất GTGT (%)", "Tiền thuế GTGT",
    "Tên hàng hóa/dịch vụ (*)", "ĐVT", "Số lượng", "Đơn giá", "Thành tiền",
]
# Extra column appended AFTER the template's 17 columns, so none of them move.
TIME_HEADER = "Giờ hóa đơn"

VN_TZ = timezone(timedelta(hours=7))
DEFAULT_VAT_PERCENT = 8            # used only if a line has no vat_tax_rate
DEFAULT_BUYER_NAME = "Bán cho người tiêu dùng"    # bills without a customer name
REPEAT_BUYER_ON_EVERY_ROW = False   # False = buyer columns only on an invoice's first row
REPEAT_PAYMENT_ON_EVERY_ROW = False  # False = Hình thức thanh toán only on an invoice's first row
REPEAT_DATE_ON_EVERY_ROW = False     # False = Ngày hóa đơn only on an invoice's first row
MERGE_TOPPINGS_INTO_DRINK = True   # True: paid toppings are added to the drink's price; False: own rows
RECALC_VAT_FROM_THANH_TIEN = True  # False: invoice total = POS amount, VAT = VAT contained in it (MISA may warn, 1 VND)
                                    # True : VAT = rate x sum of Thành tiền (what MISA recalculates: no warning,
                                    #        but the invoice total can be 1 VND away from the POS amount)
                                    # also switchable on the command line with --recalc-vat
AMOUNT_DECIMALS = 0                # Thành tiền and Tiền thuế GTGT: whole VND (what MISA keeps)
PRICE_DECIMALS = 2                 # Đơn giá (what MISA keeps)

# POS unit_id -> unit shown on the invoice. Empty/unknown ids use DEFAULT_UNIT.
UNIT_MAP = {"COC": "Cốc"}
DEFAULT_UNIT = "Cốc"

# Keyword found in the POS payment-method name (upper case) -> invoice payment type.
PAYMENT_KEYWORDS = [
    ("CASH", "TM"), ("TIỀN MẶT", "TM"),
    ("CHUYỂN KHOẢN", "CK"), ("QUẸT THẺ", "CK"), ("FOODAPP", "CK"),
]
DEFAULT_PAYMENT = "TM/CK"          # unknown method, or a bill paid with mixed methods


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def q(value: Decimal, places: int = AMOUNT_DECIMALS) -> Decimal:
    """Round half up to the given number of decimal places."""
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def xl(value: Decimal) -> int | float:
    """Decimal -> plain Excel number (whole numbers are written as int)."""
    return int(value) if value == value.to_integral_value() else float(value)


def clean(text) -> str:
    """Trim, collapse whitespace/newlines and fix JSON-escaped slashes."""
    return " ".join(str(text or "").replace("\\/", "/").split())


def norm_phone(raw) -> str:
    """'84826657868' -> '0826657868'."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if digits.startswith("84") and len(digits) >= 11:
        digits = "0" + digits[2:]
    return digits


# def payment_type(bill: dict) -> str:
#     """Return the invoice payment type for a bill. If the bill has multiple payment methods,"""
#     found = set()
#     for p in bill.get("sale_payment_method", []):
#         name = str(p.get("payment_method_name") or "").upper()
#         found.add(next((v for k, v in PAYMENT_KEYWORDS if k in name), DEFAULT_PAYMENT))
#     return found.pop() if len(found) == 1 else DEFAULT_PAYMENT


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


def make_line(item: dict, gross: int, fallback_percent: int) -> dict:
    """One invoice row. 'gross' is the VAT-inclusive amount the customer pays for it."""
    rate = item.get("vat_tax_rate")             # POS stores 0.08, the invoice wants 8
    qty = item["quantity"]
    return {
        "name": clean(item["item_name"]),
        "unit": UNIT_MAP.get(item.get("unit_id") or "", DEFAULT_UNIT),
        "qty": int(qty) if float(qty).is_integer() else qty,
        "gross": gross,
        "rate": fallback_percent if rate is None else int(round(rate * 100)),
    }


def bill_lines(bill: dict) -> list[dict]:
    """Rows of a bill: one per drink (after voucher), with its paid toppings added to it
    or, if MERGE_TOPPINGS_INTO_DRINK is False, listed as rows right below it."""
    vat_extra = bill.get("vat_extra")
    bill_percent = DEFAULT_VAT_PERCENT if vat_extra is None else int(round(vat_extra * 100))
    lines = []
    for s in bill["sale_detail"]:
        if s.get("deleted"):
            continue
        paid = [t for t in s.get("toppings", []) if not t.get("deleted") and t.get("amount")]
        gross = net_amount(s)
        if MERGE_TOPPINGS_INTO_DRINK:
            gross += sum(net_amount(t) for t in paid)
        drink = make_line(s, int(round(gross)), bill_percent)
        lines.append(drink)
        if not MERGE_TOPPINGS_INTO_DRINK:
            lines += [make_line(t, int(round(net_amount(t))), drink["rate"]) for t in paid]
    return lines


def net_amount(item: dict) -> float:
    """What the customer pays for a drink or topping: its amount minus the voucher / bill
    discount the POS has already split onto it (voucher_amount)."""
    return item["amount"] - (item.get("voucher_amount") or 0)


def spread_bill_discount(lines: list[dict], total: int) -> int:
    """Safety net: if the rows still add up to more than the bill total, a bill-level discount
    was not split onto the items by the POS. Take the difference off the rows pro rata to their
    amount (whole VND, largest fractions first). Returns the VND spread (0 = nothing to do)."""
    weight = sum(ln["gross"] for ln in lines)
    gap = weight - total
    if gap <= 0 or weight <= 0:
        return 0
    shares = [gap * ln["gross"] // weight for ln in lines]
    order = sorted(range(len(lines)), key=lambda i: (-(gap * lines[i]["gross"] % weight), i))
    for i in order[:gap - sum(shares)]:
        shares[i] += 1
    for ln, share in zip(lines, shares):
        ln["gross"] -= share
    return gap


def price_lines(lines: list[dict]) -> tuple[int, Decimal]:
    """Per row: Thành tiền = gross before VAT, Đơn giá = Thành tiền / qty.
    Returns the invoice's VAT rate and VAT amount.

    Everything is whole VND (AMOUNT_DECIMALS). Two ways to settle the rounding:
      default (RECALC_VAT_FROM_THANH_TIEN = False), the invoice adds up to the POS amount:
        VAT            = VAT contained in the gross amount (gross x rate / (100 + rate)), rounded
        sum Thành tiền = gross - VAT
      recalc (True), what MISA recalculates:
        sum Thành tiền = the exact pre-VAT amount, rounded
        VAT            = rate x sum Thành tiền, rounded
    The rounded Thành tiền of the rows are made to add up to the sum above: every row is
    rounded down, then the missing dongs go to the rows with the largest fractions."""
    unit = Decimal(1).scaleb(-AMOUNT_DECIMALS)
    vat_total = Decimal(0)
    for rate in sorted({ln["rate"] for ln in lines}):
        group = [ln for ln in lines if ln["rate"] == rate]
        gross = sum((Decimal(ln["gross"]) for ln in group), Decimal(0))
        exact = [Decimal(ln["gross"]) * 100 / (100 + rate) for ln in group]
        if RECALC_VAT_FROM_THANH_TIEN:
            base = q(sum(exact, Decimal(0)))                # sum of Thành tiền
            vat = q(base * rate / 100)
        else:
            vat = q(gross * rate / (100 + rate))
            base = gross - vat
        floors = [(e / unit).to_integral_value(rounding=ROUND_FLOOR) * unit for e in exact]
        for ln, floor in zip(group, floors):
            ln["amount"] = floor
        missing = int((base - sum(floors, Decimal(0))) / unit)             # units still to hand out
        by_fraction = sorted(range(len(group)), key=lambda i: (floors[i] - exact[i], i))
        for i in by_fraction[:max(0, min(missing, len(group)))]:
            group[i]["amount"] += unit
        leftover = base - sum((ln["amount"] for ln in group), Decimal(0))
        if leftover:                                                      # not expected; keep the sum exact
            max(group, key=lambda ln: ln["amount"])["amount"] += leftover
        vat_total += vat
    for ln in lines:
        ln["price"] = q(ln["amount"] / Decimal(str(ln["qty"])), PRICE_DECIMALS) if ln["qty"] else Decimal(0)
    return lines[0]["rate"], vat_total


def build_rows(bills: list[dict]):
    rows, warnings, rounding = [], [], []
    for seq, bill in enumerate(bills, start=1):
        lines = bill_lines(bill)
        spread = spread_bill_discount(lines, int(bill["total_amount"]))
        if spread:
            warnings.append(f"bill {bill['tran_no']}: {spread:,} of bill-level discount was not on the "
                            f"items, so it was spread over the rows pro rata")
        vat_rate, vat_amount = price_lines(lines)
        for ln in lines:      # MISA may recompute Thành tiền = Đơn giá x Số lượng from the rounded Đơn giá
            if q(ln["price"] * Decimal(str(ln["qty"]))) != ln["amount"]:
                warnings.append(f"bill {bill['tran_no']}: {ln['name']}: Đơn giá x Số lượng = "
                                f"{q(ln['price'] * Decimal(str(ln['qty']))):,} but Thành tiền = {ln['amount']:,}")
        if len({ln["rate"] for ln in lines}) > 1:
            warnings.append(f"bill {bill['tran_no']}: items have different VAT rates, "
                            f"but the invoice shows one rate ({vat_rate}%)")

        gross_sum = sum(ln["gross"] for ln in lines)
        if gross_sum != int(bill["total_amount"]):
            warnings.append(f"bill {bill['tran_no']}: items add up to {gross_sum:,} "
                            f"but the bill total is {int(bill['total_amount']):,}")
        invoice_total = sum((ln["amount"] for ln in lines), Decimal(0)) + vat_amount
        diff = invoice_total - int(bill["total_amount"])
        if diff:
            rounding.append((bill["tran_no"], diff))

        e = bill.get("extra_data") or {}
        buyer = [
            "",                                                    # Tên đơn vị mua hàng
            "",                                                    # Mã số thuế
            "", #clean(e.get("customer_address")),                      # Địa chỉ
            DEFAULT_BUYER_NAME,  #clean(e.get("customer_name")) or DEFAULT_BUYER_NAME,   # Người mua hàng
            "",    #clean(e.get("customer_email")),                        # Email
            "",   #norm_phone(e.get("customer_phone")),                   # Số điện thoại
            "",                                                    # Căn cước công dân
        ]
        blank_buyer = [""] * len(buyer)
        invoice_dt = datetime.fromtimestamp(bill["tran_date"] / 1000, VN_TZ)
        invoice_date = invoice_dt.date()
        invoice_time = invoice_dt.time().replace(microsecond=0)
        pay = DEFAULT_PAYMENT  #payment_type(bill)

        for i, ln in enumerate(lines):
            show_buyer = REPEAT_BUYER_ON_EVERY_ROW or i == 0
            show_pay = REPEAT_PAYMENT_ON_EVERY_ROW or i == 0
            show_date = REPEAT_DATE_ON_EVERY_ROW or i == 0
            rows.append([
                seq, invoice_date if show_date else "", *(buyer if show_buyer else blank_buyer),
                pay if show_pay else "",
                vat_rate if i == 0 else "", xl(vat_amount) if i == 0 else "",      # per invoice
                ln["name"], ln["unit"], ln["qty"],
                xl(ln["price"]), xl(ln["amount"]),
                invoice_time,
            ])
    return rows, warnings, rounding


# --------------------------------------------------------------------------- #
# Excel output
# --------------------------------------------------------------------------- #
AMOUNT_FMT = "#,##0" + ("." + "0" * AMOUNT_DECIMALS if AMOUNT_DECIMALS else "")   # e.g. #,##0
PRICE_FMT = "#,##0" + ("." + "0" * PRICE_DECIMALS if PRICE_DECIMALS else "")      # e.g. #,##0.00
# column index (1-based) -> (width, number format)
COLUMN_STYLE = {
    1: (12, "0"), 2: (13, "dd/mm/yyyy"), 3: (24, "@"), 4: (14, "@"), 5: (34, "@"),
    6: (24, "@"), 7: (22, "@"), 8: (15, "@"), 9: (18, "@"), 10: (14, "@"),
    11: (12, "0"), 12: (16, AMOUNT_FMT), 13: (30, "@"), 14: (8, "@"), 15: (10, "General"),
    16: (16, PRICE_FMT), 17: (18, AMOUNT_FMT), 18: (13, "hh:mm:ss"),
}


def write_excel(rows: list[list], path: Path) -> None:
    wb = Workbook()
    ws = cast(Worksheet, wb.active)   # a new Workbook always has one active sheet
    ws.title = "Sheet1"
    ws.append(HEADERS + [TIME_HEADER])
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
    ap.add_argument("--recalc-vat", action="store_true",
                    help="VAT = rate x sum of Thành tiền (as MISA recalculates); "
                         "invoice totals may then differ from the POS amount by 1 VND")
    args = ap.parse_args(argv)
    if args.recalc_vat:
        global RECALC_VAT_FROM_THANH_TIEN
        RECALC_VAT_FROM_THANH_TIEN = True

    bills = load_bills(args.input)
    kept, skipped = select_bills(bills, args.include_invoiced)
    rows, warnings, rounding = build_rows(kept)
    output = args.output or args.input.with_name(args.input.stem + "_invoices.xlsx")
    write_excel(rows, output)

    print(f"Bills read      : {len(bills)}")
    for reason, trans in skipped.items():
        print(f"  skipped {len(trans):>3} : {reason}  {', '.join(trans)}")
    print(f"Invoices written: {len(kept)}  ({len(rows)} rows)")
    vat = sum(r[11] for r in rows if r[11] != "")      # VAT is only on each invoice's first row
    amounts = sum(r[16] for r in rows)                 # Thành tiền (before VAT)
    paid = sum(int(b["total_amount"]) for b in kept)
    print(f"Total pre-tax   : {amounts:,.{AMOUNT_DECIMALS}f}")
    print(f"Total VAT       : {vat:,.{AMOUNT_DECIMALS}f}")
    print(f"Total invoiced  : {amounts + vat:,.{AMOUNT_DECIMALS}f}   (POS amount paid: {paid:,})")
    if rounding:
        print("Invoices whose total differs from the POS amount: "
              + ", ".join(f"{no} ({d:+f})" for no, d in rounding))
    for w in warnings:
        print("WARNING:", w)
    print(f"Saved -> {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
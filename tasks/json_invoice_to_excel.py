#!/usr/bin/env python3
"""Convert a POS sales export (JSON) into the e-invoice import Excel template (MISA meInvoice).

    python pos_to_invoice_excel.py sales.json [-o out.xlsx] [--include-invoiced] [--pos-total] [--buyer-name "..."]

Requires: pip install openpyxl

* One POS bill = one invoice; one row per drink. Paid toppings are added to the drink's price
  (MERGE_TOPPINGS_INTO_DRINK), free toppings add nothing.
* Amounts are what the customer paid: item vouchers and bill discounts (which the POS splits
  onto the drinks/toppings) are deducted. A bill discount NOT split onto the items is spread
  over the rows pro rata and reported.
* POS prices include VAT, so rows are priced before VAT. Thành tiền and VAT are whole VND and
  Đơn giá has 2 decimals, which is what MISA keeps.
* Date, payment type, buyer, VAT rate and VAT amount are on the invoice's first row only.
* VAT amount, two modes:
    default      VAT = rate x sum of Thành tiền, as MISA recalculates it. No MISA warning, but an
                 invoice total can be 1 VND off the POS amount (listed in the summary).
    --pos-total  invoice total = POS amount, VAT = the VAT contained in it. MISA may show its
                 1 VND "Tiền thuế GTGT khác (Tiền hàng - Chiết khấu) * Thuế suất" warning: answer "Không".
* Skipped: deleted bills, bills with total 0, bills already invoiced (is_sync_vat = 1)
  unless --include-invoiced.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from fractions import Fraction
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
    "Giờ hóa đơn",                      # extra column after the template's 17
]
VN_TZ = timezone(timedelta(hours=7))
DEFAULT_VAT_PERCENT = 8             # used only if a bill/line has no VAT rate
DEFAULT_BUYER_NAME = "Bán cho người tiêu dùng"
DEFAULT_PAYMENT = "TM/CK"
MERGE_TOPPINGS_INTO_DRINK = True    # False: every paid topping gets its own row
RECALC_VAT = True                   # False = same as --pos-total
PRICE_DECIMALS = 2                  # Đơn giá decimals (Thành tiền and VAT are whole VND)
UNIT_MAP = {"COC": "Cốc"}           # POS unit_id -> invoice unit
DEFAULT_UNIT = "Cốc"


# --------------------------------------------------------------------------- #
# Rounding helpers (exact fractions, so there is no floating-point noise)
# --------------------------------------------------------------------------- #
def rnd(x: Fraction, places: int = 0) -> Fraction:
    """Round half up."""
    scale = 10 ** places
    return Fraction(math.floor(x * scale + Fraction(1, 2)), scale)


def xl(x: Fraction) -> int | float:
    """Plain Excel number (whole numbers as int)."""
    return int(x) if x.denominator == 1 else float(x)


def round_to_total(values: list[Fraction], total: int) -> list[int]:
    """Whole numbers close to `values` that add up to exactly `total`: round every value
    down, then give the missing units to the values with the largest fractions."""
    parts = [math.floor(v) for v in values]
    by_fraction = sorted(range(len(values)), key=lambda i: (parts[i] - values[i], i))
    for i in by_fraction[:max(0, min(total - sum(parts), len(values)))]:
        parts[i] += 1
    parts[parts.index(max(parts))] += total - sum(parts)      # not expected; keeps the sum exact
    return parts


# --------------------------------------------------------------------------- #
# Reading the POS data
# --------------------------------------------------------------------------- #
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
        elif all(s.get("deleted") for s in b.get("sale_detail", [])):
            reason = "no items"
        else:
            kept.append(b)
            continue
        skipped.setdefault(reason, []).append(b["tran_no"])
    kept.sort(key=lambda b: (b["tran_date"], b["tran_no"]))
    return kept, skipped


def net_amount(item: dict) -> float:
    """What the customer pays for a drink or topping: its amount minus the voucher / bill
    discount the POS has already split onto it (voucher_amount)."""
    return item["amount"] - (item.get("voucher_amount") or 0)


def make_line(item: dict, gross: float, fallback_percent: int) -> dict:
    """One invoice row. 'gross' is the VAT-inclusive amount the customer pays for it."""
    rate, qty = item.get("vat_tax_rate"), item["quantity"]      # POS stores the rate as 0.08
    return {
        "name": " ".join(str(item["item_name"] or "").replace("\\/", "/").split()),
        "unit": UNIT_MAP.get(item.get("unit_id") or "", DEFAULT_UNIT),
        "qty": int(qty) if float(qty).is_integer() else qty,
        "gross": round(gross),
        "rate": fallback_percent if rate is None else round(rate * 100),
    }


def bill_lines(bill: dict) -> list[dict]:
    """Rows of a bill: one per drink, with its paid toppings added (or listed below it)."""
    vat_extra = bill.get("vat_extra")
    percent = DEFAULT_VAT_PERCENT if vat_extra is None else round(vat_extra * 100)
    lines = []
    for s in bill["sale_detail"]:
        if s.get("deleted"):
            continue
        toppings = [t for t in s.get("toppings", []) if not t.get("deleted") and t.get("amount")]
        gross = net_amount(s)
        if MERGE_TOPPINGS_INTO_DRINK:
            gross += sum(net_amount(t) for t in toppings)
        lines.append(make_line(s, gross, percent))
        if not MERGE_TOPPINGS_INTO_DRINK:
            lines += [make_line(t, net_amount(t), lines[-1]["rate"]) for t in toppings]
    return lines


def spread_bill_discount(lines: list[dict], total: int) -> int:
    """Safety net: if the rows add up to more than the bill total, a bill-level discount was
    not split onto the items. Take the difference off the rows pro rata to their amount.
    Returns the VND spread (0 = nothing to do)."""
    weight = sum(ln["gross"] for ln in lines)
    gap = weight - total
    if gap <= 0 or weight <= 0:
        return 0
    shares = round_to_total([Fraction(gap * ln["gross"], weight) for ln in lines], gap)
    for ln, share in zip(lines, shares):
        ln["gross"] -= share
    return gap


# --------------------------------------------------------------------------- #
# Pricing
# --------------------------------------------------------------------------- #
def price_lines(lines: list[dict], recalc: bool) -> tuple[int, int]:
    """Fill each row's Thành tiền ("amount") and Đơn giá ("price", before VAT).
    Returns the invoice's VAT rate and VAT amount."""
    vat_total = 0
    for rate in sorted({ln["rate"] for ln in lines}):
        group = [ln for ln in lines if ln["rate"] == rate]
        exact = [Fraction(ln["gross"] * 100, 100 + rate) for ln in group]       # before VAT
        if recalc:                                       # VAT = rate x Thành tiền, as MISA does
            base = int(rnd(sum(exact, Fraction(0))))
            vat = int(rnd(base * Fraction(rate, 100)))
        else:                                            # keep the POS amount: VAT = VAT inside it
            gross = sum(ln["gross"] for ln in group)
            vat = int(rnd(Fraction(gross * rate, 100 + rate)))
            base = gross - vat
        for ln, amount in zip(group, round_to_total(exact, base)):
            ln["amount"] = amount
        vat_total += vat
    for ln in lines:
        qty = Fraction(str(ln["qty"]))
        ln["price"] = rnd(ln["amount"] / qty, PRICE_DECIMALS) if qty else Fraction(0)
    return lines[0]["rate"], vat_total


def build_rows(bills: list[dict], recalc: bool = RECALC_VAT, buyer_name: str = DEFAULT_BUYER_NAME):
    rows, warnings, off_by = [], [], []
    for seq, bill in enumerate(bills, start=1):
        no, total = bill["tran_no"], int(bill["total_amount"])
        lines = bill_lines(bill)
        if spread := spread_bill_discount(lines, total):
            warnings.append(f"bill {no}: {spread:,} of bill-level discount was not on the items, "
                            f"so it was spread over the rows pro rata")
        vat_rate, vat = price_lines(lines, recalc)

        for ln in lines:      # MISA may recompute Thành tiền = Đơn giá x Số lượng from the rounded Đơn giá
            if rnd(ln["price"] * Fraction(str(ln["qty"]))) != ln["amount"]:
                warnings.append(f"bill {no}: {ln['name']}: Đơn giá x Số lượng does not give Thành tiền {ln['amount']:,}")
        if len({ln["rate"] for ln in lines}) > 1:
            warnings.append(f"bill {no}: items have different VAT rates, but the invoice shows one rate ({vat_rate}%)")
        if (items := sum(ln["gross"] for ln in lines)) != total:
            warnings.append(f"bill {no}: items add up to {items:,} but the bill total is {total:,}")
        if diff := sum(ln["amount"] for ln in lines) + vat - total:
            off_by.append((no, diff))

        when = datetime.fromtimestamp(bill["tran_date"] / 1000, VN_TZ)
        # date, buyer (7 columns), payment, VAT rate, VAT amount: first row only
        first = [when.date(), "", "", "", buyer_name, "", "", "", DEFAULT_PAYMENT, vat_rate, vat]
        for i, ln in enumerate(lines):
            rows.append([seq, *(first if i == 0 else [""] * len(first)),
                         ln["name"], ln["unit"], ln["qty"], xl(ln["price"]), ln["amount"],
                         when.time().replace(microsecond=0)])
    return rows, warnings, off_by


# --------------------------------------------------------------------------- #
# Excel output
# --------------------------------------------------------------------------- #
AMOUNT_FMT = "#,##0"
PRICE_FMT = "#,##0." + "0" * PRICE_DECIMALS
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
    ws.append(HEADERS)
    for row in rows:
        ws.append(row)

    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DDEBF7")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[1].height = 32

    for col, (width, fmt) in COLUMN_STYLE.items():
        ws.column_dimensions[get_column_letter(col)].width = width
        for r in range(1, ws.max_row + 1):
            cell = ws.cell(row=r, column=col)
            if cell.data_type == "f":          # never let item text become a formula
                cell.data_type = "s"
            cell.border = border
            if r > 1:
                cell.number_format = fmt

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    wb.save(path)


# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="POS sales JSON -> e-invoice import Excel")
    ap.add_argument("input", type=Path, help="POS export (JSON, .json or .txt)")
    ap.add_argument("-o", "--output", type=Path, help="output .xlsx (default: <input>_invoices.xlsx)")
    ap.add_argument("--include-invoiced", action="store_true",
                    help="also export bills the POS already marked as invoiced")
    ap.add_argument("--pos-total", action="store_true",
                    help="keep every invoice total equal to the POS amount (VAT may differ from "
                         "rate x Thành tiền by 1 VND, which MISA warns about)")
    ap.add_argument("--buyer-name", default=DEFAULT_BUYER_NAME,
                    help=f"text for the 'Người mua hàng' column (default: {DEFAULT_BUYER_NAME})")
    args = ap.parse_args(argv)

    bills = load_bills(args.input)
    kept, skipped = select_bills(bills, args.include_invoiced)
    rows, warnings, off_by = build_rows(kept, RECALC_VAT and not args.pos_total, args.buyer_name)
    output = args.output or args.input.with_name(args.input.stem + "_invoices.xlsx")
    write_excel(rows, output)

    amounts = sum(r[16] for r in rows)                          # Thành tiền (before VAT)
    vat = sum(r[11] for r in rows if r[11] != "")               # VAT: first row of each invoice
    print(f"Bills read      : {len(bills)}")
    for reason, nos in skipped.items():
        print(f"  skipped {len(nos):>3} : {reason}  {', '.join(nos)}")
    print(f"Invoices written: {len(kept)}  ({len(rows)} rows)")
    print(f"Total pre-tax   : {amounts:,}")
    print(f"Total VAT       : {vat:,}")
    print(f"Total invoiced  : {amounts + vat:,}   (POS amount paid: {sum(int(b['total_amount']) for b in kept):,})")
    if off_by:
        print("Invoices whose total differs from the POS amount: "
              + ", ".join(f"{no} ({d:+})" for no, d in off_by))
    for w in warnings:
        print("WARNING:", w)
    print(f"Saved -> {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
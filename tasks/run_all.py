"""Chạy tất cả tác vụ (báo cáo + đổi tài khoản ngân hàng) trong MỘT chương trình, lần lượt từng cái.

Toàn bộ lịch chạy nằm trong JOBS bên dưới. Các file trong tasks/ chỉ là tác vụ, chạy khi được gọi.
Chạy từ thư mục gốc dự án (fabi-brw-bot):  python -m tasks.run_all   (hoặc start_run_all.bat)
"""

import os
import time
from pathlib import Path

import schedule

os.chdir(Path(__file__).resolve().parent.parent)  # để ./downloads luôn nằm trong thư mục dự án

from tasks import fabi_4_report, fabi_sale_report
from tasks import fabi_bank_switcher as bank
from utils import get_gf_inv

# Giờ HH:MM theo đồng hồ máy. Thêm / bớt / đổi giờ tại đây.

# Báo cáo: chạy MỖI NGÀY
REPORT_JOBS = [
    ("08:00", fabi_4_report.main),
    ("17:00", fabi_sale_report.main),
    ("20:00", get_gf_inv.main),
]

# Đổi tài khoản nhận tiền (OANH | NUTRI) cho mọi cửa hàng: chạy thứ Hai–thứ Sáu
BANK_JOBS = [
    ("06:00", "OANH"),
    ("09:00", "NUTRI"),
    ("12:00", "OANH"),
    ("13:30", "NUTRI"),
    ("16:30", "OANH"),
]


if __name__ == "__main__":
    for at, job in REPORT_JOBS:
        schedule.every().day.at(at).do(job)
        print(f"⏳ {at}  {job.__module__.split('.')[-1]}  (mỗi ngày)")

    for at, account in BANK_JOBS:
        schedule.every().monday.at(at).do(bank.main, account)
        schedule.every().tuesday.at(at).do(bank.main, account)
        schedule.every().wednesday.at(at).do(bank.main, account)
        schedule.every().thursday.at(at).do(bank.main, account)
        schedule.every().friday.at(at).do(bank.main, account)
        print(f"⏳ {at}  bank switcher {account}  (thứ Hai–thứ Sáu)")

    nxt = schedule.next_run()
    if nxt:
        print(f"   Lượt kế tiếp: {nxt:%Y-%m-%d %H:%M}. Nhấn Ctrl+C để dừng.")

    try:
        while True:
            schedule.run_pending()
            time.sleep(10)
    except KeyboardInterrupt:
        print("Đã dừng (Ctrl+C).")

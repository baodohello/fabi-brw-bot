"""Xác thực iPOS FABI: tự động đăng nhập, lưu phiên (session), và kiểm tra/refresh phiên khi hết hạn."""

import os
from playwright.sync_api import sync_playwright
from dotenv import load_dotenv
from modules.discord_logger import DiscordLogger

load_dotenv()

CDP_URL = "http://127.0.0.1:9222"
TARGET_API_PATH = "/api/mdata/v1/store"

USER = os.getenv("FABI_USERNAME")
PASSWORD = os.getenv("FABI_PASSWORD")
SESSION_FILE = "fabi_auth_state.json"

logger = DiscordLogger()

def auto_login_and_save_session(close_browser=True):
    """Hàm tự động điền tài khoản từ .env để đăng nhập và đóng gói session."""
    if not PASSWORD or not USER:
        logger.log("Thiếu thông tin đăng nhập trong file .env!", "error")
        return False

    with sync_playwright() as p:
        logger.log(f"Agent khởi động trình duyệt để tự động đăng nhập tài khoản: {USER}...", "info")
        browser = p.chromium.connect_over_cdp(CDP_URL)

        contexts = browser.contexts
        if not contexts or not contexts[0].pages:
            raise RuntimeError("Không tìm thấy tab nào đang mở trong Chrome CDP.")
        page = contexts[0].pages[0]

        page.goto("https://fabi.ipos.vn/login")
        
        try:
            page.wait_for_selector("input[id='login_email']", timeout=10000)
            page.locator("input[id='login_email']").fill(USER)
            page.locator("input[id='login_password']").fill(PASSWORD)
            
            logger.log("Đang nhấn nút Đăng nhập hệ thống...", "info")
            page.locator("button[data-ic='reject']").click()
            page.locator("button[aria-label='Đăng nhập']").click()
            
            page.wait_for_url("**/dashboard**", timeout=10000)
            logger.log("Đăng nhập thành công vào hệ thống quản trị iPOS!", "success")
            
            contexts[0].storage_state(path=SESSION_FILE)
            logger.log(f"Đã đóng gói và lưu phiên làm việc mới vào '{SESSION_FILE}'", "success")
            if close_browser: 
                browser.close()
                return True
            else:
                return page  # Trả về page để tiếp tục thao tác nếu cần
        except Exception as e:
            logger.log(f"Tự động đăng nhập thất bại hoặc sai thông tin: {str(e)}", "error")
            browser.close()
            return False

def ensure_valid_session(force_refresh=False):
    """
    Đảm bảo có session hợp lệ trước khi thao tác.
    Nếu force_refresh=True hoặc không thấy file session, tiến hành login lại.
    """
    if force_refresh and os.path.exists(SESSION_FILE):
        logger.log("🔄 Đang xóa phiên cũ theo yêu cầu làm mới...", "warning")
        try:
            os.remove(SESSION_FILE)
        except Exception:
            pass

    if not os.path.exists(SESSION_FILE):
        logger.log("Không tìm thấy file session. Tiến hành đăng nhập tạo mới...", "warning")
        return auto_login_and_save_session()
        
    return True


if __name__ == "__main__":
    print("Testing login and saving session...")
    ok = auto_login_and_save_session()
    print("Login result:", ok)

    print("Testing ensure_valid_session(force_refresh=True)...")
    valid = ensure_valid_session(force_refresh=True)
    print("Session valid:", valid)
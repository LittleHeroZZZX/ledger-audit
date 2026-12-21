from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Optional

from ..keychain import SERVICE_ALIPAY_WEB, get_secret


ALIPAY_RECORD_URL = "https://consumeprod.alipay.com/record/advanced.htm"
ALIPAY_LOGIN_URL = "https://auth.alipay.com/login/index.htm?goto=https%3A%2F%2Fconsumeprod.alipay.com%2Frecord%2Fadvanced.htm"


def run_alipay_web_export(
    root_dir: Path,
    inbox_dir: Path,
    use_keychain: bool = True,
    timeout_seconds: int = 300,
) -> list[Path]:
    """
    Launch a visible Chrome window (standard Playwright + persistent profile) for Alipay personal bill export.

    Safety & compliance design:
    - Always runs in visible (headed) system Chrome so the user sees every action.
    - Reads optional account/password from macOS Login Keychain (never stored in plaintext).
    - NEVER attempts to bypass or solve CAPTCHA, sliders, SMS, or QR verification;
      explicitly pauses for the user to complete any verification in the browser window.
    - Automatically captures any CSV/ZIP download into inbox/alipay/.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "未安装 playwright，请运行: uv pip install --python .venv/bin/python playwright"
        ) from exc

    inbox_dir.mkdir(parents=True, exist_ok=True)
    profile_dir = root_dir / "state" / "browser_profiles" / "alipay"
    profile_dir.mkdir(parents=True, exist_ok=True)

    creds: Optional[tuple[str, str]] = None
    if use_keychain:
        creds = get_secret(SERVICE_ALIPAY_WEB)

    saved_files: list[Path] = []

    print("[Alipay Web] 正在启动 Chrome（持久化会话目录：state/browser_profiles/alipay）...")
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel="chrome",
            headless=False,
            accept_downloads=True,
            viewport={"width": 1280, "height": 860},
        )
        page = context.pages[0] if context.pages else context.new_page()

        def _on_download(download) -> None:
            suggested = download.suggested_filename or f"alipay_export_{int(time.time())}.csv"
            dest = inbox_dir / suggested
            download.save_as(str(dest))
            saved_files.append(dest)
            print(f"[Alipay Web] ✅ 已捕获导出文件并保存到: {dest}")

        context.on("page", lambda new_p: new_p.on("download", _on_download))
        page.on("download", _on_download)

        print(f"[Alipay Web] 打开支付宝交易记录页: {ALIPAY_RECORD_URL}")
        page.goto(ALIPAY_RECORD_URL, wait_until="domcontentloaded", timeout=30000)

        # If redirected to login page, optionally prefill Keychain credentials (if password form is active)
        # and ALWAYS let the user complete QR / SMS / slider verification directly in the visible window.
        if "auth.alipay.com" in page.url or "login" in page.url.lower():
            if creds:
                account, password = creds
                print(f"[Alipay Web] 已从 macOS 钥匙串读取账号 ({account[:3]}***)，尝试预填登录框...")
                try:
                    # Try switching to password tab if present, without touching any verification challenges
                    pwd_tab = page.locator("text=账密登录").first
                    if pwd_tab.is_visible(timeout=2000):
                        pwd_tab.click()
                    user_input = page.locator("#J-input-user, input[name='logonId']").first
                    pwd_input = page.locator("#password_rsainput, input[type='password']").first
                    if user_input.is_visible(timeout=2000) and pwd_input.is_visible(timeout=2000):
                        user_input.fill(account)
                        pwd_input.fill(password)
                        print("[Alipay Web] 已预填账号密码；请在浏览器窗口中点击登录并完成扫码/短信/滑块验证。")
                except Exception:
                    print("[Alipay Web] 当前页为扫码登录页，请直接用手机支付宝扫码登录。")
            else:
                print("[Alipay Web] 未在 macOS 钥匙串配置支付宝凭据，请直接用手机支付宝扫码登录。")
                print(f"             （如需存入钥匙串，运行: ledger-audit keychain set --service {SERVICE_ALIPAY_WEB} --account 你的账号）")

            print(f"[Alipay Web] 等待你在浏览器中完成登录并进入账单页（最长等待 {timeout_seconds}s）...")

        # Wait until user downloads at least one file OR closes browser OR presses Enter in terminal
        start_ts = time.time()
        notified_logged_in = False
        while time.time() - start_ts < timeout_seconds:
            if not context.pages:
                break
            cur_url = page.url
            if not notified_logged_in and "consumeprod.alipay.com" in cur_url:
                notified_logged_in = True
                print("[Alipay Web] ✅ 已进入支付宝交易记录页！请筛选日期并点击【下载查询结果 / Excel / CSV】，文件将自动保存到 inbox/alipay/。")
                print("[Alipay Web] 下载完成后关闭浏览器窗口即可自动继续入库与对账。")
            try:
                page.wait_for_timeout(1000)
            except Exception:
                break

        try:
            context.close()
        except Exception:
            pass

    return saved_files

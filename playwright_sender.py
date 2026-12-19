import json
import os
import random
import sys
import asyncio
from pathlib import Path
from typing import Optional

if getattr(sys, "frozen", False):
    bundled_browsers = Path(sys.executable).resolve().parent / "playwright-browsers"
    if bundled_browsers.is_dir():
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(bundled_browsers)

from playwright.async_api import async_playwright, Browser, BrowserContext, Page


class TikTokPlaywrightSender:
    """
    Mengirim chat ke TikTok Live melalui browser session yang sudah terautentikasi
    agar lebih aman terhadap deteksi spam dan rate limit.
    """

    def __init__(self, cookies_file: str = "tiktok_cookies.json", headless: bool = True) -> None:
        self.cookies_file = cookies_file
        self.headless = headless
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None

    async def start(self, target_username: str) -> None:
        clean_user = target_username.lstrip("@")
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=self.headless)
        self._context = await self._browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        )

        if os.path.exists(self.cookies_file):
            with open(self.cookies_file, "r", encoding="utf-8") as f:
                cookies = json.load(f)
                if isinstance(cookies, list) and cookies:
                    await self._context.add_cookies(cookies)

        self._page = await self._context.new_page()
        await self._page.goto(f"https://www.tiktok.com/@{clean_user}/live", wait_until="domcontentloaded")

    async def open_login_window(self) -> None:
        """Membuka browser non-headless agar streamer bisa login manual & menyimpan cookies."""
        pw = await async_playwright().start()
        browser = await pw.chromium.launch(headless=False)
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.goto("https://www.tiktok.com/login")
        # Tunggu hingga user menutup browser atau login sukses (cek cookie sessionid)
        for _ in range(180):
            cookies = await ctx.cookies("https://www.tiktok.com")
            if any(c.get("name") == "sessionid" for c in cookies):
                with open(self.cookies_file, "w", encoding="utf-8") as f:
                    json.dump(cookies, f, indent=2)
                break
            await asyncio.sleep(1)
        await browser.close()
        await pw.stop()

    async def send_chat(self, message: str, human_typing: bool = True) -> bool:
        if not self._page:
            return False
        selectors = [
            'div[contenteditable="true"][data-e2e="comment-input"]',
            'div[contenteditable="true"]',
            'textarea[placeholder*="Add comment"]',
        ]
        input_box = None
        for sel in selectors:
            loc = self._page.locator(sel).first
            if await loc.count() > 0:
                input_box = loc
                break
        if not input_box:
            return False

        await input_box.click()
        if human_typing:
            for ch in message:
                await self._page.keyboard.type(ch)
                await asyncio.sleep(random.uniform(0.03, 0.08))
        else:
            await input_box.fill(message)
        await self._page.keyboard.press("Enter")
        return True

    async def stop(self) -> None:
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None

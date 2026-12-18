"""Signed offline terminal: no settled book is carried across suspension."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_book_stream import frame
from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
@pytest.mark.parametrize("source", ("ws", "rest"))
async def test_suspended_book_retires_rows_and_recovers(width, source):
    if not os.getenv("CHROME_BIN"):
        pytest.importorskip("playwright.async_api")
        if not shutil.which("chromium"):
            pytest.skip("Chromium is unavailable")
    from playwright.async_api import async_playwright, expect

    resumed = asyncio.Event()
    refresh_started = asyncio.Event()
    suspended = False

    async def stream(book):
        if source != "ws":
            await asyncio.Event().wait()
        if suspended:
            await resumed.wait()
        price = 63200 if suspended else 63300
        book.apply(frame(bids=[[str(price), "3"]], asks=[[str(price + 2), "5"]]))
        await asyncio.Event().wait()

    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root), book_connect=stream)
        async with TestServer(app) as server, async_playwright() as playwright:
            url = str(server.make_url("/"))
            browser = await playwright.chromium.launch(executable_path=os.getenv("CHROME_BIN") or shutil.which("chromium"))
            page = await browser.new_page(viewport={"width": width, "height": 720},
                                          is_mobile=width < 950, has_touch=width < 950)
            page.set_default_timeout(5000)
            errors, writes = [], []
            wire = json.dumps(header()["X-Init-Data"])
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def route(request):
                target = request.request.url
                if target.startswith("https://telegram.org/"):
                    return await request.fulfill(content_type="application/javascript", body=(
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + wire + "}}"
                    ))
                if not target.startswith(url):
                    return await request.abort()
                if request.request.method != "GET":
                    writes.append(target)
                    return await request.abort()
                if urlsplit(target).path == "/static/ui-trade/bridge.js":
                    return await request.fulfill(content_type="application/javascript", body="")
                if urlsplit(target).path == "/api/book" and suspended:
                    refresh_started.set()
                    await resumed.wait()
                return await request.continue_()

            try:
                await page.route("**/*", route)
                await page.goto(url)
                await page.wait_for_selector("#home:not([hidden])")
                await page.locator("nav [data-go=trade]").click()
                await page.wait_for_selector(".price")
                await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()
                book = page.locator("#insight")
                status = "WebSocket Bybit" if source == "ws" else "Снимок Bybit · резерв"
                await expect(book.locator(".book-status")).to_have_text(status + " · BTCUSDT")

                suspended = True
                if width == 1280:
                    await page.evaluate("""() => {
                        window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}));
                        window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}));
                    }""")
                else:
                    await page.evaluate("""() => {
                        let hidden = true;
                        Object.defineProperty(document, 'hidden', {configurable:true, get:()=>hidden});
                        document.dispatchEvent(new Event('visibilitychange'));
                        hidden = false;
                        document.dispatchEvent(new Event('visibilitychange'));
                    }""")
                await asyncio.wait_for(refresh_started.wait(), 4)
                await expect(book.locator(".book-status")).to_have_count(0, timeout=1500)
                await expect(book).to_contain_text("Ожидаем свежий стакан…")
                resumed.set()
                await expect(book.locator(".book-status")).to_have_text(status + " · BTCUSDT")
                if source == "ws":
                    await expect(book).to_contain_text("63,200.00")
                await page.locator("[data-mobile-view=chart]" if width < 950 else "[data-tool=signal]").click()
                await expect(page.locator("#chartArea")).to_be_visible()
                assert not writes and not errors and not engine.ex.positions()
            finally:
                resumed.set()
                await browser.close()

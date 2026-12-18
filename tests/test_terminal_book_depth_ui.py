"""The signed fallback terminal must show levels from both sides of a real local stream."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp.test_utils import TestServer

from test_book_stream import frame
from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
async def test_signed_terminal_renders_uneven_book_depth(width):
    if os.getenv("CHROME_BIN"):
        from playwright.async_api import async_playwright, expect
    else:
        pytest.importorskip("playwright.async_api")
        from playwright.async_api import async_playwright, expect

        if not shutil.which("chromium"):
            pytest.skip("Chromium is unavailable")

    frames = asyncio.Queue()

    async def feed(book):
        book.apply(frame(bids=[["63300", "2"]], asks=[["63302", "3"], ["63303", "4"], ["63304", "5"]]))
        while True:
            book.apply(await frames.get())

    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root), book_connect=feed)
        async with TestServer(app) as server, async_playwright() as playwright:
            url = str(server.make_url("/"))
            browser = await playwright.chromium.launch(
                executable_path=os.getenv("CHROME_BIN") or shutil.which("chromium")
            )
            page = await browser.new_page(viewport={"width": width, "height": 720},
                                          is_mobile=width < 950, has_touch=width < 950)
            page.set_default_timeout(5000)
            writes, errors = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            proof = json.dumps(header()["X-Init-Data"])

            async def route(request):
                target = request.request.url
                if target.startswith("https://telegram.org/"):
                    return await request.fulfill(content_type="application/javascript", body=(
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + proof + "}}"
                    ))
                if not target.startswith(url):
                    return await request.abort()
                if request.request.method != "GET":
                    writes.append(target)
                    return await request.abort()
                if "/static/ui-trade/bridge.js" in target:
                    return await request.fulfill(content_type="application/javascript", body="")
                return await request.continue_()

            try:
                await page.route("**/*", route)
                await page.goto(url)
                await page.wait_for_selector("#home:not([hidden])")
                await page.locator("nav [data-go=trade]").click()
                await page.wait_for_selector(".price")
                await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()
                book = page.locator("#insight")
                await expect(book.locator(".book-status")).to_have_text("WebSocket Bybit · BTCUSDT")
                rows = book.locator(".bookrow")
                await expect(rows).to_have_count(3, timeout=2000)
                await expect(rows.nth(2).locator("div").nth(0)).to_be_empty()
                await expect(rows.nth(2).locator("div").nth(1)).to_contain_text("63,304.00")
                await frames.put(frame(kind="delta", u=8, seq=75, bids=[["63299", "6"]],
                                       asks=[["63303", "0"], ["63304", "0"]]))
                await expect(rows).to_have_count(2, timeout=2000)
                await expect(rows.nth(1).locator("div").nth(0)).to_contain_text("63,299.00")
                await expect(rows.nth(1).locator("div").nth(1)).to_be_empty()
                # Valid neighboring price levels must not collapse to the same visible quote.
                await frames.put(frame(u=9, seq=76, bids=[["100.000100", "2"]],
                                       asks=[["100.000200", "5"]]))
                await expect(rows).to_have_count(1, timeout=2000)
                await expect(rows.first.get_by_text("100.0001", exact=True)).to_be_visible(timeout=1200)
                await expect(rows.first.get_by_text("100.0002", exact=True)).to_be_visible()
                assert await book.evaluate("(el) => el.scrollWidth <= el.clientWidth")
                await frames.put(frame(u=10, seq=77,
                                       bids=[["100.00010000000000000001", "77777777777777777777"]],
                                       asks=[["100.00020000000000000002", "88888888888888888888"]]))
                await expect(rows.first.get_by_text("100.00010000000000000001", exact=True)).to_be_visible()
                await expect(rows.first.get_by_text("100.00020000000000000002", exact=True)).to_be_visible()
                assert await book.evaluate("(el) => el.scrollWidth <= el.clientWidth")
                await page.locator("[data-mobile-view=chart]" if width < 950 else "[data-tool=signal]").click()
                await expect(page.locator("#chartArea")).to_be_visible()
                assert not writes and not errors and not engine.ex.positions()
            finally:
                await browser.close()

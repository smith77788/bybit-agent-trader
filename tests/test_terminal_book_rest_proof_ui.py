"""A settled fallback book must not survive a changed Telegram proof."""
import asyncio
import json
import os
import shutil
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_agent_webapp import make_init_data
from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
async def test_settled_fallback_book_retires_on_proof_change(tmp_path, width):
    chromium = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chromium:
        pytest.skip("Chromium unavailable")
    from playwright.async_api import async_playwright, expect

    old = header()["X-Init-Data"]
    new = make_init_data("test-local", 42, age=5)
    receive_new = asyncio.Event()
    release_new = asyncio.Event()
    writes, errors = [], []

    async def no_stream(_book):
        await asyncio.Event().wait()

    app, engine, _ = terminal_app(tmp_path, book_connect=no_stream)
    async with TestServer(app) as server, async_playwright() as driver:
        url = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=chromium)
        page = await browser.new_page(viewport={"width": width, "height": 720},
                                      is_mobile=width < 950, has_touch=width < 950)
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def route(req):
            target = urlsplit(req.request.url)
            if target.netloc == "telegram.org":
                return await req.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(old) + "}}")
            if not req.request.url.startswith(url):
                return await req.abort()
            if req.request.method != "GET":
                writes.append(target.path)
                return await req.abort()
            if target.path == "/static/ui-trade/bridge.js":
                return await req.fulfill(content_type="application/javascript", body="")
            if target.path == "/api/book" and req.request.headers.get("x-init-data") == new:
                receive_new.set()
                await release_new.wait()
            return await req.continue_()

        try:
            # This also exercises WebViews that have no usable WebSocket implementation.
            await page.add_init_script("window.WebSocket = undefined")
            await page.route("**/*", route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator("nav [data-go=trade]").click()
            await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()
            panel = page.locator("#insight")
            status = "Снимок Bybit · резерв · BTCUSDT"
            await expect(panel.locator(".book-status")).to_have_text(status)
            # Re-reading with an unchanged proof must not blank an already settled book.
            await page.evaluate("loadBook()")
            await expect(panel.locator(".book-status")).to_have_text(status)
            await page.evaluate("(proof) => { tg.initData = proof; void loadBook(); }", new)
            await asyncio.wait_for(receive_new.wait(), 4)
            assert await panel.locator(".bookrow").count() == 0
            await expect(panel).to_contain_text("Ожидаем свежий стакан…")
            release_new.set()
            await expect(panel.locator(".book-status")).to_have_text(status)
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release_new.set()
            await browser.close()

"""A delayed REST snapshot cannot replace newer same-visit depth."""

import json
import os
import shutil
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
async def test_signed_terminal_rest_book_does_not_roll_back(tmp_path, width):
    chromium = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chromium:
        pytest.skip("Chromium unavailable")
    from playwright.async_api import async_playwright, expect

    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    reads, writes, errors = [], [], []
    frame = {"ts": 200, "server_ts": 201, "qty": "817200"}

    async with TestServer(app) as server, async_playwright() as driver:
        url = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=chromium)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 720},
                                          is_mobile=width < 950, has_touch=width < 950)
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def route(req):
                parsed = urlsplit(req.request.url)
                if parsed.netloc == "telegram.org":
                    return await req.fulfill(content_type="application/javascript", body=(
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}"))
                if not req.request.url.startswith(url):
                    return await req.abort()
                if req.request.method != "GET":
                    writes.append(parsed.path)
                    return await req.abort()
                if parsed.path == "/static/ui-trade/bridge.js":
                    return await req.fulfill(content_type="application/javascript", body="")
                if parsed.path == "/api/book":
                    # Validate the real signed endpoint before injecting synthetic market data.
                    response = await req.fetch()
                    assert response.ok and req.request.headers["x-init-data"] == proof
                    snap = dict(frame)
                    reads.append(snap["ts"])
                    return await req.fulfill(json={"ts": snap["ts"], "server_ts": snap["server_ts"],
                                                   "bids": [["100", snap["qty"]]], "asks": [["101", "1"]]})
                return await req.continue_()

            await page.add_init_script("window.WebSocket = undefined")
            await page.route("**/*", route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator("nav [data-go=trade]").click()
            await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()
            panel = page.locator("#insight")
            await expect(panel.get_by_text("817200", exact=True)).to_be_visible()

            frame.update(ts=199, qty="817199")
            await page.evaluate("loadBook()")
            assert 199 in reads
            await expect(panel.get_by_text("817200", exact=True)).to_be_visible(timeout=1000)
            assert await panel.get_by_text("817199", exact=True).count() == 0

            first_deadline = await page.evaluate("bookDeadline")
            await page.wait_for_timeout(80)
            frame.update(ts=200, server_ts=201, qty="817201")
            await page.evaluate("loadBook()")
            await expect(panel.get_by_text("817201", exact=True)).to_be_visible()
            assert await page.evaluate("bookDeadline") <= first_deadline

            frame.update(ts=202, server_ts=203, qty="817202")
            await page.evaluate("loadBook()")
            await expect(panel.get_by_text("817202", exact=True)).to_be_visible()
            assert not writes and not errors and not engine.ex.positions()
        finally:
            await browser.close()

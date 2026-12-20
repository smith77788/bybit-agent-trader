"""The transport, not a field in the HTTP body, determines book provenance."""
import json
import os
import shutil
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
async def test_signed_http_order_book_cannot_claim_stream(tmp_path, width):
    chromium = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chromium:
        pytest.skip("Chromium unavailable")
    from playwright.async_api import async_playwright, expect

    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    reads, writes, errors = [], [], []
    size = "817000"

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
                    response = await req.fetch()
                    assert response.ok and req.request.headers["x-init-data"] == proof
                    reads.append(parsed.query)
                    return await req.fulfill(json={
                        "source": "ws", "ts": 100 + len(reads), "server_ts": 101 + len(reads),
                        "bids": [["100", size]], "asks": [["101", "1"]],
                    })
                return await req.continue_()

            await page.add_init_script("window.WebSocket = undefined")
            await page.route("**/*", route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator("nav [data-go=trade]").click()
            await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()
            panel = page.locator("#insight")
            await expect(panel.get_by_text("817000", exact=True)).to_be_visible()
            assert "Снимок Bybit · резерв" in await panel.locator(".book-status").inner_text()

            prior = len(reads)
            size = "817001"
            await page.evaluate("loadBook()")
            await expect(panel.get_by_text("817001", exact=True)).to_be_visible()
            assert len(reads) > prior and all(query == "symbol=BTCUSDT" for query in reads)
            assert not writes and not errors and not engine.ex.positions()
        finally:
            await browser.close()

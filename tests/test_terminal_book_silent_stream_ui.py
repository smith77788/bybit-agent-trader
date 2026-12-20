"""A connected but silent socket must not strand the reserved mobile book."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
async def test_book_resubscribes_when_open_stream_goes_silent(width):
    browser_path = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not browser_path:
        pytest.skip("Chromium is unavailable")
    from playwright.async_api import async_playwright, expect

    sockets = asyncio.Queue()
    proof = header()["X-Init-Data"]
    errors, writes = [], []
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as driver:
            url = str(server.make_url("/"))
            async with await driver.chromium.launch(executable_path=browser_path) as browser:
                page = await browser.new_page(viewport={"width": width, "height": 720},
                                              is_mobile=width < 950, has_touch=width < 950)
                page.on("pageerror", lambda error: errors.append(str(error)))

                def stream(socket):
                    socket.on_message(lambda raw: sockets.put_nowait((socket, json.loads(raw))))

                def frame(socket, qty, ts=10):
                    socket.send(json.dumps({
                        "type": "book", "symbol": "BTCUSDT", "ts": ts, "server_ts": ts + 1,
                        "bids": [["100", qty]], "asks": [["101", "1"]],
                    }))

                async def route(req):
                    target = urlsplit(req.request.url)
                    if target.netloc == "telegram.org":
                        return await req.fulfill(content_type="application/javascript", body=(
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}"
                        ))
                    if not req.request.url.startswith(url):
                        return await req.abort()
                    if req.request.method != "GET":
                        writes.append(target.path)
                        return await req.abort()
                    if target.path == "/static/ui-trade/bridge.js":
                        return await req.fulfill(content_type="application/javascript", body="")
                    return await req.continue_()

                await page.route("**/*", route)
                await page.route_web_socket("**/market-stream", stream)
                await page.add_init_script("""
                    const timer = window.setTimeout.bind(window);
                    window.setTimeout = (fn, ms, ...args) => timer(fn, ms === 24000 ? 1000 : ms, ...args);
                """)
                await page.goto(url)
                await page.wait_for_selector("#home:not([hidden])")
                await page.locator("nav [data-go=trade]").click()
                await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()
                initial_socket, hello = await asyncio.wait_for(sockets.get(), 4)
                assert hello == {"init": proof, "symbol": "BTCUSDT"}
                book = page.locator("#insight")
                if width in (320, 430):
                    frame(initial_socket, "917001")
                    await expect(book.get_by_text("917001", exact=True)).to_be_visible()
                else:
                    await expect(book.locator(".book-status")).to_have_text("Снимок Bybit · резерв · BTCUSDT")
                # The socket is open; the fixture deliberately sends nothing else.
                new_socket, hello = await asyncio.wait_for(sockets.get(), 6)
                assert hello == {"init": proof, "symbol": "BTCUSDT"}
                await expect(book.get_by_text("917001", exact=True)).to_have_count(0)
                await expect(book.locator(".book-status")).to_have_text("Снимок Bybit · резерв · BTCUSDT")
                frame(new_socket, "917003", ts=12)
                await expect(book.locator(".book-status")).to_have_text("WebSocket Bybit · BTCUSDT")
                await expect(book.get_by_text("917003", exact=True)).to_be_visible()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert not writes and not errors and not engine.ex.positions(), (writes, errors)

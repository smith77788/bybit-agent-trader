"""Signed terminal refuses crossed or misordered public snapshots on both transports."""
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from test_terminal import header, terminal_app


async def check(width, transport, shape):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        auth = header()["X-Init-Data"]
        async with TestServer(app) as server, async_playwright() as driver:
            base = str(server.make_url("/"))
            browser = await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
            page = await browser.new_page(viewport={"width": width, "height": 740},
                                          is_mobile=width < 950, has_touch=width < 950)
            page.set_default_timeout(4500)
            sockets, writes, errors = asyncio.Queue(), [], []
            allow_good = asyncio.Event()
            page.on("pageerror", lambda e: errors.append(str(e)))
            good = {"ts": 10, "server_ts": 11, "bids": [["100", "827001"]], "asks": [["101", "1"]]}
            # Positive prices and sizes, but the levels do not make a valid snapshot.
            bad = {**good, "bids": [["102", "827099"]]} if shape == "crossed" else {
                **good, "asks": [["102", "827099"], ["101", "1"]]}
            first_read = True

            def stream(socket):
                socket.on_message(lambda raw: sockets.put_nowait((socket, json.loads(raw))))

            async def route(r):
                nonlocal first_read
                u = urlsplit(r.request.url)
                if u.netloc == "telegram.org":
                    return await r.fulfill(content_type="application/javascript",
                        body="window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(auth) + "}}")
                if not r.request.url.startswith(base):
                    return await r.abort()
                if r.request.method != "GET":
                    writes.append(u.path)
                    return await r.abort()
                if u.path == "/static/ui-trade/bridge.js":
                    return await r.fulfill(content_type="application/javascript", body="")
                if u.path == "/api/book":
                    if transport == "rest" and first_read:
                        first_read = False
                        return await r.fulfill(json=bad)
                    await allow_good.wait()
                    return await r.fulfill(json=good)
                return await r.continue_()

            try:
                await page.route("**/*", route)
                await page.route_web_socket("**/market-stream", stream)
                await page.goto(base)
                await page.wait_for_selector("#home:not([hidden])")
                await page.locator("nav [data-go=trade]").click()
                await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()
                socket, hello = await asyncio.wait_for(sockets.get(), 4)
                assert hello == {"init": auth, "symbol": "BTCUSDT"}
                panel = page.locator("#insight")
                if transport == "ws":
                    allow_good.set()
                    await panel.get_by_text("827001", exact=True).wait_for()
                    socket.send(json.dumps({**good, "bids": [["100", "827010"]], "type": "book", "symbol": "BTCUSDT"}))
                    await panel.get_by_text("827010", exact=True).wait_for()
                    socket.send(json.dumps({**bad, "type": "book", "symbol": "BTCUSDT"}))
                    await panel.get_by_text("827001", exact=True).wait_for(timeout=2300)
                    assert "резерв" in await panel.locator(".book-status").inner_text()
                else:
                    await panel.get_by_text("Свежесть стакана не подтверждена", exact=True).wait_for(timeout=2300)
                    assert await panel.locator(".bookrow").count() == 0
                    allow_good.set()
                    await panel.get_by_text("827001", exact=True).wait_for()
                assert await panel.get_by_text("827099", exact=True).count() == 0
                # A locked book with zero spread is not treated as crossed.
                socket.send(json.dumps({**good, "bids": [["101", "827020"]], "type": "book", "symbol": "BTCUSDT"}))
                await panel.get_by_text("827020", exact=True).wait_for()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                assert not writes and not errors and not engine.ex.positions()
            finally:
                allow_good.set()
                await browser.close()


@pytest.mark.parametrize(("width", "transport", "shape"), [
    (320, "ws", "crossed"), (390, "ws", "misordered"),
    (430, "rest", "crossed"), (1280, "rest", "misordered"),
])
def test_terminal_book_rejects_contradictory_snapshot(width, transport, shape):
    if not os.environ.get("CHROME_BIN"):
        pytest.skip("provide the configured Chromium executable")
    asyncio.run(check(width, transport, shape))

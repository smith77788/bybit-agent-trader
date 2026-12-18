"""Corrupt public book frames cannot replace a usable terminal depth snapshot."""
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


async def check(playwright):
    proof = header()["X-Init-Data"]
    with TemporaryDirectory() as root:
        app, engine, _agent = terminal_app(Path(root))
        async with TestServer(app) as server, playwright.async_playwright() as driver:
            url = str(server.make_url("/"))
            browser = await driver.chromium.launch(executable_path=os.getenv("CHROME_BIN") or shutil.which("chromium"))
            for width in (320, 390, 430, 1280):
                page = await browser.new_page(viewport={"width": width, "height": 720},
                                              is_mobile=width < 950, has_touch=width < 950)
                sockets, errors, writes = asyncio.Queue(), [], []
                page.on("pageerror", lambda error: errors.append(str(error)))

                def stream(socket):
                    socket.on_message(lambda raw: sockets.put_nowait((socket, json.loads(raw))))

                async def route(req):
                    u = urlsplit(req.request.url)
                    if u.netloc == "telegram.org":
                        return await req.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                    if not req.request.url.startswith(url):
                        return await req.abort()
                    if req.request.method != "GET":
                        writes.append(u.path)
                        return await req.abort()
                    if u.path == "/static/ui-trade/bridge.js":
                        return await req.fulfill(content_type="application/javascript", body="")
                    if u.path == "/api/book":
                        return await req.fulfill(json={"ts": 10, "server_ts": 11,
                                                      "bids": [["100", "827001"]], "asks": [["101", "1"]]})
                    return await req.continue_()

                def frame(socket, bids):
                    socket.send(json.dumps({"type": "book", "symbol": "BTCUSDT", "ts": 12,
                                            "server_ts": 13, "bids": bids, "asks": [["101", "1"]]}))

                try:
                    await page.route("**/*", route)
                    await page.route_web_socket("**/market-stream", stream)
                    await page.goto(url)
                    await page.wait_for_selector("#home:not([hidden])")
                    await page.locator("nav [data-go=trade]").click()
                    await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()
                    socket, hello = await asyncio.wait_for(sockets.get(), 4)
                    assert hello == {"init": proof, "symbol": "BTCUSDT"}
                    book = page.locator("#insight")
                    for good_qty, bad in [("827002", [None]), ("827003", [["100", "Infinity"]]),
                                          ("827004", [["-1", "1"]]), ("827005", [["100", 0]])]:
                        frame(socket, [["100", good_qty]])
                        await book.get_by_text(good_qty, exact=True).wait_for(timeout=2400)
                        frame(socket, bad)
                        await book.get_by_text("827001", exact=True).wait_for(timeout=2400)
                        assert "резерв" in await book.locator(".book-status").inner_text()
                        assert not errors
                    frame(socket, [["100", "827006"]])
                    await book.get_by_text("827006", exact=True).wait_for(timeout=2400)
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                    assert not writes and not errors and not engine.ex.positions(), (writes, errors)
                finally:
                    await page.close()
            await browser.close()


def test_signed_terminal_book_stream_rejects_invalid_level_and_recovers():
    if os.environ.get("CHROME_BIN"):
        import playwright.async_api as playwright
    else:
        playwright = pytest.importorskip("playwright.async_api")
        if not shutil.which("chromium"):
            pytest.skip("Chromium is unavailable")
    asyncio.run(check(playwright))

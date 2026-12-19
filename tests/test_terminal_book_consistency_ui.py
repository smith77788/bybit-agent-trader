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
            if shape == "crossed-ulp":
                bad = {**good, "bids": [["100.00010000000000000002", "827099"]],
                       "asks": [["100.00010000000000000001", "1"]]}
            elif shape == "misordered-ulp":
                bad = {**good, "asks": [["101.00000000000000000002", "827099"],
                                         ["101.00000000000000000001", "1"]]}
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
                if shape.endswith("-ulp"):
                    assert await page.evaluate("""() =>
                        bookDepthConsistent({bids: [[1e20, 1]], asks: [[1e21, 1]]})
                        && bookDepthConsistent({bids: [["0.00000000000000000001", 1]], asks: [[2e-20, 1]]})
                        && !bookDepthConsistent({bids: [[2e-20, 1]], asks: [["0.00000000000000000001", 1]]})
                    """)
                    socket.send(json.dumps({**good, "ts": 12, "server_ts": 13,
                        "bids": [["100.00010000000000000001", "827030"]],
                        "asks": [["100.00010000000000000002", "1"]],
                        "type": "book", "symbol": "BTCUSDT"}))
                    await panel.get_by_text("827030", exact=True).wait_for()
                    await panel.get_by_text("Спред 0.00000000000000000001", exact=True).wait_for()
                    socket.send(json.dumps({**good, "ts": 14, "server_ts": 15,
                        "bids": [["0.00000000000000000001", "827040"]],
                        "asks": [[2e-20, "1"]],
                        "type": "book", "symbol": "BTCUSDT"}))
                    await panel.get_by_text("827040", exact=True).wait_for()
                    await panel.get_by_text("2e-20", exact=True).wait_for()
                    socket.send(json.dumps({**good, "ts": 16, "server_ts": 17,
                        "bids": [["100", 1e308]], "asks": [["101", 1e307]],
                        "type": "book", "symbol": "BTCUSDT"}))
                    row = panel.locator(".bookrow").first
                    await row.get_by_text("1e+308", exact=True).wait_for()
                    bid, ask = await row.locator("div").evaluate_all(
                        "(cells) => cells.map(c => parseFloat(c.style.getPropertyValue('--depth')))")
                    assert bid == 100 and ask == pytest.approx(10)
                    socket.send(json.dumps({**good, "ts": 18, "server_ts": 19,
                        "bids": [["0.00000000000000000001", "827050"]],
                        "asks": [["99999999999999999999.99999999999999999999", "1"]],
                        "type": "book", "symbol": "BTCUSDT"}))
                    await panel.get_by_text("827050", exact=True).wait_for()
                    summary = panel.get_by_text("Спред", exact=False)
                    await summary.wait_for()
                    assert await panel.evaluate("(el) => el.scrollWidth <= el.clientWidth")
                    assert await summary.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                assert not writes and not errors and not engine.ex.positions()
            finally:
                allow_good.set()
                await browser.close()


@pytest.mark.parametrize(("width", "transport", "shape"), [
    (320, "ws", "crossed"), (390, "ws", "misordered"),
    (430, "rest", "crossed"), (1280, "rest", "misordered"),
    (320, "ws", "crossed-ulp"), (390, "ws", "misordered-ulp"),
    (430, "rest", "crossed-ulp"), (1280, "rest", "misordered-ulp"),
])
def test_terminal_book_rejects_contradictory_snapshot(width, transport, shape):
    if not os.environ.get("CHROME_BIN"):
        pytest.skip("provide the configured Chromium executable")
    asyncio.run(check(width, transport, shape))

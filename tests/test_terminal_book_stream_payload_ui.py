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


async def check(playwright, corruption):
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

                def frame(socket, bids, clock=(12, 13), asks=None):
                    body = {"type": "book", "symbol": "BTCUSDT", "bids": bids, "asks": [["101", "1"]] if asks is None else asks}
                    if clock is not None:
                        body.update(ts=clock[0], server_ts=clock[1])
                    socket.send(json.dumps(body))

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
                    if corruption == "replay":
                        frame(socket, [["100", "827010"]], clock=(200, 201))
                        await book.get_by_text("827010", exact=True).wait_for(timeout=2400)
                        deadline = await page.evaluate("bookDeadline")
                        await book.evaluate("""el => {
                            window.retiredFrameRendered = false;
                            new MutationObserver(() => {
                                if (el.textContent.includes("827099")) window.retiredFrameRendered = true;
                            }).observe(el, {childList: true, subtree: true, characterData: true});
                        }""")
                        frame(socket, [["100", "827099"]], clock=(199, 202))
                        # The backend may deliver another snapshot with the same exchange
                        # timestamp. Rows can change, but age must never reset on that basis.
                        frame(socket, [["100", "827011"]], clock=(200, 201))
                        await book.get_by_text("827011", exact=True).wait_for(timeout=2400)
                        assert not await page.evaluate("window.retiredFrameRendered")
                        assert await page.evaluate("bookDeadline") <= deadline
                        frame(socket, [["100", "827012"]], clock=(201, 202))
                        await book.get_by_text("827012", exact=True).wait_for(timeout=2400)
                        assert await page.evaluate("bookDeadline") > deadline
                        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                        assert not errors and not writes and not engine.ex.positions()
                        continue
                    if corruption == "reconnect":
                        frame(socket, [["100", "827010"]], clock=(200, 201))
                        await book.get_by_text("827010", exact=True).wait_for(timeout=2400)
                        deadline = await page.evaluate("bookDeadline")
                        await socket.close()
                        await book.get_by_text("827001", exact=True).wait_for(timeout=4000)
                        await book.evaluate("""el => {
                            window.retiredFrameRendered = false;
                            new MutationObserver(() => {
                                if (el.textContent.includes("827099")) window.retiredFrameRendered = true;
                            }).observe(el, {childList: true, subtree: true, characterData: true});
                        }""")
                        socket, hello = await asyncio.wait_for(sockets.get(), 5)
                        assert hello == {"init": proof, "symbol": "BTCUSDT"}
                        frame(socket, [["100", "827099"]], clock=(199, 202))
                        frame(socket, [["100", "827011"]], clock=(200, 201))
                        await book.get_by_text("827011", exact=True).wait_for(timeout=2400)
                        assert not await page.evaluate("window.retiredFrameRendered")
                        assert await page.evaluate("bookDeadline") <= deadline
                        frame(socket, [["100", "827012"]], clock=(201, 202))
                        await book.get_by_text("827012", exact=True).wait_for(timeout=2400)
                        assert await page.evaluate("bookDeadline") > deadline
                        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                        assert not errors and not writes and not engine.ex.positions()
                        continue
                    if corruption == "clock":
                        await book.evaluate("""el => {
                            window.invalidClockRendered = false;
                            new MutationObserver(() => {
                                if (el.textContent.includes("827099")) window.invalidClockRendered = true;
                            }).observe(el, {childList: true, subtree: true, characterData: true});
                        }""")
                    invalid = (
                        [([None], (12, 13)), ([["100", "Infinity"]], (12, 13)),
                         ([["-1", "1"]], (12, 13)), ([["100", 0]], (12, 13))]
                        if corruption == "level"
                        else [
                            ([["100", "827099"]], clock)
                            for clock in ((None, None), (False, False), ("12", "13"), (0, 0),
                                          (12.5, 13.5), (2**53, 2**53), None)
                        ]
                    )
                    if corruption == "empty":
                        for empty_bids, empty_asks in (([], None), ([["100", "827099"]], [])):
                            frame(socket, [["100", "827010"]])
                            await book.get_by_text("827010", exact=True).wait_for(timeout=2400)
                            frame(socket, empty_bids, asks=empty_asks)
                            await book.get_by_text("827001", exact=True).wait_for(timeout=2400)
                            assert "резерв" in await book.locator(".book-status").inner_text()
                        invalid = []
                    for i, (bad_bids, bad_clock) in enumerate(invalid):
                        good_qty = str(827010 + i)
                        frame(socket, [["100", good_qty]])
                        await book.get_by_text(good_qty, exact=True).wait_for(timeout=2400)
                        frame(socket, bad_bids, bad_clock)
                        await book.get_by_text("827001", exact=True).wait_for(timeout=2400)
                        if corruption == "clock":
                            assert not await page.evaluate("window.invalidClockRendered")
                        assert "резерв" in await book.locator(".book-status").inner_text()
                        assert not errors
                    frame(socket, [["100", "827006"]])
                    await book.get_by_text("827006", exact=True).wait_for(timeout=2400)
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                    assert not writes and not errors and not engine.ex.positions(), (writes, errors)
                finally:
                    await page.close()
            await browser.close()


@pytest.mark.parametrize("corruption", ["level", "clock", "empty", "replay", "reconnect"])
def test_signed_terminal_book_stream_rejects_invalid_snapshot_and_recovers(corruption):
    if os.environ.get("CHROME_BIN"):
        import playwright.async_api as playwright
    else:
        playwright = pytest.importorskip("playwright.async_api")
        if not shutil.which("chromium"):
            pytest.skip("Chromium is unavailable")
    asyncio.run(check(playwright, corruption))

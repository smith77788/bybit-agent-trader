"""The signed terminal never displays malformed order-book levels as prices."""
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
    with TemporaryDirectory() as root:
        async def no_book_stream(_book):
            await asyncio.Event().wait()

        app, engine, _agent = terminal_app(Path(root), book_connect=no_book_stream)
        auth = json.dumps(header()["X-Init-Data"])
        async with TestServer(app) as server, playwright.async_playwright() as driver:
            url = str(server.make_url("/"))
            browser = await driver.chromium.launch(executable_path=os.getenv("CHROME_BIN") or shutil.which("chromium"))
            malformed = [([None], [["101", "1"]]),
                         ([["100", "oops"]], [["101", "1"]]),
                         ([["100", "1"]], [["101", 0]]),
                         ([["100", "1"]], [["Infinity", "1"]])]
            levels = ([["100", "777777"]], [["101", "1"]])
            if corruption == "decimal":
                malformed = [([["0x64", "2"]], [["101", "1"]]),
                             ([["100", "0b10"]], [["101", "1"]]),
                             ([["100", "2"]], [["1.01e2", "1"]]),
                             ([["100", "2"]], [["101", " 1 "]])]
            bad = ([(bids, asks, 10000, 10001) for bids, asks in malformed] if corruption != "clock" else
                   [(*levels, ts, server_ts) for ts, server_ts in
                    ((10, None), ("10000", "10001"), (True, 2), (2**53, 2**53))])
            for width, (bids, asks, ts, server_ts) in zip((320, 390, 430, 1280), bad, strict=True):
                page = await browser.new_page(viewport={"width": width, "height": 720},
                                              is_mobile=width < 950, has_touch=width < 950)
                writes, errors = [], []
                page.on("pageerror", lambda error: errors.append(str(error)))
                stale, retry = asyncio.Event(), asyncio.Event()

                async def route(req):
                    parsed = urlsplit(req.request.url)
                    if parsed.netloc == "telegram.org":
                        return await req.fulfill(content_type="application/javascript",
                            body="window.Telegram={WebApp:{ready(){},expand(){},initData:" + auth + "}}")
                    if not req.request.url.startswith(url):
                        return await req.abort()
                    if req.request.method != "GET":
                        writes.append(parsed.path)
                        return await req.abort()
                    if parsed.path == "/static/ui-trade/bridge.js":
                        return await req.fulfill(content_type="application/javascript", body="")
                    if parsed.path == "/api/book" and not stale.is_set():
                        stale.set()
                        return await req.fulfill(json={"bids": bids, "asks": asks,
                                                      "ts": ts, "server_ts": server_ts})
                    if parsed.path == "/api/book":
                        await retry.wait()
                    return await req.continue_()

                try:
                    await page.route("**/*", route)
                    await page.goto(url)
                    await page.wait_for_selector("#home:not([hidden])")
                    await page.locator("nav [data-go=trade]").click()
                    await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()
                    await asyncio.wait_for(stale.wait(), 3)
                    try:
                        await page.get_by_text("Свежесть стакана не подтверждена", exact=True).wait_for(timeout=2500)
                    except Exception:
                        assert not errors, errors
                        raise
                    assert await page.locator("#insight .bookrow").count() == 0
                    retry.set()
                    await page.get_by_text("Снимок Bybit · резерв · BTCUSDT", exact=True).wait_for(timeout=4500)
                    assert not errors and not writes and not engine.ex.positions(), (errors, writes)
                finally:
                    retry.set()
                    await page.close()
            await browser.close()


@pytest.mark.parametrize("corruption", ["levels", "clock", "decimal"])
def test_terminal_book_payload_is_validated_before_render(corruption):
    if os.environ.get("CHROME_BIN"):
        import playwright.async_api as playwright
    else:
        playwright = pytest.importorskip("playwright.async_api")
        if not shutil.which("chromium"):
            pytest.skip("Chromium is unavailable")
    asyncio.run(check(playwright, corruption))

"""Real Chromium and same-origin WebSocket, synthetic Bybit feed only."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from test_book_stream import frame
from test_terminal import header, terminal_app


async def check():
    with TemporaryDirectory() as d:
        feeds = {}
        reconnect = asyncio.Event()
        attempts = {}
        async def feed(book):
            symbol = book.symbol
            attempts[symbol] = attempts.get(symbol, 0) + 1
            if symbol == "BTCUSDT" and attempts[symbol] > 1:
                await reconnect.wait()
            price = 63300 if symbol == "BTCUSDT" else 3330
            book.apply(frame(symbol,bids=[[str(price),"2"]],asks=[[str(price+2),"3"]]))
            q = asyncio.Queue()
            feeds[symbol] = q
            try:
                while item := await q.get():
                    book.apply(item)
            finally:
                if feeds.get(symbol) is q:
                    feeds.pop(symbol)
        app, engine, _ = terminal_app(Path(d), book_connect=feed)
        async with TestServer(app) as server, async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            page = await browser.new_page(viewport={"width":320,"height":667}, is_mobile=True, has_touch=True)
            page.set_default_timeout(5000)
            url = str(server.make_url("/"))
            auth = json.dumps(header()["X-Init-Data"])
            traffic, errors = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))
            async def route(r):
                # Keep exercising the fallback terminal when the primary UITrade bridge is offline.
                if "/static/ui-trade/bridge.js" in r.request.url:
                    return await r.fulfill(content_type="application/javascript", body="")
                if r.request.url.startswith(url):
                    traffic.append((r.request.method,r.request.url))
                    return await r.continue_()
                if r.request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript",body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+"}}")
                await r.abort()
            await page.route("**/*",route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")  # старт на «Главной» (ui-home)
            await page.click("nav [data-go=trade]")
            await page.wait_for_selector(".price")
            await page.click("[data-mobile-view=book]")
            await page.get_by_text("WebSocket Bybit · BTCUSDT").wait_for()
            await feeds["BTCUSDT"].put(frame(kind="delta",u=8,seq=75,bids=[["63300","0"],["63301","7"]],asks=[]))
            await page.locator("#insight").get_by_text("63,301.00").wait_for()
            before = sum("/api/book?" in path for _,path in traffic)
            await page.evaluate("loadBook()")
            assert sum("/api/book?" in path for _,path in traffic) == before
            await feeds["BTCUSDT"].put(None)
            await page.get_by_text("Снимок Bybit · резерв · BTCUSDT").wait_for()
            reconnect.set()
            await page.get_by_text("WebSocket Bybit · BTCUSDT").wait_for()
            await page.click("#pair")
            await page.fill("#uiMarkets .uh-search input","eth")
            await page.click("#uiMarkets [data-uh-sym=ETHUSDT]")
            await page.get_by_text("WebSocket Bybit · ETHUSDT").wait_for()
            assert "BTCUSDT" not in await page.inner_text("#insight")
            await page.click("[data-mobile-view=chart]")
            assert await page.locator("#chartArea").is_visible()
            assert "ETH" in await page.inner_text("#pair")
            assert not errors and all(method=="GET" for method,_ in traffic) and not engine.ex.positions()
            await browser.close()
            print("OK — signed Chromium WS, deltas, REST fallback, rejoin, pair isolation, no writes")


if __name__ == "__main__":
    asyncio.run(check())

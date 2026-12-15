"""Offline signed Mini App smoke: mobile market → graph → order book."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright
from test_terminal import header, terminal_app


async def check():
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            for w, h in [(320, 667), (390, 844), (430, 932)]:
                page = await browser.new_page(viewport={"width": w,"height": h}, has_touch=True, is_mobile=True)
                page.set_default_timeout(3500)
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                traffic = {"book": [], "posts": []}
                auth = json.dumps(header()["X-Init-Data"])
                state = {"bad": False,"late": False,"stale": False}
                release = asyncio.Event()
                async def route(r):
                    # Keep exercising the fallback terminal when the primary UITrade bridge is offline.
                    if "/static/ui-trade/bridge.js" in r.request.url:
                        return await r.fulfill(content_type="application/javascript", body="")
                    if r.request.url.startswith(url):
                        if r.request.method != "GET":
                            traffic["posts"].append(r.request.url)
                        if "/api/book?" not in r.request.url:
                            return await r.continue_()
                        sym = r.request.url.rsplit("=", 1)[-1]
                        traffic["book"].append(sym)
                        if sym == "ETHUSDT" and state["late"]:
                            await release.wait()
                        if state["bad"]:
                            return await r.fulfill(status=503,json={"error":"Стакан недоступен"})
                        price = 3100 if sym == "ETHUSDT" else 63000
                        ts = await page.evaluate("Date.now()") - (60000 if state["stale"] else 0)
                        return await r.fulfill(json={"bids":[[price-1,2]],"asks":[[price+1,3]],"ts":ts,
                                                      "server_ts": await page.evaluate("Date.now()")})
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript",body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+
                            ",BackButton:{show(){window.backShown=true},hide(){window.backShown=false},onClick(fn){window.tgBack=fn}}}}")
                    await r.abort()

                await page.route("**/*", route)
                await page.goto(url)
                await page.wait_for_selector("#home:not([hidden])")  # старт на «Главной» (ui-home)
                await page.click("nav [data-go=trade]")
                await page.wait_for_selector(".price")
                await page.click("nav [data-go=markets]")
                await page.fill("#uiMarkets .uh-search input", "eth")
                await page.click("#uiMarkets [data-uh-sym=ETHUSDT]")
                show = page.locator("[data-mobile-view=book]")
                assert await show.is_visible(), "order book not accessible from the instrument header"
                assert await show.evaluate("(e) => e.getBoundingClientRect().bottom < innerHeight")
                state["late"] = True
                await show.click()
                await page.get_by_text("Ожидаем свежий стакан").wait_for()
                assert await page.locator("#chartArea").is_hidden()
                assert await page.locator("#tradeActions").is_visible()
                assert await page.evaluate("window.backShown")
                await page.click("#pair")
                await page.fill("#uiMarkets .uh-search input", "btc")
                await page.click("#uiMarkets [data-uh-sym=BTCUSDT]")
                await page.wait_for_selector(".bookrow")
                assert "62,999" in await page.inner_text("#insight")
                release.set()
                await page.wait_for_timeout(100)
                assert "3,099" not in await page.inner_text("#insight")
                state["stale"] = True
                await page.evaluate("loadBook()")
                await page.get_by_text("Стакан устарел", exact=False).wait_for()
                assert await page.locator(".bookrow").is_hidden()
                state["stale"] = False
                state["bad"] = True
                await page.evaluate("loadBook()")
                await page.get_by_text("Стакан недоступен").wait_for()
                state["bad"] = False
                await page.evaluate("loadBook()")
                await page.wait_for_selector(".bookrow")
                await page.evaluate("window.tgBack()")
                assert await page.locator("#chartArea").is_visible()
                assert "BTC" in await page.inner_text("#pair")
                assert not await page.evaluate("window.backShown")
                assert await page.evaluate("document.body.scrollWidth <= innerWidth")
                assert set(traffic["book"]) == {"ETHUSDT", "BTCUSDT"}
                assert not traffic["posts"] and not errors and not engine.ex.positions()
                await page.close()
            await browser.close()
            print("OK — 320/390/430 px: pair search, top book switch, late pair/503/stale/recovery, Telegram Back, no writes")


if __name__ == "__main__":
    asyncio.run(check())

"""Local browser smoke: market icons, long tickers and no third-party icon calls."""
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
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            page = await browser.new_page(viewport={"width":320,"height":667}, has_touch=True, is_mobile=True)
            url = str(server.make_url("/"))
            auth = json.dumps(header()["X-Init-Data"])
            external, errors = [], []
            page.on("pageerror",lambda e: errors.append(str(e)))
            async def route(r):
                if r.request.url.startswith(url):
                    if "/api/markets" not in r.request.url:
                        return await r.continue_()
                    when = await page.evaluate("Date.now()/1000")
                    return await r.fulfill(json={"time":when,"tickers":[
                        {"symbol":"BTCUSDT","price":63912.1,"change":.009,"turnover":23000000},
                        {"symbol":"UNKNOWNLONGTICKERUSDT","price":.0000001594,"change":-.092,"turnover":5400000},
                    ]})
                if r.request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript",body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+"}}")
                external.append(r.request.url)
                await r.abort()
            await page.route("**/*",route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")  # старт на «Главной» (ui-home)
            await page.click("nav [data-go=trade]")
            await page.wait_for_selector("#trade .ut-host .last")
            await page.click("nav [data-go=markets]")
            await page.wait_for_selector("#uiMarkets [data-uh-sym]")
            row = page.locator("#uiMarkets [data-uh-sym=UNKNOWNLONGTICKERUSDT]")
            assert await row.locator(".uh-coin").is_visible(), "market icon hidden on narrow phones"
            assert await row.locator(".uh-coin").inner_text() == "UNK"
            assert "UNKNOWNLONGTICKER" in await row.inner_text()
            for w,h in [(320,667),(390,844),(430,932),(1280,840)]:
                await page.set_viewport_size({"width":w,"height":h})
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert await row.locator(".uh-coin").is_visible()
                bounds=await row.evaluate("""e => {
                    const first = e.firstElementChild.getBoundingClientRect();
                    const price = e.children[1].getBoundingClientRect();
                    return first.right <= price.left && e.lastElementChild.getBoundingClientRect().right <= innerWidth;
                }""")
                assert bounds
            await page.locator("#uiMarkets .uh-search input").fill("unknown")
            assert await page.locator("#uiMarkets [data-uh-sym]").count() == 1
            await page.locator("#uiMarkets .uh-search input").fill("btc")
            assert await page.locator("#uiMarkets [data-uh-sym=BTCUSDT] .uh-coin").inner_text() == "BTC"
            await page.locator("#uiMarkets [data-uh-sym=BTCUSDT]").click()
            assert "BTC" in await page.inner_text("#pair")
            assert not errors and not external and not engine.ex.positions()
            await browser.close()
            print("OK — 320/390/430/1280, local marks, long symbol, search, pair navigation")


if __name__ == "__main__":
    asyncio.run(check())

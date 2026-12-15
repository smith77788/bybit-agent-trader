"""Signed local Mini App: account display, unknown values, and privacy on refresh."""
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
            page = await browser.new_page(viewport={"width":320,"height":667}, is_mobile=True, has_touch=True)
            page.set_default_timeout(4500)
            auth = json.dumps(header()["X-Init-Data"])
            captured, errors, posts = {}, [], []
            flags = {"fail": False, "no_history": False, "no_pnl": False}
            page.on("pageerror",lambda e: errors.append(str(e)))
            async def route(r):
                # Keep exercising the fallback terminal when the primary UITrade bridge is offline.
                if "/static/ui-trade/bridge.js" in r.request.url:
                    return await r.fulfill(content_type="application/javascript", body="")
                if r.request.url.startswith(url):
                    if r.request.method != "GET":
                        posts.append(r.request.url)
                    if "/api/state" not in r.request.url:
                        return await r.continue_()
                    if flags["fail"]:
                        return await r.fulfill(status=503,json={"error":"fixture unavailable"})
                    upstream = await r.fetch()
                    state = await upstream.json()
                    state.update(equity_usdt=12345.67,available_usdt=7890.12,
                                 performance={"day_pnl_pct":4.67,"dd_pct":1.56},
                                 equity_history=None if flags["no_history"] else [[100,12100],[200,12345.67]],
                                 positions=[{"symbol":"BTCUSDT","side":"Buy","qty":1,"entry":67431,
                                             "stop":66000,"take_profit":None,"unrealized":None if flags["no_pnl"] else 9.25}])
                    captured.update(state)
                    return await r.fulfill(json=state)
                if r.request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript",body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+"}}")
                await r.abort()
            await page.route("**/*",route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")  # старт на «Главной» (ui-home)
            await page.click("nav [data-go=trade]")
            await page.wait_for_selector(".price")
            await page.click("nav [data-go=account]")
            await page.click("#privacy")
            hidden = await page.inner_text("#account")
            assert "+4.67%" not in hidden and "+1.56%" not in hidden, "privacy still reveals gains or drawdown"
            assert "12,345.67" not in hidden and "7,890.12" not in hidden
            assert await page.locator("#balance svg[aria-label]").count()==0
            await page.evaluate("loadState()")
            assert "4.67" not in await page.inner_text("#account")
            await page.click("#privacy")
            assert await page.locator("#account h1").inner_text()=="Активы"
            assert "Нереализованный P&L" in await page.inner_text("#balance")
            assert "+9.25" in await page.inner_text("#balance")
            for w,h in [(320,667),(390,844),(430,932),(1280,840)]:
                await page.set_viewport_size({"width":w,"height":h})
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            flags.update(no_history=True,no_pnl=True)
            await page.evaluate("loadState()")
            assert await page.locator("#balance svg[aria-label]").count()==0
            assert "—" in await page.inner_text("#balance")
            flags["fail"] = True
            await page.evaluate("loadState()")
            assert "Данные баланса недоступны" in await page.inner_text("#balance")
            assert "12,345.67" not in await page.inner_text("#account")
            flags["fail"] = False
            await page.evaluate("loadState()")
            assert "12,345.67" in await page.inner_text("#balance")
            assert not posts and not errors and not engine.ex.positions() and captured["mode"]=="paper"
            await browser.close()
            print("OK — mobile assets, privacy after poll, incomplete figures, 503 recovery and desktop, no writes")


if __name__ == "__main__":
    asyncio.run(check())

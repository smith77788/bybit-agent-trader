"""Дополнительный прогон Mini App с Playwright. Только временный локальный счёт."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from test_terminal import terminal_app, header
from tradebot.autopilot import Autopilot, register_routes


async def check():
    with TemporaryDirectory() as d, TemporaryDirectory() as images:
        target = Path(os.getenv("SCREENSHOTS", images))
        target.mkdir(parents=True, exist_ok=True)
        app, engine, agent = terminal_app(Path(d))
        register_routes(app, Autopilot(engine, agent), None)
        async with TestServer(app) as server, async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            page = await browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
            page.set_default_timeout(6000)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: print(m.text) if m.type == "error" else None)
            url = str(server.make_url("/"))
            auth = json.dumps(header()["X-Init-Data"])
            async def route(r):
                # Keep exercising the fallback terminal when the primary UITrade bridge is offline.
                if "/static/ui-trade/bridge.js" in r.request.url:
                    return await r.fulfill(content_type="application/javascript", body="")
                if r.request.url.startswith(url):
                    return await r.continue_()
                if r.request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript",
                                           body="window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+"}}")
                await r.abort()

            async def snap(name):
                await page.wait_for_timeout(250)
                assert await page.evaluate("document.body.scrollWidth <= innerWidth"), name
                assert not errors, errors
                await page.screenshot(path=target / (name + ".png"))

            await page.route("**/*", route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")  # старт на «Главной» (ui-home)
            await page.click("nav [data-go=trade]")
            await page.wait_for_selector(".signal h3")
            await page.wait_for_selector(".price")
            await snap("terminal")
            assert not await page.locator("#marketRail").is_visible()
            await page.click("[data-tool=context]")
            await page.wait_for_selector(".market-context")
            assert "BTCUSDT" in await page.inner_text(".market-context")
            assert "67,432.20" in await page.inner_text(".market-context")
            assert "Открытый интерес" in await page.inner_text(".market-context")
            await snap("market-context")
            await page.click("[data-tool=signal]")
            await page.click("#favorite")
            await page.wait_for_selector('#favorite[aria-pressed=true]')
            await page.click('nav [data-go=markets]')
            await snap("markets")
            await page.click('#uiMarkets [data-uh-chip=fav]')
            assert await page.locator("#uiMarkets [data-uh-sym]").count() == 1
            await page.click('#uiMarkets [data-uh-chip=all]')
            await page.fill("#uiMarkets .uh-search input", "eth")
            await page.click('#uiMarkets [data-uh-sym=ETHUSDT]')
            await page.click('[data-tool=context]')
            assert "ETHUSDT" in await page.inner_text(".market-context")
            assert "3,242.55" in await page.inner_text(".market-context")
            assert "67,432.20" not in await page.inner_text(".market-context")
            await page.set_viewport_size({"width": 320, "height": 667})
            await snap("market-context-320")
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.evaluate("marketBusy = true; marketTime = Date.now()/1000 - 40")
            await page.get_by_text("Нет свежих данных Bybit для ETHUSDT").wait_for()
            assert not await page.locator(".market-context").is_visible()
            await page.evaluate("marketBusy = false; loadMarkets()")
            await page.wait_for_selector(".market-context")
            assert "3,242.55" in await page.inner_text(".market-context")
            await page.click("[data-tool=signal]")
            await page.click('[data-iv="60"]')
            await page.wait_for_selector(".signal h3")
            await page.click("#indicator")
            await page.click("#wide")
            await snap("wide")
            await page.click("#wide")
            await page.click('[data-tool=book]')
            await page.wait_for_selector(".bookrow")
            await snap("book")
            await page.click('[data-order=Buy]')
            await page.fill("#amount", "100")
            await page.click("#preview")
            await page.wait_for_selector("#execute")
            assert not engine.ex.positions()
            await snap("order")
            await page.click("#execute")
            await page.wait_for_selector("[data-close]")
            await page.click("nav [data-go=account]")
            await snap("account")
            await page.click("#ledger [data-close]")
            await page.click("#confirm")
            await page.wait_for_selector("#ledger .empty")
            assert not engine.ex.positions()
            await page.click("[data-log=activity]")
            await page.wait_for_selector("#ledger .line")
            assert "Закрытие позиции" in await page.inner_text("#ledger")
            await snap("activity")
            await page.click("nav [data-go=agent]")
            await page.wait_for_selector(".depthTrack")
            await page.wait_for_selector("#toast", state="hidden")
            await snap("agent")
            await page.click("[data-desk=chat]")
            await page.wait_for_selector("#agentInfo .signal")
            await page.click("[data-desk=review]")
            await page.click("#deskSymbol")
            await page.fill("#uiMarkets .uh-search input", "btc")
            await page.click("#uiMarkets [data-uh-sym=BTCUSDT]")
            await page.wait_for_selector(".depthTrack")
            assert "BTC" in await page.inner_text("#deskSymbol")
            await page.click("nav [data-go=lab]")
            await page.get_by_text("Выключен настройками").wait_for()
            await page.click("#labResearch > summary")
            await page.click("#experiment")
            await page.wait_for_selector("#result details")
            await page.wait_for_selector(".folds")
            assert await page.locator(".fold").count() == 3
            await page.locator(".walk").scroll_into_view_if_needed()
            await snap("lab")
            await page.locator(".walk summary").first.click()
            await page.wait_for_selector(".walk details[open] h3")
            await page.click("#labSymbol")
            await page.fill("#uiMarkets .uh-search input", "eth")
            await page.click("#uiMarkets [data-uh-sym=ETHUSDT]")
            await page.wait_for_selector("#result .empty")
            assert not await page.locator(".folds").count()
            await page.click("nav [data-go=trade]")
            await page.click("[data-tool=signal]")
            for w, h in [(320, 667), (430, 932), (1280, 840)]:
                await page.set_viewport_size({"width": w, "height": h})
                await snap("trade-" + str(w))
            await page.click("[data-tool=context]")
            await page.wait_for_selector(".market-context")
            await page.wait_for_selector("#marketRail")
            assert await page.locator('#marketRail [aria-current="true"]').get_attribute("data-symbol") == "ETHUSDT"
            await page.fill("#railQuery", "btc")
            result = page.locator("#marketRail [data-symbol=BTCUSDT]")
            assert await page.locator("#marketRail [data-symbol]").count() == 1
            await result.focus()
            await page.evaluate("renderMarketRail()")
            assert await page.locator("#marketRail :focus").get_attribute("data-symbol") == "BTCUSDT"
            await page.keyboard.press("Enter")
            await page.wait_for_selector('#marketRail [data-symbol=BTCUSDT][aria-current="true"]')
            assert "BTCUSDT" in await page.inner_text(".market-context")
            assert await page.locator("#markets").is_hidden()
            await page.fill("#railQuery", "")
            await page.click("[data-tool=book]")
            await page.wait_for_selector(".bookrow")
            await snap("workspace-desktop")
            await page.click("#wide")
            assert not await page.locator("#marketRail").is_visible()
            await page.click("#wide")
            await page.click("[data-tool=context]")
            await page.route("**/api/markets", lambda r: r.fulfill(status=503, json={"error":"Нет котировок"}))
            await page.evaluate("loadMarkets()")
            await page.get_by_text("Нет свежих данных Bybit для BTCUSDT").wait_for()
            assert not await page.locator(".market-context").is_visible()
            assert await page.locator("[data-order=Buy]").is_disabled()
            await page.wait_for_selector("#warning")
            await page.unroute("**/api/markets")
            await page.evaluate("loadMarkets()")
            assert await page.locator("[data-order=Buy]").is_enabled()
            await page.unroute("**/*")
            await page.evaluate("delete window.Telegram")
            await page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url) else r.abort())
            await page.reload()
            await page.wait_for_selector("#openBot")
            assert not await page.locator("main").is_visible()
            await browser.close()
            print("OK — mobile, desktop, guest, charts, favorites, order book, paper order + close, agent, lab, V5 context, stale/refusal")


if __name__ == "__main__":
    asyncio.run(check())

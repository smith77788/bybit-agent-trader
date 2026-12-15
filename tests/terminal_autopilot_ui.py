"""Browser smoke for the demo autopilot dashboard. No order or setting writes."""
import asyncio
import json
import os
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
            browser = await pw.chromium.launch(executable_path=os.environ.get("CHROME_BIN") or shutil.which("chromium"))
            page = await browser.new_page(viewport={"width":320,"height":667}, is_mobile=True, has_touch=True)
            page.set_default_timeout(4500)
            errors, traffic = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))
            auth = json.dumps(header()["X-Init-Data"])
            flags = {"enabled":False,"failed":False,"held":False,"bad":False,"limits":{}}
            waiting = asyncio.Event()
            release = asyncio.Event()
            async def route(r):
                if r.request.url.startswith(url):
                    traffic.append((r.request.method,r.request.url))
                    if "/api/autopilot" not in r.request.url:
                        return await r.continue_()
                    if flags["held"]:
                        waiting.set()
                        await release.wait()
                    if flags["failed"]:
                        return await r.fulfill(status=503,json={"error":"no data"})
                    if flags["bad"]:
                        return await r.fulfill(json={"enabled":"false","paper_control":True})
                    return await r.fulfill(json={"enabled":flags["enabled"],"max_positions":2,
                        "max_orders_per_day":6,"orders_today":1,"min_turnover_musd":50,
                        "scan_top":8,"max_spread_bps":8,"positions":[],"paper_control":True, **flags["limits"]})
                if r.request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript",body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+"}}")
                await r.abort()

            await page.route("**/*",route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")  # старт на «Главной» (ui-home)
            await page.click("body > nav [data-go=lab]")
            await page.get_by_role("heading", name="Автотрейдинг", exact=True).wait_for(timeout=900)
            await page.get_by_text("Выключен настройками").wait_for()
            assert "1 / 6" in await page.inner_text("#autopilotData")
            rules = page.locator("#autopilotRules")
            summary = rules.get_by_text("Правила отбора", exact=True)
            assert await page.locator("#autopilotReceipt time").get_attribute("datetime")
            assert await summary.is_visible(), "supported filter settings are missing from the demo UI"
            assert not await rules.locator("div").first.is_visible()
            await summary.click()
            await rules.get_by_text("50 млн USDT", exact=True).wait_for()
            await rules.get_by_text("8 б.п.", exact=True).wait_for()
            await summary.focus()
            flags["limits"] = {"max_positions":0,"min_turnover_musd":None,"max_spread_bps":"8"}
            await page.evaluate("loadAutopilotStatus()")
            assert await summary.evaluate("(el) => document.activeElement === el && el.parentElement.open")
            assert await rules.get_by_text("0", exact=True).is_visible()
            assert await rules.get_by_text("Не получено", exact=True).count() == 2
            assert not await rules.get_by_text("50 млн USDT", exact=True).is_visible()
            flags["limits"] = {}
            assert not await page.locator("#experiment").is_visible()
            flags["failed"] = True
            await page.click("#autopilotRefresh")
            await page.get_by_text("Статус недоступен").wait_for()
            assert "1 / 6" not in await page.inner_text("#autopilotData")
            assert not await rules.is_visible()
            assert await page.locator("#autopilotReceipt time").count() == 0
            flags.update(failed=False,bad=True)
            await page.click("#autopilotRefresh")
            await page.get_by_text("Статус недоступен").wait_for()
            flags.update(bad=False,held=True,enabled=True)
            await page.click("#autopilotRefresh")
            await waiting.wait()
            await page.click("body > nav [data-go=markets]")
            release.set()
            await page.wait_for_timeout(80)
            assert "Разрешён настройками" not in await page.locator("#autopilotData").text_content()
            flags.update(held=False,enabled=True)
            await page.click("body > nav [data-go=lab]")
            await page.get_by_text("Разрешён настройками").wait_for()
            flags["limits"] = {"paper_control": True}
            await page.click("#autopilotRefresh")
            await page.get_by_text("Нет подтверждённой записи", exact=True).wait_for()
            valid_tick = {"outcome":"outcome_unknown","started_at":1759999990,
                          "finished_at":1760000000,"candidates":4,"checked":3}
            flags["limits"]["last_tick"] = valid_tick
            await page.click("#autopilotRefresh")
            await page.get_by_text("Итог демо-действия неизвестен", exact=False).wait_for()
            await page.get_by_text("проверено 3 из 4", exact=False).wait_for()
            invalid = [
                {**valid_tick, "outcome":["recorded_order"]},
                {**valid_tick, "started_at":None},
                {**valid_tick, "started_at":1760000005},
                {**valid_tick, "outcome":"recorded_order", "checked":0},
            ]
            for (width,height), bad_tick in zip([(320,667),(390,844),(430,932),(1280,840)], invalid):
                await page.set_viewport_size({"width":width,"height":height})
                flags["limits"]["last_tick"] = bad_tick
                await page.click("#autopilotRefresh")
                await page.get_by_text("Нет подтверждённой записи", exact=True).wait_for()
                assert await page.locator("#autopilotToggle").is_enabled()
                assert "Остановить" in await page.locator("#autopilotToggle").inner_text()
                assert not await page.get_by_text("Демо-заявка записана", exact=False).count()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert await summary.is_visible()
                assert await rules.get_by_text("50 млн USDT", exact=True).is_visible()
                flags["limits"]["last_tick"] = {**valid_tick, "outcome":"recorded_order"}
                await page.click("#autopilotRefresh")
                await page.get_by_text("Демо-заявка записана в журнал", exact=False).wait_for()
            await page.locator("#labResearch > summary").click()
            assert await page.locator("#experiment").is_visible()
            assert all(method=="GET" for method,_ in traffic) and not errors and not engine.ex.positions()
            await browser.close()
            print("OK — autopilot status, invalid/503, return after late request, 4 widths, no POST")


if __name__ == "__main__":
    asyncio.run(check())

"""Demo-autopilot position symbols are read-only and follow the latest signed status."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlparse

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


async def main():
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.getenv("CHROME_BIN") or shutil.which("chromium"))
            token = header()["X-Init-Data"]
            proof = json.dumps(token)
            replacement = header(43)["X-Init-Data"]
            for width in (320, 390, 430, 1280):
                page = await browser.new_page(
                    viewport={"width": width, "height": 844}, is_mobile=width < 600
                )
                page.set_default_timeout(2600)
                status = {"enabled": False, "paper_control": True, "scan_top": 8,
                          "orders_today": 2, "max_orders_per_day": 6, "max_positions": 3,
                          "min_turnover_musd": 50, "max_spread_bps": 8,
                          "positions": ["SOLUSDT", "ETHUSDT"]}
                response_status = 200
                errors, writes, chart_reads = [], [], []
                page.on("pageerror", lambda error: errors.append(str(error)))

                async def route(r):
                    if not r.request.url.startswith(url):
                        if r.request.url.startswith("https://telegram.org/"):
                            return await r.fulfill(content_type="application/javascript", body=(
                                "window.Telegram={WebApp:{ready(){},expand(){},initData:"+proof+","
                                "BackButton:{show(){window.fixtureBackVisible=true},"
                                "hide(){window.fixtureBackVisible=false},"
                                "onClick(fn){window.fixtureBack=fn}}}}"
                            ))
                        return await r.abort()
                    if r.request.method != "GET":
                        writes.append(r.request.method)
                        return await r.abort()
                    if urlparse(r.request.url).path == "/api/chart":
                        chart_reads.extend(parse_qs(urlparse(r.request.url).query).get("symbol", []))
                    if r.request.url.endswith("/api/autopilot"):
                        signed = (await r.request.all_headers())["x-init-data"]
                        if signed == replacement:
                            return await r.fulfill(json={**status, "positions": ["ETHUSDT"]})
                        assert signed == token
                        return await r.fulfill(status=response_status, json=status)
                    return await r.continue_()

                await page.route("**/*", route)
                await page.goto(url)
                await page.click("body > nav [data-go=lab]")
                rules = page.locator("#autopilotData")
                pairs = rules.get_by_text("Пары демо-автотрейда", exact=True)
                sol = rules.get_by_role("button", name="Открыть график SOLUSDT")
                eth = rules.get_by_role("button", name="Открыть график ETHUSDT")
                await expect(sol).to_be_visible()
                await expect(eth).to_be_visible()
                await sol.focus()
                await page.evaluate("void loadAutopilotStatus()")
                await page.wait_for_function("autopilotRequest === null")
                assert await sol.evaluate("button => button === document.activeElement")
                await sol.evaluate("button => window.retiredDemoPair = button")
                chart_reads.clear()
                await sol.click()
                await page.wait_for_function("tab === 'trade' && symbol === 'SOLUSDT'")
                await expect(page.locator("#trade")).to_be_visible()
                for _ in range(70):
                    if "SOLUSDT" in chart_reads:
                        break
                    await asyncio.sleep(.03)
                assert "SOLUSDT" in chart_reads, chart_reads
                assert await page.evaluate("window.fixtureBackVisible === true"), "native Back is missing on Lab chart"
                await page.evaluate("window.fixtureBack()")
                await page.wait_for_function("tab === 'lab' && symbol === 'SOLUSDT'")
                await expect(eth).to_be_visible()
                await page.evaluate("window.retiredDemoPair.click()")
                assert await page.evaluate("tab === 'lab'")
                await expect(pairs).to_be_visible()
                await expect(page.get_by_text("Выключен настройками", exact=True)).to_be_visible()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                status["positions"] = []
                await page.click("#autopilotRefresh")
                await expect(rules.get_by_text("Пары не получены", exact=True)).to_be_visible()
                assert not await sol.count() and not await eth.count()
                status["positions"] = ["SOLUSDT", "Некорректное значение"]
                await page.click("#autopilotRefresh")
                await expect(rules.get_by_text("Пары не получены", exact=True)).to_be_visible()
                assert not await rules.get_by_text("Некорректное значение", exact=True).count()
                status["positions"] = ["BTCUSDT"]
                await page.click("#autopilotRefresh")
                await expect(rules.get_by_role("button", name="Открыть график BTCUSDT")).to_be_visible()
                status["paper_control"] = False
                await page.click("#autopilotRefresh")
                await expect(rules.get_by_text("Статус демо-автотрейда не подтверждён сервером.", exact=True)).to_be_visible()
                assert not await pairs.count()
                assert not await rules.get_by_role("button", name="Открыть график BTCUSDT").count()
                response_status = 503
                await page.click("#autopilotRefresh")
                await expect(page.get_by_text("Статус недоступен", exact=True)).to_be_visible()
                await page.click("body > nav [data-go=trade]")
                assert await page.evaluate("window.fixtureBackVisible === false"), "old Lab return leaked into tab"
                await page.evaluate("window.fixtureBack()")
                assert await page.evaluate("tab === 'trade'")
                response_status = 200
                status.update(paper_control=True, positions=["SOLUSDT"])
                await page.click("body > nav [data-go=lab]")
                await expect(sol).to_be_visible()
                chart_reads.clear()
                # Same task, before the periodic status read can retire the old DOM.
                await sol.evaluate("(el, next) => { Telegram.WebApp.initData = next; el.click(); }", replacement)
                assert await page.evaluate("tab === 'lab'"), "old signed position opened in the new session"
                await expect(sol).to_have_count(0)
                await expect(eth).to_be_visible()
                assert "SOLUSDT" not in chart_reads, chart_reads
                await eth.click()
                await page.wait_for_function("tab === 'trade' && symbol === 'ETHUSDT'")
                assert not writes and not errors and not engine.ex.positions()
                await page.close()
            await browser.close()
    print("OK — demo-position charts at 320/390/430/1280; stale controls inert, no writes")


if __name__ == "__main__":
    asyncio.run(main())

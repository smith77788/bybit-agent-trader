"""Signed local browser regressions for autopilot status; no writes."""
import asyncio
import json
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright
from test_terminal import header, terminal_app


async def check(scenario):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            page = await browser.new_page(viewport={"width": 320, "height": 667}, is_mobile=True)
            page.set_default_timeout(3500)
            started, release, finished = (asyncio.Event() for _ in range(3))
            errors, writes = [], []
            hold = False
            page.on("pageerror", lambda error: errors.append(str(error)))
            if scenario == "timeout":
                await page.add_init_script("""
                    Object.defineProperty(AbortSignal, 'timeout', { value: undefined });
                    const originalTimer = window.setTimeout;
                    window.setTimeout = (fn, ms, ...args) =>
                      originalTimer(fn, ms === 12000 ? 150 : ms, ...args);
                """)
            auth = json.dumps(header()["X-Init-Data"])

            async def route(r):
                if r.request.url.startswith(url):
                    if r.request.method != "GET":
                        writes.append(r.request.method)
                    if not r.request.url.endswith("/api/autopilot"):
                        return await r.continue_()
                    if hold:
                        started.set()
                        await release.wait()
                        try:
                            return await r.fulfill(status=403, json={"error": "old request refused"})
                        finally:
                            finished.set()
                    return await r.fulfill(json={"enabled": False, "paper_control": True,
                        "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6})
                if r.request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+"}}")
                await r.abort()

            await page.route("**/*", route)
            try:
                await page.goto(url)
                await page.wait_for_selector(".price")
                await page.click("nav [data-go=lab]")
                await page.get_by_text("Выключен настройками").wait_for()
                hold = True
                if scenario == "timeout":
                    await page.click("#autopilotToggle")
                    await page.evaluate("void loadAutopilotStatus()")
                    await asyncio.wait_for(started.wait(), 3)
                    await page.get_by_text("Статус недоступен").wait_for(timeout=1500)
                    assert not await page.locator("#autopilotConfirm").is_visible()
                    assert await page.locator("#autopilotRefresh").is_enabled()
                    hold = False
                    await page.click("#autopilotRefresh")
                    await page.get_by_text("Выключен настройками").wait_for()
                else:
                    await page.click("#autopilotRefresh")
                    await asyncio.wait_for(started.wait(), 3)
                    await page.click("nav [data-go=markets]")
                    hold = False
                    await page.click("nav [data-go=lab]")
                    await page.get_by_text("Выключен настройками").wait_for()
                release.set()
                await asyncio.wait_for(finished.wait(), 3)
                await page.wait_for_timeout(120)
                assert await page.locator("#gate").is_hidden(), "old 403 gated the fresh view"
                assert await page.get_by_text("Выключен настройками").is_visible()
                assert not await page.locator("#autopilotConfirm").is_visible()
                assert not writes and not errors and not engine.ex.positions()
            finally:
                release.set()
                await browser.close()
            print(f"OK — {scenario}, no replay or writes")


if __name__ == "__main__":
    for scenario in sys.argv[1:] or ("timeout", "late"):
        asyncio.run(check(scenario))

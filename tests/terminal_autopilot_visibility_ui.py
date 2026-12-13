"""Integrated, signed Mini App: a background visit cannot keep demo consent alive."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright
from test_terminal import header, terminal_app
from tradebot import mission_api, services_api


async def check():
    with TemporaryDirectory() as root:
        app, engine, agent = terminal_app(Path(root))
        mission_api.register_routes(app, agent, AsyncMock())
        services_api.register_routes(app, engine.s, engine, agent, AsyncMock())
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            page = await browser.new_page(viewport={"width": 320, "height": 667}, is_mobile=True)
            page.set_default_timeout(5000)
            started, release = asyncio.Event(), asyncio.Event()
            old_started, old_release, old_finished = (asyncio.Event() for _ in range(3))
            reads, writes, errors = [], [], []
            hold, enabled, hold_old_read = False, False, False
            page.on("pageerror", lambda err: errors.append(err.stack))
            init_data = header()["X-Init-Data"]
            auth = json.dumps(init_data)

            async def route(r):
                if r.request.url.startswith(url):
                    if r.request.method != "GET":
                        writes.append(r.request.url)
                        return await r.fulfill(status=400, json={"error": "test is read-only"})
                    if not r.request.url.endswith("/api/autopilot"):
                        return await r.continue_()
                    assert (await r.request.all_headers())["x-init-data"] == init_data
                    reads.append(r.request.url)
                    if hold_old_read and not old_started.is_set():
                        old_started.set()
                        await old_release.wait()
                        try:
                            return await r.fulfill(status=403, json={"error": "retired request"})
                        finally:
                            old_finished.set()
                    if hold:
                        started.set()
                        await release.wait()
                    return await r.fulfill(json={"enabled": enabled, "paper_control": True,
                        "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6})
                if r.request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+"}}")
                await r.abort()

            await page.route("**/*", route)
            try:
                await page.goto(url)
                await page.wait_for_selector("#home:not([hidden])")
                await page.click('body > nav [data-go="lab"]')
                await page.get_by_text("Выключен настройками").wait_for()
                await page.click("#autopilotToggle")
                confirm = page.locator("#autopilotConfirm")
                assert await confirm.is_visible()
                await page.evaluate("""() => {
                    window.testOldConfirm = document.querySelector('#autopilotConfirm');
                    Object.defineProperty(document, 'hidden', { configurable: true, value: true });
                    document.dispatchEvent(new Event('visibilitychange'));
                }""")
                assert not await confirm.is_visible(), "background left the old start confirmation open"
                assert await page.locator("#autopilotToggle").is_hidden()
                assert await page.locator("#autopilotReceipt").is_hidden()
                assert not await page.get_by_text("Выключен настройками").is_visible()
                # Simulate return with the current status response intentionally held.
                hold, enabled = True, True
                await page.evaluate("""() => {
                    Object.defineProperty(document, 'hidden', { configurable: true, value: false });
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.testOldConfirm.click();
                }""")
                await asyncio.wait_for(started.wait(), 4)
                assert await page.locator("#autopilotToggle").is_hidden()
                assert not writes
                release.set()
                await page.get_by_role("button", name="Остановить демо-автотрейд").wait_for()
                assert not await confirm.is_visible(), "return revived an old confirmation"
                # Same protection on a pagehide/pageshow pair without visibility events.
                await page.click("#autopilotToggle")
                assert await confirm.is_visible()
                await page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}))")
                assert not await confirm.is_visible()
                assert await page.locator("#autopilotToggle").is_hidden()
                await page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
                await page.get_by_role("button", name="Остановить демо-автотрейд").wait_for()
                hold, hold_old_read = False, True
                await page.evaluate("void loadAutopilotStatus()")
                await asyncio.wait_for(old_started.wait(), 4)
                await page.evaluate("""() => {
                    for (const hidden of [true, false]) {
                        Object.defineProperty(document, 'hidden', { configurable: true, value: hidden });
                        document.dispatchEvent(new Event('visibilitychange'));
                    }
                }""")
                await page.get_by_role("button", name="Остановить демо-автотрейд").wait_for()
                old_release.set()
                await asyncio.wait_for(old_finished.wait(), 4)
                assert await page.locator("#gate").is_hidden(), "stale 403 closed the fresh view"
                for width in (320, 390, 430, 1280):
                    await page.set_viewport_size({"width": width, "height": 844})
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert len(reads) >= 3 and not writes and not errors and not engine.ex.positions(), (len(reads), writes, errors)
            finally:
                release.set()
                old_release.set()
                await browser.close()
    print("OK — background and page cache retire consent; read-only refresh restores current control")


if __name__ == "__main__":
    asyncio.run(check())

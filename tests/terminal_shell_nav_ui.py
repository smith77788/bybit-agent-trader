"""Signed loopback browser check for the integrated terminal's shell at mobile widths."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from test_terminal import header, terminal_app
from tradebot import autopilot, mission_api, services_api


async def main():
    with TemporaryDirectory() as root:
        app, engine, agent = terminal_app(Path(root))
        autopilot.register_routes(app, autopilot.Autopilot(engine, agent), AsyncMock())
        mission_api.register_routes(app, agent, AsyncMock())
        services_api.register_routes(app, engine.s, engine, agent, AsyncMock())
        auth = json.dumps(header()["X-Init-Data"])
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            for width in (320, 390, 430, 1280):
                page = await browser.new_page(viewport={"width": width, "height": 844},
                    is_mobile=width < 950, has_touch=width < 950)
                page.set_default_timeout(5000)
                writes, errors = [], []
                page.on("pageerror", lambda error: errors.append(str(error)))

                async def route(r):
                    if r.request.url.startswith(url):
                        if r.request.method == "GET":
                            return await r.continue_()
                        writes.append(r.request.url)
                        return await r.fulfill(status=400, json={"error": "test is read-only"})
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+"}}")
                    await r.abort()

                await page.route("**/*", route)
                await page.goto(url)
                await page.wait_for_selector("#home:not([hidden])")
                chrome = await page.evaluate("""() => {
                    const nested = document.querySelector('#home nav.uh-actions');
                    const top = document.querySelector('header.top')
                    return {width: innerWidth, scroll: document.documentElement.scrollWidth,
                        nestedNav: getComputedStyle(nested).position,
                        topRight: Math.max(...[...top.children].map(e=>e.getBoundingClientRect().right))};
                }""")
                assert chrome["width"] == width and chrome["scroll"] <= width, (width, chrome)
                assert chrome["nestedNav"] == "static", (width, chrome)
                assert chrome["topRight"] <= width, (width, chrome)
                if width < 950:
                    # Emulate Telegram's nonzero bottom inset; verify the actual button hit.
                    await page.evaluate("""document.documentElement.style.setProperty(
                        '--tg-content-safe-area-inset-bottom', '24px')""")
                    assert await page.locator("body > nav").evaluate(
                        "n => getComputedStyle(n).paddingBottom") == "24px"
                    await page.evaluate("scrollTo(0, document.documentElement.scrollHeight)")
                bar = page.locator("body > nav")
                await bar.locator('[data-go="lab"]').click()
                await page.wait_for_selector("#lab:not([hidden])")
                await page.locator("#autopilotToggle:not([hidden])").wait_for()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                await bar.locator('[data-go="trade"]').click()
                await page.wait_for_selector("#trade:not([hidden]) .ut-host.uit")
                await bar.locator('[data-go="markets"]').click()
                await page.wait_for_selector("#markets:not([hidden]) #uiMarkets")
                await bar.locator('[data-go="home"]').click()
                await page.wait_for_selector("#home:not([hidden])")
                # The service sheet must still be above the terminal nav, not underneath it.
                await page.locator('header.top [aria-label="Услуги"]').click()
                await page.locator("#svc:not([hidden])").wait_for()
                assert await page.locator("#svc").evaluate("""el => {
                    const r = el.getBoundingClientRect();
                    return el.contains(document.elementFromPoint(r.width / 2, r.height - 5));
                }""")
                await page.locator("#svcBack").click()
                assert await page.locator("#svc").is_hidden()
                assert not writes and not errors, (writes, errors)
                await page.close()
            assert not engine.ex.positions()
            await browser.close()
    print("OK — shell and navigation 320/390/430/1280, safe area and service overlay, no writes")


if __name__ == "__main__":
    asyncio.run(main())

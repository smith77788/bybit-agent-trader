"""Native Back from the market picker returns to its actual entry screen."""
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
            for width in (320, 390, 430):
                page = await browser.new_page(viewport={"width": width, "height": 844},
                                              is_mobile=True, has_touch=True)
                page.set_default_timeout(5000)
                errors, writes = [], []
                page.on("pageerror", lambda error: errors.append(error.stack))

                async def route(r):
                    if r.request.url.startswith(url):
                        if r.request.method == "GET":
                            return await r.continue_()
                        writes.append(r.request.url)
                        return await r.fulfill(status=400, json={"error": "test is read-only"})
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+
                            ",BackButton:{onClick(fn){window.nativeBack=fn},"
                            "show(){window.nativeBackVisible=true},hide(){window.nativeBackVisible=false}}}}")
                    await r.abort()

                async def visible_section():
                    return await page.locator("main > section:not([hidden])").get_attribute("id")

                async def return_from_market(expected):
                    await page.wait_for_selector("#markets:not([hidden]) #uiMarkets")
                    assert await page.evaluate("window.nativeBackVisible === true")
                    await page.evaluate("window.nativeBack()")
                    assert await visible_section() == expected, (
                        width, expected, await visible_section()
                    )

                await page.route("**/*", route)
                await page.goto(url)
                await page.wait_for_selector("#home:not([hidden])")
                nav = page.locator("body > nav")
                await nav.locator('[data-go="lab"]').click()
                await page.wait_for_selector("#lab:not([hidden])")
                await page.locator("#labResearch > summary").click()
                original_pair = await page.locator("#labSymbol").inner_text()
                await page.locator("#labSymbol").click()
                await return_from_market("lab")
                assert await page.locator("#labResearch").get_attribute("open") is not None
                assert await page.locator("#labSymbol").inner_text() == original_pair

                for source in ("home", "trade"):
                    await nav.locator(f'[data-go="{source}"]').click()
                    await nav.locator('[data-go="markets"]').click()
                    await return_from_market(source)

                assert not writes and not errors, (writes, errors)
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                await page.close()
            assert not engine.ex.positions()
            await browser.close()
    print("OK — native Back restores the lab, home or chart at 320/390/430, no writes")


if __name__ == "__main__":
    asyncio.run(main())

"""The signed terminal recovers from a transient boot failure without a new document."""
import asyncio
import json
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app
from tradebot import autopilot, mission_api, services_api


async def main(stall_only=False):
    with TemporaryDirectory() as root:
        app, engine, agent = terminal_app(Path(root))
        autopilot.register_routes(app, autopilot.Autopilot(engine, agent), AsyncMock())
        mission_api.register_routes(app, agent, AsyncMock())
        services_api.register_routes(app, engine.s, engine, agent, AsyncMock())
        token = header()["X-Init-Data"]
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            transient = [] if stall_only else [(w, False) for w in (320, 390, 430, 1280)]
            for width, stall in [*transient, (320, True), (390, True), (430, True)]:
                page = await browser.new_page(viewport={"width": width, "height": 844},
                                              is_mobile=width < 600, has_touch=width < 600)
                page.set_default_timeout(6500)
                errors, writes, reads = [], [], []
                state_evaluations = 0
                first, release_first, busy, release = (asyncio.Event() for _ in range(4))
                if stall:
                    await page.add_init_script("""
                        Object.defineProperty(AbortSignal, 'timeout', {value: undefined});
                        const originalTimer = window.setTimeout;
                        let capFirst = true;
                        window.setTimeout = (fn, delay, ...args) => {
                            if (capFirst && delay === 20000) {
                                capFirst = false;
                                delay = 200;
                            }
                            return originalTimer(fn, delay, ...args);
                        };
                    """)
                page.on("pageerror", lambda e: errors.append(str(e)))

                async def route(r):
                    nonlocal state_evaluations
                    if r.request.url.startswith(url):
                        if r.request.method != "GET":
                            writes.append(r.request.url)
                            return await r.fulfill(status=400, json={"error": "read-only fixture"})
                        path = r.request.url.removeprefix(url)
                        if path.startswith("api/"):
                            reads.append(path)
                        if path == "api/state":
                            assert (await r.request.all_headers())["x-init-data"] == token
                            state_evaluations += 1
                            if state_evaluations == 1:
                                first.set()
                                if stall:
                                    await release_first.wait()
                                    try:
                                        return await r.fulfill(status=403, json={"error": "expired old request"})
                                    except Exception:
                                        return  # The browser may have already abandoned the intercepted request.
                                return await r.fulfill(status=503, json={"error": "fixture temporarily unavailable"})
                            if state_evaluations == 2:
                                busy.set()
                                await release.wait()
                        return await r.continue_()
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) + "}}")
                    await r.abort()

                try:
                    await page.route("**/*", route)
                    await page.goto(url)
                    await asyncio.wait_for(first.wait(), timeout=3)
                    await expect(page.locator("#retry")).to_be_visible(timeout=1400 if stall else 6500)
                    await expect(page.locator("#mode")).to_have_text("Нет связи")
                    await expect(page.locator("#settings")).to_be_hidden()
                    await expect(page.locator("main")).to_be_hidden()
                    assert reads.count("api/state") == 1, reads
                    await page.evaluate("window.fixtureOriginalDocument = true")
                    await page.locator("#retry").click()
                    await asyncio.wait_for(busy.wait(), timeout=5)
                    await page.evaluate("document.querySelector('#retry').click()")
                    await expect(page.locator("main")).to_be_hidden()
                    assert reads.count("api/state") == 2, reads
                    release.set()
                    await expect(page.locator("#home")).to_be_visible()
                    await expect(page.locator("#settings")).to_be_visible()
                    await expect(page.locator("#gate")).to_be_hidden()
                    if stall:
                        release_first.set()
                        await page.wait_for_timeout(150)
                        await expect(page.locator("#gate")).to_be_hidden()
                    assert await page.evaluate("window.fixtureOriginalDocument === true")
                    assert not writes and not errors, (writes, errors)
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                finally:
                    release_first.set()
                    release.set()
                    await page.close()

            denied = await browser.new_page(viewport={"width": 320, "height": 844})
            api = []

            async def no_access(r):
                if r.request.url.startswith(url):
                    path = r.request.url.removeprefix(url)
                    if path.startswith("api/"):
                        api.append(path)
                        return await r.fulfill(status=403, json={"error": "fixture access denied"})
                    return await r.continue_()
                if r.request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) + "}}")
                await r.abort()

            await denied.route("**/*", no_access)
            await denied.goto(url)
            await expect(denied.locator("#mode")).to_have_text("Закрытый доступ")
            await expect(denied.locator("#gateText")).to_contain_text("Вход недоступен")
            await expect(denied.locator("main")).to_be_hidden()
            assert api.count("api/state") == 1, api
            await denied.close()

            assert not engine.ex.positions()
            await browser.close()
    print("OK — stalled old WebView and transient boot recover in place; current 403 stays locked")


if __name__ == "__main__":
    asyncio.run(main(stall_only='--stall-only' in sys.argv))

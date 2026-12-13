"""Measure chart traffic on the signed, integrated Mini App without external I/O."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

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
            for legacy in (False, True):
                page = await browser.new_page(viewport={"width": 320, "height": 667}, is_mobile=True)
                page.set_default_timeout(6000)
                writes, errors = [], []
                page.on("pageerror", lambda err: errors.append(err.stack))
                await page.add_init_script("""(() => {
                    window.chartCalls = [];
                    const raw = window.fetch;
                    window.fetch = function (path, ...rest) {
                        if (typeof path === 'string' && path.startsWith('/api/chart?')) {
                            const stack = new Error().stack;
                            chartCalls.push([path, stack.includes('/static/terminal.js') ? 'shell' : 'module']);
                        }
                        return raw.call(window, path, ...rest);
                    };
                })();""")
                started, release, finished = (asyncio.Event() for _ in range(3))
                hold_stale = False

                async def route(r):
                    if r.request.url.startswith(url):
                        if r.request.method != "GET":
                            writes.append(r.request.url)
                            return await r.fulfill(status=400, json={"error": "test is read-only"})
                        path = urlsplit(r.request.url).path
                        if legacy and path == "/static/ui-trade/bridge.js":
                            return await r.fulfill(content_type="application/javascript", body="")
                        if hold_stale and path == "/api/chart":
                            started.set()
                            await release.wait()
                            try:
                                return await r.fulfill(status=403, json={"error": "obsolete chart"})
                            finally:
                                finished.set()
                        return await r.continue_()
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+"}}")
                    await r.abort()

                await page.route("**/*", route)
                try:
                    await page.goto(url)
                    await page.wait_for_selector("#home:not([hidden])")
                    await page.evaluate("chartCalls.length = 0")
                    bar = page.locator("body > nav")
                    await bar.locator('[data-go="trade"]').click()
                    await page.wait_for_function("chartCalls.length >= 1")
                    if not legacy:
                        await page.wait_for_selector("#trade .ut-host.uit [data-iv='60']")
                        # Trigger the same owning shell refresh that otherwise also runs every 10s.
                        await page.evaluate("void loadChart()")
                        await page.locator("#trade .ut-host.uit [data-iv='60']").click()
                        calls = await page.evaluate("chartCalls")
                        assert [who for _, who in calls] == ["module", "module"], calls
                        assert "interval=60" in calls[-1][0], calls
                        assert await page.locator("#trade .ut-host.uit [data-iv='60']").get_attribute("aria-pressed") == "true"
                    else:
                        assert (await page.evaluate("chartCalls"))[0][1] == "shell"
                        hold_stale = True
                        await page.evaluate("void loadChart()")
                        await asyncio.wait_for(started.wait(), 4)
                        await bar.locator('[data-go="markets"]').click()
                        release.set()
                        await asyncio.wait_for(finished.wait(), 4)
                        await page.wait_for_timeout(150)
                        assert await page.locator("#gate").is_hidden(), "obsolete chart gated the visible screen"
                        assert await page.locator("#markets").is_visible()
                    assert not writes and not errors and not engine.ex.positions(), (writes, errors)
                finally:
                    release.set()
                    await page.close()
            await browser.close()
    print("OK — one active chart consumer; fallback chart remains; stale chart completion cannot gate the new view")


if __name__ == "__main__":
    asyncio.run(main())

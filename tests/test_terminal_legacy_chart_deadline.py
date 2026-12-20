"""A slow read cannot keep an old fallback chart or hold a new pair hostage."""

import asyncio
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width,check_limit", [
    (320, False), (390, False), (430, False), (1280, False), (320, True),
])
async def test_fallback_chart_times_out_even_if_webview_ignores_abort(tmp_path, width, check_limit):
    from playwright.async_api import async_playwright, expect

    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    held, release = asyncio.Event(), asyncio.Event()
    phase, writes, errors = "ready", [], []
    stalled_reads = 0
    async with TestServer(app) as server, async_playwright() as driver:
        url = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(
                viewport={"width": width, "height": 800}, is_mobile=width < 950,
            )
            page.on("pageerror", lambda err: errors.append(str(err)))
            await page.add_init_script("""(() => {
                const every = window.setInterval.bind(window);
                const after = window.setTimeout.bind(window);
                window.setInterval = (fn, ms, ...args) =>
                    ms === 2000 && fn.name === 'refresh' ? 0 : every(fn, ms, ...args);
                // Only stalled chart reads use a controlled deadline. A healthy
                // load must not race an artificially shortened CI wall clock.
                const cancel = window.clearTimeout.bind(window);
                const chartTimers = new Map();
                window.holdChartDeadline = false;
                window.setTimeout = (fn, ms, ...args) => {
                    if (!window.holdChartDeadline || ms !== 8000)
                        return after(fn, ms, ...args);
                    const id = after(() => {
                        chartTimers.delete(id);
                        fn(...args);
                    }, ms);
                    chartTimers.set(id, () => fn(...args));
                    return id;
                };
                window.clearTimeout = (id) => {
                    chartTimers.delete(id);
                    cancel(id);
                };
                window.expireHeldChart = () => {
                    if (chartTimers.size !== 1) throw new Error('Expected one chart deadline');
                    const [id, run] = chartTimers.entries().next().value;
                    window.clearTimeout(id);
                    run();
                };
                const fetchBase = window.fetch.bind(window);
                window.fetch = (url, options) => {
                    if (typeof url === 'string' && url.startsWith('/api/chart?')) {
                        const {signal, ...rest} = options;
                        return fetchBase(url, rest);
                    }
                    return fetchBase(url, options);
                };
            })()""")

            async def route(r):
                nonlocal stalled_reads
                req = r.request
                path = urlsplit(req.url)
                if path.netloc == "telegram.org":
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(url):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(path.path)
                    return await r.abort()
                if path.path == "/static/ui-trade/bridge.js":
                    return await r.fulfill(content_type="application/javascript", body="")
                if path.path != "/api/chart":
                    return await r.continue_()
                assert req.headers["x-init-data"] == proof
                if phase == "stall":
                    stalled_reads += 1
                    held.set()
                    await release.wait()
                    return await r.fulfill(status=403, json={"error": "Устаревший отказ"})
                if phase == "ready" and width == 390:
                    # Exceeds the old harness timer, not the product deadline.
                    await asyncio.sleep(0.35)
                response = await r.fetch()
                assert response.ok
                data = await response.json()
                data["position"] = {"entry": 41 if phase == "fresh" else 33, "stop": 30, "tp": 60}
                return await r.fulfill(json=data)

            await page.route("**/*", route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go="trade"]').click()
            await expect(page.locator("#legend")).to_contain_text("EMA")
            assert await page.evaluate("candles.position.entry") == 33
            phase = "stall"
            await page.evaluate("window.holdChartDeadline = true; loadChart(); loadChart(); void 0")
            await asyncio.wait_for(held.wait(), 4)
            await page.evaluate("window.expireHeldChart()")
            await expect(page.locator("#chartError")).to_have_text("График не ответил вовремя", timeout=1500)
            await expect(page.locator("#legend")).to_be_empty()
            assert await page.evaluate("candles === null")
            assert stalled_reads == 1

            if check_limit:
                held.clear()
                await page.evaluate("loadChart(); void 0")
                await asyncio.wait_for(held.wait(), 4)
                assert stalled_reads == 2
                await page.evaluate("window.expireHeldChart()")
                await expect(page.locator("#chartError")).to_have_text("График не ответил вовремя")
                await page.evaluate("loadChart()")
                assert stalled_reads == 2
                await expect(page.locator("#chartError")).to_have_text("Обновление графика задерживается")
                release.set()
                await page.wait_for_function("legacyChartInFlight === 0")

            phase = "fresh"
            await page.evaluate("window.holdChartDeadline = false; loadChart()")
            await expect(page.locator("#legend")).to_contain_text("EMA")
            assert await page.evaluate("candles.position.entry") == 41
            if not check_limit:
                # Subscribe before delivering the obsolete response.
                async with page.expect_response(lambda r: r.status == 403 and "/api/chart?" in r.url):
                    release.set()
                await page.wait_for_function("legacyChartInFlight === 0")
            await expect(page.locator("#gate")).to_be_hidden()
            assert await page.evaluate("candles.position.entry") == 41
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

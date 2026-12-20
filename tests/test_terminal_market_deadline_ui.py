"""Legacy quotes recover if a WebView ignores market-fetch cancellation."""
import asyncio
import json
import os
import time

import pytest

from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_market_deadline_recovers_with_only_two_pending_transports(width, tmp_path):
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright, expect

    chrome = os.getenv("CHROME_BIN")
    if not chrome:
        pytest.skip("provide configured Chromium")
    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    writes, errors = [], []
    elapsed, held_requests = 0, 0
    phase = "initial"

    async with TestServer(app) as server, async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 950)
            page.set_default_timeout(6000)
            await page.clock.install()
            page.on("pageerror", lambda e: errors.append(str(e)))

            async def route(r):
                nonlocal held_requests
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(req.method)
                    return await r.abort()
                if req.url.split("?", 1)[0].endswith("/ui-trade/bridge.js"):
                    return await r.fulfill(content_type="application/javascript", body="/* legacy fixture */")
                if not req.url.endswith("/api/markets"):
                    return await r.continue_()
                assert req.headers["x-init-data"] == proof
                was_held = phase == "held"
                if was_held:
                    idx = held_requests
                    held_requests += 1
                    if idx >= len(entered):
                        return await r.abort()
                    entered[idx].set()
                    await release[idx].wait()
                    if idx == 0:
                        return await r.fulfill(status=403, json={"error": "нет доступа"})
                price = "63333" if not was_held and phase == "fresh" else "62020"
                return await r.fulfill(json={"time": int(time.time()) + elapsed, "tickers": [
                    {"symbol": "BTCUSDT", "price": price, "change": "0.01",
                     "high": "64000", "low": "61500", "funding": "0.001"}]})

            await page.add_init_script("""(() => {
                const interval = window.setInterval.bind(window);
                window.setInterval = (fn, ms, ...args) =>
                    fn.name === "refresh" && ms === 2000 ? 0 : interval(fn, ms, ...args);
                const realFetch = window.fetch.bind(window);
                window.fetch = (url, options) => String(url) === "/api/markets"
                    ? realFetch(url, {...options, signal: undefined})
                    : realFetch(url, options);
            })()""")
            await page.route("**/*", route)
            await page.goto(base)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go="trade"]').click()
            await page.wait_for_function("() => !marketBusy && ticker()?.price === '62020'")
            phase = "held"
            for started in entered:
                await page.evaluate("() => { void loadMarkets(); }")
                await asyncio.wait_for(started.wait(), 4)
                await page.clock.fast_forward(20_050)
                elapsed += 20
                assert not await page.evaluate("marketBusy")
                await expect(page.locator("#quote .price")).to_have_count(0)
                await expect(page.locator('#tradeActions [data-order="Buy"]')).to_be_disabled()

            await page.evaluate("Promise.all([loadMarkets(),loadMarkets(),loadMarkets()])")
            assert held_requests == 2
            async with page.expect_response(lambda r: r.url.endswith("/api/markets") and r.status == 403):
                release[0].set()
            await page.wait_for_function("marketReadsInFlight === 1")
            await expect(page.locator("body > nav")).to_be_visible()

            phase = "fresh"
            await page.evaluate("loadMarkets()")
            await page.wait_for_function("() => !marketBusy && ticker()?.price === '63333'")
            await expect(page.locator("#quote .price")).to_be_visible()
            release[1].set()
            await page.wait_for_function("marketReadsInFlight === 0")
            await expect(page.locator("#quote .price")).to_be_visible()
            assert await page.evaluate("ticker()?.price === '63333'")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not writes and not errors and not engine.ex.positions()
        finally:
            for stop in release:
                stop.set()
            await browser.close()

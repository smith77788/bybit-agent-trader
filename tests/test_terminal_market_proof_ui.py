"""A delayed market read does not affect a replacement Telegram session."""

import asyncio
import json
import os
import time

import pytest

from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width, late_status", [(320, 403), (390, 200), (430, 403), (1280, 200)])
async def test_market_read_is_bound_to_signed_session(width, late_status, tmp_path):
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright, expect

    chrome = os.getenv("CHROME_BIN")
    if not chrome:
        pytest.skip("provide configured Chromium")
    app, engine, _ = terminal_app(tmp_path)
    prior, replacement = (header(uid)["X-Init-Data"] for uid in (42, 43))
    held, release = asyncio.Event(), asyncio.Event()
    writes, errors = [], []
    mode = "initial"

    def quote(price):
        return {"time": int(time.time()), "tickers": [
            {"symbol": "BTCUSDT", "price": str(price), "change": "0.01",
             "high": str(price + 5), "low": str(price - 5), "funding": "0.001"},
        ]}

    async with TestServer(app) as server, async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 950)
            page.set_default_timeout(6000)
            page.on("pageerror", lambda e: errors.append(str(e)))

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(prior) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(req.method)
                    return await r.abort()
                if req.url.split("?", 1)[0].endswith("/ui-trade/bridge.js"):
                    return await r.fulfill(content_type="application/javascript", body="/* legacy fixture */")
                if not req.url.endswith("/api/markets"):
                    return await r.continue_()
                sent = req.headers["x-init-data"]
                if mode == "hold" and sent == prior:
                    held.set()
                    await release.wait()
                    if late_status == 403:
                        return await r.fulfill(status=403, json={"error": "нет доступа"})
                    return await r.fulfill(json=quote(61313))
                if mode == "deny" and sent == replacement:
                    return await r.fulfill(status=403, json={"error": "нет доступа"})
                assert sent == (prior if mode == "initial" else replacement)
                return await r.fulfill(json=quote(62020 if mode == "initial" else 63333))

            await page.add_init_script("""(() => {
                const interval = window.setInterval.bind(window);
                window.setInterval = (fn, ms, ...args) =>
                    fn.name === "refresh" && ms === 2000 ? 0 : interval(fn, ms, ...args);
            })()""")
            await page.route("**/*", route)
            await page.goto(base)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go="trade"]').click()
            await page.wait_for_function("() => !marketBusy && ticker()?.price === '62020'")
            mode = "hold"
            await page.evaluate("() => { window.fixtureMarketRead = loadMarkets(); }")
            await asyncio.wait_for(held.wait(), 4)
            await page.evaluate("proof => { window.Telegram.WebApp.initData = proof; }", replacement)
            release.set()
            await page.evaluate("window.fixtureMarketRead")
            await expect(page.locator("body > nav")).to_be_visible()
            assert not await page.evaluate("tickers.some(t => t.price === '61313')")

            mode = "fresh"
            await page.evaluate("loadMarkets()")
            await page.wait_for_function("() => !marketBusy && ticker()?.price === '63333'")
            await expect(page.locator("#quote .price")).to_be_visible()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")

            mode = "deny"
            await page.evaluate("loadMarkets()")
            await expect(page.locator("#gate")).to_be_visible()
            await expect(page.locator("body > nav")).not_to_be_visible()
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

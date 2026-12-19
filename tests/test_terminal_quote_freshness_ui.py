"""Signed, offline coverage for the terminal-owned legacy quote and action gate."""

import asyncio
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
def test_legacy_terminal_does_not_display_or_admit_unproven_quotes(width, tmp_path):
    chrome = os.environ.get("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    pytest.importorskip("playwright.async_api")
    asyncio.run(check(width, tmp_path, chrome))


async def check(width, tmp_path: Path, chrome: str):
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright, expect

    app, engine, _ = terminal_app(tmp_path)
    async with TestServer(app) as server, async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 950)
        proof = header()["X-Init-Data"]
        held, release = asyncio.Event(), asyncio.Event()
        writes, errors, market_reads = [], [], []
        mode = "future"
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=(
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:"
                    + json.dumps(proof) + "}}"
                ))
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.method)
                return await r.abort()
            if req.url.split("?", 1)[0].endswith("/ui-trade/bridge.js"):
                return await r.fulfill(content_type="application/javascript", body="/* legacy terminal fixture */")
            if not req.url.endswith("/api/markets"):
                return await r.continue_()
            assert req.headers["x-init-data"] == proof
            market_reads.append(mode)
            if mode == "hold":
                held.set()
                await release.wait()
            offset = 30 if mode == "future" else 0
            stamp = int(time.time()) + offset
            if mode == "near":
                await page.evaluate("""stamp => {
                    window.fixtureMarketClock = [stamp * 1000 + 24200, performance.now()];
                }""", stamp)
            return await r.fulfill(json={
                "time": stamp,
                "tickers": [{"symbol": "BTCUSDT", "price": "61616", "change": "0.01",
                             "high": "61700", "low": "61500", "funding": "0.001"}],
            })

        await page.add_init_script("""(() => {
          const now = Date.now.bind(Date);
          Date.now = () => {
            const [stamp, start] = window.fixtureMarketClock || [];
            return stamp ? stamp + performance.now() - start : now() + (window.fixtureClockOffset || 0);
          };
          const interval = window.setInterval.bind(window);
          window.setInterval = (fn, ms, ...args) => {
            if (fn.name === "refresh" && ms === 2000) { window.fixtureRefresh = fn; return 0; }
            return interval(fn, ms, ...args);
          };
        })()""")
        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go="trade"]').click()
            bad = page.locator("#quote").get_by_text("Нет свежих котировок", exact=True)
            price = page.locator("#quote .price")
            order = page.locator('#tradeActions [data-order="Buy"]')
            await page.wait_for_function("() => marketTime > 0 && !marketBusy")
            assert not await page.evaluate("!!quoteReady()")
            await expect(bad).to_be_visible()
            await expect(price).to_have_count(0)
            await expect(order).to_be_disabled()

            mode = "fresh"
            await page.evaluate("loadMarkets()")
            await expect(price).to_be_visible()
            await expect(order).to_be_enabled()

            # No periodic callback or new response at the 25-second boundary.
            mode = "near"
            await page.evaluate("loadMarkets()")
            await expect(price).to_be_visible(timeout=500)
            await expect(order).to_be_enabled(timeout=500)
            reads_at_expiry = len(market_reads)
            await expect(bad).to_be_visible(timeout=1700)
            assert len(market_reads) == reads_at_expiry
            await expect(order).to_be_disabled()
            assert not await page.evaluate("!!quoteReady()")

            await page.evaluate("window.fixtureMarketClock = null")
            mode = "fresh"
            await page.evaluate("loadMarkets()")
            await expect(price).to_be_visible()
            await expect(order).to_be_enabled()

            # A newer quote replaces the previous expiry, without inheriting it.
            mode = "near"
            await page.evaluate("loadMarkets()")
            await page.evaluate("window.fixtureMarketClock = null")
            mode = "fresh"
            await page.evaluate("loadMarkets()")
            await page.wait_for_timeout(950)
            await expect(price).to_be_visible()
            await expect(order).to_be_enabled()

            # The worker may keep an HTTP read open. Existing stale numbers
            # must retire on the terminal tick, not when that response settles.
            mode = "hold"
            await page.evaluate("""() => {
              window.fixtureClockOffset = 26_000;
              window.fixtureRefresh();
            }""")
            await asyncio.wait_for(held.wait(), 3)
            await expect(bad).to_be_visible()
            await expect(price).to_have_count(0)
            await expect(order).to_be_disabled()
            mode = "fresh"
            await page.evaluate("window.fixtureClockOffset = 0")
            release.set()
            await expect(price).to_be_visible()
            await expect(order).to_be_enabled()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

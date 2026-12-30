"""Offline signed mobile fallback Markets: stale quotes are not live prices."""
import asyncio
import json
import os
import shutil
import time

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390])
async def test_legacy_market_list_expires_without_new_read(tmp_path, width):
    pw = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium unavailable")
    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    phase = "initial"
    initial_stamp = int(time.time())
    held, release = asyncio.Event(), asyncio.Event()
    reads, writes, errors = [], [], []

    async with TestServer(app) as server, pw.async_playwright() as client:
        base = str(server.make_url("/"))
        browser = await client.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
        page = await browser.new_page(viewport={"width": width, "height": 844},
                                      is_mobile=True, has_touch=True)
        page.on("pageerror", lambda e: errors.append(str(e)))

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.method)
                return await r.abort()
            if req.url.split("?", 1)[0].endswith(("/ui-home/bridge.js", "/ui-trade/bridge.js")):
                return await r.fulfill(content_type="application/javascript", body="/* fallback fixture */")
            if not req.url.endswith("/api/markets"):
                return await r.continue_()
            assert req.headers["x-init-data"] == proof
            request_phase = phase
            reads.append(request_phase)
            if request_phase == "hold":
                held.set()
                await release.wait()
            stamp = initial_stamp
            if request_phase in ("near", "hold", "reordered"):
                stamp += 1  # same source quote during the held cache replay
            elif request_phase in ("fresh", "same_fresh"):
                stamp += 2
            elif request_phase == "newer":
                stamp += 3
            elif request_phase == "expired":
                stamp -= 30
            elif request_phase == "future":
                stamp += 30
            if request_phase == "near":
                await page.evaluate("stamp => { window.fixtureMarketClock = [stamp * 1000 + 24100, performance.now()]; }", stamp)
            price = "63333" if request_phase in ("fresh", "same_fresh", "newer") else "61616"
            return await r.fulfill(json={"time": stamp, "tickers": [
                {"symbol": "BTCUSDT", "price": price, "change": "0.01",
                 "turnover": "10000", "high": "64000", "low": "61500", "funding": "0.001"}]})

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
            await page.wait_for_function("shellStarted && !marketBusy && marketTime > 0")
            phase = "expired"
            await page.locator('body > nav [data-go="markets"]').tap()
            await page.wait_for_function("!marketBusy")
            rows = page.locator("#instruments .marketrow")
            instruments = page.locator("#instruments")
            await pw.expect(rows).to_have_count(0)
            await pw.expect(instruments).to_contain_text("Нет свежих котировок")
            phase = "future"
            await page.evaluate("loadMarkets()")
            await pw.expect(rows).to_have_count(0)
            # Rejected future timestamp must not become valid just because
            # wall time advances into its previously-invalid window.
            future_reads = len(reads)
            await page.evaluate("window.fixtureClockOffset = 30000")
            await page.locator("#filter").fill("B")
            assert await rows.count() == 0
            assert len(reads) == future_reads
            await page.evaluate("window.fixtureClockOffset = 0")

            phase = "near"
            await page.evaluate("loadMarkets()")
            await pw.expect(rows).to_have_count(1)
            phase = "hold"
            await page.evaluate("() => { void loadMarkets(); }")
            await asyncio.wait_for(held.wait(), 3)
            prior = len(reads)
            # A rollback before expiry must not prolong the accepted age.
            await page.evaluate("window.fixtureMarketClock[0] -= 2000")
            await pw.expect(rows).to_have_count(0, timeout=2200)
            await pw.expect(instruments).to_contain_text("Нет свежих котировок")
            assert len(reads) == prior
            # No GET settles. Rolling wall time back shows the same expired
            # receipt as live in R1. Check synchronously, not eventual empty.
            await page.evaluate("window.fixtureMarketClock[0] -= 2000")
            await page.locator("#filter").fill("BTC")
            assert await rows.count() == 0
            await pw.expect(page.locator("#more")).to_be_hidden()

            # The real backend can replay its cached timestamp on exchange
            # failure. A wall rollback must not give that sample a new lifetime.
            release.set()
            await page.wait_for_function("!marketBusy")
            assert await rows.count() == 0
            assert len(reads) == prior

            await page.evaluate("window.fixtureMarketClock = null")
            phase = "fresh"
            await page.evaluate("loadMarkets()")
            await page.wait_for_function("!marketBusy && ticker()?.price === '63333'")
            await pw.expect(rows).to_have_count(1)
            phase = "reordered"
            await page.evaluate("loadMarkets()")
            assert await rows.count() == 0
            phase = "same_fresh"
            await page.evaluate("loadMarkets()")
            assert await rows.count() == 0  # a retired stamp stays retired
            phase = "newer"
            await page.evaluate("loadMarkets()")
            await pw.expect(rows).to_have_count(1)

            # WebView clock jumps before periodic refresh settles; the stale
            # snapshot must be retired immediately on the existing shell tick.
            await page.evaluate("window.fixtureClockOffset = 35000; window.fixtureRefresh()")
            await pw.expect(rows).to_have_count(0)
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

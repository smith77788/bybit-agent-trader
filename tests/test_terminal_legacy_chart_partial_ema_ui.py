"""The signed fallback chart must not label a partial seed as a complete EMA."""
import json
import os
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import Quotes, header, terminal_app
from tradebot import terminal


class ShortHistory(Quotes):
    lengths = {"15": 5, "5": 20, "60": 50, "1": 10}

    def candles(self, symbol, iv, limit):
        bars = super().candles(symbol, iv, limit)[-self.lengths[iv]:]
        for bar in bars:
            bar.open = bar.high = bar.low = bar.close = 100
        return bars


@pytest.mark.parametrize("iv,count", ShortHistory.lengths.items())
def test_public_chart_returns_available_short_history(iv, count):
    result = terminal.chart_data(ShortHistory(), "BTCUSDT", iv)
    assert len(result["candles"]) == count
    assert result["analysis"] is None
    assert all(bar["close"] == 100 for bar in result["candles"])


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_partial_ema_on_signed_fallback_chart(tmp_path, width):
    from playwright.async_api import async_playwright, expect

    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    reads, writes, errors = [], [], []
    async with TestServer(app) as server, async_playwright() as driver:
        url = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(viewport={"width": width, "height": 800}, is_mobile=width < 950)
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.add_init_script("""(() => {
                const every = window.setInterval.bind(window);
                window.setInterval = (fn, ms, ...args) =>
                    ms === 2000 && fn.name === 'refresh' ? 0 : every(fn, ms, ...args);
            })()""")

            async def route(r):
                req = r.request
                path = urlsplit(req.url)
                if req.method != "GET":
                    writes.append(path.path)
                    return await r.abort()
                if path.netloc == "telegram.org":
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(url):
                    return await r.abort()
                # Exercise the real fallback when the primary bridge cannot load.
                if path.path == "/static/ui-trade/bridge.js":
                    return await r.fulfill(content_type="application/javascript", body="")
                if path.path != "/api/chart":
                    return await r.continue_()
                assert req.headers["x-init-data"] == proof
                response = await r.fetch()
                assert response.ok
                data = await response.json()
                query = parse_qs(path.query)
                iv = query["interval"][0]
                # Feed the same actual backend projection, derived solely from
                # controlled synthetic short history. Other signed routes are real.
                data.update(terminal.chart_data(ShortHistory(), "BTCUSDT", iv))
                data.update(position=None, markers=[])
                reads.append(iv)
                return await r.fulfill(json=data)

            await page.route("**/*", route)
            await page.goto(url)
            await expect(page.locator("#home:not([hidden])")).to_be_visible()
            await page.locator('body > nav [data-go="trade"]').click()

            legend = page.locator("#legend")
            async def assert_chart(iv, expected20, expected50):
                await page.wait_for_function(f"candles && candles.candles.length === {ShortHistory.lengths[iv]}")
                for period, value in [(20, expected20), (50, expected50)]:
                    await expect(legend.locator("span").filter(has_text=f"EMA{period}")).to_have_text(
                        re.compile(rf"^EMA{period}\s+{re.escape(value)}$"))
                await expect(page.locator("#trade canvas").first).to_be_visible()

            await assert_chart("15", "н/д", "н/д")
            for iv, v20, v50 in [("5", "100.00", "н/д"), ("60", "100.00", "100.00"), ("1", "н/д", "н/д")]:
                await page.locator(f'#periods [data-iv="{iv}"]').click()
                await assert_chart(iv, v20, v50)
            reads_before_toggle = reads.copy()
            await page.locator("#indicator").click()
            await expect(legend).to_be_empty()
            await page.locator("#indicator").click()
            await assert_chart("1", "н/д", "н/д")
            # Shell initialization may fetch its default interval twice. The
            # three deliberate taps use exactly their selected interval, and
            # changing indicator visibility does not fetch additional history.
            assert reads == reads_before_toggle
            assert reads[-3:] == ["5", "60", "1"]
            assert reads[:-3] and set(reads[:-3]) == {"15"}
            assert await page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
            assert not writes and not errors and not engine.ex.positions()
        finally:
            await browser.close()

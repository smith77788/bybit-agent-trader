"""The fallback chart supports a WebView without Array.prototype.findLast."""
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_legacy_marker_compatibility(tmp_path, width):
    from playwright.async_api import TimeoutError as PlaywrightTimeout, async_playwright, expect

    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    writes, errors, reads = [], [], []
    async with TestServer(app) as server, async_playwright() as pw:
        url = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(viewport={"width": width, "height": 800}, is_mobile=width < 950)
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.add_init_script("""(() => {
                delete Array.prototype.findLast;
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
                if path.path == "/static/ui-trade/bridge.js":
                    return await r.fulfill(content_type="application/javascript", body="")
                if path.path != "/api/chart":
                    return await r.continue_()
                assert req.headers["x-init-data"] == proof
                response = await r.fetch()
                assert response.ok
                data = await response.json()
                bars = data["candles"]
                assert len(bars) >= 50
                # Synthetic, sorted receipts only; no orders or writes are sent.
                data["markers"] = [
                    {"time": bars[0]["time"] - 1, "kind": "entry", "side": "Buy"},
                    {"time": bars[0]["time"], "kind": "entry", "side": "Buy"},
                    {"time": bars[1]["time"] + 1, "kind": "entry", "side": "Sell"},
                    {"time": bars[-1]["time"], "kind": "exit", "pnl": 2, "text": "+2"},
                ]
                reads.append(data["interval"])
                return await r.fulfill(json=data)

            await page.route("**/*", route)
            await page.goto(url)
            await expect(page.locator("#home:not([hidden])")).to_be_visible()
            await page.locator('body > nav [data-go="trade"]').click()
            assert await page.evaluate("typeof Array.prototype.findLast") == "undefined"
            try:
                await page.wait_for_function("candles && candles.markers.length === 4 && candles.interval === '15'", timeout=5000)
            except PlaywrightTimeout:
                pytest.fail("Fallback chart did not draw: " + await page.locator("#chartError").inner_text())
            await expect(page.locator("#chartError")).to_be_hidden()
            await expect(page.locator("#legend")).to_contain_text("EMA20")
            await expect(page.locator("#trade canvas").first).to_be_visible()
            await page.locator('#periods [data-iv="5"]').click()
            await page.wait_for_function("candles && candles.markers.length === 4 && candles.interval === '5'", timeout=5000)
            await expect(page.locator("#chartError")).to_be_hidden()
            assert reads[-1] == "5" and "15" in reads
            assert await page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
            assert not writes and not errors and not engine.ex.positions()
        finally:
            await browser.close()

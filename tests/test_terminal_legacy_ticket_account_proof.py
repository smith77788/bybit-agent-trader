"""Do not build a Paper ticket from another accepted account snapshot."""
import asyncio
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
async def test_legacy_ticket_waits_for_current_account_snapshot(tmp_path, width):
    app, engine, _ = terminal_app(tmp_path)
    old, new = [header(uid)["X-Init-Data"] for uid in (42, 43)]
    pending, release = asyncio.Event(), asyncio.Event()
    writes, errors = [], []
    async with TestServer(app) as server, async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 950)
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.add_init_script("""() => {
                const every = setInterval.bind(window);
                window.setInterval = (fn, ms, ...args) =>
                    ms === 2000 && fn.name === "refresh" ? 0 : every(fn, ms, ...args);
            }""")

            async def route(r):
                req = r.request
                path = urlsplit(req.url)
                if path.netloc == "telegram.org":
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(old) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(path.path)
                    return await r.abort()
                if path.path == "/static/ui-trade/bridge.js":
                    return await r.fulfill(content_type="application/javascript", body="")
                if path.path != "/api/state":
                    return await r.continue_()
                proof = req.headers["x-init-data"]
                response = await r.fetch()
                assert response.ok and proof in (old, new)
                result = await response.json()
                result["equity_usdt"] = 100_000 if proof == old else 200_000
                result["limits"]["risk_per_trade_pct"] = 1
                if proof == new:
                    pending.set()
                    await release.wait()
                return await r.fulfill(json=result)

            await page.route("**/*", route)
            await page.goto(base)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go="trade"]').click()
            buy = page.locator("#trade [data-order=Buy]")
            await expect(buy).to_be_enabled()
            await page.evaluate("""proof => {
                Telegram.WebApp.initData = proof;
                window.newState = loadState();
            }""", new)
            await asyncio.wait_for(pending.wait(), 5)
            # Exercise the admission guard as well as the button's disabled state.
            await page.evaluate("ticket('Buy')")
            await expect(page.locator("#sheet")).to_be_hidden(timeout=500)
            await expect(buy).to_be_disabled()
            release.set()
            await page.evaluate("window.newState")
            await expect(buy).to_be_enabled()
            await buy.click()
            await expect(page.locator("#sheet")).to_be_visible()
            await expect(page.locator("#sheet").get_by_text("2,000.00 USDT", exact=True)).to_be_visible()
            await expect(page.locator("#sheet")).not_to_contain_text("1,000.00 USDT")
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

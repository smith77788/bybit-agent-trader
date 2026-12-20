"""A backgrounded fallback chart must not show old signed positions on resume."""
import asyncio
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
async def test_waiting_resume_retires_old_chart_even_with_same_proof(tmp_path, width):
    from playwright.async_api import async_playwright, expect

    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    old_started, old_release = asyncio.Event(), asyncio.Event()
    new_started, new_release = asyncio.Event(), asyncio.Event()
    phase, writes, errors = "initial", [], []
    async with TestServer(app) as server, async_playwright() as driver:
        url = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(
                viewport={"width": width, "height": 800}, is_mobile=width < 950,
            )
            page.on("pageerror", lambda e: errors.append(str(e)))
            await page.add_init_script("""() => {
                const every = window.setInterval.bind(window);
                window.setInterval = (fn, ms, ...args) =>
                    ms === 2000 && fn.name === 'refresh' ? 0 : every(fn, ms, ...args);
            }""")

            async def route(r):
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
                observed_phase = phase
                response = await r.fetch()
                assert response.ok and req.headers["x-init-data"] == proof
                data = await response.json()
                if observed_phase == "old":
                    old_started.set()
                    await old_release.wait()
                    return await r.fulfill(status=403, json={"error": "Устаревший запрос"})
                if observed_phase == "resumed":
                    new_started.set()
                    await new_release.wait()
                data["position"] = {"entry": 41 if observed_phase == "resumed" else 33, "stop": 30, "tp": 60}
                return await r.fulfill(json=data)

            await page.route("**/*", route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go="trade"]').click()
            await expect(page.locator("#legend")).to_contain_text("EMA")
            assert await page.evaluate("candles.position.entry") == 33
            phase = "old"
            await page.evaluate("window.oldChart = loadChart(); void 0")
            await asyncio.wait_for(old_started.wait(), 5)
            await page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}));")
            phase = "resumed"
            await page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}));")
            await asyncio.wait_for(new_started.wait(), 5)
            await expect(page.locator("#legend")).to_be_empty(timeout=800)
            await expect(page.locator("#chartError")).to_have_text("Загрузка свечей…")
            assert await page.evaluate("candles === null")
            old_release.set()
            await page.evaluate("window.oldChart")
            await expect(page.locator("#gate")).to_be_hidden()
            await expect(page.locator("#legend")).to_be_empty()
            new_release.set()
            await expect(page.locator("#legend")).to_contain_text("EMA")
            assert await page.evaluate("candles.position.entry") == 41
            assert not writes and not errors and not engine.ex.positions()
        finally:
            old_release.set()
            new_release.set()
            await browser.close()

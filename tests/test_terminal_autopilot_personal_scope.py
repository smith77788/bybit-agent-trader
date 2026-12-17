"""Offline signed WebView: operator Paper controls never survive a personal view."""
import asyncio
import json
import os
import shutil

from aiohttp.test_utils import TestServer
import pytest

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
def test_personal_paper_retires_operator_controls(tmp_path, width):
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("requires the offline Paper CI Chromium browser")
    from playwright.async_api import async_playwright, expect

    async def check():
        app, engine, _ = terminal_app(tmp_path)
        async with TestServer(app) as server, async_playwright() as pw:
            origin = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=chrome)
            posted, release = asyncio.Event(), asyncio.Event()
            try:
                page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
                page.set_default_timeout(4000)
                personal, writes, errors = False, [], []
                page.on("pageerror", lambda err: errors.append(str(err)))

                async def route(r):
                    req = r.request
                    if req.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=(
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}"))
                    if not req.url.startswith(origin):
                        return await r.abort()
                    if req.url.endswith("/api/state"):
                        assert (await req.all_headers())["x-init-data"] == proof
                        return await r.fulfill(json={"mode": "paper", "personal_demo": personal,
                                                     "symbols": ["BTCUSDT"], "positions": [], "paper_balance": 1000})
                    if req.url.endswith("/api/autopilot"):
                        assert (await req.all_headers())["x-init-data"] == proof
                        if req.method == "POST":
                            writes.append(req.post_data_json)
                            posted.set()
                            await release.wait()
                            return await r.fulfill(status=403, json={"error": "synthetic permission changed"})
                        assert not personal, "personal view must not read operator autopilot"
                        return await r.fulfill(json={"enabled": True, "paper_control": True,
                                                     "positions": ["BTCUSDT"], "scan_top": 8,
                                                     "orders_today": 0, "max_orders_per_day": 6})
                    assert req.method == "GET", req.url
                    return await r.continue_()

                await page.add_init_script("""
                    const original = window.setInterval.bind(window);
                    window.setInterval = (fn, ms, ...args) =>
                      ms === 2000 && fn?.name === "refresh" ? 0 : original(fn, ms, ...args);
                """)
                await page.route("**/*", route)
                await page.goto(origin)
                await page.locator('body > nav [data-go="lab"]').click()
                toggle, sheet = page.locator("#autopilotToggle"), page.locator("#sheet")
                await toggle.click()
                await expect(page.locator("#autopilotConfirm")).to_be_visible()
                await page.evaluate("window.oldConfirm = document.querySelector('#autopilotConfirm')")
                personal = True
                await page.evaluate("loadState()")
                assert not await sheet.is_visible(), "personal account kept the operator Stop sheet"
                await expect(page.locator("#autopilotData button")).to_have_count(0)
                await page.evaluate("window.oldConfirm.click()")
                assert writes == []
                personal = False
                await page.evaluate("loadState()")
                await expect(toggle).to_be_visible()
                await toggle.click()
                await page.locator("#autopilotConfirm").click()
                await asyncio.wait_for(posted.wait(), timeout=4)
                personal = True
                await page.evaluate("loadState()")
                await expect(sheet).to_be_hidden()
                release.set()
                await page.wait_for_function("!autopilotSaving")
                await expect(page.locator("#gate")).to_be_hidden()
                assert writes == [{"enabled": False}] and not errors and not engine.ex.positions()
            finally:
                release.set()
                await browser.close()

    asyncio.run(check())

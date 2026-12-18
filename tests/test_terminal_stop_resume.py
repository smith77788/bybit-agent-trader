"""A held resume read must not remove the already-proven Paper Stop."""
import asyncio
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer

from test_agent_webapp import make_init_data
from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
async def test_paper_stop_survives_resume_without_restoring_start(tmp_path, width):
    chromium = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chromium:
        pytest.skip("Chromium unavailable")
    from playwright.async_api import async_playwright, expect

    old = header()["X-Init-Data"]
    new = make_init_data("test-local", 42, age=5)
    held, release = asyncio.Event(), asyncio.Event()
    after_resume = False
    app, engine, _ = terminal_app(tmp_path)
    async with TestServer(app) as server, async_playwright() as pw:
        url = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chromium)
        page = await browser.new_page(viewport={"width": width, "height": 740}, is_mobile=width < 950)
        writes, errors = [], []
        page.on("pageerror", lambda err: errors.append(str(err)))

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:"+json.dumps(old)+"}}")
            if not req.url.startswith(url):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.url)
                return await r.abort()
            if req.url.endswith("/api/autopilot"):
                if after_resume and not held.is_set():
                    held.set()
                    await release.wait()
                enabled = (await req.all_headers())["x-init-data"] == old
                return await r.fulfill(json={"paper_control": True, "enabled": enabled,
                    "scan_top": 8, "max_orders_per_day": 6, "orders_today": 0})
            return await r.continue_()

        try:
            await page.route("**/*", route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go="lab"]').click()
            stop = page.get_by_role("button", name="Остановить демо-автотрейд")
            confirm = page.locator('#autopilotConfirm[data-intent="stop"]')
            await expect(stop).to_be_enabled()
            await stop.click()
            await expect(confirm).to_be_visible()
            await page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}))")
            await expect(stop).to_be_hidden()
            await expect(confirm).to_be_hidden()
            after_resume = True
            await page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
            await asyncio.wait_for(held.wait(), 4)
            await expect(stop).to_be_enabled(timeout=800)
            await expect(confirm).to_be_hidden()
            await stop.click()
            await expect(confirm).to_be_visible()
            release.set()
            await expect(page.get_by_text("Разрешён настройками")).to_be_visible()
            await expect(confirm).to_be_visible()
            await page.evaluate("""proof => {
                window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}));
                tg.initData = proof;
                window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}));
            }""", new)
            await expect(stop).to_be_hidden()
            await expect(confirm).to_be_hidden()
            await expect(page.get_by_role("button", name="Запустить демо-автотрейд")).to_be_visible()
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

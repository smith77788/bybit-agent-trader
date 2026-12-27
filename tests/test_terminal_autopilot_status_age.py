"""Only fresh signed Paper status admits Start; a proven Stop stays reachable."""
import asyncio
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width,stop", [(320, False), (390, False), (320, True), (390, True), (430, True)])
@pytest.mark.asyncio
async def test_paper_status_age(width, stop, tmp_path):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        token = header()["X-Init-Data"]
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True)
        page.set_default_timeout(3500)
        posts, errors = [], []
        posted = asyncio.Event()
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            window.paperTestJump = 0;
            const native = performance.now.bind(performance), schedule = setInterval;
            Object.defineProperty(performance, 'now', {value: () => native() + window.paperTestJump});
            window.setInterval = (fn, period, ...args) => period === 2000 ? 0 : schedule(fn, period, ...args);
        """)

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if not req.url.endswith("/api/autopilot"):
                assert req.method == "GET"
                return await r.continue_()
            assert (await req.all_headers())["x-init-data"] == token
            if req.method != "GET":
                posts.append(req.post_data_json)
                posted.set()
                return await r.fulfill(status=409, json={"error": "synthetic rejection"})
            return await r.fulfill(json={
                "enabled": stop, "paper_control": True, "scan_top": 8,
                "positions": [], "orders_today": 6 if stop else 0, "max_orders_per_day": 6,
            })

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').tap()
            toggle = page.locator("#autopilotToggle")
            await pw_api.expect(toggle).to_be_enabled()
            if stop:
                await pw_api.expect(page.locator("[data-autopilot-readiness]")).to_contain_text(
                    "Дневной лимит исчерпан")
                await pw_api.expect(page.locator("[data-autopilot-readiness]")).to_contain_text(
                    "по последнему статусу")
                await pw_api.expect(page.locator("#autopilotData")).to_contain_text(
                    "Демо-заявок на момент статуса / лимит")
            if width == 390 and not stop:
                await page.evaluate("window.paperTestJump += 28000")
                await toggle.tap()
                await pw_api.expect(page.locator("#autopilotConfirm")).to_be_visible()
                await page.evaluate("window.paperTestJump += 4000")
                await page.locator("#autopilotConfirm").tap()
                await pw_api.expect(page.locator("#sheet")).not_to_be_visible()
                assert posts == [], "fresh consent cannot authorize Start with an expired status receipt"
                await page.evaluate("loadState()")  # Renew account only; scanner proof stays stale.
            else:
                await page.evaluate("window.paperTestJump += 31000")
                await page.evaluate("loadState()")  # Fresh account is not fresh scanner status.

            if stop:
                await pw_api.expect(page.locator("[data-autopilot-readiness]")).to_contain_text(
                    "Статус демо-автотрейда устарел")
                await pw_api.expect(page.locator("[data-autopilot-readiness]")).not_to_contain_text(
                    "Дневной лимит исчерпан")
                await pw_api.expect(toggle).to_have_text("Остановить демо-автотрейд")
                await toggle.tap()
                await page.locator("#autopilotConfirm").tap()
                await asyncio.wait_for(posted.wait(), 2)
                assert posts == [{"enabled": False}]
            else:
                await pw_api.expect(toggle).to_be_disabled()
                await pw_api.expect(page.locator("[data-autopilot-readiness]")).to_contain_text(
                    "Статус демо-автотрейда устарел")
                assert posts == []
                await page.locator("#autopilotRefresh").tap()
                await pw_api.expect(toggle).to_be_enabled()
                await toggle.tap()
                await pw_api.expect(page.locator("#autopilotConfirm")).to_be_visible()
                await page.locator("#autopilotCancel").tap()
                assert posts == []
            assert not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()

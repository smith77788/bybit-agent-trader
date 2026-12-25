"""A fresh scanner GET does not renew the signed account snapshot."""
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer
from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", [320, 390, 430])
@pytest.mark.asyncio
async def test_account_monotonic_age_is_independent_of_scanner(width, tmp_path):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium unavailable")
    app, engine, _ = terminal_app(tmp_path)
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        origin = str(server.make_url("/"))
        proof = header()["X-Init-Data"]
        browser = await pw.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True)
        page.set_default_timeout(5000)
        state_reads, scanner_reads, writes, errors = [], [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            window.clockJump = 0;
            const native = performance.now.bind(performance), interval = setInterval;
            Object.defineProperty(performance, 'now', {value: () => native() + window.clockJump});
            window.setInterval = (fn, period, ...args) => period === 2000 ? 0 : interval(fn, period, ...args);
        """)

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
            if not req.url.startswith(origin):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.url)
                return await r.abort()
            if req.url.endswith("/api/state"):
                state_reads.append(req.url)
            if req.url.endswith("/api/autopilot"):
                scanner_reads.append(req.url)
                return await r.fulfill(json={"enabled": False, "paper_control": True, "scan_top": 8,
                    "positions": [], "orders_today": 0, "max_orders_per_day": 6})
            return await r.continue_()

        try:
            await page.route("**/*", route)
            await page.goto(origin)
            await page.locator('body > nav [data-go="lab"]').tap()
            toggle = page.locator("#autopilotToggle")
            await pw_api.expect(toggle).to_be_enabled()
            await page.wait_for_function("accountRequest === null && autopilotRequest === null")
            old_state_count, old_scanner_count = len(state_reads), len(scanner_reads)
            # Simulate a wall clock kept near the receipt after elapsed time.
            # Only the scanner is refreshed: the account receipt is still old.
            await page.evaluate("window.clockJump += 31000; loadAutopilotStatus(true)")
            await page.wait_for_function("autopilotRequest === null")
            assert len(state_reads) == old_state_count
            assert len(scanner_reads) == old_scanner_count + 1
            await pw_api.expect(toggle).to_be_disabled(timeout=2000)
            await pw_api.expect(page.locator("[data-autopilot-readiness]")).to_contain_text("Данные счёта устарели")
            await page.locator("#autopilotRefresh").tap()
            await pw_api.expect(toggle).to_be_enabled()
            assert len(state_reads) == old_state_count + 1
            assert not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()

"""Observed account-proof turnover retires visible Lab status before the new read settles."""
import asyncio
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width,late", [(320, None), (390, 200), (430, 403)])
async def test_lab_prior_status_not_visible_while_reauthorizing(tmp_path, width, late):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    p1, p2 = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True)
        account_held, account_release, old_held, old_release = (asyncio.Event() for _ in range(4))
        status_reads, posts, errors = [], [], []
        arm_old = False
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            const originalInterval = window.setInterval.bind(window), nativeFetch = window.fetch.bind(window);
            window.setInterval = (fn, ms, ...args) => ms === 2000 ? 0 : originalInterval(fn, ms, ...args);
            window.labArmOldRead = false;
            window.fetch = (url, init) => {
                if (url !== "/api/autopilot" || init?.method !== "GET") return nativeFetch(url, init);
                const {signal, ...rest} = init, monitored = window.labArmOldRead;
                window.labArmOldRead = false;
                return nativeFetch(url, rest).then(reply => {
                    if (monitored) {
                        const decode = reply.json.bind(reply);
                        reply.json = async () => {
                            const value = await decode();
                            window.labOldStatusConsumed = true;
                            return value;
                        };
                    }
                    return reply;
                });
            };
        """)

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(p1) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                posts.append(req.method)
                return await r.abort()
            if req.url.endswith("/api/state"):
                if (await req.all_headers()).get("x-init-data") == p2:
                    account_held.set()
                    await account_release.wait()
                return await r.continue_()
            if req.url.endswith("/api/autopilot"):
                proof = (await req.all_headers()).get("x-init-data")
                assert proof in (p1, p2)
                status_reads.append(proof)
                if late and arm_old and proof == p1 and not old_held.is_set():
                    old_held.set()
                    await old_release.wait()
                    if late == 403:
                        return await r.fulfill(status=403, json={"error": "old fixture proof"})
                return await r.fulfill(json={
                    "enabled": False, "paper_control": True, "scan_top": 8,
                    "positions": ["SOLUSDT" if proof == p1 else "ETHUSDT"],
                    "orders_today": 1 if proof == p1 else 0, "max_orders_per_day": 6,
                })
            return await r.continue_()

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').tap()
            previous = page.get_by_role("button", name="Открыть график SOLUSDT")
            current = page.get_by_role("button", name="Открыть график ETHUSDT")
            await pw_api.expect(previous).to_be_visible()
            await pw_api.expect(page.locator("#autopilotReceipt")).to_be_visible()
            await page.evaluate("loadState()")  # Same proof must not discard current evidence.
            await pw_api.expect(previous).to_be_visible()
            await pw_api.expect(page.locator("#autopilotRefresh")).to_be_enabled()
            if late:
                arm_old = True
                await page.evaluate("window.labArmOldRead = true; void loadAutopilotStatus()")
                await asyncio.wait_for(old_held.wait(), 3)
            before_rotation = status_reads[:]
            await page.evaluate("proof => { Telegram.WebApp.initData = proof; void loadState(); }", p2)
            await asyncio.wait_for(account_held.wait(), 3)
            await pw_api.expect(previous).to_have_count(0, timeout=1700)
            await pw_api.expect(page.locator("#autopilotReceipt")).to_be_hidden()
            await pw_api.expect(page.locator("#autopilotRules")).to_be_hidden()
            await pw_api.expect(current).to_have_count(0)
            assert status_reads == before_rotation and p2 not in status_reads
            if late:
                old_release.set()
                await page.wait_for_function("window.labOldStatusConsumed === true")
                await pw_api.expect(previous).to_have_count(0)
                await pw_api.expect(page.locator("#gate")).to_be_hidden()
            account_release.set()
            await pw_api.expect(current).to_be_visible()
            await pw_api.expect(page.locator("#autopilotReceipt")).to_be_visible()
            assert status_reads.count(p2) == 1
            assert not posts and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            account_release.set()
            old_release.set()
            await browser.close()

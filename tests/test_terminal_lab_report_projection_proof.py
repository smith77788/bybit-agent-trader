"""Only current signed Lab report/history can be shown while the account is replaced."""
import asyncio
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width,late", [(320, None), (390, 200), (430, 403)])
async def test_saved_lab_history_retires_at_observed_account_proof_change(tmp_path, width, late):
    pw_api = pytest.importorskip("playwright.async_api")
    chromium = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chromium:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    p1, p2 = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chromium)
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True)
        p2_held, p2_release, old_held, old_release = (asyncio.Event() for _ in range(4))
        reads, writes, errors = [], [], []
        arm_old = False
        replacement_missing_interval = True
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.add_init_script("""
            const before = window.setInterval.bind(window), fetchBefore = window.fetch.bind(window);
            window.setInterval = (fn, ms, ...a) => ms === 2000 ? 0 : before(fn, ms, ...a);
            window.labArmFixture = false;
            window.fetch = (url, init) => {
                if (url !== "/api/lab" || init?.method !== "GET" || !window.labArmFixture) return fetchBefore(url, init);
                window.labArmFixture = false;
                const {signal, ...rest} = init; // Model WebView that ignores abort.
                return fetchBefore(url, rest).then(response => {
                    const json = response.json.bind(response);
                    response.json = async () => {
                        const data = await json();
                        window.oldLabFixtureConsumed = true;
                        return data;
                    };
                    return response;
                });
            };
        """)

        def report(name, previous=False):
            data = reading("BTCUSDT")
            data["report"]["summary"] = f"fixture\n{name}\n"
            if previous:
                older = report("OLD_SELECTED_HISTORY")
                older["ts"] -= 60
                data["previous"] = [older]
            return data

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(p1) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.method)
                return await r.abort()
            if req.url.endswith("/api/state"):
                if (await req.all_headers()).get("x-init-data") == p2:
                    p2_held.set()
                    await p2_release.wait()
                    if replacement_missing_interval:
                        local = await r.fetch()
                        return await r.fulfill(response=local, json={**await local.json(), "interval": None})
                return await r.continue_()
            if req.url.endswith("/api/autopilot"):
                return await r.fulfill(json={"enabled": False, "paper_control": True, "scan_top": 8,
                                              "orders_today": 0, "max_orders_per_day": 6})
            if not req.url.endswith("/api/lab"):
                return await r.continue_()
            request_headers = await req.all_headers()
            proof = request_headers.get("x-init-data")
            assert proof in (p1, p2) and request_headers.get("x-lab-symbol") == "BTCUSDT"
            reads.append(proof)
            if late and arm_old and proof == p1 and not old_held.is_set():
                old_held.set()
                await old_release.wait()
                if late == 403:
                    return await r.fulfill(status=403, json={"error": "old fixture denial"})
                return await r.fulfill(json=report("OLD_DELAYED"))
            return await r.fulfill(json=report("NEW_SAVED" if proof == p2 else "OLD_SAVED", proof == p1))

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').tap()
            await page.locator("#labResearch > summary").tap()
            result, history = page.locator("#result"), page.locator("#labHistory")
            await pw_api.expect(result).to_contain_text("OLD_SAVED")
            await pw_api.expect(page.locator("#labInterval")).not_to_be_empty()
            await pw_api.expect(page.locator("#experiment")).to_be_enabled()
            await pw_api.expect(history.locator("button")).to_have_count(2)
            await history.locator("button").nth(1).tap()
            await pw_api.expect(result).to_contain_text("OLD_SELECTED_HISTORY")
            await page.evaluate("loadState()")
            await pw_api.expect(result).to_contain_text("OLD_SELECTED_HISTORY")
            if late:
                arm_old = True
                await page.evaluate("window.labArmFixture = true; refreshLabReport()")
                await asyncio.wait_for(old_held.wait(), 3)
            prior = list(reads)
            await page.evaluate("proof => { Telegram.WebApp.initData = proof; }", p2)
            if not late:
                # The user may revisit Lab before the periodic account refresh
                # has even started.
                await page.locator('body > nav [data-go="lab"]').tap()
                await pw_api.expect(result).to_be_empty(timeout=1700)
                await pw_api.expect(history).to_be_hidden()
            await page.evaluate("loadState()")
            await asyncio.wait_for(p2_held.wait(), 3)
            if late:
                old_release.set()
                await page.wait_for_function("window.oldLabFixtureConsumed === true")
            # Revisiting Lab while the replacement account is pending must not
            # re-enable the action or reuse the previous account's timeframe.
            await page.locator('body > nav [data-go="lab"]').tap()
            await pw_api.expect(page.locator("#experiment")).to_be_disabled(timeout=1700)
            await pw_api.expect(page.locator("#labInterval")).to_be_empty(timeout=1700)
            await pw_api.expect(result).to_be_empty(timeout=1700)
            await pw_api.expect(history).to_be_hidden()
            await pw_api.expect(history.locator("button")).to_have_count(0)
            await pw_api.expect(page.locator("#gate")).to_be_hidden()
            assert reads == prior and p2 not in reads
            p2_release.set()
            await pw_api.expect(result).to_contain_text("NEW_SAVED")
            await pw_api.expect(page.locator("#labInterval")).to_have_text("Таймфрейм не подтверждён")
            await pw_api.expect(page.locator("#experiment")).to_be_disabled()
            await pw_api.expect(result).not_to_contain_text("OLD_")
            assert reads == prior + [p2] and not writes
            replacement_missing_interval = False
            await page.evaluate("loadState()")
            await pw_api.expect(page.locator("#experiment")).to_be_enabled()
            await pw_api.expect(page.locator("#labInterval")).not_to_contain_text("не подтверждён")
            await pw_api.expect(result).to_contain_text("NEW_SAVED")
            assert reads == prior + [p2, p2] and not writes and not errors and not engine.ex.positions()
        finally:
            p2_release.set()
            old_release.set()
            await browser.close()

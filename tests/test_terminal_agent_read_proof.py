"""Shared terminal read-only auth projection; signed synthetic fixtures, no writes."""
import asyncio
import json
import os
import shutil
import time

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


def desk_result(marker):
    now = time.time()
    return {"symbol": "BTCUSDT", "bid_share": 0.5, "verdict": "NO-GO", "idea": None,
            "reasons": [marker], "ema50": 100, "ema200": 99, "change": 0,
            "interval": "15", "time": now, "regime": "fixture", "levels": 12,
            "bid_value": 10, "ask_value": 10, "spread": 1, "rsi": 50, "atr": 1,
            "regime_reason": "fixture", "closed": now, "review_enabled": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390])
async def test_agent_read_projection_retires_with_signed_account(tmp_path, width):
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
        held, release = asyncio.Event(), asyncio.Event()
        state_reads, writes, errors = [], [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.add_init_script("""
            const before = window.setInterval.bind(window);
            window.setInterval = (fn, ms, ...a) => ms === 2000 ? 0 : before(fn, ms, ...a);
        """)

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
                proof = (await req.all_headers()).get("x-init-data")
                state_reads.append(proof)
                assert proof in (p1, p2)
                if proof == p2:
                    held.set()
                    await release.wait()
                local = await r.fetch()
                assert local.status == 200
                data = await local.json()
                data["chat"] = [{"role": "user", "text": "OLD_PRIVATE_FIXTURE" if proof == p1 else "NEW_PRIVATE_FIXTURE"}]
                return await r.fulfill(response=local, json=data)
            if "/api/desk?" in req.url:
                return await r.fulfill(json=desk_result("desk fixture"))
            if req.url.endswith("/api/autopilot"):
                return await r.fulfill(json={"enabled": False, "paper_control": True, "scan_top": 8,
                                             "orders_today": 0, "max_orders_per_day": 6})
            return await r.continue_()

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').tap()
            await page.locator('#lab [data-go="desk"]').tap()
            await page.locator('[data-desk="chat"]').tap()
            chat = page.locator("#messages")
            await pw_api.expect(chat).to_contain_text("OLD_PRIVATE_FIXTURE")
            await page.evaluate("document.getElementById('question').value='OLD_DRAFT_FIXTURE'")
            prior = list(state_reads)
            await page.evaluate("proof => { Telegram.WebApp.initData = proof; void loadState(); }", p2)
            await asyncio.wait_for(held.wait(), 3)
            await pw_api.expect(chat).to_be_empty()
            await pw_api.expect(page.locator("#mission")).to_be_empty()
            await pw_api.expect(page.locator("#ideas")).to_be_empty()
            await pw_api.expect(page.locator("#question")).to_have_value("")
            await pw_api.expect(page.locator("#clearChat")).to_be_disabled()
            await pw_api.expect(page.locator("#chatForm")).to_be_hidden()
            await page.locator('[data-desk="chat"]').tap()
            await pw_api.expect(chat).to_be_empty()
            await pw_api.expect(page.locator("#gate")).to_be_hidden()
            release.set()
            await pw_api.expect(chat).to_contain_text("NEW_PRIVATE_FIXTURE")
            await pw_api.expect(chat).not_to_contain_text("OLD_PRIVATE_FIXTURE")
            assert state_reads == prior + [p2] and not writes and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width,late", [(320, 200), (390, 403)])
async def test_old_desk_get_cannot_gate_or_render_new_proof(tmp_path, width, late):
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
        held, release = asyncio.Event(), asyncio.Event()
        reads, writes, errors = [], [], []
        deny_current = False
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.add_init_script("""
            const before = window.setInterval.bind(window), fetchBefore = window.fetch.bind(window);
            window.setInterval = (fn, ms, ...a) => ms === 2000 ? 0 : before(fn, ms, ...a);
            window.fetch = (url, init) => fetchBefore(url, init).then(response => {
                if (typeof url === "string" && url.startsWith("/api/desk?")) {
                    const json = response.json.bind(response);
                    response.json = async () => {
                        const data = await json();
                        window.deskFixtureConsumed = (window.deskFixtureConsumed || 0) + 1;
                        return data;
                    };
                }
                return response;
            });
        """)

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
            if req.url.endswith("/api/autopilot"):
                return await r.fulfill(json={"enabled": False, "paper_control": True, "scan_top": 8,
                                             "orders_today": 0, "max_orders_per_day": 6})
            if "/api/desk?" in req.url:
                proof = (await req.all_headers()).get("x-init-data")
                reads.append(proof)
                if proof == p1:
                    held.set()
                    await release.wait()
                    if late == 403:
                        return await r.fulfill(status=403, json={"error": "OLD_FIXTURE_DENIAL"})
                    return await r.fulfill(json=desk_result("OLD_FIXTURE_DESK"))
                assert proof == p2
                if deny_current:
                    return await r.fulfill(status=403, json={"error": "current fixture denial"})
                return await r.fulfill(json=desk_result("NEW_FIXTURE_DESK"))
            return await r.continue_()

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').tap()
            await page.locator('#lab [data-go="desk"]').tap()
            await asyncio.wait_for(held.wait(), 3)
            await page.evaluate("proof => { Telegram.WebApp.initData = proof; }", p2)
            release.set()
            await page.wait_for_function("window.deskFixtureConsumed === 1")
            await pw_api.expect(page.locator("#deskRefresh")).to_be_enabled()
            await pw_api.expect(page.locator("#deskResult")).not_to_contain_text("OLD_FIXTURE")
            await pw_api.expect(page.locator("#gate")).to_be_hidden()
            # Same-proof GET still renders a valid signed response, without added requests.
            await page.evaluate("loadState()")
            await page.locator("#deskRefresh").tap()
            await pw_api.expect(page.locator("#deskResult")).to_contain_text("NEW_FIXTURE_DESK")
            assert reads == [p1, p2]
            deny_current = True
            await page.locator("#deskRefresh").tap()
            await pw_api.expect(page.locator("#gate")).to_be_visible()
            assert reads == [p1, p2, p2] and not writes and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

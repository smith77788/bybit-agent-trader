"""Legacy chart reads and already-painted markers belong to their Telegram proof."""
import asyncio
import json
import os
import shutil
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_agent_webapp import make_init_data
from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
@pytest.mark.parametrize("delay_obsolete_denial", (False, True))
async def test_legacy_chart_does_not_reuse_signed_chart_after_proof_change(tmp_path, width, delay_obsolete_denial):
    chromium = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if os.getenv("CHROME_BIN"):
        from playwright.async_api import async_playwright, expect
    else:
        pytest.importorskip("playwright.async_api")
        from playwright.async_api import async_playwright, expect
        if not chromium:
            pytest.skip("Chromium unavailable")
    old = header()["X-Init-Data"]
    renewed = make_init_data("test-local", 43, age=5)
    reopened = make_init_data("test-local", 43, age=8)
    held_old, release_old, held_new, release_new, held_state, release_state = (
        asyncio.Event() for _ in range(6)
    )
    phase, writes, errors = "baseline", [], []
    app, engine, _ = terminal_app(tmp_path)
    async with TestServer(app) as server, async_playwright() as pw:
        url = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chromium)
        page = await browser.new_page(viewport={"width": width, "height": 800}, is_mobile=width < 950)
        page.on("pageerror", lambda err: errors.append(str(err)))
        await page.add_init_script("""() => {
            const interval = window.setInterval.bind(window);
            window.setInterval = (fn, ms, ...args) =>
                ms === 2000 && fn.name === "refresh" ? 0 : interval(fn, ms, ...args);
        }""")

        async def route(r):
            req = r.request
            path = urlsplit(req.url).path
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(old) + "}}")
            if not req.url.startswith(url):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.url)
                return await r.abort()
            if path == "/static/ui-trade/bridge.js":
                return await r.fulfill(content_type="application/javascript", body="")
            if path == "/api/state" and phase == "desk-reopen":
                held_state.set()
                await release_state.wait()
            if path != "/api/chart":
                return await r.continue_()
            proof = (await req.all_headers())["x-init-data"]
            assert proof in (old, renewed, reopened)
            if phase == "old-denial" and proof == old:
                held_old.set()
                await release_old.wait()
                return await r.fulfill(status=403, json={"error": "Обновите старый сеанс"})
            if phase == "current-refresh-failed":
                return await r.fulfill(status=503, json={"error": "График временно недоступен"})
            if phase == "current-denial":
                return await r.fulfill(status=403, json={"error": "Доступ к текущему сеансу отозван"})
            if proof == reopened and phase == "reopen":
                held_new.set()
                await release_new.wait()
            query = parse_qs(urlsplit(req.url).query)
            note = {old: "Снимок первого сеанса", renewed: "Снимок второго сеанса",
                    reopened: "Снимок после возврата"}[proof]
            return await r.fulfill(json={
                "symbol": query["symbol"][0], "interval": query["interval"][0],
                "candles": [{"time": 1700000000 + i * 900, "open": 33, "close": 34,
                             "high": 35, "low": 32, "volume": 100} for i in range(55)],
                "markers": [{"time": 1700000000, "kind": "entry", "side": "Buy"}],
                "position": {"entry": 33, "stop": 30, "tp": 40},
                "analysis": {"regime": "Демо-тест", "note": note, "close_time": 1700000000,
                             "rsi": 55, "atr": 1, "why": note},
            })

        try:
            await page.route("**/*", route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go="trade"]').click()
            insight = page.locator("#insight")
            await expect(insight).to_contain_text("Снимок первого сеанса")
            await expect(page.locator("#legend")).to_contain_text("EMA")
            phase = "current-refresh-failed"
            await page.evaluate("loadChart()")
            await expect(page.locator("#legend")).to_be_empty(timeout=1200)
            assert await page.evaluate("candles === null")
            phase = "baseline"
            await page.evaluate("loadChart()")
            await expect(insight).to_contain_text("Снимок первого сеанса")
            await expect(page.locator("#legend")).to_contain_text("EMA")
            if delay_obsolete_denial:
                phase = "old-denial"
                await page.evaluate("window.heldLegacy = loadChart(); void 0")
                await asyncio.wait_for(held_old.wait(), 5)
                await page.evaluate("proof => { tg.initData = proof; }", renewed)
                release_old.set()
                await page.evaluate("window.heldLegacy")
                await expect(page.locator("#gate")).to_be_hidden(timeout=800)
            else:
                await page.evaluate("proof => { tg.initData = proof; }", renewed)
            await page.evaluate("loadChart()")
            await expect(insight).to_contain_text("Снимок второго сеанса")
            await expect(page.locator("#legend")).to_contain_text("EMA")
            await insight.locator('[data-action="analysis"]').click()
            await expect(page.locator("#sheet")).to_be_visible()
            await expect(page.locator("#sheet")).to_contain_text("Снимок второго сеанса")
            phase = "reopen"
            await page.evaluate("""proof => {
                window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}));
                tg.initData = proof;
                window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}));
            }""", reopened)
            await asyncio.wait_for(held_new.wait(), 5)
            await expect(insight).not_to_contain_text("Снимок второго сеанса", timeout=800)
            await expect(page.locator("#sheet")).to_be_hidden()
            await expect(page.locator("#legend")).to_be_empty()
            assert await page.evaluate("candles === null")
            release_new.set()
            await expect(insight).to_contain_text("Снимок после возврата")
            assert await page.evaluate("candles.position.entry") == 33
            await page.evaluate("deskTab='chat'; navigation('desk')")
            await expect(page.locator("#agentInfo")).to_contain_text("Снимок после возврата")
            phase = "desk-reopen"
            await page.evaluate("""proof => {
                window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}));
                tg.initData = proof;
                window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}));
            }""", renewed)
            await asyncio.wait_for(held_state.wait(), 5)
            agent = page.locator("#agentInfo")
            await expect(agent).not_to_contain_text("Снимок после возврата")
            # A replaced proof must not present the previous account as current.
            # Keep the real /api/state receipt held while asserting the pending state.
            await expect(agent).to_have_text("Обновляем данные счёта…")
            await expect(agent.locator("[data-legacy-chart-analysis]")).to_have_count(0)
            await expect(page.locator("#messages")).to_be_empty()
            await expect(page.locator("#mission")).to_be_empty()
            await expect(page.locator("#ideas")).to_be_empty()
            await expect(page.locator("#chatForm")).to_be_hidden()
            await expect(page.locator("#clearChat")).to_be_disabled()
            assert not release_state.is_set()
            release_state.set()
            await expect(agent).to_contain_text("Агент BITCHANGE")
            await expect(agent).not_to_contain_text("Снимок после возврата")
            await expect(agent.locator("[data-legacy-chart-analysis]")).to_have_count(0)
            phase = "current-denial"
            await page.evaluate("navigation('trade')")
            await page.evaluate("loadChart()")
            await expect(page.locator("#gate")).to_be_visible()
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release_old.set()
            release_new.set()
            release_state.set()
            await browser.close()

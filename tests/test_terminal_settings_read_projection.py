"""Settings summary must not display the prior proof while the account read waits."""
import asyncio
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width,opened", [(320, True), (390, False), (430, True), (1280, False)])
async def test_settings_summary_retires_at_observed_proof_change(tmp_path, width, opened):
    app, engine, _ = terminal_app(tmp_path)
    proof_a, proof_b = (header(uid)["X-Init-Data"] for uid in (42, 43))
    waiting, release = asyncio.Event(), asyncio.Event()
    writes, settings_reads, errors = [], [], []
    replacement_failures = 0
    async with TestServer(app) as server, async_playwright() as driver:
        base = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 950, has_touch=width < 950)
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.add_init_script("""(() => {
                const every = setInterval.bind(window);
                window.setInterval = (fn, ms, ...args) => {
                    if (ms === 2000 && fn.name === 'refresh') { window.fixtureRefresh = fn; return 0; }
                    return every(fn, ms, ...args);
                };
            })()""")

            async def route(r):
                nonlocal replacement_failures
                req = r.request
                path = urlsplit(req.url)
                if path.netloc == "telegram.org":
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof_a) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(path.path)
                    return await r.abort()
                if path.path == "/api/settings":
                    settings_reads.append(path.path)
                    return await r.abort()
                if path.path != "/api/state":
                    return await r.continue_()
                proof = req.headers["x-init-data"]
                assert proof in (proof_a, proof_b)
                response = await r.fetch()
                assert response.ok
                body = await response.json()
                assert body["mode"] == "paper"
                if proof == proof_b:
                    waiting.set()
                    await release.wait()
                    if not opened and replacement_failures == 0:
                        replacement_failures += 1
                        return await r.fulfill(status=503, json={"error": "fixture unavailable"})
                body["agent_enabled"] = True
                body["model"] = "FIXTURE_OLD_MODEL" if proof == proof_a else "FIXTURE_NEW_MODEL"
                body["llm_cost_today"] = 43.125 if proof == proof_a else 51.25
                return await r.fulfill(json=body)

            await page.route("**/*", route)
            await page.goto(base)
            await expect(page.locator("#settings")).to_be_visible()
            settings, sheet, body = page.locator("#settings"), page.locator("#sheet"), page.locator("#sheetBody")
            await settings.click()
            await expect(body).to_contain_text("FIXTURE_OLD_MODEL")
            await expect(body).to_contain_text("43")
            await expect(body.locator("#saveKeys")).to_have_count(0)
            await page.evaluate("loadState()")
            await expect(body).to_contain_text("FIXTURE_OLD_MODEL")
            if not opened:
                await page.locator("#dismiss").click()
                await expect(sheet).to_be_hidden()
            else:
                # Tick 0 performs a normal account read. Tick 1 observes a new
                # proof independently of the slower 10-second account poll.
                await page.evaluate("fixtureRefresh()")
                await page.wait_for_function("accountRequest === null")
                await page.evaluate("proof => {Telegram.WebApp.initData=proof; fixtureRefresh();}", proof_b)
                await expect(body).not_to_contain_text("FIXTURE_OLD_MODEL", timeout=1200)
                assert not waiting.is_set(), "retirement must not issue an extra account read"
            await page.evaluate("proof => {Telegram.WebApp.initData=proof; window.pendingState=loadState();}", proof_b)
            await asyncio.wait_for(waiting.wait(), 5)
            if not opened:
                await settings.click()
            await expect(sheet).to_be_visible()
            await expect(body).not_to_contain_text("FIXTURE_OLD_MODEL", timeout=1200)
            await expect(body).not_to_contain_text("43.125")
            await expect(body).to_contain_text("Обновляем данные счёта")
            await expect(body.locator("#saveKeys")).to_have_count(0)
            release.set()
            await page.evaluate("window.pendingState")
            if not opened:
                await page.locator("#dismiss").click()
                await expect(sheet).to_be_hidden()
                await settings.click()
                await expect(body).to_contain_text("Данные счёта недоступны")
                await expect(body).not_to_contain_text("FIXTURE_OLD_MODEL")
                await expect(body).not_to_contain_text("43.125")
                await page.evaluate("loadState()")
            await page.locator("#dismiss").click()
            await expect(sheet).to_be_hidden()
            await settings.click()
            await expect(body).to_contain_text("FIXTURE_NEW_MODEL")
            await expect(body).not_to_contain_text("FIXTURE_OLD_MODEL")
            await expect(body).to_contain_text("51")
            assert not writes and not settings_reads and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            release.set()
            await browser.close()

"""Render the busy slot without carrying a prior signed run into a new session."""
import asyncio
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width,after", [(320, False), (390, True), (430, False), (1280, True)])
async def test_research_run_timeout_is_projected_only_to_its_proof(tmp_path, width, after):
    pw_api = pytest.importorskip("playwright.async_api")
    chromium = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chromium:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    p1, p2 = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
    admitted, release, new_state, allow_state = (asyncio.Event() for _ in range(4))
    calls, errors = [], []

    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chromium)
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            const before = window.setInterval.bind(window), set = window.setTimeout.bind(window);
            window.setInterval = (fn, ms, ...args) => ms === 2000 ? 0 : before(fn, ms, ...args);
            window.setTimeout = (fn, ms, ...args) => {
                if (ms !== 180000) return set(fn, ms, ...args);
                window.fireResearchDeadline = () => fn(...args);
                return set(() => {}, 3600000);
            };
            const fetchOriginal = window.fetch.bind(window);
            window.fetch = (url, opts) => url === "/api/lab" && opts?.method === "POST"
                ? fetchOriginal(url, {...opts, signal: undefined}) : fetchOriginal(url, opts);
        """)

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(p1) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            proof = (await req.all_headers()).get("x-init-data")
            if req.url.endswith("/api/state") and proof == p2:
                new_state.set()
                await allow_state.wait()
            if req.url.endswith("/api/lab"):
                calls.append((proof, req.method))
                if req.method == "POST":
                    assert (proof, req.post_data_json) == (p1, {"symbol": "BTCUSDT"})
                    admitted.set()
                    await release.wait()
                    return await r.fulfill(status=403, json={"error": "prior fixture"})
                if proof == p1:
                    return await r.fulfill(json={})
                assert proof == p2
                data = reading("BTCUSDT")
                data["report"]["summary"] = "fixture\nCURRENT_SAVED_FIXTURE\n"
                return await r.fulfill(json=data)
            assert req.method == "GET"
            return await r.continue_()

        try:
            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            section = page.locator("#labResearch > summary")
            await section.click()
            result, run = page.locator("#result"), page.locator("#experiment")
            await pw_api.expect(result).to_contain_text("Здесь появится результат")
            await run.click()
            await asyncio.wait_for(admitted.wait(), 3)
            if after:
                await page.evaluate("window.fireResearchDeadline()")
                await pw_api.expect(result).to_contain_text("Результат запуска неизвестен")
            await page.evaluate("proof => { Telegram.WebApp.initData = proof; void loadState(); }", p2)
            await asyncio.wait_for(new_state.wait(), 3)
            if not after:
                await page.evaluate("window.fireResearchDeadline()")
            else:
                # Reopening the same pane must use the current proof.
                await section.click()
                await section.click()
            await pw_api.expect(result).to_have_text("Дождитесь завершения текущего запроса.", timeout=1700)
            await pw_api.expect(run).to_be_disabled()
            await pw_api.expect(run).to_have_text("Проверка занята")
            assert calls == [(p1, "GET"), (p1, "POST")]
            allow_state.set()
            release.set()
            await pw_api.expect(result).to_contain_text("CURRENT_SAVED_FIXTURE")
            await pw_api.expect(page.locator("#gate")).to_be_hidden()
            assert [c for c in calls if c[1] == "POST"] == [(p1, "POST")]
            assert not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            allow_state.set()
            release.set()
            await browser.close()

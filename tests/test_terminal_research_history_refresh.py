"""A signed Lab refresh retires old history until this read is confirmed."""
import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest
from aiohttp.test_utils import TestServer


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_refresh_cannot_be_overwritten_by_previous_report(tmp_path: Path, width: int):
    if not (chromium := os.environ.get("CHROME_BIN") or shutil.which("chromium")):
        pytest.skip("Chromium is unavailable")
    playwright = pytest.importorskip("playwright.async_api")
    from terminal_research_pair_ui import reading
    from test_terminal import header, terminal_app

    app, engine, _ = terminal_app(tmp_path)
    old, fresh = reading("BTCUSDT"), reading("BTCUSDT")
    old["report"]["summary"] = "fixture\nOLD_SAVED\n"
    fresh["report"]["summary"] = "fixture\nFRESH_SAVED\n"
    for report in (old, fresh):
        report["previous"] = [reading("BTCUSDT")]
    held, release = asyncio.Event(), asyncio.Event()
    reads, writes, errors = [], [], []
    proof = header(42)["X-Init-Data"]

    async with TestServer(app) as server, playwright.async_playwright() as pw:
        url = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chromium)
        page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 600)
        page.set_default_timeout(3500)
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
            if not req.url.startswith(url):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.url)
                return await r.abort()
            if req.url.endswith("/api/autopilot"):
                return await r.fulfill(json={"paper_control": True, "enabled": False,
                                             "orders_today": 0, "max_orders_per_day": 10})
            if not req.url.endswith("/api/lab"):
                return await r.continue_()
            reads.append((await req.all_headers())["x-init-data"])
            if len(reads) == 1:
                return await r.fulfill(json=old)
            if len(reads) == 2:
                held.set()
                await release.wait()
                return await r.fulfill(status=503, json={"error": "fixture unavailable"})
            return await r.fulfill(json=fresh)

        try:
            await page.route("**/*", route)
            await page.goto(url)
            tab = page.locator("body > nav [data-go=lab]")
            await tab.click()
            await page.locator("#labResearch > summary").click()
            result = page.locator("#result")
            history = page.locator("#labHistory")
            await playwright.expect(result).to_contain_text("OLD_SAVED")
            await playwright.expect(history.locator("button")).to_have_count(2)
            await tab.click()
            await asyncio.wait_for(held.wait(), 3)
            await playwright.expect(result).to_contain_text("Читаем сохранённый отчёт")
            assert await history.locator("button").count() == 0, "old reports remain actionable during refresh"
            release.set()
            retry = result.get_by_role("button", name="Повторить чтение")
            await playwright.expect(retry).to_be_visible()
            assert await history.locator("button").count() == 0
            await retry.click()
            await playwright.expect(result).to_contain_text("FRESH_SAVED")
            await playwright.expect(history.locator("button")).to_have_count(2)
            assert reads == [proof] * 3
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

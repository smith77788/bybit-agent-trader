"""Saved history never switches the displayed Lab report to a different read scope."""
import json
import os
import shutil
from pathlib import Path

import pytest
from aiohttp.test_utils import TestServer


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_history_keeps_pair_and_interval_scope(tmp_path: Path, width: int):
    if not (chromium := os.environ.get("CHROME_BIN") or shutil.which("chromium")):
        pytest.skip("Chromium is unavailable")
    playwright = pytest.importorskip("playwright.async_api")
    from terminal_research_pair_ui import reading
    from test_terminal import header, terminal_app

    app, engine, _ = terminal_app(tmp_path)
    engine.s.interval = "15"
    def saved(pair, interval, token):
        item = reading(pair)
        item["report"].update(interval=interval, summary=f"fixture\n{token}\n")
        return item

    head = saved("BTCUSDT", "15", "HEAD_INTERVAL")
    head["previous"] = [
        saved("BTCUSDT", "60", "WRONG_INTERVAL"),
        saved("BTCUSDT", "15", "MATCHING_HISTORY"),
        saved("ETHUSDT", "15", "WRONG_PAIR"),
    ]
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
            return await r.fulfill(json=head)

        try:
            await page.route("**/*", route)
            await page.goto(url)
            tab = page.locator("body > nav [data-go=lab]")
            await tab.click()
            await page.locator("#labResearch > summary").click()
            result = page.locator("#result")
            history = page.locator("#labHistory")
            await playwright.expect(page.locator("#labInterval")).to_contain_text("15м")
            await playwright.expect(result).to_contain_text("HEAD_INTERVAL")
            await playwright.expect(history.get_by_role("button")).to_have_count(2)
            await history.get_by_role("button").nth(1).click()
            await playwright.expect(result).to_contain_text("MATCHING_HISTORY")
            await history.get_by_role("button", name="Последний").click()
            await playwright.expect(result).to_contain_text("HEAD_INTERVAL")
            assert reads == [proof]
            assert not writes and not errors and not engine.ex.positions()
        finally:
            await browser.close()

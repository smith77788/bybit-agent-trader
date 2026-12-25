"""Malformed optional multi-window analytics never masquerade as verified results."""
import json
import os
import shutil
from copy import deepcopy

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import Quotes, header, terminal_app
from tradebot import research


@pytest.mark.asyncio
@pytest.mark.parametrize("width,damage", [
    (320, "hits"), (390, "baseline"), (430, "overlap"), (1280, "unknown_required"),
    (320, "base_total"), (390, "trend_total"), (430, "stress_total"), (1280, "filtered_total"),
])
async def test_inconsistent_walk_report_keeps_core_and_renders_valid_recovery(tmp_path, width, damage):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    # Match /api/state to the timeframe of the intercepted research payload;
    # the inconsistency under test is its optional walk data, not its period.
    engine.s.interval = "15"
    token = header()["X-Init-Data"]
    good = reading("BTCUSDT")
    good["report"] = research.run(Quotes().candles("BTCUSDT", "15", 1500), "BTCUSDT", "15",
                                  research.Assumptions(0.5, 20, 6, 2, 35040), 10)
    good["report"]["summary"] = "fixture\nCORE_SAVED\n"
    assert len(good["report"]["walk"]["windows"]) == 3
    bad = deepcopy(good)
    walk = bad["report"]["walk"]
    if damage == "hits":
        walk["hits"] = walk["calls"] + 1
    elif damage == "baseline":
        walk["passes"] = ["base"]
    elif damage == "overlap":
        walk["windows"][1]["start"] = walk["windows"][0]["end"]
    elif damage.endswith("_total"):
        walk["totals"][damage.removesuffix("_total")]["trades"] += 1
    else:
        bad["report"]["walk"] = {"windows": []}

    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844},
                                      is_mobile=width < 1000, has_touch=width < 1000)
        reads, writes, errors = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            const intervalBefore = window.setInterval.bind(window);
            window.setInterval = (fn, ms, ...args) => ms === 2000 ? 0 : intervalBefore(fn, ms, ...args);
        """)

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.method)
                return await r.abort()
            if req.url.endswith("/api/lab"):
                headers = await req.all_headers()
                assert headers["x-init-data"] == token and headers["x-lab-symbol"] == "BTCUSDT"
                reads.append(req.method)
                return await r.fulfill(json=bad if len(reads) == 1 else good)
            return await r.continue_()

        def press(loc):
            return loc.tap() if width < 1000 else loc.click()

        await page.route("**/*", route)
        try:
            await page.goto(base)
            tab = page.locator('body > nav [data-go="lab"]')
            await press(tab)
            await press(page.locator("#labResearch > summary"))
            result = page.locator("#result")
            await pw_api.expect(page.locator("#labInterval")).to_contain_text("15м")
            await pw_api.expect(result).to_contain_text("CORE_SAVED")
            await pw_api.expect(result).to_contain_text("Данные по периодам неполные", timeout=2000)
            await pw_api.expect(result.get_by_role("heading", name="Проверка по периодам")).to_have_count(0)
            await press(tab)
            await pw_api.expect(result.get_by_role("heading", name="Проверка по периодам")).to_be_visible()
            await pw_api.expect(result).to_contain_text("CORE_SAVED")
            assert reads == ["GET", "GET"] and not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()

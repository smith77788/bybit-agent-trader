"""Saved Paper reports cannot contradict their own window totals."""
import json
import math
import os
import shutil
from copy import deepcopy

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import Quotes, header, terminal_app
from tradebot import research


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["profitable", "trades", "ret_pct"])
@pytest.mark.parametrize("width,strategy", [
    (320, "base"), (390, "filtered"), (430, "stress"), (1280, "trend_stress"),
])
async def test_inconsistent_window_totals_hide_only_optional_breakdown(tmp_path, width, strategy, field):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    token = header()["X-Init-Data"]
    good = reading("BTCUSDT")
    good["report"] = research.run(Quotes().candles("BTCUSDT", "60", 1500), "BTCUSDT", "60",
                                  research.Assumptions(0.5, 20, 6, 2, 8760), 10)
    good["report"]["summary"] = "fixture\nCORE_SAVED\n"
    assert len(good["report"]["walk"]["windows"]) == 3
    bad = deepcopy(good)
    walk = bad["report"]["walk"]
    total = walk["totals"][strategy]
    assert total["profitable"] == sum(window[strategy]["ret_pct"] > 1e-10 for window in walk["windows"])
    assert total["trades"] == sum(window[strategy]["trades"] for window in walk["windows"])
    factors = [max(0, 1 + window[strategy]["ret_pct"] / 100) for window in walk["windows"]]
    assert total["ret_pct"] == pytest.approx(100 * (math.prod(factors) - 1))
    if field == "ret_pct":
        total["ret_pct"] += 25  # Counts and shape agree, but the return does not.
    elif field == "trades":
        total["trades"] += 1  # Shape remains valid.
    else:
        total["profitable"] = (total["profitable"] + 1) % 4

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

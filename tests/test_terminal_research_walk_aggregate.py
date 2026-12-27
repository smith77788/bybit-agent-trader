"""Saved Lab window summaries must be supported by their own period receipts."""
import json
import os
import shutil
from copy import deepcopy

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import Quotes, header, terminal_app
from tradebot import research
from tradebot.desk.evaluation import _aggregate, greater


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430])
@pytest.mark.parametrize("damage", ["return", "profit_count", "drawdown", "qualification", "borderline_qualification", "near_qualified_omitted"])
async def test_walk_aggregate_receipt_matches_windows(tmp_path, width, damage):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    engine.s.interval = "15"
    token = header()["X-Init-Data"]
    good = reading("BTCUSDT")
    good["report"] = research.run(Quotes().candles("BTCUSDT", "15", 1500), "BTCUSDT", "15",
                                  research.Assumptions(0.5, 20, 6, 2, 35040), 10)
    good["report"]["summary"] = "fixture\nCORE_SAVED\n"
    walk = good["report"]["walk"]
    assert len(walk["windows"]) == 3
    if damage in ("borderline_qualification", "near_qualified_omitted"):
        # Producer uses math.isclose around breakeven and the DD limit.
        # Tiny positive returns are not profitable periods, and a DD within
        # tolerance of the cap does not qualify, even if strictly below it.
        qualified = damage == "near_qualified_omitted"
        dd = 10 - (2e-10 if qualified else 5e-11)
        for window in walk["windows"]:
            window["base"].update(ret_pct=5e-11, trades=10, max_dd_pct=1)
            window["filtered"].update(ret_pct=1, trades=10, max_dd_pct=dd)
            window["stress"].update(ret_pct=.5, trades=10, max_dd_pct=1)
            window["trend"].update(ret_pct=0, trades=0, max_dd_pct=0)
            window["trend_stress"].update(ret_pct=0, trades=0, max_dd_pct=0)
        walk["totals"] = {name: _aggregate([window[name] for window in walk["windows"]])
                          for name in ("base", "filtered", "stress", "trend", "trend_stress")}
        assert walk["totals"]["base"]["profitable"] == 0
        assert greater(10, walk["windows"][0]["filtered"]["max_dd_pct"]) is qualified
        walk["passes"] = ["filtered"] if qualified else []
    bad = deepcopy(good)
    walk = bad["report"]["walk"]
    if damage == "return":
        walk["totals"]["base"]["ret_pct"] += 123
    elif damage == "profit_count":
        walk["totals"]["filtered"]["profitable"] = (walk["totals"]["filtered"]["profitable"] + 1) % 4
    elif damage == "drawdown":
        walk["totals"]["trend"]["max_window_dd"] += 1
    else:
        # Remains an allowed strategy flag, but contradicts the actual
        # producer qualification for these same simulated windows.
        if "filtered" in walk["passes"]:
            walk["passes"].remove("filtered")
        else:
            walk["passes"].append("filtered")

    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True)
        reads, writes, errors = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            const original = window.setInterval.bind(window);
            window.setInterval = (fn, ms, ...args) => ms === 2000 ? 0 : original(fn, ms, ...args);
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

        await page.route("**/*", route)
        try:
            await page.goto(base)
            tab = page.locator('body > nav [data-go="lab"]')
            await tab.tap()
            await page.locator("#labResearch > summary").tap()
            result = page.locator("#result")
            await pw_api.expect(result).to_contain_text("CORE_SAVED")
            await pw_api.expect(result).to_contain_text("Данные по периодам неполные", timeout=2000)
            await pw_api.expect(result.get_by_role("heading", name="Проверка по периодам")).to_have_count(0)
            # A repeat signed GET can restore a coherent optional block without
            # asking for a new experiment or losing the separate core report.
            await tab.tap()
            await pw_api.expect(result.get_by_role("heading", name="Проверка по периодам")).to_be_visible()
            await pw_api.expect(result).to_contain_text("CORE_SAVED")
            assert reads == ["GET", "GET"] and not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()

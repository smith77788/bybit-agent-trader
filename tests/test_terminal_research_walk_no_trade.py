"""Zero-trade independent windows cannot claim gains or drawdown in Lab."""
import json
import os
import shutil
from copy import deepcopy

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import Quotes, header, terminal_app
from tradebot import backtest, research
from tradebot.desk.evaluation import _aggregate


def test_independent_zero_trade_receipt():
    bars = Quotes().candles("BTCUSDT", "15", 400)
    frames = backtest.prepare(bars, "BTCUSDT")
    result = research.Assumptions(.5, 20, 6, 2, 35040).score(frames, ())
    assert result.trades == result.ret_pct == result.max_dd_pct == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("width,damage", [
    (320, "return"), (390, "drawdown"), (430, "stress_return"),
    (1280, "stress_drawdown"),
])
async def test_zero_trade_window_receipt(tmp_path, width, damage):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    engine.s.interval = "15"
    token = header()["X-Init-Data"]
    good = reading("BTCUSDT")
    good["report"] = research.run(Quotes().candles("BTCUSDT", "15", 1500), "BTCUSDT", "15",
                                  research.Assumptions(.5, 20, 6, 2, 35040), 10)
    good["report"]["summary"] = "fixture\nCORE_SAVED\n"
    walk = good["report"]["walk"]
    assert len(walk["windows"]) == 3
    for window in walk["windows"]:
        for name in ("trend", "trend_stress"):
            window[name].update(trades=0, ret_pct=0, max_dd_pct=0, avg_r=0, winrate=0, sharpe=0)
    walk["passes"] = [p for p in walk["passes"] if p != "trend"]
    for name in ("trend", "trend_stress"):
        walk["totals"][name] = _aggregate([window[name] for window in walk["windows"]])
    bad = deepcopy(good)
    walk = bad["report"]["walk"]
    name = "trend_stress" if damage.startswith("stress") else "trend"
    # Keep the aggregate mathematically consistent: only the zero-trade
    # producer invariant is contradicted, not the aggregate arithmetic.
    field = "ret_pct" if damage.endswith("return") else "max_dd_pct"
    walk["windows"][1][name][field] = 8
    walk["totals"][name] = _aggregate([window[name] for window in walk["windows"]])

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
            details = result.locator("details").filter(has_text="Сделки и расходы ×2")
            await press(details.locator("summary"))
            expected = sum(window[k]["trades"] == 0 for window in good["report"]["walk"]["windows"]
                           for k in ("base", "filtered", "trend", "stress", "trend_stress"))
            await pw_api.expect(details.get_by_text("Нет сделок", exact=True)).to_have_count(expected)
            await pw_api.expect(result.locator('.column.trend[title="Тренд MA50 · Нет сделок"]')).to_have_count(3)
            await pw_api.expect(result).to_contain_text("CORE_SAVED")
            assert reads == ["GET", "GET"] and not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()

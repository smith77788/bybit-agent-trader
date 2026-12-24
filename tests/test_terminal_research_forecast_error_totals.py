"""The forecast accuracy score must reflect the reported period errors."""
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
    (320, "mismatch"), (390, "missing"), (430, "out_of_range"), (1280, "negative"),
])
async def test_brier_score_matches_periods_without_hiding_counts(tmp_path, width, damage):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    engine.s.interval = "15"  # The generated report below is for 15m.
    token = header()["X-Init-Data"]
    good = reading("BTCUSDT")
    good["report"] = research.run(Quotes().candles("BTCUSDT", "15", 1500), "BTCUSDT", "15",
                                  research.Assumptions(0.5, 20, 6, 2, 35040), 10)
    good["report"]["summary"] = "fixture\nCORE_SAVED\n"
    assert len(good["report"]["walk"]["windows"]) == 3
    bad = deepcopy(good)
    walk = bad["report"]["walk"]
    assert walk["calls"] > 0
    if damage == "mismatch":
        walk["brier"] = 0.99 if walk["brier"] < 0.5 else 0.01
    elif damage == "missing":
        del walk["windows"][1]["forecast"]["squared_error"]
    elif damage == "out_of_range":
        f = walk["windows"][1]["forecast"]
        f["squared_error"] = f["calls"] + 1
    else:
        walk["windows"][1]["forecast"]["squared_error"] = -0.001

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
            await pw_api.expect(result.get_by_role("heading", name="Проверка по периодам")).to_be_visible()
            forecast = result.locator("details").filter(has_text="Точность прогноза первой цели")
            await press(forecast.locator("summary"))
            await pw_api.expect(forecast).to_contain_text(
                "Оценка точности не подтверждена данными периодов.", timeout=2000,
            )
            await pw_api.expect(forecast).to_contain_text("Достигли цели")
            await pw_api.expect(forecast).not_to_contain_text("Оценка Брайера")
            await press(tab)
            await press(forecast.locator("summary"))
            await pw_api.expect(forecast).to_contain_text("Оценка Брайера")
            await pw_api.expect(result).to_contain_text("CORE_SAVED")
            assert reads == ["GET", "GET"] and not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()

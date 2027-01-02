"""A complete independent holdout with no trades cannot claim a return."""
import json
import os
import shutil
from copy import deepcopy

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_holdout_zero_trade_metrics_and_read_recovery(tmp_path, width):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    token = header()["X-Init-Data"]
    good = reading("BTCUSDT")
    stats = dict(trades=0, ret_pct=0, max_dd_pct=0, winrate=0, avg_r=0, sharpe=0)
    profitable = dict(trades=7, ret_pct=1, max_dd_pct=1, winrate=.6, avg_r=.2, sharpe=.1)
    good["report"].update(baseline=deepcopy(stats), selected=["calm"],
        check=deepcopy(stats), stress=deepcopy(stats),
        trials=[{"regimes":["calm"],"first":profitable,"second":profitable}],
        summary="fixture\nHOLDOUT_SAVED\n")
    damaged = []
    for key, field, value in (
        ("baseline","ret_pct",8), ("check","ret_pct",8), ("check","max_dd_pct",4),
        ("check","winrate",.5), ("check","avg_r",1), ("stress","ret_pct",-2),
    ):
        bad = deepcopy(good)
        bad["report"][key][field] = value
        damaged.append(bad)
    good["previous"] = [deepcopy(damaged[0]), deepcopy(good)]
    for i, row in enumerate(good["previous"], 1):
        row["ts"] -= i*60
    good["previous"][1]["report"]["summary"] = "fixture\nVALID_HISTORY\n"
    responses = damaged + [good]
    reads, writes, errors = [], [], []

    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width":width,"height":844},is_mobile=width<1000,has_touch=width<1000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            const old = window.setInterval.bind(window);
            window.setInterval = (fn, ms, ...a) => ms === 2000 ? 0 : old(fn, ms, ...a);
        """)
        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript",body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:"+json.dumps(token)+"}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.method)
                return await r.abort()
            if req.url.endswith("/api/lab"):
                headers = await req.all_headers()
                assert headers["x-init-data"] == token and headers["x-lab-symbol"] == "BTCUSDT"
                reads.append(req.method)
                return await r.fulfill(json=responses[len(reads)-1])
            return await r.continue_()

        def press(loc):
            return loc.tap() if width < 1000 else loc.click()

        await page.route("**/*",route)
        try:
            await page.goto(base)
            await press(page.locator('body > nav [data-go="lab"]'))
            await press(page.locator("#labResearch > summary"))
            result = page.locator("#result")
            for i in range(len(damaged)):
                await pw_api.expect(result).to_contain_text("Не удалось прочитать сохранённый отчёт.",timeout=2000)
                await pw_api.expect(result).not_to_contain_text("HOLDOUT_SAVED")
                assert len(reads)==i+1
                await press(result.get_by_role("button",name="Повторить чтение"))
            await pw_api.expect(result).to_contain_text("HOLDOUT_SAVED")
            await pw_api.expect(result.get_by_text("Нет сделок",exact=True)).to_have_count(3)
            await pw_api.expect(result).to_contain_text("Нет сделок для расчёта винрейта")
            await pw_api.expect(result.get_by_text("Винрейт",exact=True)).to_have_count(0)
            history=page.locator("#labHistory")
            await pw_api.expect(history.locator("button")).to_have_count(2)
            await press(history.locator("button").nth(1))
            await pw_api.expect(result).to_contain_text("VALID_HISTORY")
            await pw_api.expect(result.get_by_text("Нет сделок",exact=True)).to_have_count(3)
            assert len(reads)==len(responses) and not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()

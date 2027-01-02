"""Saved Lab windows keep their UTC date across local timezones and year boundaries."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import Quotes, header, terminal_app
from tradebot import research


def ms(year, month, day, hour, minute):
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp() * 1000)


@pytest.mark.asyncio
@pytest.mark.parametrize("width,zone", [(320, "America/Los_Angeles"), (390, "Asia/Tokyo"),
                                         (430, "Europe/Kyiv")])
async def test_saved_research_dates_match_backend_utc(tmp_path, width, zone):
    pw = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium unavailable")

    app, engine, _ = terminal_app(tmp_path)
    engine.s.interval = "15"
    proof = header()["X-Init-Data"]
    saved = reading("BTCUSDT")
    saved["ts"] = ms(2027, 1, 1, 1, 15) // 1000
    saved["report"] = research.run(Quotes().candles("BTCUSDT", "15", 1500), "BTCUSDT", "15",
                                   research.Assumptions(0.5, 20, 6, 2, 35040), 10)
    saved["report"]["summary"] = "fixture\nUTC_SAVED\n"
    saved["report"]["holdout_ts"] = ms(2026, 12, 31, 23, 30)
    saved["report"]["last_ts"] = ms(2027, 1, 1, 0, 30)
    for win, times in zip(saved["report"]["walk"]["windows"], [
        (ms(2026, 12, 29, 23, 30), ms(2026, 12, 30, 0, 30)),
        (ms(2026, 12, 30, 23, 30), ms(2026, 12, 31, 0, 30)),
        (ms(2026, 12, 31, 23, 30), ms(2027, 1, 1, 0, 30)),
    ]):
        win["start"], win["end"] = times
    previous = deepcopy(saved)
    previous["ts"] = ms(2026, 12, 31, 23, 45) // 1000
    previous["report"]["summary"] = "fixture\nUTC_PREVIOUS\n"
    saved["previous"] = [previous]
    reads, writes, errors = [], [], []

    async with TestServer(app) as server, pw.async_playwright() as play:
        base = str(server.make_url("/"))
        browser = await play.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844},
                                      is_mobile=True, has_touch=True, timezone_id=zone)
        page.set_default_timeout(6000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.method)
                return await r.abort()
            if req.url.endswith("/api/autopilot"):
                return await r.fulfill(json={"paper_control": True, "enabled": False})
            if req.url.endswith("/api/lab"):
                headers = await req.all_headers()
                assert headers["x-init-data"] == proof and headers["x-lab-symbol"] == "BTCUSDT"
                reads.append(req.method)
                return await r.fulfill(json=saved)
            return await r.continue_()

        try:
            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').tap()
            await page.locator("#labResearch > summary").tap()
            result = page.locator("#result")
            await pw.expect(result).to_contain_text("UTC_SAVED")
            await pw.expect(result).to_contain_text("01.01.2027, 01:15 UTC")
            await pw.expect(result).to_contain_text("31.12.2026, 23:30 UTC — 01.01.2027, 00:30 UTC")
            await result.get_by_text("Сделки и расходы ×2", exact=True).tap()
            await pw.expect(result.get_by_role("heading", name=
                "3 · 31.12.2026, 23:30 UTC — 01.01.2027, 00:30 UTC")).to_be_visible()
            button = page.locator("#labHistory").get_by_role("button", name=
                "№2 · 31.12.2026, 23:45:00 UTC", exact=True)
            await button.tap()
            await pw.expect(result).to_contain_text("UTC_PREVIOUS")
            await pw.expect(result).to_contain_text("31.12.2026, 23:45 UTC")
            assert reads == ["GET"] and not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()

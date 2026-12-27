"""Incomplete research variant receipts never appear as a verified demo report."""
import asyncio
import copy
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import Quotes, header, terminal_app
from tradebot import research
from tradebot.engine import INTERVAL_MIN


def _responses():
    stats = {"ret_pct": 0, "trades": 0, "winrate": 0, "max_dd_pct": 0, "avg_r": 0}
    valid = reading("BTCUSDT")
    valid["report"].update(selected=["calm"], check=stats, stress=stats,
        trials=[{"regimes": ["calm"], "first": stats, "second": stats}])
    invalid = []
    for change in (
        lambda r: r.update(selected=["nervous"]),
        lambda r: r.update(selected=["calm", "calm"], trials=[
            {"regimes": ["calm", "calm"], "first": stats, "second": stats}]),
        lambda r: r.update(trials=r["trials"] * 2),
        lambda r: r.update(bars=0),
        lambda r: r.update(trials=r["trials"] * 8),
        lambda r: r.update(bars=5001),
    ):
        item = copy.deepcopy(valid)
        change(item["report"])
        invalid.append(item)
    actual = reading("BTCUSDT")
    interval = actual["report"]["interval"]
    actual["report"] = research.run(Quotes().candles("BTCUSDT", interval, 800), "BTCUSDT", interval,
        research.Assumptions(0.5, 20, 6, 2, 365 * 1440 / INTERVAL_MIN[interval]), 10)
    return invalid, valid, actual


async def _check(width, chromium):
    from playwright.async_api import async_playwright, expect
    invalid, valid, actual = _responses()
    responses = invalid + [valid, actual, reading("BTCUSDT")]
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            origin = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=chromium, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
            reads, writes, errors = [], [], []
            page.on("pageerror", lambda err: errors.append(str(err)))

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript",
                        body="window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(origin):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(req.url)
                    return await r.abort()
                if req.url.endswith("/api/autopilot"):
                    return await r.fulfill(json={"enabled": False, "paper_control": True,
                        "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6})
                if req.url.endswith("/api/lab"):
                    assert (await req.all_headers())["x-init-data"] == proof
                    reads.append(req.url)
                    return await r.fulfill(json=responses[len(reads)-1])
                return await r.continue_()

            try:
                await page.route("**/*", route)
                await page.goto(origin)
                await page.click('body > nav [data-go="lab"]')
                summary = page.locator("#labResearch > summary")
                await summary.click()
                result = page.locator("#result")
                for i in range(len(invalid)):
                    await expect(result).to_contain_text("Не удалось прочитать сохранённый отчёт.")
                    await expect(result.get_by_role("heading")).to_have_count(0)
                    assert len(reads) == i + 1
                    await result.get_by_role("button", name="Повторить чтение").click()
                await expect(result.get_by_role("heading")).to_contain_text("BTCUSDT")
                await expect(result).to_contain_text("Выбранный вариант")
                await summary.click()
                await expect(result).to_be_empty()
                await summary.click()
                await expect(result).to_contain_text("800 свечей")
                await summary.click()
                await expect(result).to_be_empty()
                await summary.click()
                await expect(result.get_by_role("heading")).to_contain_text("BTCUSDT")
                assert len(reads) == len(responses)
                assert not writes and not errors and not engine.ex.positions()
            finally:
                await page.close()
                await browser.close()


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
def test_signed_report_rejects_contradictory_trials(width):
    pytest.importorskip("playwright.async_api")
    chromium = os.environ.get("CHROME_BIN") or shutil.which("chromium")
    if not chromium:
        pytest.skip("Chromium unavailable")
    asyncio.run(_check(width, chromium))

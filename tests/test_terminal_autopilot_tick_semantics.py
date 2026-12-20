"""Contradictory optional receipts cannot misstate the last Paper scan."""
import json
import os
import shutil
from pathlib import Path

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_zero_scan_receipts_and_confirmed_stop_are_independent(tmp_path: Path, width):
    app, engine, _ = terminal_app(tmp_path)
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium unavailable")
    async with TestServer(app) as server, async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
        page = await browser.new_page(
            viewport={"width": width, "height": 844}, is_mobile=width < 950,
        )
        page.set_default_timeout(4000)
        base = str(server.make_url("/"))
        proof = header()["X-Init-Data"]
        receipt = {"outcome": "disabled", "started_at": 1759999990, "finished_at": 1760000000,
                   "candidates": 0, "checked": 0}
        writes, errors = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))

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
            if not req.url.endswith("/api/autopilot"):
                return await r.continue_()
            assert req.headers["x-init-data"] == proof
            return await r.fulfill(json={"enabled": True, "paper_control": True, "scan_top": 8,
                "orders_today": 1, "max_orders_per_day": 6, "max_positions": 3, "last_tick": receipt})

        async def display(outcome, candidates, checked, text):
            receipt.update(outcome=outcome, candidates=candidates, checked=checked)
            await page.locator("#autopilotRefresh").click()
            await expect(page.locator("#autopilotData").get_by_text(text, exact=False)).to_be_visible()
            await expect(page.locator("#autopilotToggle")).to_have_text("Остановить демо-автотрейд")
            await expect(page.locator("#autopilotToggle")).to_be_enabled()

        try:
            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            await expect(page.get_by_text("Проход пропущен: рынок не проверялся", exact=False)).to_be_visible()
            for outcome, valid_label in (
                ("disabled", "Проход пропущен"),
                ("risk_paused", "Пауза по риску"),
                ("no_candidates", "Нет подходящих кандидатов"),
            ):
                await display(outcome, 1, 0, "Нет подтверждённой записи")
                await display(outcome, 0, 0, valid_label)
                await display(outcome, 3, 2, "Нет подтверждённой записи")
            # Candidate analysis and admission cannot fail after zero checks,
            # and a rank-level data failure occurs before candidate counters.
            for outcome, label in (
                ("partial", "Часть проверок не завершилась"),
                ("outcome_unknown", "Итог демо-действия неизвестен"),
            ):
                await display(outcome, 3, 0, "Нет подтверждённой записи")
                await display(outcome, 3, 1, label)
            await display("data_unavailable", 2, 1, "Нет подтверждённой записи")
            await display("data_unavailable", 2, 0, "Нет подтверждённой записи")
            await display("data_unavailable", 0, 0, "Данные для прохода недоступны")
            await display("position_limit", 4, 3, "Достигнут лимит позиций")
            await display("recorded_order", 4, 3, "Демо-заявка записана в журнал")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not writes and not errors and not engine.ex.positions()
        finally:
            await browser.close()

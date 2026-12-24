"""The Paper form never treats structurally impossible terminal counts as confirmed."""
import json
import os
from dataclasses import asdict
from pathlib import Path

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app
from tradebot.paper_cycles import Session, terms


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_terminal_count_requires_matching_ledger(width, tmp_path: Path):
    chrome = os.getenv("CHROME_BIN")
    if not chrome:
        pytest.skip("provide configured Chromium")
    app, engine, _ = terminal_app(tmp_path)
    spec = Session("synthetic", 4_000_000_000, 10, 2, 2)
    def status_for(n):
        state = {"spec": asdict(spec), "cycles": [
            {"cycle": i + 1, "state": "closed", "symbol": "BTCUSDT", "pnl": 1}
            for i in range(n)
        ]}
        return {"status": terms(state, spec, now=2_000_000_000), **state}

    receipt = status_for(2)
    setup = "available"
    writes, errors = [], []
    async with TestServer(app) as server, async_playwright() as pw:
        base = str(server.make_url("/"))
        proof = header()["X-Init-Data"]
        browser = await pw.chromium.launch(executable_path=chrome)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 600)
            page.set_default_timeout(5000)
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
                    assert req.headers["x-init-data"] == proof
                    return await r.fulfill(json={"enabled": False, "paper_control": True,
                        "cycle_control": setup == "available", "cycle_setup": setup, "cycle_session": receipt,
                        "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6, "max_positions": 3})
                return await r.continue_()

            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            tab = page.get_by_role("region", name="Демо-циклы")
            title = page.get_by_text("Новая демо-сессия", exact=True)
            assert receipt["status"] == "cycle_limit"
            await expect(tab).to_contain_text("Достигнут лимит циклов")
            await title.click()
            await page.evaluate("window.oldCycleForm=document.querySelector('[data-autopilot-cycle-form]')")
            for declared, count in (("cycle_limit", 0), ("cycle_limit", 1), ("goal_reached", 0)):
                receipt = {**status_for(count), "status": declared}
                await page.evaluate("loadAutopilotStatus()")
                await expect(tab).to_contain_text("История циклов не подтверждена.")
                await expect(title).to_have_count(0)
                await expect(page.locator("#autopilotToggle")).to_be_disabled()
                await page.evaluate("oldCycleForm.dispatchEvent(new Event('submit',{cancelable:true}))")
            for declared, amounts, expected in (
                ("goal_reached", [1], "Итог по лимиту не подтверждён"),
                ("goal_reached", [None], "Итог по лимиту не подтверждён"),
                ("loss_limit", [1], "Итог по лимиту не подтверждён"),
                ("risk_exhausted", [4, -1], "Итог по лимиту не подтверждён"),
                ("risk_exhausted", [-2], "Итог по лимиту не подтверждён"),
                ("risk_exhausted", [12, -2], "Итог по лимиту не подтверждён"),
                ("goal_reached", [10], "Цель достигнута"),
                ("loss_limit", [-2], "Достигнут лимит убытка"),
                ("risk_exhausted", [4, -2], "Бюджет риска исчерпан"),
            ):
                ledger = status_for(len(amounts))
                for row, pnl in zip(ledger["cycles"], amounts, strict=True):
                    row["pnl"] = pnl
                receipt = {**ledger, "status": declared}
                await page.evaluate("loadAutopilotStatus()")
                await expect(tab).to_contain_text(expected)
                await expect(tab).to_contain_text(f"Закрыто: {len(amounts)} / 2")
                await expect(page.locator("#autopilotToggle")).to_be_disabled()
            confirmed = status_for(0)
            assert confirmed["status"] == "ready"
            for field, invalid in (
                ("id", None), ("id", "invalid id"), ("id", "valid\n"),
                ("deadline", "4000000000"), ("deadline", 0),
                ("goal_profit", None), ("goal_profit", -1),
                ("loss_limit", False), ("loss_limit", 0),
            ):
                receipt = {**confirmed, "spec": {**confirmed["spec"], field: invalid}}
                await page.evaluate("loadAutopilotStatus()")
                await expect(tab).to_contain_text("История циклов не подтверждена.")
                await expect(page.locator("#autopilotToggle")).to_be_disabled()
            receipt = confirmed
            await page.evaluate("loadAutopilotStatus()")
            await expect(tab).to_contain_text("Готов к следующему циклу")
            await expect(page.locator("#autopilotToggle")).to_be_enabled()
            receipt = status_for(2)
            await page.evaluate("loadAutopilotStatus()")
            await expect(tab).to_contain_text("Достигнут лимит циклов")
            await expect(title).to_be_visible()
            setup = "fixed_session"
            receipt = {**status_for(0), "status": "cycle_limit"}
            await page.evaluate("loadAutopilotStatus()")
            await expect(tab).to_contain_text("История циклов не подтверждена.")
            await expect(page.locator("[data-autopilot-readiness]")).to_contain_text(
                "История демо-циклов не подтверждена")
            receipt = status_for(2)
            await page.evaluate("loadAutopilotStatus()")
            await expect(page.locator("[data-autopilot-readiness]")).to_contain_text(
                "Фиксированная демо-сессия завершена")
            assert not writes and not errors and not engine.ex.positions()
        finally:
            await browser.close()

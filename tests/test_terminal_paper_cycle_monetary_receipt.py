"""Signed loopback UI: session labels and controls cannot contradict ledger terms."""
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
@pytest.mark.parametrize("width", [320, 390, 430])
async def test_cycle_monetary_receipt(width, tmp_path: Path):
    chrome = os.getenv("CHROME_BIN")
    if not chrome:
        pytest.skip("provide configured Chromium")
    app, engine, _ = terminal_app(tmp_path)
    spec = Session("synthetic", 4_000_000_000, 10, 2, 2)
    proof = header()["X-Init-Data"]
    writes, errors = [], []
    enabled = False

    def status_for(amounts, declared=None, now=2_000_000_000):
        state = {"spec": asdict(spec), "cycles": [
            {"cycle": i + 1, "state": "closed", "symbol": "BTCUSDT", "pnl": pnl}
            for i, pnl in enumerate(amounts)
        ]}
        return {"status": declared or terms(state, spec, now), **state}

    receipt = status_for([])
    async with TestServer(app) as server, async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=True)
            page.set_default_timeout(3500)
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
                    return await r.fulfill(json={"enabled": enabled, "paper_control": True,
                        "cycle_control": True, "cycle_setup": "available", "cycle_session": receipt,
                        "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6, "max_positions": 3})
                return await r.continue_()

            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            region = page.get_by_role("region", name="Демо-циклы")
            toggle = page.locator("#autopilotToggle")
            form = page.get_by_text("Новая демо-сессия", exact=True)
            await expect(region).to_contain_text("Готов к следующему циклу")
            await expect(toggle).to_be_enabled()
            # Confirmed rows remain visible even when their aggregate status cannot be verified.
            for declared, amounts, old_label, pnl in (
                ("ready", [10], "Готов к следующему циклу", "P&L: +10.00 USDT"),
                ("ready", [-2], "Готов к следующему циклу", "P&L: -2.00 USDT"),
                ("ready", [None], "Готов к следующему циклу", "P&L: не подтверждён"),
                ("expired", [10], "Время сессии истекло", "P&L: +10.00 USDT"),
                ("expired", [4, -2], "Время сессии истекло", "P&L: +2.00 USDT"),
                ("cycle_limit", [1, -2], "Достигнут лимит циклов", "P&L: -1.00 USDT"),
                ("cycle_limit", [1, None], "Достигнут лимит циклов", "P&L неполный"),
            ):
                receipt = status_for(amounts, declared)
                await page.evaluate("loadAutopilotStatus()")
                await expect(region).to_contain_text("Состояние сессии не подтверждено")
                await expect(region).not_to_contain_text(old_label)
                await expect(region).to_contain_text(pnl)
                await expect(region.locator("summary")).to_have_count(len(amounts))
                await expect(toggle).to_be_disabled()
                await expect(form).to_have_count(0)
            # A contradictory monetary terminal receipt cannot render replacement creation.
            receipt = status_for([1], "goal_reached")
            await page.evaluate("loadAutopilotStatus()")
            await expect(region).to_contain_text("Итог по лимиту не подтверждён")
            await expect(form).to_have_count(0)
            # Explicit Stop is independent and remains available on an enabled setting.
            enabled = True
            await page.evaluate("loadAutopilotStatus()")
            await expect(toggle).to_have_text("Остановить демо-автотрейд")
            await expect(toggle).to_be_enabled()
            enabled = False
            # Server-derived control matrix (without fake client clock).
            for amounts, now, label, new_session in (
                ([1], 2_000_000_000, "Готов к следующему циклу", False),
                ([1], 4_000_000_000, "Время сессии истекло", True),
                ([1, 1], 2_000_000_000, "Достигнут лимит циклов", True),
                ([10], 2_000_000_000, "Цель достигнута", True),
                ([-2], 2_000_000_000, "Достигнут лимит убытка", True),
                ([4, -2], 2_000_000_000, "Бюджет риска исчерпан", True),
            ):
                receipt = status_for(amounts, now=now)
                await page.evaluate("loadAutopilotStatus()")
                await expect(region).to_contain_text(label)
                if new_session:
                    await expect(form).to_be_visible()
                    await expect(toggle).to_be_disabled()
                else:
                    await expect(toggle).to_be_enabled()
                    await expect(form).to_have_count(0)
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not writes and not errors and not engine.ex.positions()
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430])
@pytest.mark.parametrize("variant", ["contradictory", "missing", "nonempty", "valid"])
async def test_create_cycle_fresh_receipt(width, variant, tmp_path: Path):
    """Only fake intercepted POST replies; no request reaches the server."""
    chrome = os.getenv("CHROME_BIN")
    if not chrome:
        pytest.skip("provide configured Chromium")
    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    writes, reads, errors = [], [], []
    confirmed_session = None

    async with TestServer(app) as server, async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=True)
            page.set_default_timeout(3500)
            page.on("pageerror", lambda e: errors.append(str(e)))

            async def route(r):
                nonlocal confirmed_session
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.url.endswith("/api/autopilot"):
                    assert req.headers["x-init-data"] == proof
                    envelope = {"enabled": False, "paper_control": True, "cycle_control": True,
                                "cycle_setup": "available", "scan_top": 8, "orders_today": 0,
                                "max_orders_per_day": 6, "max_positions": 3}
                    if req.method == "POST":
                        writes.append(req.post_data_json)
                        assert set(writes[-1]) == {"create_cycle"}
                        spec = writes[-1]["create_cycle"]
                        rows = [] if variant == "valid" else [{
                            "cycle": 1, "state": "closed", "symbol": "BTCUSDT",
                            "pnl": {"contradictory": spec["goal_profit"], "missing": None,
                                    "nonempty": 1}[variant],
                        }]
                        # Independent subsequent GET confirms empty synthetic data,
                        # not the malformed response. Nothing actually persisted.
                        confirmed_session = {"status": "ready", "spec": spec, "cycles": []}
                        return await r.fulfill(json={**envelope, "cycle_session": {
                            **confirmed_session, "cycles": rows}})
                    assert req.method == "GET"
                    reads.append(bool(writes))
                    return await r.fulfill(json={**envelope, "cycle_session":
                        confirmed_session or {"status": "not_configured"}})
                assert req.method == "GET"
                return await r.continue_()

            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            await page.get_by_text("Новая демо-сессия", exact=True).click()
            form = page.locator("[data-autopilot-cycle-form]")
            await form.locator('[name="goal_profit"]').fill("10")
            await form.locator('[name="loss_limit"]').fill("2")
            await form.get_by_role("button", name="Сохранить демо-сессию").click()
            await expect(page.get_by_text("Готов к следующему циклу", exact=False)).to_be_visible()
            assert True in reads, "synthetic read-after-write did not happen"
            toast = await page.locator("#toast").inner_text()
            if variant == "valid":
                assert "Демо-сессия сохранена" in toast, toast
            else:
                assert "Сохранение не подтверждено" in toast, toast
                assert "Демо-сессия сохранена" not in toast
            assert len(writes) == 1 and not engine.ex.positions()
            assert engine.ex.configured_cycle() is None and not errors
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()

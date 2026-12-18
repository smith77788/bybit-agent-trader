"""Paper Start cannot use a status read while cycle setup is still in flight."""
from __future__ import annotations

import asyncio
import json
import os

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
@pytest.mark.asyncio
async def test_demo_start_requires_snapshot_after_cycle_setup_settlement(tmp_path, width):
    chrome = os.getenv("CHROME_BIN")
    if not chrome:
        pytest.skip("set CHROME_BIN for signed UI tests")
    pw_api = pytest.importorskip("playwright.async_api")
    app, engine, _ = terminal_app(tmp_path)
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base, proof = str(server.make_url("/")), header()["X-Init-Data"]
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
        await page.add_init_script("""
            const nativeInterval = window.setInterval;
            window.setInterval = (fn, ms, ...args) =>
                ms === 2000 ? 0 : nativeInterval(fn, ms, ...args);
        """)
        attempted, release, final_read = (asyncio.Event() for _ in range(3))
        writes, reads, errors = [], [], []
        page.on("pageerror", lambda err: errors.append(str(err)))
        running = False

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript",
                                       body="window.Telegram={WebApp:{ready(){},expand(){},initData:"
                                       + json.dumps(proof) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.url.endswith("/api/autopilot"):
                assert req.headers["x-init-data"] == proof
                status = {"enabled": running, "paper_control": True, "cycle_control": True,
                          "cycle_setup": "available", "scan_top": 8, "orders_today": 0,
                          "max_orders_per_day": 6, "cycle_session": {"status": "not_configured"}}
                if req.method == "POST":
                    writes.append(req.post_data_json)
                    assert "create_cycle" in writes[-1]
                    attempted.set()
                    await release.wait()
                    return await r.fulfill(status=409, json={"error": "synthetic delayed response"})
                reads.append("settled" if release.is_set() else "pending" if writes else "initial")
                if writes:
                    spec = writes[0]["create_cycle"] if release.is_set() else {
                        **writes[0]["create_cycle"], "id": "earlier-observation",
                    }
                    status["cycle_session"] = {"status": "ready", "spec": spec, "cycles": []}
                if release.is_set():
                    final_read.set()
                return await r.fulfill(json=status)
            assert req.method == "GET"
            return await r.continue_()

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            await page.get_by_text("Новая демо-сессия", exact=True).click()
            form = page.locator("[data-autopilot-cycle-form]")
            await form.locator('[name="goal_profit"]').fill("10")
            await form.locator('[name="loss_limit"]').fill("2")
            await form.locator("button").click()
            await asyncio.wait_for(attempted.wait(), 3)
            refresh, toggle = page.locator("#autopilotRefresh"), page.locator("#autopilotToggle")
            await refresh.click()
            await page.get_by_text("Готов к следующему циклу", exact=False).wait_for(timeout=3500)
            assert await toggle.is_disabled(), "Start was offered for an observation made during a Paper write"
            assert len(writes) == 1
            if width == 390:
                # If a confirmed observation says the setting is on, Stop remains possible.
                running = True
                await refresh.click()
                await page.get_by_text("Разрешён настройками", exact=True).wait_for(timeout=3500)
                assert await toggle.is_enabled()
                assert "Остановить" in await toggle.text_content()
                running = False
            release.set()
            await asyncio.wait_for(final_read.wait(), 3)
            await page.get_by_text("Выключен настройками", exact=True).wait_for(timeout=3500)
            assert await toggle.is_enabled()
            assert writes == [{"create_cycle": writes[0]["create_cycle"]}]
            assert "initial" in reads and "pending" in reads and "settled" in reads
            assert not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

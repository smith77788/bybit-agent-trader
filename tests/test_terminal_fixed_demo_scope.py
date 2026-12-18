"""The Paper operator cannot Start against unavailable fixed demo sessions."""
import asyncio
from contextlib import ExitStack
import json
import os
import time
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app
from tradebot.autopilot import Autopilot, register_routes
from tradebot.paper_cycles import Session


async def scenario(width, mode):
    deadline = int(time.time()) + 3600
    configured = dict(id="new-session", deadline=deadline, goal_profit=25, loss_limit=5, max_cycles=2)
    mismatch = mode in {"mismatch", "stop"}
    active = mode in {"stop", "expired-stop"}
    reason = "session_mismatch" if mismatch else ("expired" if active else mode)
    with ExitStack() as stack:
        root = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, {"PAPER_AUTOPILOT_SESSION": json.dumps(configured)}))
        app, engine, agent = terminal_app(Path(root))
        engine.s.allowed_user_ids = {42}
        stored = {**configured, "id": "old-session"} if mismatch else configured
        engine.ex.create_cycle_session(Session(**stored))
        if reason == "expired":
            stack.enter_context(patch("tradebot.paper_cycles.time", SimpleNamespace(time=lambda: deadline + 1)))
        results = {"goal_reached": [25], "loss_limit": [-5],
                   "risk_exhausted": [2, -6], "cycle_limit": [0, 0]}
        if reason in results:
            engine.ex.autopilot_session["cycles"] = [
                {"cycle": i, "state": "closed", "symbol": "ETHUSDT", "pnl": pnl}
                for i, pnl in enumerate(results[reason], 1)]
        auto = Autopilot(engine, agent)
        if active:
            engine.j.set("autopilot", {**auto.config(), "enabled": True})
        register_routes(app, auto, lambda *_: None)
        status = auto.status(owner=42)
        assert status["cycle_setup"] == "fixed_session"
        assert status["cycle_session"]["status"] == reason
        assert status["enabled"] is active
        async with TestServer(app) as server, async_playwright() as pw:
            base = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"])
            try:
                page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 600)
                page.set_default_timeout(3500)
                local = []
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))

                async def route(r):
                    req = r.request
                    if req.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                    if not req.url.startswith(base):
                        return await r.abort()
                    local.append(req.method)
                    if req.method != "GET":
                        return await r.abort()
                    return await r.continue_()

                await page.route("**/*", route)
                await page.goto(base)
                await page.locator('body > nav [data-go="lab"]').click()
                toggle = page.locator("#autopilotToggle")
                await expect(toggle).to_be_visible()
                if mode == "mismatch":
                    assert "Запустить" in await toggle.inner_text()
                    await expect(toggle).to_be_disabled(timeout=1300)
                    await expect(page.get_by_text("Настройки и сохранённая демо-сессия не совпадают.", exact=False)).to_be_visible()
                elif active:
                    assert "Остановить" in await toggle.inner_text()
                    await expect(toggle).to_be_enabled()
                elif reason != "ready":
                    assert "Запустить" in await toggle.inner_text()
                    await expect(toggle).to_be_disabled(timeout=1300)
                    await expect(page.get_by_text("Запуск заблокирован", exact=False)).to_be_visible()
                else:
                    assert "Запустить" in await toggle.inner_text()
                    await expect(toggle).to_be_enabled()
                assert set(local) == {"GET"} and not engine.ex.positions() and not errors
            finally:
                await browser.close()


@pytest.mark.parametrize(("width", "mode"), [
    (320, "mismatch"), (390, "mismatch"), (430, "ready"), (1280, "stop"),
    (320, "expired"), (390, "goal_reached"), (430, "loss_limit"),
    (390, "risk_exhausted"), (320, "cycle_limit"), (430, "expired-stop"),
])
def test_fixed_demo_session_status_blocks_only_start(width, mode):
    if not os.environ.get("CHROME_BIN"):
        pytest.skip("provide the configured Chromium executable")
    asyncio.run(scenario(width, mode))

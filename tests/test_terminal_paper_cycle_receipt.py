"""A Paper cycle confirmation must match the saved session and its terms."""
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app
from tradebot.autopilot import Autopilot, register_routes


async def scenario(width, variant):
    with TemporaryDirectory() as root, patch.dict(os.environ, {"PAPER_CYCLE_CONTROL": "1"}):
        os.environ.pop("PAPER_AUTOPILOT_SESSION", None)
        app, engine, agent = terminal_app(Path(root))
        engine.s.allowed_user_ids = {42}
        auto = Autopilot(engine, agent)
        register_routes(app, auto, lambda *_: None)
        async with TestServer(app) as server, async_playwright() as pw:
            base = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"])
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 600)
            page.set_default_timeout(6000)
            writes, reads, errors = [], [], []
            page.on("pageerror", lambda err: errors.append(str(err)))

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.url.endswith("/api/autopilot"):
                    assert (await req.all_headers())["x-init-data"] == proof
                    if req.method == "POST":
                        writes.append(req.post_data_json)
                        response = await r.fetch(max_redirects=0, max_retries=0)
                        assert response.ok
                        receipt = await response.json()
                        if variant == "not-paper":
                            receipt["paper_control"] = False
                        elif variant == "not-owner":
                            receipt.pop("cycle_control")
                        elif variant == "wrong-terms":
                            receipt["cycle_session"]["spec"]["loss_limit"] += 1
                        elif variant == "unverified":
                            receipt["cycle_session"]["status"] = "session_mismatch"
                        elif variant == "impossible-history":
                            receipt["cycle_session"]["cycles"] = [{"cycle": 1, "state": "open"}]
                        return await r.fulfill(response=response, json=receipt)
                    reads.append(bool(writes))
                assert req.method == "GET"
                return await r.continue_()

            try:
                await page.route("**/*", route)
                await page.goto(base)
                await page.locator('body > nav [data-go="lab"]').click()
                await page.get_by_text("Новая демо-сессия", exact=True).click()
                form = page.locator("[data-autopilot-cycle-form]")
                await form.locator('[name="goal_profit"]').fill("10")
                await form.locator('[name="loss_limit"]').fill("2")
                await form.get_by_role("button", name="Сохранить демо-сессию").click()
                await expect(page.get_by_text("Готов к следующему циклу", exact=False)).to_be_visible()
                assert True in reads, "saved state was not reread"
                toast = await page.locator("#toast").inner_text()
                if variant == "valid":
                    assert "Демо-сессия сохранена" in toast
                else:
                    assert "Сохранение не подтверждено" in toast, toast
                    assert "Демо-сессия сохранена" not in toast
                assert len(writes) == 1 and set(writes[0]) == {"create_cycle"}
                assert engine.ex.configured_cycle().id == writes[0]["create_cycle"]["id"]
                assert not auto.config()["enabled"] and not engine.ex.positions() and not errors
            finally:
                await browser.close()


@pytest.mark.parametrize(("width", "variant"), [
    (320, "not-paper"), (390, "not-owner"), (430, "wrong-terms"),
    (390, "unverified"), (320, "impossible-history"), (1280, "valid"),
])
def test_only_current_paper_cycle_receipt_proves_saved(width, variant):
    if not os.environ.get("CHROME_BIN"):
        pytest.skip("provide the configured Chromium executable")
    asyncio.run(scenario(width, variant))

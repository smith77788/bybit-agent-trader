"""Signed mobile Paper cycle setup; no network outside the loopback test app."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app
from tradebot.autopilot import KEY, Autopilot, register_routes


async def check(width):
    with TemporaryDirectory() as root, patch.dict(os.environ, {"PAPER_CYCLE_CONTROL": "1"}):
        os.environ.pop("PAPER_AUTOPILOT_SESSION", None)
        app, engine, agent = terminal_app(Path(root))
        engine.s.allowed_user_ids = {42}
        auto = Autopilot(engine, agent)
        register_routes(app, auto, lambda *_: None)
        engine.j.set(KEY, {"enabled": True})
        async with TestServer(app) as server, async_playwright() as pw:
            base = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=True)
            page.set_default_timeout(6000)
            posted, errors = [], []
            page.on("pageerror", lambda err: errors.append(str(err)))

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.url.endswith("/api/autopilot") and req.method == "POST":
                    assert (await req.all_headers())["x-init-data"] == proof
                    posted.append(req.post_data_json)
                return await r.continue_()

            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            await expect(page.get_by_text("Прибыль к риску после расчётных комиссий")).to_be_visible()
            await expect(page.get_by_text("Остановите демо-автотрейд, чтобы появилась форма.", exact=False)).to_be_visible()
            await expect(page.get_by_text("Новая демо-сессия", exact=True)).to_have_count(0)
            await page.locator("#autopilotToggle").click()
            await page.locator("#autopilotConfirm").click()
            await expect(page.locator("#autopilotToggle")).to_be_disabled()
            await page.get_by_text("Новая демо-сессия", exact=True).click()
            form = page.locator("[data-autopilot-cycle-form]")
            await form.locator('[name="goal_profit"]').fill("10")
            # the periodic status poll must keep the form open with typed values and focus (mobile keyboard)
            await form.locator('[name="loss_limit"]').focus()
            await page.evaluate("document.querySelector('[data-autopilot-cycle-details]').dataset.probe = '1'")
            await page.evaluate("loadAutopilotStatus()")
            await expect(page.locator("[data-autopilot-cycle-details][data-probe]")).to_have_attribute("open", "")
            await expect(form.locator('[name="goal_profit"]')).to_have_value("10")
            assert await page.evaluate("document.activeElement?.name") == "loss_limit"
            await form.locator('[name="loss_limit"]').fill("2")
            await form.get_by_role("button", name="Сохранить демо-сессию").click()
            await expect(page.get_by_text("Готов к следующему циклу", exact=False)).to_be_visible()
            assert len(posted) == 2 and posted[0] == {"enabled": False} and set(posted[1]) == {"create_cycle"}
            assert not auto.config()["enabled"] and not engine.ex.positions()
            toggle = page.locator("#autopilotToggle")
            await toggle.click()
            await page.locator("#autopilotConfirm").click()
            await expect(toggle).to_have_text("Остановить демо-автотрейд")
            assert posted[-1] == {"enabled": True} and auto.config()["enabled"]
            assert not engine.ex.positions() and not errors
            await browser.close()
    print(f"{width}px: signed cycle setup persisted without auto-start; separate confirmed Start")


async def main():
    for width in (320, 390):
        await check(width)


if __name__ == "__main__":
    asyncio.run(main())

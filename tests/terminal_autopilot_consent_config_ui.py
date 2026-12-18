"""Changed demo settings or session require new Start consent; Stop still works."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


async def check(width):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            base = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 600)
            page.set_default_timeout(3600)
            enabled, posted, errors = False, [], []
            stop_post_recorded = asyncio.Event()
            limits = {"scan_top": 8, "max_positions": 3, "max_orders_per_day": 6,
                      "min_turnover_musd": 2, "max_spread_bps": 10}
            session = {"id": "demo-a", "deadline": 1810000000, "goal_profit": 5,
                       "loss_limit": 3, "max_cycles": 3}
            orders_today = 0
            page.on("pageerror", lambda err: errors.append(str(err)))

            async def route(r):
                nonlocal enabled
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.url.endswith("/api/autopilot"):
                    assert (await req.all_headers())["x-init-data"] == proof
                    if req.method == "POST":
                        posted.append(req.post_data_json)
                        enabled = req.post_data_json["enabled"]
                        if enabled is False:
                            stop_post_recorded.set()
                    return await r.fulfill(json={
                        "enabled": enabled, "paper_control": True, **limits,
                        "orders_today": orders_today, "positions": [],
                        "cycle_control": True, "cycle_setup": "available",
                        "cycle_session": {"status": "ready", "spec": session, "cycles": []},
                    })
                assert req.method == "GET"
                return await r.continue_()

            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            toggle = page.locator("#autopilotToggle")
            await expect(toggle).to_be_enabled()
            await expect(toggle).to_have_text("Запустить демо-автотрейд")
            for key in limits:
                await toggle.click()
                limits[key] += 1
                await page.evaluate("loadAutopilotStatus()")
                await page.locator("#autopilotConfirm").click()
                await page.wait_for_function("!document.querySelector('#sheet').open")
                assert posted == [], f"Start sent under changed {key}: {posted}"
                await expect(page.locator("#toast")).to_contain_text("Настройки демо-автотрейда изменились")
            for key, value in (("id", "demo-b"), ("deadline", 1810003600),
                               ("goal_profit", 7), ("loss_limit", 4), ("max_cycles", 4)):
                await toggle.click()
                session[key] = value
                await page.evaluate("loadAutopilotStatus()")
                await page.locator("#autopilotConfirm").click()
                await page.wait_for_function("!document.querySelector('#sheet').open")
                assert posted == [], f"Start sent after a change to the Paper session {key}"
                await expect(page.locator("#toast")).to_contain_text("Настройки демо-автотрейда изменились")
            # A malformed observed parameter is not a valid Start snapshot.
            await toggle.click()
            good_spread = limits["max_spread_bps"]
            limits["max_spread_bps"] = None
            await page.evaluate("loadAutopilotStatus()")
            assert await toggle.is_disabled(), "malformed spread allowed Start"
            assert not await page.locator("#sheet").is_visible()
            assert posted == []
            await expect(page.locator("[data-autopilot-readiness]")).to_contain_text(
                "Некорректные настройки демо-автотрейда"
            )
            for key, value in [("max_positions", 1.5), ("min_turnover_musd", "50"), ("max_spread_bps", -1)]:
                original = limits[key]
                limits[key] = value
                await page.evaluate("loadAutopilotStatus()")
                assert await toggle.is_disabled(), key
                limits[key] = original
            limits["max_spread_bps"] = good_spread
            await page.evaluate("loadAutopilotStatus()")
            await expect(toggle).to_be_enabled()
            await toggle.click()
            orders_today += 1
            await page.evaluate("loadAutopilotStatus()")
            await page.locator("#autopilotConfirm").click()
            await expect(toggle).to_have_text("Остановить демо-автотрейд")
            assert posted == [{"enabled": True}]
            await toggle.click()
            limits["max_positions"] = "invalid"
            session["id"] = "demo-c"
            await page.evaluate("loadAutopilotStatus()")
            await expect(toggle).to_be_enabled()
            await page.locator("#autopilotConfirm").click()
            await expect(toggle).to_have_text("Запустить демо-автотрейд")
            # Button text can reset while the intercepted request is still pending.
            await asyncio.wait_for(stop_post_recorded.wait(), timeout=2)
            assert posted == [{"enabled": True}, {"enabled": False}]
            assert not errors and not engine.ex.positions()
            await browser.close()
    print(f"{width}px: changed settings and sessions rejected, unchanged Start and changed-session Stop preserved")


async def main():
    import sys
    for width in ((int(sys.argv[1]),) if len(sys.argv) > 1 else (320, 390, 430, 1280)):
        await check(width)


if __name__ == "__main__":
    asyncio.run(main())

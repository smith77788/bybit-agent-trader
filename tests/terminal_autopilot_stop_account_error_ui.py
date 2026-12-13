"""A failed account snapshot must not remove the admitted Paper-only stop."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


async def main():
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            for width in (320, 390, 430, 1280):
                page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
                page.set_default_timeout(3500)
                state_case, enabled, paper_control = "ok", True, True
                posts, errors, state_reads = [], [], []
                page.on("pageerror", lambda error: errors.append(str(error)))

                async def route(r):
                    nonlocal enabled
                    req = r.request
                    if req.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                    if not req.url.startswith(url):
                        return await r.abort()
                    if req.url.endswith("/api/state"):
                        state_reads.append(state_case)
                        assert (await req.all_headers())["x-init-data"] == proof
                        if state_case == "network":
                            return await r.fulfill(status=503, json={"error": "Synthetic unavailable"})
                        state = {"mode": "paper", "symbols": ["BTCUSDT"], "positions": [],
                                 "paper_balance": 10_000}
                        if state_case == "error":
                            state["account_error"] = "Synthetic account degraded"
                        if state_case == "live":
                            state["mode"] = "live"
                        return await r.fulfill(json=state)
                    if req.url.endswith("/api/autopilot"):
                        assert (await req.all_headers())["x-init-data"] == proof
                        if req.method == "POST":
                            posts.append(req.post_data_json)
                            assert paper_control and posts == [{"enabled": False}]
                            enabled = False
                        return await r.fulfill(json={
                            "enabled": enabled, "paper_control": paper_control, "positions": [],
                            "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6,
                        })
                    assert req.method == "GET", req.url
                    return await r.continue_()

                # Drive account updates explicitly so a timed poll cannot satisfy the click assertion.
                await page.add_init_script("""
                    const realSetInterval = window.setInterval.bind(window);
                    window.setInterval = (fn, ms, ...args) =>
                        ms === 2000 && fn?.name === "refresh" ? 0 : realSetInterval(fn, ms, ...args);
                """)
                await page.route("**/*", route)
                await page.goto(url)
                await page.locator('body > nav [data-go="lab"]').click()
                toggle = page.locator("#autopilotToggle")
                await expect(toggle).to_have_text("Остановить демо-автотрейд")
                await expect(toggle).to_be_visible()
                state_case = "network" if width in (320, 430) else "error"
                await page.evaluate("loadState()")
                await expect(page.locator("#autopilotData")).to_contain_text("Состояние счёта недоступно")
                await expect(toggle).to_be_enabled()
                await toggle.click()
                await expect(page.locator("#sheetBody")).to_contain_text("уже начатая демо-операция может завершиться")
                await expect(page.locator("#sheetBody")).to_contain_text("открытые позиции не закрываются")
                await page.locator("#autopilotConfirm").click()
                await expect(page.locator("#autopilotData")).to_contain_text("Выключен настройками")
                await expect(toggle).to_be_disabled()
                await expect(page.locator("#toast")).to_contain_text("Настройка демо-автотрейда выключена")
                await expect(page.locator("#toast")).not_to_contain_text("Демо-режим выключен")
                assert posts == [{"enabled": False}]
                state_case = "ok"
                # A recent successful snapshot is not fresh evidence after a subsequent failure.
                await page.evaluate("lastState = Date.now()")
                before = len(state_reads)
                await expect(page.locator("#autopilotRefresh")).to_be_enabled()
                await page.locator("#autopilotRefresh").click()
                await expect(toggle).to_be_enabled(timeout=2200)
                assert state_reads[before:] == ["ok"]
                await toggle.click()
                await expect(page.locator("#autopilotConfirm")).to_be_visible()
                await page.evaluate("window.retiredStart = document.querySelector('#autopilotConfirm')")
                state_case = "network"
                await page.evaluate("loadState()")
                await expect(page.locator("#sheet")).to_be_hidden()
                await page.evaluate("window.retiredStart.click()")
                assert posts == [{"enabled": False}]
                # A fresh signed refusal or an actual live snapshot removes control.
                paper_control = False
                await page.evaluate("loadAutopilotStatus(true)")
                await expect(toggle).to_be_hidden()
                state_case = "live"
                paper_control, enabled = True, True
                await page.evaluate("loadState()")
                await expect(page.locator("#autopilotData")).to_contain_text("только на демосчёте")
                await expect(toggle).to_be_hidden()
                assert posts == [{"enabled": False}] and not errors and not engine.ex.positions()
                await page.close()
            await browser.close()
    print("OK — Stop stays available on paper state failure at 320/390/430/1280; no Start or trades")


if __name__ == "__main__":
    asyncio.run(main())

"""A fresh balance/status poll cannot extend a stale Start confirmation."""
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
                    return await r.fulfill(json={
                        "enabled": enabled, "paper_control": True, "scan_top": 8,
                        "orders_today": 0, "max_orders_per_day": 6, "positions": [],
                    })
                assert req.method == "GET"
                return await r.continue_()

            await page.add_init_script("""
                const realClock = performance.now.bind(performance);
                window.consentTimeJump = 0;
                Object.defineProperty(performance, "now", {value: () => realClock() + window.consentTimeJump});
            """)
            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            toggle = page.locator("#autopilotToggle")
            await expect(toggle).to_be_enabled()
            await expect(toggle).to_have_text("Запустить демо-автотрейд")
            await toggle.click()
            await page.evaluate("""async () => {
                window.consentTimeJump += 31_000;
                await loadState();
                await loadAutopilotStatus();
            }""")
            await expect(page.locator("#autopilotConfirm")).to_be_visible()
            await page.locator("#autopilotConfirm").click()
            await page.wait_for_function("!document.querySelector('#sheet').open")
            assert posted == [], f"stale start sent with a refreshed account: {posted}"
            await expect(page.locator("#toast")).to_contain_text("Подтверждение запуска устарело")
            await expect(toggle).to_be_enabled()
            await toggle.click()
            await page.locator("#autopilotConfirm").click()
            await expect(toggle).to_have_text("Остановить демо-автотрейд")
            assert posted == [{"enabled": True}]
            await toggle.click()
            await page.evaluate("window.consentTimeJump += 31_000")
            await page.locator("#autopilotConfirm").click()
            await expect(toggle).to_have_text("Запустить демо-автотрейд")
            assert posted == [{"enabled": True}, {"enabled": False}]
            assert not errors and not engine.ex.positions()
            await browser.close()
    print(f"{width}px: old Start rejected after fresh reads; fresh Start and old Stop fake-only")


async def main():
    import sys
    for width in ((int(sys.argv[1]),) if len(sys.argv) > 1 else (320, 390, 430, 1280)):
        await check(width)


if __name__ == "__main__":
    asyncio.run(main())

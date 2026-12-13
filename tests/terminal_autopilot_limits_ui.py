"""Signed read-only proof that confirmed limits explain why new demo entries pause."""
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
            token = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            for width in (320, 390, 430, 1280):
                page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
                page.set_default_timeout(3200)
                status = {"enabled": True, "paper_control": True, "max_positions": 2,
                          "scan_top": 8, "orders_today": 6, "max_orders_per_day": 6, "positions": []}
                writes, errors = [], []
                page.on("pageerror", lambda err: errors.append(str(err)))

                async def route(route):
                    req = route.request
                    if req.url.startswith("https://telegram.org/"):
                        return await route.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) + "}}")
                    if not req.url.startswith(url):
                        return await route.abort()
                    if req.method != "GET":
                        writes.append(req.url)
                        return await route.abort()
                    if req.url.endswith("/api/autopilot"):
                        assert (await req.all_headers())["x-init-data"] == token
                        return await route.fulfill(json=status)
                    return await route.continue_()

                try:
                    await page.route("**/*", route)
                    await page.goto(url)
                    await page.click('body > nav [data-go="lab"]')
                    note = page.locator("[data-autopilot-readiness]")
                    toggle = page.locator("#autopilotToggle")
                    await expect(note).to_contain_text("Дневной лимит исчерпан")
                    await expect(toggle).to_have_text("Остановить демо-автотрейд")
                    await expect(toggle).to_be_enabled()
                    for values, text in (
                        ({"orders_today": 1, "max_orders_per_day": 0}, "Лимит демо-заявок установлен в 0"),
                        ({"max_orders_per_day": 6, "max_positions": 0}, "Лимит демо-позиций установлен в 0"),
                        ({"max_positions": 2, "scan_top": 0}, "Число пар за проход установлено в 0"),
                        ({"scan_top": 8}, "не подтверждает, что сейчас идёт поиск"),
                        ({"positions": ["BTCUSDT", "ETHUSDT"]}, "Лимит открытых демо-позиций занят: 2 из 2"),
                        ({"max_positions": 3}, "не подтверждает, что сейчас идёт поиск"),
                        ({"max_positions": 2, "positions": ["BTCUSDT", "BTCUSDT"]},
                         "не подтверждает, что сейчас идёт поиск"),
                        ({"positions": ["BTCUSDT", "invalid pair"]}, "не подтверждает, что сейчас идёт поиск"),
                        ({"positions": []}, "не подтверждает, что сейчас идёт поиск"),
                        ({"positions": ["BTCUSDT", "ETHUSDT"], "orders_today": 6}, "Дневной лимит исчерпан"),
                        ({"enabled": False}, "не подтверждает, что сейчас идёт поиск"),
                    ):
                        status.update(values)
                        await page.locator("#autopilotRefresh").click()
                        await expect(note).to_contain_text(text)
                        if status["enabled"]:
                            await expect(toggle).to_be_enabled()
                    await expect(toggle).to_have_text("Запустить демо-автотрейд")
                    await expect(toggle).to_be_enabled()
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    assert not writes and not errors and not engine.ex.positions()
                finally:
                    await page.close()
            await browser.close()
    print("OK — daily/zero and occupied position caps, updated status, Stop remains enabled, no writes or trades")


if __name__ == "__main__":
    asyncio.run(main())

"""Reject a response that does not prove Paper, without losing transient-error Stop."""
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
                page = await browser.new_page(viewport={"width": width, "height": 840}, is_mobile=width < 600)
                page.set_default_timeout(3500)
                mode = "paper"
                posts, errors = [], []
                page.on("pageerror", lambda e: errors.append(str(e)))

                async def route(r):
                    req = r.request
                    if req.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                    if not req.url.startswith(url):
                        return await r.abort()
                    if req.url.endswith("/api/autopilot"):
                        assert (await req.all_headers())["x-init-data"] == proof
                        if req.method != "GET":
                            posts.append(req.method)
                            return await r.abort()
                        if mode == "null":
                            return await r.fulfill(content_type="application/json", body="null")
                        payload = {
                            "enabled": True, "positions": [],
                            "scan_top": 8 if mode == "paper" else 199,
                            "orders_today": 0, "max_orders_per_day": 6,
                        }
                        if mode != "missing":
                            payload["paper_control"] = mode == "paper"
                        return await r.fulfill(json=payload)
                    assert req.method == "GET", req.url
                    return await r.continue_()

                await page.add_init_script("""
                  const original = window.setInterval.bind(window);
                  window.setInterval = (f, ms, ...args) =>
                    ms === 2000 && f.name === "refresh" ? 0 : original(f, ms, ...args);
                """)
                await page.route("**/*", route)
                await page.goto(url)
                await page.locator('body > nav [data-go="lab"]').click()
                toggle = page.locator("#autopilotToggle")
                status = page.locator("#autopilotData")
                await expect(toggle).to_have_text("Остановить демо-автотрейд")
                for mode in ("refused", "missing", "null"):
                    await toggle.click()
                    confirm = page.locator("#autopilotConfirm")
                    await expect(confirm).to_have_attribute("data-intent", "stop")
                    await page.evaluate("loadAutopilotStatus()")
                    message = ("Статус недоступен" if mode == "null" else
                               "Статус демо-автотрейда не подтверждён сервером.")
                    await expect(status).to_have_text(message)
                    await expect(confirm).to_be_hidden()
                    await expect(toggle).to_be_hidden()
                    await expect(page.locator("#autopilotRefresh")).to_be_enabled()
                    assert not posts
                    # Only a newly confirmed Paper response restores controls.
                    mode = "paper"
                    await page.locator("#autopilotRefresh").click()
                    await expect(toggle).to_be_visible()
                    await expect(status).to_contain_text("Разрешён настройками")
                assert not errors and not posts and not engine.ex.positions()
                await page.close()
            await browser.close()
    print("OK — false, missing and null Paper proof withdraw UI controls, and a fresh proof restores them")


if __name__ == "__main__":
    asyncio.run(main())

"""An authenticated Paper Stop remains available after a transient status read failure."""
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
                enabled, failure = True, None
                posts, errors = [], []
                page.on("pageerror", lambda e: errors.append(str(e)))

                async def route(r):
                    nonlocal enabled, failure
                    req = r.request
                    if req.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                    if not req.url.startswith(url):
                        return await r.abort()
                    if req.url.endswith("/api/autopilot"):
                        assert (await req.all_headers())["x-init-data"] == proof
                        if req.method == "POST":
                            posts.append(req.post_data_json)
                            assert posts == [{"enabled":False}]
                            enabled, failure = False, None
                        elif failure == "network":
                            return await r.abort("failed")
                        elif failure:
                            return await r.fulfill(status=failure, json={"error":"Fixture read unavailable"})
                        return await r.fulfill(json={
                            "enabled":enabled, "paper_control":True, "positions":[],
                            "scan_top":8, "orders_today":0, "max_orders_per_day":6,
                        })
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
                failure = 503 if width in (320,430) else "network"
                await page.locator("#autopilotRefresh").click()
                await expect(status).to_contain_text("Статус недоступен")
                await expect(toggle).to_be_visible()
                await expect(toggle).to_have_text("Остановить демо-автотрейд")
                await expect(status).not_to_contain_text("Разрешён настройками")
                await toggle.click()
                await expect(page.locator("#autopilotConfirm")).to_have_attribute("data-intent","stop")
                await page.locator("#autopilotConfirm").click()
                await expect(status).to_contain_text("Выключен настройками")
                assert posts == [{"enabled": False}]

                # A read fault never restores Start after a confirmed Stop.
                failure = 503
                await page.locator("#autopilotRefresh").click()
                await expect(status).to_have_text("Статус недоступен")
                await expect(toggle).to_be_hidden()
                enabled, failure = True, None
                await page.evaluate("loadAutopilotStatus(true)")
                await expect(toggle).to_be_visible()
                failure = 503
                await page.evaluate("""() => {
                    window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}));
                    window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}));
                }""")
                # Resuming the same signed Paper visit retains Stop only.
                await expect(status).to_contain_text("Доступна только остановка демо-автотрейда")
                await expect(toggle).to_have_text("Остановить демо-автотрейд")
                await expect(page.locator("#autopilotConfirm")).to_have_count(0)
                # Leaving Lab really retires the proof-bound Stop receipt.
                await page.locator('body > nav [data-go="trade"]').click()
                await page.locator('body > nav [data-go="lab"]').click()
                await expect(status).to_contain_text("Статус недоступен")
                await expect(toggle).to_be_hidden()
                failure = None
                await page.evaluate("loadAutopilotStatus(true)")
                await expect(toggle).to_be_visible()
                failure = 403
                await page.evaluate("loadAutopilotStatus(true)")
                await expect(page.locator("#gate")).to_be_visible()
                assert not errors and posts == [{"enabled":False}] and not engine.ex.positions()
                await page.close()
            await browser.close()
    print("OK — only explicit Stop across a transient read fault; same-proof resume retains Stop, retired Lab visit and signed refusal fail closed")


if __name__ == "__main__":
    asyncio.run(main())

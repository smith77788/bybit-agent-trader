"""Signed offline browser checks for a held Lab status read on proof rotation."""
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import Error, async_playwright

from test_terminal import header, terminal_app


async def check(width, outcome):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"], args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 950)
            page.set_default_timeout(5000)
            old, new, release_old, release_new, old_done = (asyncio.Event() for _ in range(5))
            requests, writes, errors = [], [], []
            armed = False
            p1, p2 = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def route(r):
                if not r.request.url.startswith(url):
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(p1) + "}}")
                    return await r.abort()
                if r.request.method != "GET":
                    writes.append(r.request.method)
                    return await r.abort()
                if not r.request.url.endswith("/api/autopilot"):
                    return await r.continue_()
                proof = r.request.headers["x-init-data"]
                assert proof in {p1, p2}
                requests.append(proof)
                payload = {"enabled": proof == p1, "paper_control": True, "scan_top": 8,
                           "orders_today": int(proof == p2), "max_orders_per_day": 6,
                           "last_tick": {"outcome": "disabled", "started_at": 10, "finished_at": 11,
                                         "checked": 0, "candidates": 0}}
                if armed and proof == p1 and not old.is_set():
                    old.set()
                    await release_old.wait()
                    try:
                        if outcome == "403":
                            return await r.fulfill(status=403, json={"error": "fixture old denial"})
                        if outcome == "disconnect":
                            return await r.abort()
                        return await r.fulfill(json=payload)
                    except Error:
                        # The old request may have already been aborted by the browser.
                        return None
                    finally:
                        old_done.set()
                if proof == p2:
                    new.set()
                    await release_new.wait()
                return await r.fulfill(json=payload)

            await page.add_init_script("""
                const original = window.setInterval.bind(window);
                window.setInterval = (f, ms, ...args) =>
                  ms === 2000 && f.name === "refresh" ? 0 : original(f, ms, ...args);
            """)
            await page.route("**/*", route)
            try:
                await page.goto(url)
                await page.click("body > nav [data-go=lab]")
                await page.get_by_text("Разрешён настройками").wait_for()
                await page.get_by_text("Проход пропущен: рынок не проверялся", exact=False).wait_for()
                assert await page.get_by_text("Настройка выключена, рынок не проверялся", exact=False).count() == 0
                await page.wait_for_function("() => autopilotRequest === null")
                initial = len(requests)
                assert initial >= 1 and all(proof == p1 for proof in requests)
                armed = True
                await page.evaluate("() => { void loadAutopilotStatus(); }")
                await asyncio.wait_for(old.wait(), 3)
                if outcome == "same":
                    await page.evaluate("() => { void loadAutopilotStatus(); }")
                    assert requests[initial:] == [p1]
                    assert await page.locator("#autopilotRules").is_visible()
                    assert "Остановить" in await page.locator("#autopilotToggle").text_content()
                    release_old.set()
                    await asyncio.wait_for(old_done.wait(), 3)
                else:
                    await page.evaluate("proof => { window.Telegram.WebApp.initData = proof; void loadAutopilotStatus(); }", p2)
                    await asyncio.wait_for(new.wait(), 3)
                    assert await page.locator("#autopilotRules").is_hidden()
                    assert await page.locator("#autopilotToggle").is_hidden()
                    assert await page.get_by_text("Разрешён настройками").count() == 0
                    release_old.set()
                    await asyncio.wait_for(old_done.wait(), 3)
                    assert await page.locator("#autopilotRefresh").is_disabled()
                    release_new.set()
                    await page.get_by_text("Выключен настройками").wait_for()
                    await page.get_by_text("Проход пропущен: рынок не проверялся", exact=False).wait_for()
                    await page.get_by_text("1 / 6", exact=True).wait_for()
                    assert requests[initial:] == [p1, p2]
                    assert await page.locator("#gate").is_hidden()
                assert not writes and not errors and not engine.ex.positions()
                print(f"OK {width}px {outcome}, no write")
            except Exception:
                print(f"Failed width={width} outcome={outcome}; reads={len(requests)}; "
                      f"status={await page.locator('#autopilotData').text_content()!r}; "
                      f"gate={await page.locator('#gate').text_content()!r}; errors={errors!r}")
                raise
            finally:
                release_old.set()
                release_new.set()
                await browser.close()


if __name__ == "__main__":
    for case in ((320, "403"), (390, "success"), (430, "disconnect"), (1280, "same")):
        asyncio.run(check(*case))

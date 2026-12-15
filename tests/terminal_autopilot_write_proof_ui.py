"""Loopback browser check: a delayed Paper setting reply belongs to its proof."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from test_terminal import header, terminal_app


async def check(width, scenario):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            command = os.getenv("CHROME_BIN") or shutil.which("chromium")
            browser = await pw.chromium.launch(executable_path=command, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 950)
            page.set_default_timeout(5000)
            attempted, release = asyncio.Event(), asyncio.Event()
            posts, reads, errors = [], [], []
            p1, p2 = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def route(r):
                if not r.request.url.startswith(url):
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(p1) + "}}")
                    return await r.abort()
                if r.request.url.endswith("/api/autopilot"):
                    proof = r.request.headers["x-init-data"]
                    assert proof in {p1, p2}
                    if r.request.method == "POST":
                        posts.append((proof, r.request.post_data_json))
                        attempted.set()
                        await release.wait()
                        if scenario == "old-disconnect":
                            return await r.abort()
                        if scenario.endswith("403"):
                            return await r.fulfill(status=403, json={"error": "synthetic denial"})
                        return await r.fulfill(json={"enabled": True, "paper_control": True})
                    reads.append(proof)
                    return await r.fulfill(json={"enabled": False, "paper_control": True,
                        "scan_top": 8, "orders_today": int(proof == p2), "max_orders_per_day": 6})
                assert r.request.method == "GET"
                return await r.continue_()

            await page.route("**/*", route)
            try:
                await page.goto(url)
                await page.click("body > nav [data-go=lab]")
                await page.get_by_text("Выключен настройками").wait_for()
                await page.click("#autopilotToggle")
                await page.click("#autopilotConfirm")
                await asyncio.wait_for(attempted.wait(), 3)
                if scenario.startswith("old"):
                    await page.click("#autopilotCancel")
                    await page.evaluate("proof => { window.Telegram.WebApp.initData = proof; }", p2)
                release.set()
                if scenario == "same-403":
                    await page.get_by_text("Вход недоступен.", exact=False).wait_for()
                else:
                    await page.wait_for_function("""() =>
                        document.getElementById('autopilotData').textContent.includes('1 / 6')""")
                    assert await page.locator("#gate").is_hidden()
                    assert await page.locator("#toast").is_hidden()
                    assert reads[-1] == p2
                assert posts == [(p1, {"enabled": True})]
                assert not errors and not engine.ex.positions()
                print(f"OK {width}px {scenario}, one intercepted write")
            finally:
                release.set()
                await browser.close()


if __name__ == "__main__":
    for width, scenario in ((320, "old-403"), (390, "old-success"),
                            (430, "old-disconnect"), (1280, "same-403")):
        asyncio.run(check(width, scenario))

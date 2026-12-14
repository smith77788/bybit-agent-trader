"""Returning to the Mini App does not reuse a prior visit's account snapshot."""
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
                await page.add_init_script("""
                  const install = window.setInterval.bind(window);
                  window.setInterval = (f, ms, ...args) =>
                    ms === 2000 && f.name === "refresh" ? 0 : install(f, ms, ...args);
                """)
                stage = "healthy"
                began, release, retired_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
                reads, errors, posts = [], [], []
                page.on("pageerror", lambda error: errors.append(str(error)))

                async def route(r):
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                    if not r.request.url.startswith(url):
                        return await r.abort()
                    if r.request.method == "POST":
                        posts.append(r.request.url)
                        return await r.fulfill(status=409, json={"error": "Fixture does not execute writes"})
                    if r.request.url.endswith("/api/state"):
                        which = stage
                        reads.append(which)
                        assert (await r.request.all_headers())["x-init-data"] == proof
                        if which == "retired":
                            began.set()
                            await release.wait()
                        state = {"mode": "paper", "symbols": ["BTCUSDT"], "positions": [],
                                 "paper_balance": 10_000, "paused": which == "paused"}
                        try:
                            if which == "retired" and width in (390, 1280):
                                return await r.fulfill(status=403, json={"error": "Retired denial"})
                            return await r.fulfill(json=state)
                        finally:
                            if which == "retired":
                                retired_done.set()
                    if r.request.url.endswith("/api/autopilot"):
                        assert (await r.request.all_headers())["x-init-data"] == proof
                        return await r.fulfill(json={
                            "enabled": stage == "running", "paper_control": True, "positions": [],
                            "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6,
                        })
                    return await r.continue_()

                await page.route("**/*", route)
                await page.goto(url)
                await page.locator('body > nav [data-go="lab"]').click()
                start = page.locator("#autopilotToggle")
                await expect(start).to_be_enabled()
                before = len(reads)
                stage = "retired"
                await page.evaluate("void loadState()")
                await asyncio.wait_for(began.wait(), 3)
                stage = "paused"
                try:
                    await page.evaluate("""() => {
                      window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}));
                      window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}));
                    }""")
                    await expect(page.locator("#autopilotData")).to_contain_text("Счёт на паузе", timeout=1750)
                    assert reads[before:] == ["retired", "paused"], reads
                    await expect(start).to_be_disabled()
                finally:
                    release.set()
                    await asyncio.wait_for(retired_done.wait(), 3)

                # Active Paper Stop remains available despite the account pause.
                stage = "running"
                await page.evaluate("loadAutopilotStatus(true)")
                await expect(start).to_have_text("Остановить демо-автотрейд")
                await expect(start).to_be_enabled()
                assert await page.locator("#gate").is_hidden()
                assert not posts and not errors and not engine.ex.positions()
                await page.close()
            await browser.close()
    print("OK — fresh signed account read on resume; retired denial ignored; Paper Stop stays available; no writes")


if __name__ == "__main__":
    asyncio.run(main())

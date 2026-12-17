"""An old WebView can abandon the wait without replaying a Paper create write."""
import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


async def scenario(width):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            base = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=os.environ.get("CHROME_BIN"))
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 600)
            page.set_default_timeout(5500)
            posted, reads = [], []
            posted_now, stale_now = asyncio.Event(), asyncio.Event()
            release_post, release_stale = asyncio.Event(), asyncio.Event()
            stale_read = False

            async def route(r):
                nonlocal stale_read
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
                        posted_now.set()
                        await release_post.wait()
                        return
                    reads.append(bool(posted))
                    body = {"enabled": False, "paper_control": True, "cycle_control": True,
                            "cycle_setup": "available", "cycle_session": {"status": "not_configured"},
                            "scan_top": 8, "orders_today": 0, "max_orders_per_day": 15}
                    if stale_read:
                        stale_read = False
                        stale_now.set()
                        await release_stale.wait()
                        return
                    if posted:
                        body["cycle_session"] = {
                            "status": "ready", "spec": {"id": posted[0]["create_cycle"]["id"]},
                        }
                    return await r.fulfill(json=body)
                assert req.method == "GET"
                return await r.continue_()

            try:
                await page.route("**/*", route)
                await page.add_init_script("Object.defineProperty(AbortSignal,'timeout',{value:undefined,configurable:true})")
                await page.goto(base)
                await page.locator('body > nav [data-go="lab"]').click()
                await page.get_by_text("Новая демо-сессия", exact=True).click()
                form = page.locator("[data-autopilot-cycle-form]")
                await form.locator('[name="goal_profit"]').fill("10")
                await form.locator('[name="loss_limit"]').fill("2")
                await page.evaluate("""() => {
                    const realTimeout = window.setTimeout;
                    window.setTimeout = (cb, ms, ...args) => {
                      if (ms === 20000) {
                        window.expireCycleWait = () => cb(...args);
                        return realTimeout(() => {}, ms);
                      }
                      return realTimeout(cb, ms, ...args);
                    };
                }""")
                # Hold an already-started status read captured before saving.
                stale_read = True
                await page.evaluate("void loadAutopilotStatus()")
                await asyncio.wait_for(stale_now.wait(), 2)
                await form.get_by_role("button", name="Сохранить демо-сессию").click()
                await asyncio.wait_for(posted_now.wait(), 2)
                assert await page.evaluate("typeof expireCycleWait === 'function'"), "no deadline on older WebView"
                await page.evaluate("expireCycleWait()")
                await expect(page.get_by_text("Готов к следующему циклу", exact=False)).to_be_visible()
                assert reads.count(False) >= 2 and True in reads, reads
                assert len(posted) == 1 and set(posted[0]) == {"create_cycle"}
                assert not engine.ex.positions()
            finally:
                release_stale.set()
                release_post.set()
                await browser.close()


@pytest.mark.parametrize("width", [320, 390])
def test_cycle_write_deadline_does_not_replay(width):
    if not os.environ.get("CHROME_BIN"):
        pytest.skip("provide the configured Chromium executable")
    asyncio.run(scenario(width))


async def main():
    for width in ((int(sys.argv[1]),) if len(sys.argv) > 1 else (320, 390, 430, 1280)):
        await scenario(width)
        print(f"{width}px: lost receipt reconciled by GET without replay")


if __name__ == "__main__":
    asyncio.run(main())

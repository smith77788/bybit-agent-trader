"""Legacy Paper close confirmation must never cross Telegram proof boundaries."""
import asyncio
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
@pytest.mark.parametrize("case", ("stale-dialog", "proof-without-state", "late-denial", "same-proof"))
async def test_legacy_paper_close_owned_by_current_proof(tmp_path, width, case):
    app, engine, _ = terminal_app(tmp_path)
    old, new = [header(uid)["X-Init-Data"] for uid in (42, 43)]
    entered, release = asyncio.Event(), asyncio.Event()
    writes, errors = [], []
    async with TestServer(app) as server, async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(viewport={"width": width, "height": 800}, is_mobile=width < 950)
            page.on("pageerror", lambda e: errors.append(str(e)))
            await page.add_init_script("""() => {
              const every=setInterval.bind(window);
              window.setInterval=(fn,ms,...args) => ms===2000&&fn.name==='refresh'?0:every(fn,ms,...args);
            }""")

            async def route(r):
                req = r.request
                url = urlsplit(req.url)
                if url.netloc == "telegram.org":
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(old) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if url.path == "/static/ui-trade/bridge.js":
                    return await r.fulfill(content_type="application/javascript", body="")
                if req.method != "GET":
                    writes.append((url.path, req.headers["x-init-data"], req.post_data_json))
                    if url.path != "/api/close":
                        return await r.abort()
                    if case == "late-denial":
                        entered.set()
                        await release.wait()
                        return await r.fulfill(status=403, json={"error":"Старый доступ отозван"})
                    return await r.fulfill(json={"ok":True})
                if url.path != "/api/state":
                    return await r.continue_()
                response = await r.fetch()
                assert response.ok and req.headers["x-init-data"] in (old, new)
                data = await response.json()
                data["positions"] = [{"symbol":"BTCUSDT", "side":"Buy", "qty":1,
                                       "entry":21, "stop":19, "unrealized":3, "take_profit":24}]
                return await r.fulfill(json=data)

            await page.route("**/*", route)
            await page.goto(base)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go=trade]').click()
            await page.locator('[data-tool=positions]').click()
            position = page.locator('#insight [data-close="BTCUSDT"]')
            await expect(position).to_be_visible()
            if case == "proof-without-state":
                await page.evaluate("proof => { Telegram.WebApp.initData=proof; }", new)
                await position.click()
                await expect(page.locator("#sheet")).to_be_hidden(timeout=700)
                assert not writes
                return
            await position.click()
            await expect(page.locator("#sheet")).to_be_visible()
            if case == "stale-dialog":
                await page.evaluate("async proof => { Telegram.WebApp.initData=proof; await loadState(); }", new)
                if await page.locator("#confirm").is_visible():
                    await page.locator("#confirm").click()
                await expect(page.locator("#sheet")).to_be_hidden(timeout=700)
                assert not writes
                return
            await page.locator("#confirm").click()
            if case == "late-denial":
                await asyncio.wait_for(entered.wait(), 5)
                await page.evaluate("async proof => { Telegram.WebApp.initData=proof; await loadState(); }", new)
                async with page.expect_response(lambda r:r.url.endswith("/api/close")) as event:
                    release.set()
                await (await event.value).finished()
                await expect(page.locator("#gate")).to_be_hidden()
                await expect(page.locator("#sheet")).to_be_hidden(timeout=700)
                await expect(page.locator("#toast")).not_to_contain_text("Старый доступ отозван")
            else:
                await expect(page.locator("#sheet")).to_be_hidden()
                await expect(page.locator("#toast")).to_contain_text("Готово")
            assert writes == [("/api/close",old,{"symbol":"BTCUSDT"})]
            assert not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

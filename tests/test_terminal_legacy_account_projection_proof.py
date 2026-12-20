"""Prior signed balance and position DOM must retire before the next snapshot."""
import asyncio
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width,screen", [(320, "account"), (390, "trade"), (430, "account"), (1280, "trade")])
async def test_old_account_projection_is_not_shown_while_new_proof_waits(tmp_path, width, screen):
    app, engine, _ = terminal_app(tmp_path)
    proof_a, proof_b = (header(uid)["X-Init-Data"] for uid in (42, 43))
    old_position, new_position = "OLDUSDT", "NEWUSDT"
    waiting, release = asyncio.Event(), asyncio.Event()
    writes, errors = [], []
    async with TestServer(app) as server, async_playwright() as driver:
        base = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(viewport={"width": width, "height": 800}, is_mobile=width < 950)
            page.on("pageerror", lambda err: errors.append(str(err)))
            await page.add_init_script("""() => {
                const every = setInterval.bind(window);
                window.setInterval = (fn, ms,...args) =>
                    ms === 2000 && fn.name === 'refresh' ? 0 : every(fn,ms,...args);
            }""")

            async def route(r):
                req = r.request
                path = urlsplit(req.url)
                if path.netloc == "telegram.org":
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof_a) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(path.path)
                    return await r.abort()
                if path.path == "/static/ui-trade/bridge.js":
                    return await r.fulfill(content_type="application/javascript", body="")
                if path.path != "/api/state":
                    return await r.continue_()
                proof = req.headers["x-init-data"]
                assert proof in (proof_a, proof_b)
                response = await r.fetch()
                assert response.ok
                result = await response.json()
                if proof == proof_b:
                    waiting.set()
                    await release.wait()
                result["equity_usdt"] = 44311 if proof == proof_a else 55422
                result["positions"] = [{"symbol": old_position if proof == proof_a else new_position,
                                        "side": "Buy", "qty": 1, "entry": 21, "stop": 19, "unrealized": 3,
                                        "take_profit": 24}]
                return await r.fulfill(json=result)

            await page.route("**/*", route)
            await page.goto(base)
            await page.wait_for_selector("#home:not([hidden])")
            # Paint both views before switching the accepted proof.
            await page.locator("body > nav [data-go=account]").click()
            await expect(page.locator("#ledger")).to_contain_text(old_position)
            await page.locator("body > nav [data-go=trade]").click()
            await page.locator("[data-tool=positions]").click()
            await expect(page.locator("#insight")).to_contain_text(old_position)
            if screen == "account":
                await page.locator("body > nav [data-go=account]").click()
            panel = page.locator("#ledger" if screen == "account" else "#insight")
            await expect(panel).to_contain_text(old_position)
            if screen == "account":
                await expect(page.locator("#balance .price")).to_be_visible()
            await page.evaluate("""proof => {
                Telegram.WebApp.initData = proof;
                window.pendingState = loadState();
            }""", proof_b)
            await asyncio.wait_for(waiting.wait(), 5)
            await expect(panel).to_contain_text("Обновляем данные счёта", timeout=800)
            await expect(panel).not_to_contain_text(old_position)
            await expect(panel.locator("[data-close]")).to_have_count(0)
            # Hidden DOM from the other previously painted view is retired too.
            await expect(page.locator("#balance .price")).to_have_count(0)
            await expect(page.locator("#limits")).to_be_empty()
            for elt in ("#ledger", "#insight"):
                await expect(page.locator(elt)).not_to_contain_text(old_position)
            release.set()
            await page.evaluate("window.pendingState")
            await expect(panel).to_contain_text(new_position)
            if screen == "account":
                await expect(page.locator("#balance .price")).to_be_visible()
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

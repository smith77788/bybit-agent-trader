"""Header account-type receipt belongs to the observed signed snapshot only."""
import asyncio
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_mode_badge_retires_previous_account_type(tmp_path, width):
    app, engine, _ = terminal_app(tmp_path)
    proof_a, proof_b = (header(uid)["X-Init-Data"] for uid in (42, 43))
    held_b, release_b = asyncio.Event(), asyncio.Event()
    held_a, release_a = asyncio.Event(), asyncio.Event()
    settled_a = asyncio.Event()
    reads, writes, errors = [], [], []
    next_b, next_a = "failure", "ok"
    async with TestServer(app) as server, async_playwright() as driver:
        base = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(
                viewport={"width": width, "height": 844},
                is_mobile=width < 950, has_touch=width < 950,
            )
            page.on("pageerror", lambda e: errors.append(str(e)))
            await page.add_init_script("""(() => {
                const every=setInterval.bind(window);
                window.setInterval=(fn,ms,...args)=>{
                    if(ms===2000&&fn.name==='refresh'){
                        window.fixtureRefresh=fn;return 0;
                    }
                    return every(fn,ms,...args);
                };
            })()""")

            async def route(r):
                req = r.request
                path = urlsplit(req.url)
                if path.netloc == "telegram.org":
                    return await r.fulfill(
                        content_type="application/javascript",
                        body="window.Telegram={WebApp:{ready(){},expand(){},initData:"
                        + json.dumps(proof_a) + "}}",
                    )
                if not req.url.startswith(base):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(path.path)
                    return await r.abort()
                if path.path.endswith(("/ui-home/bridge.js", "/ui-trade/bridge.js")):
                    return await r.fulfill(
                        content_type="application/javascript", body="/* fallback fixture */"
                    )
                if path.path != "/api/state":
                    return await r.continue_()
                proof = req.headers["x-init-data"]
                assert proof in (proof_a, proof_b)
                reads.append(proof)
                response = await r.fetch()
                assert response.ok
                body = await response.json()
                assert body["mode"] == "paper"
                # Both signed response fixtures are paper-only. We vary the
                # account-type projection, never change the engine/account.
                body["personal_demo"] = proof == proof_a
                if proof == proof_b and next_b == "failure":
                    held_b.set()
                    await release_b.wait()
                    return await r.fulfill(status=503, json={"error": "fixture unavailable"})
                if proof == proof_a and next_a == "held-denied":
                    held_a.set()
                    await release_a.wait()
                    try:
                        return await r.fulfill(status=403, json={"error": "fixture old denial"})
                    except Exception:
                        # Cancellation of the old transport is permitted.
                        pass
                    finally:
                        settled_a.set()
                if proof == proof_a and next_a == "denied":
                    return await r.fulfill(status=403, json={"error": "fixture current denial"})
                return await r.fulfill(json=body)

            await page.route("**/*", route)
            await page.goto(base)
            await expect(page.locator("#gate")).to_be_hidden()
            badge = page.locator("#mode")
            await expect(badge).to_have_text("Личный демо")
            await page.evaluate("loadState()")
            await expect(badge).to_have_text("Личный демо")
            await page.evaluate("fixtureRefresh()")  # tick zero signed read
            await page.wait_for_function("accountRequest===null")
            before = len(reads)
            await page.evaluate(
                "proof=>{Telegram.WebApp.initData=proof;fixtureRefresh();}", proof_b
            )
            # Tick one observes changed proof but does not request state.
            await expect(badge).to_have_text("—", timeout=900)
            assert len(reads) == before and not held_b.is_set()
            assert await badge.get_attribute("data-go") == "account"
            assert await badge.get_attribute("aria-label") == "Тип счёта не подтверждён. Открыть Активы"
            await expect(page.locator("#warning")).to_contain_text("Данные счёта текущего сеанса не подтверждены")
            assert not await badge.evaluate("b=>b.classList.contains('live')")
            # The neutral status must not displace the header controls offscreen.
            assert await badge.evaluate("""b=>{
                const r=b.getBoundingClientRect();
                const settings=document.getElementById('settings').getBoundingClientRect();
                const header=b.closest('header').getBoundingClientRect();
                return r.width>0 && r.left>=0 && r.right<=innerWidth+1 &&
                       r.top>=header.top && r.bottom<=header.bottom &&
                       settings.right<=innerWidth+1 &&
                       document.documentElement.scrollWidth<=innerWidth+1;
            }""")
            await page.locator('body > nav [data-go="account"]').click(timeout=1500)
            await expect(page.locator("#account")).to_be_visible()
            await page.locator('body > nav [data-go="trade"]').click(timeout=1500)
            await expect(page.locator("#trade")).to_be_visible()
            await badge.click(timeout=1500)
            await expect(page.locator("#account")).to_be_visible()
            await expect(page.locator('body > nav [data-go="account"]')).to_be_visible()
            assert len(reads) == before
            await page.evaluate("() => {window.pendingState=loadState();}")
            await asyncio.wait_for(held_b.wait(), 5)
            await expect(badge).to_have_text("—")
            release_b.set()
            await page.evaluate("window.pendingState")
            await expect(badge).to_have_text("—")
            next_b = "ok"
            await page.evaluate("loadState()")
            await expect(badge).to_have_text("Демо")
            assert await badge.get_attribute("aria-label") is None
            assert reads.count(proof_b) == 2

            # A late old denial is not a current access receipt.
            next_a = "held-denied"
            await page.evaluate(
                "proof=>{Telegram.WebApp.initData=proof;window.oldState=loadState();}",
                proof_a,
            )
            await asyncio.wait_for(held_a.wait(), 5)
            await expect(badge).to_have_text("—")
            await page.evaluate(
                "proof=>{Telegram.WebApp.initData=proof;return loadState();}", proof_b
            )
            await expect(badge).to_have_text("Демо")
            release_a.set()
            await asyncio.wait_for(settled_a.wait(), 5)
            await page.evaluate("window.oldState")
            await expect(badge).to_have_text("Демо")
            await expect(page.locator("#gate")).to_be_hidden()
            assert reads.count(proof_b) == 3

            # Current denial keeps the preexisting terminal gate authoritative.
            next_a = "denied"
            await page.evaluate(
                "proof=>{Telegram.WebApp.initData=proof;return loadState();}", proof_a
            )
            await expect(page.locator("#gate")).to_be_visible()
            await expect(badge).to_have_text("Закрытый доступ")
            assert await badge.get_attribute("aria-label") is None
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release_b.set()
            release_a.set()
            await browser.close()

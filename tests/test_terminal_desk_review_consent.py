"""Synthetic confirmation must not survive an identity or desk generation change."""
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
@pytest.mark.parametrize("change", ["proof", "refresh", "leave", "late-200", "late-403", "late-network", "same"])
async def test_stale_desk_review_consent_never_requests_external_review(tmp_path, monkeypatch, width, change):
    from tradebot.desk import committee
    monkeypatch.setattr(committee, "configured", lambda: False)
    app, engine, _ = terminal_app(tmp_path)
    a, b = (header(uid)["X-Init-Data"] for uid in (42, 43))
    writes, errors = [], []
    held, release = asyncio.Event(), asyncio.Event()
    async with TestServer(app) as server, async_playwright() as driver:
        base = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(viewport={"width": width, "height":844},
                                          is_mobile=width<950, has_touch=width<950)
            page.on("pageerror", lambda e: errors.append(str(e)))
            await page.add_init_script("""(() => {
              const every=setInterval.bind(window);
              window.setInterval=(fn,ms,...args)=>ms===2000&&fn.name==='refresh'?0:every(fn,ms,...args);
            })()""")
            async def route(r):
                req = r.request
                path = urlsplit(req.url)
                if path.netloc == "telegram.org":
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:"+json.dumps(a)+"}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(path.path)
                    if (change.startswith("late-") or change == "same") and path.path == "/api/desk/review":
                        held.set()
                        await release.wait()
                        if change in ("late-200", "same"):
                            return await r.fulfill(json={"final":"SYNTHETIC_STALE_RECEIPT","bull":"fixture","bear":"fixture","invalidation":"fixture"})
                        if change == "late-403":
                            return await r.fulfill(status=403,json={"error":"SYNTHETIC_STALE_ERROR"})
                    return await r.abort()  # No model, trade or network side effect.
                if path.path != "/api/desk":
                    return await r.continue_()
                response = await r.fetch()
                assert response.ok
                body = await response.json()
                body.update(review_enabled=True, ref="synthetic-not-a-real-review-reference")
                return await r.fulfill(json=body)
            await page.route("**/*", route)
            await page.goto(base)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go="lab"]').click()
            await page.locator('#lab [data-go="desk"]').click()
            await page.locator("#review").click()
            await expect(page.locator("#requestReview")).to_be_visible()
            # Simulate a change of signed WebView identity before the owner
            # confirms; do not rely on the polling retirement hook.
            if change == "same":
                await page.locator("#requestReview").click()
                await asyncio.wait_for(held.wait(),5)
                release.set()
                await expect(page.locator("#sheet")).not_to_be_visible()
                await expect(page.locator("#secondOpinion")).to_contain_text("SYNTHETIC_STALE_RECEIPT")
                assert writes == ["/api/desk/review"] and not errors and not engine.ex.positions()
                return
            if change.startswith("late-"):
                await page.locator("#requestReview").click()
                await asyncio.wait_for(held.wait(),5)
                await page.evaluate("proof=>Telegram.WebApp.initData=proof", b)
                release.set()
                await expect(page.locator("#sheet")).not_to_be_visible(timeout=1500)
                assert writes == ["/api/desk/review"]
                await expect(page.locator("#deskResult")).not_to_contain_text("SYNTHETIC_STALE_RECEIPT")
                await expect(page.locator("#gate")).not_to_be_visible()
                await expect(page.locator("#toast")).not_to_be_visible()
                assert not errors and not engine.ex.positions()
                return
            if change == "proof":
                await page.evaluate("proof=>Telegram.WebApp.initData=proof", b)
            elif change == "refresh":
                await page.evaluate("loadDesk()")
            else:
                await page.evaluate("navigation('lab')")
            await page.locator("#requestReview").click()
            await page.wait_for_timeout(100)
            assert not writes, "stale consent attempted an intercepted request"
            await expect(page.locator("#sheet")).not_to_be_visible()
            assert not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            release.set()
            await browser.close()

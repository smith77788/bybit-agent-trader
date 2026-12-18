"""The fallback Paper ticket remains tappable with the personal demo header."""
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 480, 1280))
async def test_personal_demo_ticket_accepts_pointer_input(tmp_path, width):
    chrome = os.environ.get("CHROME_BIN")
    if not chrome:
        pytest.skip("CHROME_BIN is required for the browser test")
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright, expect

    proof = header()["X-Init-Data"]
    requests, errors = [], []
    app, engine, _ = terminal_app(tmp_path)
    async with TestServer(app) as server, async_playwright() as pw:
        url = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        mobile = width < 950
        page = await browser.new_page(
            viewport={"width": width, "height": 780},
            is_mobile=mobile,
            has_touch=mobile,
        )
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.set_default_timeout(5500)

        async def route(r):
            req = r.request
            path = urlsplit(req.url).path
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
            if not req.url.startswith(url):
                return await r.abort()
            if path == "/static/ui-trade/bridge.js":
                return await r.fulfill(content_type="application/javascript", body="")
            if path == "/api/state":
                response = await r.fetch()
                assert response.ok and (await req.all_headers())["x-init-data"] == proof
                return await r.fulfill(json={**await response.json(), "personal_demo": True})
            if req.method == "GET":
                return await r.continue_()
            requests.append((path, (await req.all_headers())["x-init-data"]))
            if path != "/api/demo/preview":
                return await r.abort()
            # The real preview echoes the order's pair and side, and the ticket checks them.
            body = req.post_data_json
            return await r.fulfill(json={
                "symbol": body["symbol"], "side": body["side"], "token": "fixture-preview", "qty": .01, "entry": 60000,
                "stop": 59000, "target": 62000, "fees": .2, "risk": 10, "gap": 11,
            })

        async def assert_viewport():
            assert await page.evaluate(
                "document.documentElement.scrollWidth === document.documentElement.clientWidth"
            ), "the terminal overflows the device viewport"

        try:
            await page.route("**/*", route)
            await page.goto(url)
            # The real services module injects its header controls asynchronously.
            await expect(page.locator(".top .svc-entry").first).to_be_visible()
            await expect(page.locator("#mode")).to_have_text("Личный демо")
            await page.locator('body > nav [data-go="trade"]').click()
            await assert_viewport()
            await page.locator("#trade [data-order=Buy]").click()
            await expect(page.locator("#sheet")).to_contain_text("Личный демо-счёт")
            await page.locator("#amount").fill("50")
            preview = page.locator("#preview")
            if mobile:
                await preview.tap()
            else:
                await preview.click()
            await expect(page.locator("#execute")).to_be_enabled()
            await assert_viewport()
            assert requests == [("/api/demo/preview", proof)]
            assert not errors and not engine.ex.positions()
        finally:
            await browser.close()

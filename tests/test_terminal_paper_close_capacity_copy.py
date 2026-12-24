"""Capacity and a previously attempted close have distinct read-only receipts."""
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_paper_close_capacity_is_not_a_retry(tmp_path, width):
    playwright = pytest.importorskip("playwright.async_api")
    chrome = os.environ.get("CHROME_BIN")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    proof = header(42)["X-Init-Data"]
    writes, errors = [], []
    async with TestServer(app) as server, playwright.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 800}, is_mobile=width < 950)
        page.on("pageerror", lambda e: errors.append(str(e)))

        async def route(r):
            req = r.request
            url = urlsplit(req.url)
            if url.netloc == "telegram.org":
                return await r.fulfill(content_type="application/javascript", body=(
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}"
                ))
            if not req.url.startswith(base):
                return await r.abort()
            if url.path == "/static/ui-trade/bridge.js":
                return await r.fulfill(content_type="application/javascript", body="")
            if req.method != "GET":
                writes.append(url.path)
                return await r.abort()
            if url.path != "/api/state":
                return await r.continue_()
            response = await r.fetch()
            assert response.ok and req.headers["x-init-data"] == proof
            data = await response.json()
            data["positions"] = [{"symbol":"BTCUSDT","side":"Buy","qty":1,"entry":21,"stop":19,
                                  "unrealized":3,"take_profit":24,"opened":11111}]
            return await r.fulfill(json=data)

        try:
            await page.route("**/*", route)
            await page.goto(base)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go=trade]').click()
            await page.locator('[data-tool=positions]').click()
            panel = page.locator("#insight")
            button = panel.get_by_role("button", name="Закрыть по рынку")
            await playwright.expect(button).to_be_visible()
            await page.evaluate("""() => {
              paperCloseAttemptProof=accountProof;
              for(let i=0;i<PAPER_CLOSE_VIEW_LIMIT-1;i++) paperCloseAttempts.add(paperCloseKey('ETHUSDT',i));
              renderTool();
            }""")
            await playwright.expect(button).to_be_enabled()
            await page.evaluate("""() => {
              paperCloseAttempts.add(paperCloseKey('ETHUSDT',PAPER_CLOSE_VIEW_LIMIT-1)); renderTool();
            }""")
            await playwright.expect(button).to_be_disabled()
            await playwright.expect(panel).to_contain_text("Достигнут лимит проверок закрытия")
            assert "Повтор закрытия недоступен" not in await panel.inner_text()
            await page.evaluate("async () => { await loadState(); renderTool(); }")
            await playwright.expect(button).to_be_disabled()
            await playwright.expect(panel).to_contain_text("Достигнут лимит проверок закрытия")
            await page.evaluate("""() => { paperCloseAttempts.add(paperCloseKey('BTCUSDT',11111)); renderTool(); }""")
            await playwright.expect(button).to_be_disabled()
            await playwright.expect(panel).to_contain_text("Повтор закрытия недоступен")
            assert "лимит проверок закрытия" not in await panel.inner_text()
            assert not writes and not errors and not engine.ex.positions()
        finally:
            await browser.close()

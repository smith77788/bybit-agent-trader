"""The Paper close guard distinguishes uncertainty from reaching its local limit."""
import json
import os

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_paper_close_explains_local_limit_without_sending(tmp_path, width):
    app, engine, _ = terminal_app(tmp_path)
    proof = header(42)["X-Init-Data"]
    writes = []
    errors = []
    async with TestServer(app) as server, async_playwright() as pw:
        root = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 600)
            page.set_default_timeout(3000)
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(root):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(req.url)
                    return await r.abort()
                if req.url.endswith("/static/ui-trade/bridge.js") or "/static/ui-trade/bridge.js?" in req.url:
                    return await r.fulfill(content_type="application/javascript", body="")
                if not req.url.endswith("/api/state"):
                    return await r.continue_()
                response = await r.fetch()
                assert response.ok and req.headers["x-init-data"] == proof
                state = await response.json()
                state["positions"] = [{"symbol": symbol, "opened": opened, "side": "Buy", "qty": 1,
                                        "entry": 10, "stop": 9, "unrealized": 1}
                                       for symbol, opened in (("BTCUSDT", 1), ("ETHUSDT", 2), ("SOLUSDT", -1))]
                return await r.fulfill(json=state)

            await page.route("**/*", route)
            await page.goto(root)
            await page.locator('body > nav [data-go=trade]').click()
            await page.locator('[data-tool=positions]').click()
            panel = page.locator('#insight')
            old, fresh, invalid = [panel.locator(f'.position:has(button[data-close={s}])')
                                   for s in ('BTCUSDT', 'ETHUSDT', 'SOLUSDT')]
            await expect(fresh.locator('[data-close]')).to_be_enabled()
            # Fill only synthetic local guard entries; none represent an actual submitted close.
            await page.evaluate("""() => {
              paperCloseAttemptProof=accountProof;
              paperCloseAttempts.add(paperCloseKey('BTCUSDT', 1));
              for (let i=0;i<254;i++) paperCloseAttempts.add(paperCloseKey('XUSDT', i));
              refreshPaperClosePanel();
            }""")
            await expect(old).to_contain_text("Повтор закрытия недоступен")
            await expect(fresh.locator('[data-close]')).to_be_enabled()
            await expect(invalid.locator('[data-close]')).to_be_disabled()
            await page.evaluate("""() => {
              paperCloseAttempts.add(paperCloseKey('YUSDT', 1));
              refreshPaperClosePanel();
            }""")
            await expect(fresh.locator('[data-close]')).to_be_disabled()
            await expect(fresh).to_contain_text("Достигнут лимит проверок закрытия")
            await expect(fresh).not_to_contain_text("Повтор закрытия недоступен")
            await expect(old).to_contain_text("Повтор закрытия недоступен")
            await expect(invalid).to_contain_text("Не удалось подтвердить позицию")
            assert not writes and not errors and not engine.ex.positions()
        finally:
            await browser.close()

"""A known pre-journal history refusal is not a lost Lab acknowledgement."""
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_short_history_refusal_allows_manual_reconfiguration(tmp_path, monkeypatch, width):
    chromium = os.environ.get("CHROME_BIN") or shutil.which("chromium")
    if not chromium:
        pytest.skip("Chromium is unavailable")
    pwapi = pytest.importorskip("playwright.async_api")
    from test_terminal import header, terminal_app

    app, engine, _ = terminal_app(tmp_path)
    candles, last = engine.closed_candles("BTCUSDT", 60)
    assert len(candles) >= 20
    monkeypatch.setattr(engine, "closed_candles", lambda *_a, **_k: (candles[-20:], last))
    token = header()["X-Init-Data"]
    requests, responses, errors = [], [], []

    async with TestServer(app) as server, pwapi.async_playwright() as pw:
        url = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chromium)
        page = await browser.new_page(viewport={"width": width, "height": 840},
                                      is_mobile=width < 600, has_touch=width < 600)
        page.set_default_timeout(4500)
        page.on("pageerror", lambda e: errors.append(str(e)))

        async def route(r):
            request = r.request
            if request.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) + "}}")
            if not request.url.startswith(url):
                return await r.abort()
            if request.url != url + "api/lab":
                assert request.method == "GET"
                return await r.continue_()
            if request.method == "GET":
                return await r.continue_()
            assert request.method == "POST"
            assert (await request.all_headers())["x-init-data"] == token
            requests.append(request.post_data_json)
            if len(requests) == 1:
                response = await r.fetch()
                responses.append((response.status, await response.json()))
                return await r.fulfill(response=response)
            return await r.fulfill(status=400, json={"error": "Иная ошибка проверки"})

        try:
            await page.route("**/*", route)
            await page.goto(url)
            await page.locator('body > nav [data-go="lab"]').click()
            await page.locator("#labResearch > summary").click()
            result, run = page.locator("#result"), page.locator("#experiment")
            await pwapi.expect(result).to_contain_text("Здесь появится результат")
            await run.click()
            await pwapi.expect(result).to_contain_text("Недостаточно закрытых свечей")
            assert responses[0][0] == 400 and responses[0][1]["error"].startswith("Для /lab нужно минимум ")
            await pwapi.expect(run).to_be_enabled()
            assert requests == [{"symbol": "BTCUSDT"}]
            assert not engine.j.recent(("research",))
            assert not engine.ex.positions()

            # A deliberate click is allowed, not an automated resend. A different
            # 400 is still uncertain because it does not prove a pre-write refusal.
            await run.click()
            await pwapi.expect(result).to_contain_text("Результат запуска неизвестен")
            await pwapi.expect(run).to_be_disabled()
            assert requests == [{"symbol": "BTCUSDT"}, {"symbol": "BTCUSDT"}]
            assert not errors and not engine.j.recent(("research",)) and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()

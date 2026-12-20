"""The current chart response must identify the selected pair and interval."""
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width,field,value", [(320,"symbol","SOLUSDT"),(390,"interval","1"),
    (430,"symbol",None),(1280,"interval",None)])
async def test_current_chart_with_bad_context_stays_hidden(tmp_path, width, field, value):
    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    writes, errors = [], []
    reject = False
    async with TestServer(app) as server, async_playwright() as driver:
        url = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(viewport={"width":width,"height":720}, is_mobile=width<950)
            page.on("pageerror", lambda e: errors.append(str(e)))
            await page.add_init_script("""() => {
                const every = window.setInterval.bind(window);
                window.setInterval = (fn, ms, ...args) =>
                    ms === 2000 && fn.name === 'refresh' ? 0 : every(fn, ms, ...args);
            }""")
            async def route(r):
                req=r.request
                path=urlsplit(req.url)
                if path.netloc=="telegram.org":
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:"+json.dumps(proof)+"}}")
                if not req.url.startswith(url):
                    return await r.abort()
                if req.method!="GET":
                    writes.append(path.path)
                    return await r.abort()
                if path.path=="/static/ui-trade/bridge.js":
                    return await r.fulfill(content_type="application/javascript", body="")
                if path.path!="/api/chart":
                    return await r.continue_()
                response=await r.fetch()
                assert response.ok and req.headers["x-init-data"]==proof
                data=await response.json()
                data["position"]={"entry": 777000 if reject else 33,"stop":30,"tp":40}
                if reject:
                    data[field]=value
                return await r.fulfill(json=data)
            await page.route("**/*", route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator("body > nav [data-go=trade]").click()
            await expect(page.locator("#legend")).to_contain_text("EMA")
            assert await page.evaluate("candles.position.entry") == 33
            reject=True
            await page.evaluate("loadChart()")
            assert await page.evaluate("candles?.position?.entry ?? null") is None
            await expect(page.locator("#chartError")).to_have_text("Ответ графика не соответствует паре или интервалу", timeout=800)
            await expect(page.locator("#legend")).to_be_empty()
            assert await page.evaluate("candles===null")
            reject=False
            await page.evaluate("loadChart()")
            await expect(page.locator("#legend")).to_contain_text("EMA")
            assert await page.evaluate("candles.position.entry") == 33
            assert not writes and not errors and not engine.ex.positions()
        finally:
            await browser.close()

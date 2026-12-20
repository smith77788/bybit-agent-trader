"""An empty depth snapshot still has a freshness deadline."""
import asyncio
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320,390,430,1280))
@pytest.mark.parametrize("source", ("rest","ws"))
async def test_book_loses_fresh_status_before_the_next_poll(tmp_path, width, source):
    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    next_read, release = asyncio.Event(), asyncio.Event()
    reads, writes, errors = [], [], []
    async with TestServer(app) as server, async_playwright() as driver:
        url = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page=await browser.new_page(viewport={"width":width,"height":720}, is_mobile=width<950)
            page.on("pageerror", lambda e: errors.append(str(e)))
            if source == "rest":
                await page.add_init_script("window.WebSocket=undefined")
            sockets=asyncio.Queue()
            await page.route_web_socket("**/market-stream", lambda ws: ws.on_message(
                lambda _: sockets.put_nowait(ws)))
            await page.add_init_script("""(() => {
                const every=window.setInterval.bind(window), elapsed=performance.now.bind(performance);
                let offset=0;
                Object.defineProperty(performance,"now",{value:()=>elapsed()+offset});
                window.setInterval=(fn,ms,...args) => {
                    if (ms===2000) { window.fixtureTick=()=>{offset+=9000;fn()}; return 0; }
                    return every(fn,ms,...args);
                }
            })()""")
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
                if path.path!="/api/book":
                    return await r.continue_()
                response=await r.fetch()
                assert response.ok and req.headers["x-init-data"]==proof
                reads.append(path.query)
                if len(reads)==1:
                    return await r.fulfill(json={"ts":100,"server_ts":7500 if source=="rest" else 101,"bids":[],"asks":[]})
                next_read.set()
                await release.wait()
                return await r.fulfill(json={"ts":102,"server_ts":103,"bids":[["100","7211"]],"asks":[["101","1"]]})
            await page.route("**/*",route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator("body > nav [data-go=trade]").click()
            await page.locator("[data-mobile-view=book]" if width<950 else "[data-tool=book]").click()
            panel=page.locator("#insight")
            await expect(panel).to_contain_text("Нет уровней в стакане")
            if source=="ws":
                ws=await asyncio.wait_for(sockets.get(),3)
                ws.send(json.dumps({"type":"book","symbol":"BTCUSDT","ts":120,"server_ts":7520,
                                    "bids":[["100","7210"]],"asks":[["101","1"]]}))
                await expect(panel.get_by_text("7210",exact=True)).to_be_visible()
            await expect(panel).to_contain_text("Стакан устарел · ждём обновления",timeout=1800)
            assert not next_read.is_set(), "expiration must not start another request"
            await page.wait_for_function('typeof window.fixtureTick === "function"',timeout=4000)
            await page.evaluate("fixtureTick()")
            await asyncio.wait_for(next_read.wait(),4)
            await expect(panel).to_contain_text("Стакан устарел · ждём обновления",timeout=800)
            await expect(panel).not_to_contain_text("Нет уровней в стакане")
            release.set()
            await expect(panel.get_by_text("7211",exact=True)).to_be_visible()
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

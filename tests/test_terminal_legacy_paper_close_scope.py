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
@pytest.mark.parametrize("case", ("stale-dialog", "proof-without-state", "late-denial", "same-proof", "lost-response", "bad-json", "bad-receipt", "gateway", "rejected", "position-replaced", "position-missing-identity", "pnl-missing", "pnl-foreign", "pnl-string", "pnl-submitted", "pnl-zero", "pnl-loss", "receipt-after-disappearance", "receipt-after-replacement", "deadline-denial", "deadline-json", "reopen-after-loss", "reopen-while-pending", "replacement-after-loss"))
async def test_legacy_paper_close_owned_by_current_proof(tmp_path, width, case):
    app, engine, _ = terminal_app(tmp_path)
    old, new = [header(uid)["X-Init-Data"] for uid in (42, 43)]
    entered, release = asyncio.Event(), asyncio.Event()
    writes, errors = [], []
    opened = 11111
    position_exists = True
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

            if case.startswith("deadline-"):
                await page.add_init_script("""((kind) => {
                  AbortSignal.timeout = undefined; // Older Telegram WebView.
                  const realFetch = window.fetch.bind(window);
                  window.fetch = async (url, options) => {
                    if (url !== "/api/close") return realFetch(url, options);
                    const {signal, ...request} = options;
                    window.closeTransport = "pending";
                    signal?.addEventListener("abort", () => { window.closeAborted = true; });
                    // The fixture transport deliberately ignores the abort signal.
                    const response = await realFetch(url, request);
                    const readJson = response.json.bind(response);
                    response.json = async () => {
                      const data = await readJson();
                      if (kind === "deadline-json") {
                        window.closeTransport = "body";
                        await new Promise(resolve => { window.releaseCloseBody = resolve; });
                      }
                      window.closeTransport = "late";
                      return data;
                    };
                    return response;
                  };
                })(""" + json.dumps(case) + ")")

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
                    if case == "deadline-denial":
                        entered.set()
                        await release.wait()
                        return await r.fulfill(status=403, json={"error":"Поздний отказ"})
                    if case == "late-denial":
                        entered.set()
                        await release.wait()
                        return await r.fulfill(status=403, json={"error":"Старый доступ отозван"})
                    if case == "reopen-while-pending":
                        entered.set()
                        await release.wait()
                        return await r.fulfill(status=409, json={"error":"Поздний отказ"})
                    if case == "lost-response" or (case in ("reopen-after-loss", "replacement-after-loss")
                                                   and len(writes) == 1):
                        return await r.abort()
                    if case == "bad-json":
                        return await r.fulfill(status=200, content_type="text/html", body="<html></html>")
                    if case == "bad-receipt":
                        return await r.fulfill(json={"ok":"true"})
                    if case == "gateway":
                        return await r.fulfill(status=502, json={"error":"Unavailable"})
                    if case == "rejected":
                        return await r.fulfill(status=409, json={"error":"Операция отклонена"})
                    if case.startswith("receipt-after-"):
                        entered.set()
                        await release.wait()
                    fill = {"symbol":"ETHUSDT" if case == "pnl-foreign" else "BTCUSDT",
                            "pnl":"3.25" if case == "pnl-string" else 0 if case == "pnl-zero" else -1.75 if case == "pnl-loss" else 3.25}
                    return await r.fulfill(json={"ok":True,
                        "status":"submitted" if case == "pnl-submitted" else "filled",
                        **({} if case == "pnl-missing" else {"receipt":fill})})
                if url.path != "/api/state":
                    return await r.continue_()
                response = await r.fetch()
                assert response.ok and req.headers["x-init-data"] in (old, new)
                data = await response.json()
                data["positions"] = [{"symbol":"BTCUSDT", "side":"Buy", "qty":1,
                                       "entry":21, "stop":19, "unrealized":3, "take_profit":24}]
                if not position_exists:
                    data["positions"] = []
                elif case != "position-missing-identity":
                    data["positions"][0]["opened"] = opened
                return await r.fulfill(json=data)

            await page.route("**/*", route)
            await page.goto(base)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go=trade]').click()
            await page.locator('[data-tool=positions]').click()
            position = page.locator('#insight [data-close="BTCUSDT"]')
            await expect(position).to_be_visible()
            if case == "position-missing-identity":
                if await position.is_enabled():
                    await position.click()
                await expect(page.locator("#sheet")).to_be_hidden(timeout=700)
                assert not writes
                return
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
            if case == "position-replaced":
                opened = 22222
                await page.evaluate("async () => { await loadState(); }")
                if await page.locator("#confirm").is_visible():
                    await page.locator("#confirm").click()
                await expect(page.locator("#sheet")).to_be_hidden(timeout=700)
                assert not writes, "a fresh position with the same symbol cannot inherit confirmation"
                return
            if case.startswith("deadline-"):
                await page.clock.install()
            await page.locator("#confirm").click()
            if case in ("reopen-after-loss", "reopen-while-pending", "replacement-after-loss"):
                if case == "reopen-while-pending":
                    await asyncio.wait_for(entered.wait(), 5)
                    await page.locator("#dismiss").click()
                else:
                    await expect(page.locator("#modalError")).to_contain_text("Закрытие не подтверждено")
                    await page.locator("#cancel").click()
                await expect(page.locator("#sheet")).to_be_hidden()
                if case == "replacement-after-loss":
                    opened = 22222
                await page.evaluate("async () => { await loadState(); }")
                await expect(position).to_be_visible()
                if case == "replacement-after-loss":
                    await position.click()
                    await page.locator("#confirm").click()
                    await expect(page.locator("#toast")).to_contain_text("P&L: +3.25 USDT")
                    assert writes == [("/api/close", old, {"symbol":"BTCUSDT", "opened":value})
                                      for value in (11111, 22222)]
                else:
                    # If the old path allows it, reproduce the second actual POST.
                    if await position.is_enabled():
                        await position.click()
                        async with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/api/close")):
                            await page.locator("#confirm").click()
                    await expect(position).to_be_disabled(timeout=700)
                    await expect(page.locator("#insight")).to_contain_text("Проверьте позиции и историю")
                    assert writes == [("/api/close", old, {"symbol":"BTCUSDT", "opened":11111})]
                assert not errors and not engine.ex.positions()
                return
            if case.startswith("deadline-"):
                if case == "deadline-json":
                    await page.wait_for_function("window.closeTransport === 'body'")
                else:
                    await asyncio.wait_for(entered.wait(), 5)
                await expect(page.locator("#confirm")).to_be_disabled()
                await page.clock.fast_forward(20_001)
                await expect(page.locator("#modalError")).to_contain_text("Закрытие не подтверждено", timeout=1100)
                await expect(page.locator("#confirm")).to_be_hidden()
                await expect(page.locator("#cancel")).to_have_text("Закрыть")
                assert await page.evaluate("window.closeAborted === true")
                await page.evaluate("document.querySelector('#confirm').click()")
                if case == "deadline-json":
                    await page.evaluate("window.releaseCloseBody()")
                else:
                    release.set()
                await page.wait_for_function("window.closeTransport === 'late'")
                await expect(page.locator("#gate")).to_be_hidden()
                await expect(page.locator("#sheet")).to_be_visible()
                await expect(page.locator("#modalError")).to_contain_text("Закрытие не подтверждено")
                await expect(page.locator("#toast")).not_to_contain_text("P&L:")
            elif case == "late-denial":
                await asyncio.wait_for(entered.wait(), 5)
                await page.evaluate("async proof => { Telegram.WebApp.initData=proof; await loadState(); }", new)
                async with page.expect_response(lambda r:r.url.endswith("/api/close")) as event:
                    release.set()
                await (await event.value).finished()
                await expect(page.locator("#gate")).to_be_hidden()
                await expect(page.locator("#sheet")).to_be_hidden(timeout=700)
                await expect(page.locator("#toast")).not_to_contain_text("Старый доступ отозван")
            elif case in ("lost-response", "bad-json", "bad-receipt", "gateway", "pnl-missing", "pnl-foreign", "pnl-string", "pnl-submitted"):
                await expect(page.locator("#modalError")).to_contain_text("Закрытие не подтверждено")
                await expect(page.locator("#confirm")).to_be_hidden()
                await expect(page.locator("#cancel")).to_have_text("Закрыть")
                await page.evaluate("document.querySelector('#confirm').click()")
            elif case.startswith("receipt-after-"):
                await asyncio.wait_for(entered.wait(), 5)
                position_exists = case == "receipt-after-replacement"
                opened = 22222
                await page.evaluate("async () => { await loadState(); }")
                async with page.expect_response(lambda r:r.url.endswith("/api/close")) as event:
                    release.set()
                await (await event.value).finished()
                await expect(page.locator("#sheet")).to_be_hidden()
                if position_exists:
                    await expect(page.locator("#toast")).not_to_contain_text("P&L:")
                else:
                    await expect(page.locator("#toast")).to_contain_text("P&L: +3.25 USDT", timeout=1600)
            elif case == "rejected":
                await expect(page.locator("#modalError")).to_contain_text("Операция отклонена")
                await expect(page.locator("#confirm")).to_be_hidden()
                await expect(position).to_be_disabled()
            else:
                await expect(page.locator("#sheet")).to_be_hidden()
                await expect(page.locator("#toast")).to_contain_text(
                    "P&L: 0.00 USDT" if case == "pnl-zero" else "P&L: -1.75 USDT" if case == "pnl-loss" else "P&L: +3.25 USDT")
            assert writes == [("/api/close",old,{"symbol":"BTCUSDT","opened":11111})]
            assert not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

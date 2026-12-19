"""The fallback Paper ticket never sends an old confirmation under a new proof."""
import asyncio
import json
import os
import shutil
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_agent_webapp import make_init_data
from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", (320, 390, 430, 1280))
@pytest.mark.parametrize("change", (
    "held-denial", "confirm-other-pair", "settled-proof", "settled-mode", "held-confirm-denial", "same-proof-confirm",
    "expired-before-tick", "expired-wall-rollback", "expired-preview",
    "confirm-missing-ack", "confirm-bad-price", "confirm-lost-response",
    "edit-during-preview", "edit-before-access-revoked",
    "preview-wrong-pair", "preview-wrong-side", "preview-missing-token",
    "preview-missing-risk", "preview-bad-fee", "preview-bad-bracket", "valid-short-quote",
))
async def test_fallback_paper_ticket_retired_before_action(tmp_path, width, change):
    chromium = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not os.getenv("CHROME_BIN"):
        pytest.importorskip("playwright.async_api")
        if not chromium:
            pytest.skip("Chromium unavailable")
    from playwright.async_api import async_playwright, expect

    old = header()["X-Init-Data"]
    new = make_init_data("test-local", 43, age=5)
    expired = change.startswith("expired-")
    held, release = asyncio.Event(), asyncio.Event()
    requests, errors, preview_payloads = [], [], []
    auth_reads = 0
    app, engine, _ = terminal_app(tmp_path)
    async with TestServer(app) as server, async_playwright() as pw:
        url = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chromium)
        page = await browser.new_page(viewport={"width": width, "height": 780}, is_mobile=width < 950, has_touch=width < 950)
        page.on("pageerror", lambda err: errors.append(str(err)))
        await page.add_init_script("""(() => {
            const every = window.setInterval.bind(window);
            window.setInterval = (fn, ms, ...args) =>
                ms === 2000 && fn.name === "refresh" ? 0 : every(fn, ms, ...args);
        })()""")

        if expired:
            await page.add_init_script("""(() => {
                const every = window.setInterval.bind(window);
                const wall = Date.now.bind(Date), monotonic = performance.now.bind(performance);
                window.previewClockShift = {wall: 0, monotonic: 0};
                Date.now = () => wall() + window.previewClockShift.wall;
                performance.now = () => monotonic() + window.previewClockShift.monotonic;
                window.setInterval = (fn, ms, ...args) =>
                    ms === 500 && fn.name === "remaining" ? 0 : every(fn, ms, ...args);
            })()""")

        async def route(r):
            nonlocal auth_reads
            req = r.request
            path = urlsplit(req.url).path
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(old) + "}}")
            if not req.url.startswith(url):
                return await r.abort()
            if path == "/api/auth":
                auth_reads += 1
            if path == "/static/ui-trade/bridge.js":
                return await r.fulfill(content_type="application/javascript", body="")
            if req.method == "GET":
                return await r.continue_()
            proof = (await req.all_headers())["x-init-data"]
            requests.append((path, proof))
            if path == "/api/demo/confirm" and (
                change in {"held-confirm-denial", "same-proof-confirm"} or change.startswith("confirm-")
            ):
                # Return a fixture receipt, never forward any confirmation to the server.
                if change == "held-confirm-denial":
                    held.set()
                    await release.wait()
                    return await r.fulfill(status=403, json={"error": "Отказ прежнего подтверждения"})
                if change == "confirm-other-pair":
                    held.set()
                    await release.wait()
                if change == "confirm-lost-response":
                    return await r.abort()
                if change == "confirm-missing-ack":
                    return await r.fulfill(json={"price": 60000})
                if change == "confirm-bad-price":
                    return await r.fulfill(json={"ok": True, "price": 0})
                return await r.fulfill(json={"ok": True, "price": 60000})
            if path != "/api/demo/preview":
                return await r.abort()
            if proof == old and change == "held-denial":
                held.set()
                await release.wait()
                return await r.fulfill(status=403, json={"error": "Отказ прежнего сеанса"})
            preview_payloads.append(req.post_data_json)
            if change in {"expired-preview", "edit-during-preview", "edit-before-access-revoked"} and len(requests) == 1:
                held.set()
                await release.wait()
                if change == "edit-before-access-revoked":
                    return await r.fulfill(status=403, json={"error": "Доступ отозван"})
                if change == "edit-during-preview" and width == 390:
                    return await r.fulfill(status=422, json={"error": "Сбой расчёта прежней суммы"})
            payload = {
                "token": "fixture-old-token" if proof == old else "fixture-new-token",
                "symbol": req.post_data_json["symbol"], "side": req.post_data_json["side"],
                "qty": .01, "entry": 60000, "stop": 59000, "target": 62000,
                "fees": .2, "risk": 10, "gap": 11,
            }
            if payload["side"] == "Sell":
                payload.update(stop=61000, target=58000, fees=0)
            if len(requests) == 1:
                if change == "preview-wrong-pair":
                    payload["symbol"] = "ETHUSDT"
                elif change == "preview-wrong-side":
                    payload["side"] = "Sell"
                elif change == "preview-missing-token":
                    payload.pop("token")
                elif change == "preview-missing-risk":
                    payload.pop("risk")
                elif change == "preview-bad-fee":
                    payload["fees"] = -1
                elif change == "preview-bad-bracket":
                    payload["stop"] = 61500
            return await r.fulfill(json=payload)

        async def open_preview():
            side = "Sell" if change == "valid-short-quote" else "Buy"
            await page.locator(f"#trade [data-order={side}]").click()
            await page.locator("#amount").fill("50")
            await page.locator("#preview").click()

        try:
            await page.route("**/*", route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go="trade"]').click()
            await expect(page.locator("#trade [data-order=Buy]")).to_be_enabled()
            await open_preview()
            if change in {"edit-during-preview", "edit-before-access-revoked"}:
                await asyncio.wait_for(held.wait(), 4)
                auth_before = auth_reads
                field, edited = (
                    {430: ("target", "65000"), 1280: ("stop", "55000")}.get(width, ("amount", "75"))
                    if change == "edit-during-preview" else ("amount", "75")
                )
                await page.locator("#" + field).fill(edited)
                async with page.expect_response(lambda r: r.url.endswith("/demo/preview")) as info:
                    release.set()
                await (await info.value).finished()
                if change == "edit-before-access-revoked":
                    await expect(page.locator("#gate")).to_be_visible()
                    await expect(page.locator("#sheet")).to_be_hidden()
                    assert requests == [("/api/demo/preview", old)]
                    assert [body["amount"] for body in preview_payloads] == ["50"]
                    assert not errors and not engine.ex.positions()
                    return
                await expect(page.locator("#preview")).to_be_enabled(timeout=2500)
                await expect(page.locator("#" + field)).to_have_value(edited)
                await expect(page.locator("#execute")).to_have_count(0)
                await expect(page.locator("#modalError")).to_have_text(
                    "Параметры изменились. Рассчитайте риск заново."
                )
                preview = page.locator("#preview")
                if width < 950:
                    await preview.tap()
                else:
                    await preview.click()
                await expect(page.locator("#execute")).to_be_enabled()
                assert requests == [("/api/demo/preview", old), ("/api/demo/preview", old)]
                assert preview_payloads[0][field] != edited
                assert preview_payloads[1] == {**preview_payloads[0], field: edited}
                assert auth_reads == auth_before
                assert not errors and not engine.ex.positions()
                return
            if change == "valid-short-quote":
                await expect(page.locator("#execute")).to_be_enabled()
                await expect(page.locator("#sheetTitle")).to_contain_text("Шорт")
                assert requests == [("/api/demo/preview", old)]
                assert preview_payloads[0]["side"] == "Sell"
                assert not errors and not engine.ex.positions()
                return
            if change.startswith("preview-"):
                await expect(page.locator("#modalError")).to_have_text(
                    "Расчёт не подтверждён. Проверьте параметры и рассчитайте риск заново.",
                    timeout=2200,
                )
                await expect(page.locator("#execute")).to_have_count(0)
                await expect(page.locator("#amount")).to_have_value("50")
                await expect(page.locator("#gate")).to_be_hidden()
                preview = page.locator("#preview")
                if width < 950:
                    await preview.tap()
                else:
                    await preview.click()
                await expect(page.locator("#execute")).to_be_enabled()
                assert requests == [("/api/demo/preview", old), ("/api/demo/preview", old)]
                assert preview_payloads[0] == preview_payloads[1]
                assert not errors and not engine.ex.positions()
                return
            if expired:
                if change == "expired-preview":
                    await asyncio.wait_for(held.wait(), 4)
                else:
                    await expect(page.locator("#execute")).to_be_enabled()
                await page.evaluate("""rollback => {
                    window.previewClockShift.wall = rollback ? -60000 : 31000;
                    window.previewClockShift.monotonic = 31000;
                }""", change == "expired-wall-rollback")
                if change == "expired-preview":
                    release.set()
                else:
                    # Exact old enabled button click, before its suspended tick.
                    await page.locator("#execute").evaluate("(el) => el.click()")
                await expect(page.locator("#expires")).to_have_text("Расчёт истёк. Обновите заявку.", timeout=1300)
                await expect(page.locator("#execute")).to_be_disabled()
                assert requests == [("/api/demo/preview", old)]
                assert not errors and not engine.ex.positions()
                return
            if change == "confirm-other-pair":
                await page.locator("#execute").click()
                await asyncio.wait_for(held.wait(), 4)
                await page.locator("#dismiss").click()
                await expect(page.locator("#sheet")).to_be_hidden()
                # Simulate the existing market-navigation entry point and keep its book open.
                await page.evaluate("() => { choose('ETHUSDT'); switchTool('book'); }")
                assert await page.evaluate("() => [symbol, tool]") == ["ETHUSDT", "book"]
                async with page.expect_response(lambda r: r.url.endswith("/api/state")) as refreshed:
                    release.set()
                await (await refreshed.value).finished()
                await expect(page.locator("#toast")).to_contain_text("Демо-позиция открыта")
                await page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                assert await page.evaluate("() => [symbol, tool]") == ["ETHUSDT", "book"]
                await expect(page.locator("#toast")).to_contain_text("BTCUSDT")
                assert requests == [("/api/demo/preview", old), ("/api/demo/confirm", old)]
                assert not errors and not engine.ex.positions()
                return
            if change.startswith("confirm-"):
                await page.locator("#execute").click()
                await expect(page.locator("#modalError")).to_have_text(
                    "Результат заявки не подтверждён. Проверьте позиции перед новой заявкой.",
                    timeout=2500,
                )
                await expect(page.locator("#execute")).to_be_hidden()
                await expect(page.locator("#toast")).not_to_contain_text("Демо-позиция открыта")
                await page.locator("#execute").evaluate("(el) => el.click()")
                await expect(page.locator("#modalError")).to_contain_text("не подтверждён")
                assert requests == [("/api/demo/preview", old), ("/api/demo/confirm", old)]
                assert not errors and not engine.ex.positions()
                return
            if change in {"held-confirm-denial", "same-proof-confirm"}:
                await expect(page.locator("#execute")).to_be_enabled()
                await page.locator("#execute").click()
                if change == "held-confirm-denial":
                    await asyncio.wait_for(held.wait(), 4)
                    await page.evaluate("proof => { tg.initData = proof; }", new)
                    async with page.expect_response(lambda r: r.url.endswith("/demo/confirm")) as info:
                        release.set()
                    await (await info.value).finished()
                    await expect(page.locator("#sheet")).to_be_hidden(timeout=1400)
                    await expect(page.locator("#gate")).to_be_hidden()
                    await expect(page.locator("#toast")).not_to_contain_text("Отказ прежнего подтверждения")
                    assert requests == [("/api/demo/preview", old), ("/api/demo/confirm", old)]
                else:
                    await expect(page.locator("#toast")).to_contain_text("Демо-позиция открыта")
                    await expect(page.locator("#sheet")).to_be_hidden()
                    assert requests == [("/api/demo/preview", old), ("/api/demo/confirm", old)]
                assert not errors and not engine.ex.positions()
                return
            if change == "held-denial":
                await asyncio.wait_for(held.wait(), 4)
                await page.evaluate("proof => { tg.initData = proof; }", new)
                async with page.expect_response(lambda r: r.url.endswith("/demo/preview")) as info:
                    release.set()
                await (await info.value).finished()
                await expect(page.locator("#sheet")).to_be_hidden(timeout=1000)
                await expect(page.locator("#gate")).to_be_hidden()
            else:
                await expect(page.locator("#execute")).to_be_enabled()
                if change == "settled-proof":
                    await page.evaluate("proof => { tg.initData = proof; }", new)
                else:
                    await page.evaluate("account = {...account, mode:'testnet'}")
                # Invoke the exact already-rendered button rather than rely on
                # a foreground refresh hiding it first.
                await page.locator("#execute").evaluate("(el) => el.click()")
                await expect(page.locator("#sheet")).to_be_hidden(timeout=1000)
                await expect(page.locator("#gate")).to_be_hidden()
                assert requests == [("/api/demo/preview", old)]
                if change == "settled-mode":
                    await page.evaluate("proof => { tg.initData = proof; }", new)
            # A new ticket must use a successful signed account read, not the
            # prior snapshot relabelled by the WebView's changed initData.
            await page.evaluate("loadState()")
            await open_preview()
            await expect(page.locator("#execute")).to_be_enabled()
            assert requests == [("/api/demo/preview", old), ("/api/demo/preview", new)]
            assert not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()

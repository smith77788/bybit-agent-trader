"""Saved reports update when a signed account read observes a new timeframe."""
import asyncio
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width,late,invalid", [(320, None, "unsupported"), (390, 200, None), (430, 403, 15)])
async def test_visible_lab_report_follows_observed_interval(tmp_path, width, late, invalid):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True)
        previous_started, previous_release, previous_delivered = (asyncio.Event() for _ in range(3))
        interval, reads, writes, errors = "15", [], [], []
        await page.add_init_script("""
            const originalInterval = window.setInterval.bind(window), nativeFetch = window.fetch.bind(window);
            window.setInterval = (fn, ms, ...args) => ms === 2000 ? 0 : originalInterval(fn, ms, ...args);
            let savedReads = 0;
            window.fetch = (url, init) => {
                if (url !== "/api/lab" || init?.method !== "GET") return nativeFetch(url, init);
                const {signal, ...rest} = init, index = ++savedReads;
                return nativeFetch(url, rest).then(reply => {
                    if (index === 1) {
                        const decode = reply.json.bind(reply);
                        reply.json = async () => {
                            const value = await decode();
                            window.labPriorPayloadConsumed = true;
                            return value;
                        };
                    }
                    return reply;
                });
            };
        """)
        page.on("pageerror", lambda e: errors.append(str(e)))

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.method)
                return await r.abort()
            if req.url.endswith("/api/state"):
                local = await r.fetch()
                return await r.fulfill(response=local, json={**await local.json(), "interval": interval})
            if req.url.endswith("/api/autopilot"):
                return await r.fulfill(json={"enabled": False, "paper_control": True,
                                              "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6})
            if not req.url.endswith("/api/lab"):
                return await r.continue_()
            headers = await req.all_headers()
            assert headers["x-init-data"] == proof and headers["x-lab-symbol"] == "BTCUSDT"
            request_interval = interval
            reads.append(request_interval)
            saved = reading("BTCUSDT")
            saved["report"].update(interval=request_interval,
                                   summary="fixture\n" + ("OLD_SAVED" if interval == "15" else "FRESH_SAVED") + "\n")
            if len(reads) == 1:
                previous_started.set()
                if late:
                    await previous_release.wait()
                    try:
                        if late == 403:
                            return await r.fulfill(status=403, json={"error": "fixture old denial"})
                        return await r.fulfill(json=saved)
                    finally:
                        previous_delivered.set()
            return await r.fulfill(json=saved)

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').tap()
            await page.locator("#labResearch > summary").tap()
            await asyncio.wait_for(previous_started.wait(), 3)
            target = page.locator("#result")
            await pw_api.expect(page.locator("#labInterval")).to_contain_text("15м")
            if not late:
                await pw_api.expect(target).to_contain_text("OLD_SAVED")
            interval = invalid
            await page.evaluate("loadState()")
            await pw_api.expect(page.locator("#labInterval")).to_contain_text("15м")
            if not late:
                await pw_api.expect(target).to_contain_text("OLD_SAVED")
            assert reads == ["15"], "unusable interval must not retire a known report or dispatch a new read"
            await pw_api.expect(page.locator("#experiment")).to_be_disabled()
            await pw_api.expect(page.locator("#labInterval")).to_contain_text("не подтверждён")
            # Simulate a previously captured UI handler; it must recheck the
            # latest account receipt rather than dispatch a run with null scope.
            await page.evaluate("document.getElementById('experiment').onclick()")
            assert not writes, "invalid interval dispatched a research POST"
            interval = "60"
            await page.evaluate("loadState()")
            await pw_api.expect(page.locator("#labInterval")).to_contain_text("1ч")
            await pw_api.expect(target).to_contain_text("FRESH_SAVED")
            await pw_api.expect(page.locator("#experiment")).to_be_enabled()
            await pw_api.expect(page.locator("#labInterval")).not_to_contain_text("не подтверждён")
            if late:
                previous_release.set()
                await asyncio.wait_for(previous_delivered.wait(), 3)
                await page.wait_for_function("window.labPriorPayloadConsumed === true")
            await pw_api.expect(target).not_to_contain_text("OLD_SAVED")
            await pw_api.expect(page.locator("#gate")).to_be_hidden()
            assert reads == ["15", "60"] and not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            previous_release.set()
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
@pytest.mark.parametrize("width", [320, 390, 430])
async def test_interval_refresh_waits_for_original_research_reservation(tmp_path, uncertain, width):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True)
        dispatched, release = asyncio.Event(), asyncio.Event()
        interval, reads, writes, errors = "15", [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            const schedule = window.setInterval.bind(window);
            window.setInterval = (fn, ms, ...a) => ms === 2000 ? 0 : schedule(fn, ms, ...a);
        """)

        def report(timeframe, marker):
            body = reading("BTCUSDT")
            body["report"].update(interval=timeframe, summary=f"fixture\n{marker}\n")
            return body

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.url.endswith("/api/lab"):
                headers = await req.all_headers()
                assert headers["x-init-data"] == proof
                if req.method == "POST":
                    writes.append(req.post_data_json)
                    dispatched.set()
                    await release.wait()
                    if uncertain:
                        return await r.fulfill(status=503, json={"error": "fixture unknown result"})
                    return await r.fulfill(json=report("15", "ORIGINAL_RECEIPT"))
                assert req.method == "GET" and headers["x-lab-symbol"] == "BTCUSDT"
                reads.append(interval)
                return await r.fulfill(json=report(interval, "CURRENT_SAVED" if interval == "60" else "ORIGINAL_SAVED"))
            assert req.method == "GET"
            if req.url.endswith("/api/state"):
                response = await r.fetch()
                return await r.fulfill(response=response, json={**await response.json(), "interval": interval})
            if req.url.endswith("/api/autopilot"):
                return await r.fulfill(json={"enabled": False, "paper_control": True,
                                              "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6})
            return await r.continue_()

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').tap()
            await page.locator("#labResearch > summary").tap()
            target = page.locator("#result")
            await pw_api.expect(target).to_contain_text("ORIGINAL_SAVED")
            await page.locator("#experiment").tap()
            await asyncio.wait_for(dispatched.wait(), 3)
            interval = "60"
            for _ in range(2):
                await page.evaluate("loadState()")
                await pw_api.expect(page.locator("#labInterval")).to_contain_text("15м")
                await pw_api.expect(page.locator("#experiment")).to_be_disabled()
                assert reads == ["15"] and len(writes) == 1
            release.set()
            if uncertain:
                retry = target.get_by_role("button", name="Прочитать сохранённый отчёт")
                await pw_api.expect(retry).to_be_visible()
                await page.evaluate("loadState()")
                await pw_api.expect(page.locator("#labInterval")).to_contain_text("15м")
                await pw_api.expect(page.locator("#experiment")).to_be_disabled()
                assert reads == ["15"] and len(writes) == 1
                interval = "15"
                await retry.tap()
                await pw_api.expect(target).to_contain_text("ORIGINAL_SAVED")
                # The signed account still reports 60, while the reconciled
                # report/label remains 15. No new run can use the unseen scope.
                await pw_api.expect(page.locator("#experiment")).to_be_disabled()
                await page.evaluate("document.getElementById('experiment').onclick()")
                assert reads == ["15", "15"] and len(writes) == 1
                interval = "60"
            else:
                await pw_api.expect(target).to_contain_text("ORIGINAL_RECEIPT")
                await pw_api.expect(page.locator("#labInterval")).to_contain_text("15м")
                await pw_api.expect(page.locator("#experiment")).to_be_disabled()
                await page.evaluate("document.getElementById('experiment').onclick()")
                assert reads == ["15"] and len(writes) == 1
            await page.evaluate("loadState()")
            await pw_api.expect(target).to_contain_text("CURRENT_SAVED")
            await pw_api.expect(page.locator("#labInterval")).to_contain_text("1ч")
            await pw_api.expect(page.locator("#experiment")).to_be_enabled()
            await page.evaluate("loadState()")
            assert reads == (["15", "15", "60"] if uncertain else ["15", "60"])
            assert writes == [{"symbol": "BTCUSDT"}] and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            release.set()
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "empty,mismatched_receipt,width",
    [(False, False, 390), (True, False, 390), (False, True, 320),
     (False, True, 390), (True, True, 430), (True, True, 1280)],
)
async def test_later_timeframe_cannot_resolve_uncertain_history(tmp_path, empty, mismatched_receipt, width):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 950, has_touch=width < 950)
        async def activate(control):
            if width < 950:
                await control.tap()
            else:
                await control.click()

        dispatched, release = asyncio.Event(), asyncio.Event()
        interval, reads, writes, errors = "15", [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            const schedule = window.setInterval.bind(window);
            window.setInterval = (fn, ms, ...a) => ms === 2000 ? 0 : schedule(fn, ms, ...a);
        """)

        def report(timeframe, marker):
            body = reading("BTCUSDT")
            body["report"].update(interval=timeframe, summary=f"fixture\n{marker}\n")
            return body

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.url.endswith("/api/lab"):
                headers = await req.all_headers()
                assert headers["x-init-data"] == proof
                if req.method == "POST":
                    writes.append(req.post_data_json)
                    dispatched.set()
                    await release.wait()
                    if mismatched_receipt:
                        return await r.fulfill(json=report("60", "WRONG_INTERVAL_RECEIPT"))
                    return await r.fulfill(status=503, json={"error": "fixture unknown result"})
                assert req.method == "GET" and headers["x-lab-symbol"] == "BTCUSDT"
                reads.append(interval)
                if interval == "60" and empty:
                    return await r.fulfill(json={})
                return await r.fulfill(json=report(interval, "CURRENT_SAVED" if interval == "60" else "ORIGINAL_SAVED"))
            assert req.method == "GET"
            if req.url.endswith("/api/state"):
                response = await r.fetch()
                return await r.fulfill(response=response, json={**await response.json(), "interval": interval})
            if req.url.endswith("/api/autopilot"):
                return await r.fulfill(json={"enabled": False, "paper_control": True,
                                              "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6})
            return await r.continue_()

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await activate(page.locator('body > nav [data-go="lab"]'))
            await activate(page.locator("#labResearch > summary"))
            target = page.locator("#result")
            await pw_api.expect(target).to_contain_text("ORIGINAL_SAVED")
            await activate(page.locator("#experiment"))
            await asyncio.wait_for(dispatched.wait(), 3)
            interval = "60"
            for _ in range(2):
                await page.evaluate("loadState()")
                await pw_api.expect(page.locator("#labInterval")).to_contain_text("15м")
                await pw_api.expect(page.locator("#experiment")).to_be_disabled()
                assert reads == ["15"] and len(writes) == 1
            release.set()
            if mismatched_receipt:
                await pw_api.expect(target).to_contain_text("Ответ относится к другому таймфрейму", timeout=2000)
                await pw_api.expect(target).not_to_contain_text("WRONG_INTERVAL_RECEIPT")
            retry = target.get_by_role("button", name="Прочитать сохранённый отчёт")
            await pw_api.expect(retry).to_be_visible()
            await activate(retry)
            await page.wait_for_function("labRead === null")
            assert reads == ["15", "60"]
            assert await page.locator("#experiment").is_disabled()
            assert writes == [{"symbol": "BTCUSDT"}] and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_saved_read_does_not_present_new_server_interval_as_selected(tmp_path, width):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844},
                                      is_mobile=width < 600, has_touch=width < 600)
        page.set_default_timeout(4500)
        reads, writes, errors = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            const schedule = window.setInterval.bind(window);
            window.setInterval = (fn, ms, ...a) => ms === 2000 ? 0 : schedule(fn, ms, ...a);
        """)

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.method)
                return await r.abort()
            if req.url.endswith("/api/state"):
                response = await r.fetch()
                return await r.fulfill(response=response, json={**await response.json(), "interval": "15"})
            if req.url.endswith("/api/autopilot"):
                return await r.fulfill(json={"enabled": False, "paper_control": True,
                                              "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6})
            if not req.url.endswith("/api/lab"):
                return await r.continue_()
            headers = await req.all_headers()
            assert headers["x-init-data"] == proof and headers["x-lab-symbol"] == "BTCUSDT"
            interval = "60" if not reads else "15"
            reads.append(interval)
            data = reading("BTCUSDT")
            marker = "WRONG_SAVED_PERIOD" if interval == "60" else "MATCHING_SAVED_PERIOD"
            data["report"].update(interval=interval, summary=f"fixture\n{marker}\n")
            return await r.fulfill(json=data)

        try:
            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            await page.locator("#labResearch > summary").click()
            target = page.locator("#result")
            await pw_api.expect(page.locator("#labInterval")).to_contain_text("15м")
            await pw_api.expect(target.get_by_role("button", name="Повторить чтение")).to_be_visible()
            await pw_api.expect(target).not_to_contain_text("WRONG_SAVED_PERIOD")
            await pw_api.expect(page.locator("#labHistory")).to_be_hidden()
            await target.get_by_role("button", name="Повторить чтение").click()
            await pw_api.expect(target).to_contain_text("MATCHING_SAVED_PERIOD")
            assert reads == ["60", "15"] and not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()

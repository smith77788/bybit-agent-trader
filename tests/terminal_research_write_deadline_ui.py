"""A missing research reply must recover via a signed read, not a replay."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestServer
from playwright.async_api import Error, async_playwright, expect

from terminal_research_pair_ui import reading
from test_terminal import header, terminal_app
from tradebot import autopilot, mission_api, services_api


async def main():
    with TemporaryDirectory() as root:
        app, engine, agent = terminal_app(Path(root))
        autopilot.register_routes(app, autopilot.Autopilot(engine, agent), AsyncMock())
        mission_api.register_routes(app, agent, AsyncMock())
        services_api.register_routes(app, engine.s, engine, agent, AsyncMock())
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ.get("CHROME_BIN") or shutil.which("chromium"))
            token = header()["X-Init-Data"]
            for width, reply_kind in ((320, "timeout"), (390, "disconnect"), (430, "gateway"),
                                      (1280, "malformed"), (320, "other-conflict")):
                page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
                page.set_default_timeout(3500)
                release = asyncio.Event()
                busy = True
                saved, methods, errors = {}, [], []
                page.on("pageerror", lambda error: errors.append(str(error)))
                await page.add_init_script("""
                    Object.defineProperty(AbortSignal, "timeout", {value: undefined});
                    const original = window.setTimeout;
                    window.setTimeout = (fn, ms, ...args) =>
                      original(fn, ms === 180000 ? 450 : ms, ...args);
                """)

                async def route(r):
                    nonlocal busy
                    request = r.request
                    if request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) + "}}")
                    if not request.url.startswith(url):
                        return await r.abort()
                    if request.url.endswith("/api/lab"):
                        assert (await request.all_headers())["x-init-data"] == token
                        methods.append(request.method)
                        if request.method == "GET":
                            if len(methods) == 4:
                                return await r.fulfill(json={"ok": True})
                            return await r.fulfill(json=saved)
                        assert request.method == "POST" and request.post_data_json == {"symbol": "BTCUSDT"}
                        if busy:
                            busy = False
                            # Exercise the real handler. Holding the history lock must
                            # reject this request before any research is dispatched.
                            async with engine.history_lock:
                                response = await r.fetch()
                            assert response.status == 409
                            assert (await response.json())["error"] == "Уже идёт расчёт на истории"
                            return await r.fulfill(response=response)
                        saved.update(reading("BTCUSDT"))
                        if reply_kind == "disconnect":
                            return await r.abort("connectionreset")
                        if reply_kind == "gateway":
                            return await r.fulfill(status=502, body="Bad Gateway")
                        if reply_kind == "other-conflict":
                            return await r.fulfill(status=409, json={"error": "Неизвестный конфликт"})
                        if reply_kind == "malformed":
                            incomplete = reading("BTCUSDT")
                            del incomplete["report"]["baseline"]["trades"]
                            return await r.fulfill(json=incomplete)
                        await release.wait()
                        try:
                            return await r.fulfill(json=saved)
                        except Error:
                            return
                    if request.method != "GET":
                        methods.append("unexpected write")
                        return await r.abort()
                    return await r.continue_()

                try:
                    await page.route("**/*", route)
                    await page.goto(url)
                    await page.locator('body > nav [data-go="lab"]').click()
                    await page.locator("#labResearch > summary").click()
                    result, run = page.locator("#result"), page.locator("#experiment")
                    await expect(result).to_contain_text("Здесь появится результат")
                    await run.click()
                    await expect(result).to_contain_text("Эта проверка не началась")
                    await expect(run).to_be_enabled()
                    assert methods == ["GET", "POST"]
                    # A separate, explicit tap can attempt a new simulation.
                    await run.click()
                    await expect(result).to_contain_text("Результат запуска неизвестен", timeout=1800)
                    await expect(run).to_be_disabled()
                    assert methods == ["GET", "POST", "POST"]
                    await result.get_by_role("button", name="Прочитать сохранённый отчёт").click()
                    await expect(run).to_be_disabled()
                    await result.get_by_role("button", name="Повторить чтение").click()
                    await expect(result.get_by_role("heading")).to_contain_text("BTCUSDT")
                    await expect(result).to_contain_text("не подтверждает завершение предыдущего запуска")
                    await expect(run).to_be_enabled()
                    release.set()
                    assert methods == ["GET", "POST", "POST", "GET", "GET"] and not errors
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                finally:
                    release.set()
                    await page.close()
            assert not engine.ex.positions()
            await browser.close()
    print("OK — busy, timeout, disconnect, other conflict and malformed research replies recover at 320/390/430/1280; zero replays or trades")

async def check_uncertain_pair(width):
    with TemporaryDirectory() as root:
        app, engine, agent = terminal_app(Path(root))
        autopilot.register_routes(app, autopilot.Autopilot(engine, agent), AsyncMock())
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"])
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True)
            token = header()["X-Init-Data"]
            calls, errors = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) + "}}")
                if not req.url.startswith(url):
                    return await r.abort()
                if not req.url.endswith("/api/lab"):
                    assert req.method == "GET"
                    return await r.continue_()
                headers = await req.all_headers()
                assert headers["x-init-data"] == token
                if req.method == "POST":
                    calls.append(("POST", req.post_data_json["symbol"]))
                    return await r.fulfill(status=502, body="fixture gateway")
                pair = headers["x-lab-symbol"]
                calls.append(("GET", pair))
                report = reading(pair) if pair == "BTCUSDT" and calls.count(("GET", pair)) > 1 else {}
                return await r.fulfill(json=report)

            try:
                await page.route("**/*", route)
                await page.goto(url)
                await page.locator('body > nav [data-go="lab"]').click()
                await page.locator("#labResearch > summary").click()
                result, run = page.locator("#result"), page.locator("#experiment")
                await expect(result).to_contain_text("Здесь появится результат")
                await run.click()
                await expect(result).to_contain_text("Результат запуска неизвестен")
                await expect(run).to_be_disabled()
                await page.locator("#labSymbol").click()
                await page.locator('#uiMarkets [data-uh-sym="ETHUSDT"]').click()
                await expect(result).to_contain_text("Здесь появится результат")
                # Reading ETH must not satisfy the pending BTC receipt check.
                await expect(run).to_be_disabled(timeout=1200)
                assert calls == [("GET", "BTCUSDT"), ("POST", "BTCUSDT"), ("GET", "ETHUSDT")]
                await result.get_by_role("button", name="Прочитать отчёт BTCUSDT").click()
                await expect(result.get_by_role("heading")).to_contain_text("BTCUSDT")
                await expect(result).to_contain_text("не подтверждает завершение")
                await expect(run).to_be_enabled()
                assert calls == [("GET", "BTCUSDT"), ("POST", "BTCUSDT"), ("GET", "ETHUSDT"), ("GET", "BTCUSDT")]
                assert not errors and not engine.ex.positions()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            finally:
                await browser.close()
    print(f"OK {width} — changing pairs does not acknowledge a lost research reply")


async def run_all():
    if os.getenv("LAB_PAIR_RECEIPT_ONLY") != "1":
        await main()
    for width in (320, 390):
        await check_uncertain_pair(width)


if __name__ == "__main__":
    asyncio.run(run_all())

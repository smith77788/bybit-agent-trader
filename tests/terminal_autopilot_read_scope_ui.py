"""Signed offline browser checks for a held Lab status read on proof rotation."""
import asyncio
import json
import os
import time
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import Error, async_playwright, expect

from test_terminal import header, terminal_app
from tradebot.paper_cycles import Session


def valid_paper_spec(session_id, max_cycles, deadline):
    # The real ledger returns asdict(Session), including the risk and time terms.
    return asdict(Session(id=session_id, deadline=deadline, goal_profit=5.0,
                          loss_limit=10.0, max_cycles=max_cycles))


async def check(width, outcome):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"], args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 950)
            page.set_default_timeout(5000)
            old, new, release_old, release_new, old_done = (asyncio.Event() for _ in range(5))
            requests, writes, errors = [], [], []
            armed = False
            p1, p2 = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def route(r):
                if not r.request.url.startswith(url):
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(p1) + "}}")
                    return await r.abort()
                if r.request.method != "GET":
                    writes.append(r.request.method)
                    return await r.abort()
                if not r.request.url.endswith("/api/autopilot"):
                    return await r.continue_()
                proof = r.request.headers["x-init-data"]
                assert proof in {p1, p2}
                requests.append(proof)
                payload = {"enabled": proof == p1, "paper_control": True, "scan_top": 8,
                           "orders_today": int(proof == p2), "max_orders_per_day": 6,
                           "last_tick": {"outcome": "disabled", "started_at": 10, "finished_at": 11,
                                         "checked": 0, "candidates": 0}}
                if armed and proof == p1 and not old.is_set():
                    old.set()
                    await release_old.wait()
                    try:
                        if outcome == "403":
                            return await r.fulfill(status=403, json={"error": "fixture old denial"})
                        if outcome == "disconnect":
                            return await r.abort()
                        return await r.fulfill(json=payload)
                    except Error:
                        # The old request may have already been aborted by the browser.
                        return None
                    finally:
                        old_done.set()
                if proof == p2:
                    new.set()
                    await release_new.wait()
                return await r.fulfill(json=payload)

            await page.add_init_script("""
                const original = window.setInterval.bind(window);
                window.setInterval = (f, ms, ...args) =>
                  ms === 2000 && f.name === "refresh" ? 0 : original(f, ms, ...args);
            """)
            await page.route("**/*", route)
            try:
                await page.goto(url)
                await page.click("body > nav [data-go=lab]")
                await page.get_by_text("Разрешён настройками").wait_for()
                await page.get_by_text("Проход пропущен: рынок не проверялся", exact=False).wait_for()
                assert await page.get_by_text("Настройка выключена, рынок не проверялся", exact=False).count() == 0
                await page.wait_for_function("() => autopilotRequest === null")
                initial = len(requests)
                assert initial >= 1 and all(proof == p1 for proof in requests)
                armed = True
                await page.evaluate("() => { void loadAutopilotStatus(); }")
                await asyncio.wait_for(old.wait(), 3)
                if outcome == "same":
                    await page.evaluate("() => { void loadAutopilotStatus(); }")
                    assert requests[initial:] == [p1]
                    assert await page.locator("#autopilotRules").is_visible()
                    assert "Остановить" in await page.locator("#autopilotToggle").text_content()
                    release_old.set()
                    await asyncio.wait_for(old_done.wait(), 3)
                else:
                    await page.evaluate("proof => { window.Telegram.WebApp.initData = proof; void loadAutopilotStatus(); }", p2)
                    await asyncio.wait_for(new.wait(), 3)
                    assert await page.locator("#autopilotRules").is_hidden()
                    assert await page.locator("#autopilotToggle").is_hidden()
                    assert await page.get_by_text("Разрешён настройками").count() == 0
                    release_old.set()
                    await asyncio.wait_for(old_done.wait(), 3)
                    assert await page.locator("#autopilotRefresh").is_disabled()
                    release_new.set()
                    await page.get_by_text("Выключен настройками").wait_for()
                    await page.get_by_text("Проход пропущен: рынок не проверялся", exact=False).wait_for()
                    await page.get_by_text("1 / 6", exact=True).wait_for()
                    assert requests[initial:] == [p1, p2]
                    assert await page.locator("#gate").is_hidden()
                assert not writes and not errors and not engine.ex.positions()
                print(f"OK {width}px {outcome}, no write")
            except Exception:
                print(f"Failed width={width} outcome={outcome}; reads={len(requests)}; "
                      f"status={await page.locator('#autopilotData').text_content()!r}; "
                      f"gate={await page.locator('#gate').text_content()!r}; errors={errors!r}")
                raise
            finally:
                release_old.set()
                release_new.set()
                await browser.close()



async def check_cycle_rows(width):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"], args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 950)
            page.set_default_timeout(5000)
            proof = header()["X-Init-Data"]
            entry, session_id = 100, "fixture-session-a"
            unavailable = False
            writes, errors = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))

            deadline = time.time() + 3600

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(url):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(req.method)
                    return await r.abort()
                if not req.url.endswith("/api/autopilot"):
                    return await r.continue_()
                assert req.headers["x-init-data"] == proof
                if unavailable:
                    return await r.fulfill(status=503, content_type="text/plain", body="offline")
                return await r.fulfill(json={
                    "enabled": True, "paper_control": True, "scan_top": 8,
                    "orders_today": 1, "max_orders_per_day": 6,
                    "cycle_control": True, "cycle_session": {
                        "status": "position_open", "spec": valid_paper_spec(session_id, 3, deadline),
                        "cycles": [{"cycle": 1, "state": "open", "symbol": "BTCUSDT", "entry": entry}],
                    },
                })

            await page.route("**/*", route)
            await page.goto(url)
            await page.click("body > nav [data-go=lab]")
            row = page.get_by_role("region", name="Демо-циклы").locator("details")
            summary = row.locator("summary")
            await summary.click()
            await expect(row.get_by_text("Вход 100", exact=False)).to_be_visible()
            await summary.focus()
            entry = 101
            await page.evaluate("loadAutopilotStatus()")
            await expect(row.get_by_text("Вход 101", exact=False)).to_be_visible(timeout=1800)
            await expect(summary).to_be_focused()
            unavailable = True
            await page.evaluate("loadAutopilotStatus()")
            await expect(page.get_by_text("Статус недоступен", exact=False)).to_be_visible()
            await expect(row).to_have_count(0)
            assert await page.evaluate("autopilotControlIntent()") != "start"
            refresh = page.locator("body > nav [data-go=lab]")
            await refresh.focus()
            unavailable = False
            entry = 102
            await page.evaluate("loadAutopilotStatus(true)")
            await expect(row.get_by_text("Вход 102", exact=False)).to_be_visible(timeout=1800)
            await expect(refresh).to_be_focused()

            session_id = "fixture-session-b"
            entry = 103
            await page.evaluate("loadAutopilotStatus()")
            await expect(row.get_by_text("Вход 103", exact=False)).to_be_hidden()
            assert await row.get_attribute("open") is None
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not writes and not errors and not engine.ex.positions()
            print(f"OK {width}px cycle poll preserves expansion and focus only in the same session")
            await browser.close()

async def check_cycle_totals(width):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            base = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"], args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 950)
            page.set_default_timeout(3500)
            proof = header()["X-Init-Data"]
            rows, writes, errors = [], [], []
            cycle_status, enabled = "ready", False
            cycle_spec = valid_paper_spec("paper-fixture", 5, time.time() + 3600)
            page.on("pageerror", lambda error: errors.append(str(error)))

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
                if not req.url.endswith("/api/autopilot"):
                    return await r.continue_()
                assert req.headers["x-init-data"] == proof
                return await r.fulfill(json={"enabled": enabled, "paper_control": True, "scan_top": 8,
                    "orders_today": 0, "max_orders_per_day": 6, "cycle_control": True,
                    "cycle_session": {"status": cycle_status, "spec": cycle_spec,
                                      "cycles": rows}})

            await page.route("**/*", route)
            try:
                await page.goto(base)
                await page.locator('body > nav [data-go="lab"]').click()
                region = page.get_by_role("region", name="Демо-циклы")
                await expect(region.get_by_text("P&L: ещё нет закрытых циклов", exact=False)).to_be_visible()
                rows[:] = [{"cycle": 1, "state": "closed", "symbol": "BTCUSDT", "entry": 100, "exit": 101},
                           {"cycle": 2, "state": "closed", "symbol": "SOLUSDT", "entry": 20, "exit": 21, "pnl": 1.25}]
                await page.evaluate("loadAutopilotStatus()")
                await expect(region.get_by_text("Закрыто: 2 / 5", exact=False)).to_be_visible()
                await expect(region.get_by_text("P&L неполный: +1.25 USDT по 1 из 2", exact=False)).to_be_visible()
                await expect(region.locator("summary").get_by_text("Итог не записан", exact=False)).to_be_visible()
                rows[1]["pnl"] = None
                await page.evaluate("loadAutopilotStatus()")
                await expect(region.get_by_text("P&L: не подтверждён", exact=False)).to_be_visible()
                rows[0]["pnl"], rows[1]["pnl"] = -1.25, 1.25
                rows.append({"cycle": 3, "state": "open", "symbol": "ETHUSDT", "entry": 50})
                toggle = page.locator("#autopilotToggle")
                await page.evaluate("loadAutopilotStatus()")
                await expect(toggle).to_be_disabled(timeout=850)
                await expect(region.get_by_text("История циклов не подтверждена.", exact=True)).to_be_visible()
                await expect(region.locator("summary")).to_have_count(0)
                # The same ledger with an honest open-state label preserves the
                # realized total and does not count its open last row.
                cycle_status = "position_open"
                await page.evaluate("loadAutopilotStatus()")
                await expect(region.get_by_text("Закрыто: 2 / 5 · P&L: 0.00 USDT", exact=True)).to_be_visible()
                valid = [dict(row) for row in rows]
                for invalid in (
                    [valid[0], {**valid[0], "pnl": 9.0}, valid[1]],
                    [valid[0], {**valid[1], "cycle": 7}],
                    [valid[0], {**valid[1], "state": "pending"}],
                    [valid[0], valid[2], {**valid[2], "cycle": 4}],
                ):
                    rows[:] = invalid
                    await page.evaluate("loadAutopilotStatus()")
                    await expect(region.get_by_text("История циклов не подтверждена.", exact=True)).to_be_visible()
                    await expect(region.get_by_text("Закрыто:", exact=False)).to_have_count(0)
                    await expect(region.locator("summary")).to_have_count(0)
                rows[:] = valid
                await page.evaluate("loadAutopilotStatus()")
                await expect(region.get_by_text("Закрыто: 2 / 5 · P&L: 0.00 USDT", exact=True)).to_be_visible()
                # A malformed snapshot cannot enable Start or suggest a new
                # session, but explicit Stop is still available when enabled.
                cycle_status = "goal_reached"
                await page.evaluate("loadAutopilotStatus()")
                await expect(region.get_by_text("История циклов не подтверждена.", exact=True)).to_be_visible()
                await expect(page.get_by_text("Новая демо-сессия", exact=True)).to_have_count(0)
                await expect(toggle).to_be_disabled()
                enabled = True
                await page.evaluate("loadAutopilotStatus()")
                await expect(toggle).to_have_text("Остановить демо-автотрейд")
                await expect(toggle).to_be_enabled()
                enabled, cycle_status = False, "ready"
                rows.pop()
                await page.evaluate("loadAutopilotStatus()")
                await expect(toggle).to_have_text("Запустить демо-автотрейд")
                await expect(toggle).to_be_enabled()

                # A fixed config mismatch returns the previously stored spec
                # and rows. They remain inspectable, but are not the current session.
                cycle_status = "session_mismatch"
                await page.evaluate("loadAutopilotStatus()")
                await expect(region.get_by_text("Журнал предыдущей сессии", exact=True)).to_be_visible()
                await expect(region.get_by_text("Закрыто: 2 / 5 · P&L: 0.00 USDT", exact=True)).to_be_visible()
                await expect(toggle).to_be_disabled()

                # A bare ready envelope is not a receipt from the signed API.
                cycle_status, cycle_spec = "ready", None
                await page.evaluate("loadAutopilotStatus()")
                await expect(region.get_by_text("История циклов не подтверждена.", exact=True)).to_be_visible()
                await expect(page.get_by_text("Готов к следующему циклу", exact=False)).to_have_count(0)
                await expect(region.get_by_text("P&L:", exact=False)).to_have_count(0)
                await expect(toggle).to_be_disabled()

                # Empty not_configured is still an ordinary first-use state.
                cycle_status = "not_configured"
                rows.clear()
                await page.evaluate("loadAutopilotStatus()")
                await expect(page.get_by_text("Демо-циклы: Сессия ещё не создана", exact=True)).to_be_visible()
                await expect(page.get_by_text("Новая демо-сессия", exact=True)).to_be_visible()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert not writes and not errors and not engine.ex.positions()
                print(f"OK {width}px Paper cycle states, P&L and disabled Start / available Stop")
            finally:
                await browser.close()


async def check_account_scope(width, tail):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"], args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": width, "height": 790}, is_mobile=True)
            page.set_default_timeout(4500)
            a, b = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
            armed = False
            old_seen, new_seen, release_old, release_new, old_done = (asyncio.Event() for _ in range(5))
            writes, errors = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))
            await page.add_init_script("""() => {
                const old = window.setInterval.bind(window);
                window.setInterval = (f, ms, ...args) => ms === 2000 && f.name === "refresh" ? 0 : old(f, ms, ...args);
            }""")

            async def route(r):
                q = r.request
                if q.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(a) + "}}")
                if not q.url.startswith(url):
                    return await r.abort()
                if q.method != "GET":
                    writes.append(q.method)
                    return await r.abort()
                if q.url.endswith("/api/autopilot"):
                    return await r.fulfill(json={"paper_control": True, "enabled": False, "scan_top": 8,
                                                 "orders_today": 0, "max_orders_per_day": 6})
                if not armed or not q.url.endswith("/api/state"):
                    return await r.continue_()
                proof = q.headers["x-init-data"]
                if proof == a:
                    old_seen.set()
                    await release_old.wait()
                    try:
                        if tail == "denied":
                            return await r.fulfill(status=403, json={"error":"stale denial"})
                        return await r.fulfill(json={"mode":"testnet","symbols":["BTCUSDT"]})
                    except Error:
                        return None
                    finally:
                        old_done.set()
                assert proof == b
                new_seen.set()
                await release_new.wait()
                return await r.fulfill(json={"mode":"paper","symbols":["BTCUSDT"]})

            try:
                await page.route("**/*", route)
                await page.goto(url)
                await page.locator('body > nav [data-go="lab"]').click()
                button = page.locator("#autopilotToggle")
                await expect(button).to_be_enabled()
                armed = True
                await page.evaluate("() => { void loadState(); }")
                await asyncio.wait_for(old_seen.wait(), 3)
                await page.evaluate("proof => { Telegram.WebApp.initData = proof; void loadAutopilotStatus(); }", b)
                await expect(button).to_be_disabled(timeout=1200)
                await asyncio.wait_for(new_seen.wait(), 3)
                release_old.set()
                await asyncio.wait_for(old_done.wait(), 3)
                await expect(page.locator("#gate")).to_be_hidden()
                await expect(button).to_be_disabled()
                release_new.set()
                await expect(button).to_be_enabled()
                await expect(page.locator("#gate")).to_be_hidden()
                assert not writes and not errors and not engine.ex.positions()
                print(f"OK {width}px old account {tail}, new proof needs fresh account")
            finally:
                release_old.set()
                release_new.set()
                await browser.close()


async def check_boot_account_proof():
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"], args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 390, "height": 790}, is_mobile=True)
            a, b = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
            held, release = asyncio.Event(), asyncio.Event()
            proofs, writes, errors = [], [], []
            page.on("pageerror", lambda e: errors.append(str(e)))

            async def route(r):
                q = r.request
                if q.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(a) + "}}")
                if not q.url.startswith(url):
                    return await r.abort()
                if q.method != "GET":
                    writes.append(q.method)
                    return await r.abort()
                if q.url.endswith("/api/state"):
                    proof = q.headers["x-init-data"]
                    proofs.append(proof)
                    if proof == a:
                        held.set()
                        await release.wait()
                        return await r.fulfill(status=403, json={"error":"obsolete startup denial"})
                    assert proof == b
                return await r.continue_()

            try:
                await page.add_init_script("""() => {
                    const old = window.setInterval.bind(window);
                    window.setInterval = (f, ms, ...args) => ms === 2000 && f.name === "refresh" ? 0 : old(f, ms, ...args);
                }""")
                await page.route("**/*", route)
                await page.goto(url)
                await asyncio.wait_for(held.wait(), 3)
                await page.evaluate("proof => { Telegram.WebApp.initData = proof; }", b)
                release.set()
                await expect(page.locator("body > nav")).to_be_visible()
                await expect(page.locator("#gate")).to_be_hidden()
                assert proofs in ([a, b], [a, b, b]), [proof == b for proof in proofs]
                assert not writes and not errors and not engine.ex.positions(), (writes, errors)
                print("OK 390px obsolete startup denial does not lock a new signed shell")
            finally:
                release.set()
                await browser.close()


if __name__ == "__main__":
    for case in ((320, "403"), (390, "success"), (430, "disconnect"), (1280, "same")):
        asyncio.run(check(*case))
    for width in (320, 390, 430, 1280):
        asyncio.run(check_cycle_rows(width))
        asyncio.run(check_cycle_totals(width))
    for width, tail in ((320, "denied"), (390, "stale-mode")):
        asyncio.run(check_account_scope(width, tail))
    asyncio.run(check_boot_account_proof())

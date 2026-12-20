"""A Paper cycle draft cannot carry over to a different observed session."""
import asyncio
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app
from tradebot.paper_cycles import Session, terms


async def check(width):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            base = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=os.environ.get("CHROME_BIN"))
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 600)
            page.set_default_timeout(5000)
            posted, errors = [], []
            # The signed API returns the full spec and ledger for configured sessions.
            def ended(status, session_id):
                spec = Session(session_id, 1_000_000_000 if status == "expired" else 4_000_000_000, 10, 2, 5)
                rows = [{"cycle": 1, "state": "closed", "symbol": "BTCUSDT",
                         "entry": 100, "exit": 110, "pnl": 10}] if status == "goal_reached" else []
                ledger = {"spec": asdict(spec), "cycles": rows}
                observed = terms(ledger, spec, now=2_000_000_000)
                assert observed == status
                return {"status": observed, **ledger}

            state = ended("expired", "synthetic-A")
            orders = 0
            page.on("pageerror", lambda err: errors.append(str(err)))

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.url.endswith("/api/autopilot"):
                    assert (await req.all_headers())["x-init-data"] == proof
                    if req.method == "POST":
                        posted.append(req.post_data_json)
                        return await r.fulfill(status=409, json={"error": "synthetic: no mutation"})
                    return await r.fulfill(json={
                        "enabled": False, "paper_control": True, "cycle_control": True,
                        "cycle_setup": "available", "cycle_session": state,
                        "scan_top": 8, "orders_today": orders, "max_orders_per_day": 15,
                    })
                assert req.method == "GET"
                return await r.continue_()

            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            form = page.locator("[data-autopilot-cycle-form]")
            details = page.locator("[data-autopilot-cycle-details]")
            btn = form.get_by_role("button", name="Сохранить демо-сессию")
            goal = form.locator('[name="goal_profit"]')
            limit = form.locator('[name="loss_limit"]')
            summary = page.get_by_text("Новая демо-сессия", exact=True)
            await summary.click()

            async def draft():
                await goal.fill("10")
                await limit.fill("2")
                await limit.focus()
                await page.evaluate("window.oldDraft=document.querySelector('[data-autopilot-cycle-form]')")

            await draft()
            orders += 1
            await page.evaluate("loadAutopilotStatus()")
            await expect(goal).to_have_value("10")
            assert await page.evaluate("oldDraft.isConnected && document.activeElement.name === 'loss_limit'")

            for incoming in (
                ended("expired", "synthetic-B"),
                ended("goal_reached", "synthetic-B"),
                {"status": "not_configured"},
            ):
                state = incoming
                await page.evaluate("loadAutopilotStatus()")
                assert not await page.evaluate("oldDraft.isConnected"), "previous cycle draft remains actionable"
                await expect(details).not_to_have_attribute("open", "")
                await page.evaluate("oldDraft.dispatchEvent(new Event('submit', {cancelable:true}))")
                assert posted == []
                await summary.click()
                await expect(goal).to_have_value("")
                await expect(limit).to_have_value("")
                await draft()

            orders += 1
            await page.evaluate("loadAutopilotStatus()")
            await expect(goal).to_have_value("10")
            assert await page.evaluate("oldDraft.isConnected && document.activeElement.name === 'loss_limit'")

            await btn.click()
            await expect(page.locator("#toast")).to_contain_text("synthetic")
            assert len(posted) == 1 and set(posted[0]) == {"create_cycle"}
            assert posted[0]["create_cycle"]["goal_profit"] == 10 and not errors
            assert not engine.ex.positions()
            await browser.close()
    print(f"{width}px: same-session drafts retained; superseded session never sends an old draft")


@pytest.mark.parametrize("width", [320, 390])
def test_cycle_draft_respects_observed_session(width):
    if not os.environ.get("CHROME_BIN"):
        pytest.skip("provide the configured Chromium executable")
    asyncio.run(check(width))


async def main():
    for width in ((int(sys.argv[1]),) if len(sys.argv) > 1 else (320, 390, 430, 1280)):
        await check(width)


if __name__ == "__main__":
    asyncio.run(main())


@pytest.mark.parametrize("width,mode", [
    (320, "temporary"), (390, "manual"), (430, "changed"), (1280, "changed_terms"), (390, "changed_proof"),
    (320, "automatic_changed_terms"), (390, "collapsed"), (430, "collapsed_poll"),
])
def test_open_cycle_draft_recovers_only_after_matching_status(width, mode):
    chrome = os.environ.get("CHROME_BIN")
    if not chrome:
        pytest.skip("provide the configured Chromium executable")

    async def scenario():
        with TemporaryDirectory() as root:
            app, engine, _ = terminal_app(Path(root))
            async with TestServer(app) as server, async_playwright() as pw:
                base = str(server.make_url("/"))
                proof = header()["X-Init-Data"]
                browser = await pw.chromium.launch(executable_path=chrome)
                page = await browser.new_page(viewport={"width": width, "height": 820},
                                              is_mobile=width < 600, has_touch=width < 600)
                page.set_default_timeout(3500)
                phase = "first"
                next_proof = header(43)["X-Init-Data"]
                touched, release = asyncio.Event(), asyncio.Event()
                posted = []

                async def route(r):
                    req = r.request
                    if req.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                    if not req.url.startswith(base):
                        return await r.abort()
                    if req.method != "GET":
                        posted.append(req.method)
                        return await r.abort()
                    if not req.url.endswith("/api/autopilot"):
                        return await r.continue_()
                    expected = next_proof if phase == "changed_proof" else proof
                    assert (await req.all_headers())["x-init-data"] == expected
                    if phase == "held":
                        touched.set()
                        await release.wait()
                    if phase == "offline":
                        return await r.fulfill(status=503, json={"error": "fixture unavailable"})
                    spec = Session("synthetic-A", 1_000_000_000, 10, 2, 3)
                    if phase == "changed":
                        spec = Session("synthetic-B", 1_000_000_000, 10, 2, 3)
                    if phase == "changed_terms":
                        spec = Session("synthetic-A", 1_000_000_000, 10, 3, 3)
                    return await r.fulfill(json={
                        "enabled": False, "paper_control": True, "cycle_control": True,
                        "cycle_setup": "available",
                        "cycle_session": {"status": "expired", "spec": asdict(spec), "cycles": []},
                        "scan_top": 8, "orders_today": 0, "max_orders_per_day": 15,
                    })

                await page.add_init_script("""
                    const set = window.setInterval.bind(window);
                    window.setInterval = (fn, ms, ...a) => ms === 2000 ? 0 : set(fn, ms, ...a);
                """)
                await page.route("**/*", route)
                try:
                    await page.goto(base)
                    await page.locator('body > nav [data-go="lab"]').click()
                    details = page.locator("[data-autopilot-cycle-details]")
                    form = details.locator("form")
                    goal = form.locator('[name="goal_profit"]')
                    risk = form.locator('[name="loss_limit"]')
                    await details.locator("summary").click()
                    await goal.fill("12.75")
                    await risk.fill("3.25")
                    await page.evaluate("window.retiredDraft = document.querySelector('[data-autopilot-cycle-form]')")
                    if mode == "automatic_changed_terms":
                        phase = "changed_terms"
                        await page.evaluate("loadAutopilotStatus()")
                        assert not await page.evaluate("retiredDraft.isConnected"), "changed terms left old form active"
                        await page.evaluate("retiredDraft.dispatchEvent(new Event('submit', {cancelable:true}))")
                        assert not posted and not engine.ex.positions()
                        assert await details.get_attribute("open") is None
                        await details.locator("summary").click()
                        await expect(goal).to_have_value("")
                        await expect(risk).to_have_value("")
                        return
                    if mode in ("collapsed", "collapsed_poll"):
                        await details.locator("summary").click()
                        if mode == "collapsed_poll":
                            await page.evaluate("document.activeElement.blur()")
                        await page.evaluate("loadAutopilotStatus()")
                        assert await details.get_attribute("open") is None
                        assert await goal.input_value() == "12.75"
                        await page.evaluate("window.retiredDraft = document.querySelector('[data-autopilot-cycle-form]')")
                    if mode == "manual":
                        phase = "held"
                        await page.locator("#autopilotRefresh").click()
                        await asyncio.wait_for(touched.wait(), 2)
                    else:
                        phase = "offline"
                        await page.evaluate("loadAutopilotStatus()")
                        await expect(page.locator("#autopilotData")).to_contain_text("Статус недоступен")
                    await expect(form).to_have_count(0)
                    await page.evaluate("retiredDraft.dispatchEvent(new Event('submit', {cancelable:true}))")
                    assert not posted

                    changed = mode.startswith("changed")
                    phase = mode if changed else "matched"
                    if mode == "changed_proof":
                        await page.evaluate("proof => { Telegram.WebApp.initData = proof }", next_proof)
                        await page.evaluate("loadState()")
                    if mode == "manual":
                        release.set()
                    else:
                        await page.locator("#autopilotRefresh").click()
                    await expect(details).to_have_count(1)
                    if changed:
                        assert await details.get_attribute("open") is None
                        await details.locator("summary").click()
                        await expect(goal).to_have_value("")
                        await expect(risk).to_have_value("")
                    else:
                        if mode in ("collapsed", "collapsed_poll"):
                            assert await details.get_attribute("open") is None
                            await details.locator("summary").click()
                        await expect(details).to_have_attribute("open", "")
                        await expect(goal).to_have_value("12.75")
                        await expect(risk).to_have_value("3.25")
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    assert not posted and not engine.ex.positions()
                finally:
                    release.set()
                    await browser.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("width,changed", [(320, False), (390, False), (430, True)])
def test_late_previous_proof_write_keeps_only_matching_current_draft(width, changed):
    chrome = os.environ.get("CHROME_BIN")
    if not chrome:
        pytest.skip("provide the configured Chromium executable")

    async def scenario():
        with TemporaryDirectory() as root:
            app, engine, _ = terminal_app(Path(root))
            async with TestServer(app) as server, async_playwright() as pw:
                base = str(server.make_url("/"))
                first, second = (header(uid)["X-Init-Data"] for uid in (42, 43))
                browser = await pw.chromium.launch(executable_path=chrome)
                page = await browser.new_page(viewport={"width": width, "height": 820},
                                              is_mobile=True, has_touch=True)
                page.set_default_timeout(5000)
                post_started, finish_post, fresh_started, finish_fresh = [asyncio.Event() for _ in range(4)]
                posted = []

                async def route(r):
                    req = r.request
                    if req.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(first) + "}}")
                    if not req.url.startswith(base):
                        return await r.abort()
                    if not req.url.endswith("/api/autopilot"):
                        assert req.method == "GET"
                        return await r.continue_()
                    proof = (await req.all_headers())["x-init-data"]
                    if req.method == "POST":
                        posted.append((proof, req.post_data_json))
                        post_started.set()
                        await finish_post.wait()
                        return await r.fulfill(status=403, json={"error": "old proof"})
                    session = {"status": "not_configured"}
                    if proof == second and finish_post.is_set():
                        fresh_started.set()
                        await finish_fresh.wait()
                        if changed:
                            spec = Session("unrelated-new-terms", 1_000_000_000, 15, 3, 4)
                            session = {"status": "expired", "spec": asdict(spec), "cycles": []}
                    return await r.fulfill(json={
                        "enabled": False, "paper_control": True, "cycle_control": True,
                        "cycle_setup": "available", "cycle_session": session,
                        "scan_top": 8, "orders_today": 0, "max_orders_per_day": 15,
                    })

                await page.add_init_script("""
                    const orig = window.setInterval.bind(window);
                    window.setInterval = (fn, ms, ...rest) => ms === 2000 ? 0 : orig(fn, ms, ...rest);
                """)
                await page.route("**/*", route)
                try:
                    await page.goto(base)
                    await page.locator('body > nav [data-go="lab"]').click()
                    details = page.locator("[data-autopilot-cycle-details]")
                    form = details.locator("form")
                    goal, risk = form.locator('[name="goal_profit"]'), form.locator('[name="loss_limit"]')
                    await details.locator("summary").click()
                    await goal.fill("10")
                    await risk.fill("2")
                    await form.get_by_role("button", name="Сохранить демо-сессию").click()
                    await asyncio.wait_for(post_started.wait(), 3)
                    await page.evaluate("proof => { Telegram.WebApp.initData = proof }", second)
                    await page.evaluate("loadState()")
                    await page.evaluate("loadAutopilotStatus()")
                    await expect(details).to_have_count(1)
                    if await details.get_attribute("open") is None:
                        await details.locator("summary").click()
                    await expect(goal).to_have_value("")
                    await goal.fill("22.5")
                    await risk.fill("4.25")
                    await expect(form.locator("button")).to_be_disabled()
                    await form.evaluate("el => el.dispatchEvent(new Event('submit',{cancelable:true}))")
                    assert len(posted) == 1
                    finish_post.set()
                    await asyncio.wait_for(fresh_started.wait(), 3)
                    await expect(form).to_have_count(0)
                    await expect(page.locator("#autopilotToggle")).to_be_disabled()
                    finish_fresh.set()
                    await expect(details).to_have_count(1)
                    if changed:
                        assert await details.get_attribute("open") is None
                        await details.locator("summary").click()
                        await expect(goal).to_have_value("")
                        await expect(risk).to_have_value("")
                    else:
                        assert await goal.input_value() == "22.5", "old write settlement erased the current unrelated draft"
                        assert await risk.input_value() == "4.25"
                        assert await details.get_attribute("open") is not None
                    await expect(page.locator("#gate")).to_be_hidden()
                    assert len(posted) == 1 and posted[0][0] == first and not engine.ex.positions()
                finally:
                    finish_post.set()
                    finish_fresh.set()
                    await browser.close()

    asyncio.run(scenario())

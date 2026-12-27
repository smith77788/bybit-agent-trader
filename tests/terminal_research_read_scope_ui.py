"""Offline signed shell: saved research reads never cross Telegram proofs."""
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from terminal_research_pair_ui import reading
from test_terminal import header, terminal_app


async def check(width, outcome):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"])
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
            page.set_default_timeout(3500)
            old_started, release = asyncio.Event(), asyncio.Event()
            state_started, state_release = asyncio.Event(), asyncio.Event()
            reads, writes, errors, state_reads = [], [], [], []
            old, new = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
            old_report = reading("BTCUSDT")
            old_report["report"]["summary"] = "fixture\nOLD_SAVED_RESULT\n"
            # This recovery should be initiated by the retired read itself,
            # not eventually by the 2-second poll (account read every fifth tick).
            await page.add_init_script("""(() => {
                const interval = window.setInterval.bind(window);
                window.setInterval = (fn, ms, ...args) => {
                    if (ms === 2000) {
                        window.scopeRefreshHeld = true;
                        return 0;
                    }
                    return interval(fn, ms, ...args);
                };
            })()""")
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def route(r):
                request = r.request
                if request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(old) + "}}")
                if not request.url.startswith(url):
                    return await r.abort()
                if request.method != "GET":
                    writes.append(request.url)
                    return await r.abort()
                if request.url.endswith("/api/autopilot"):
                    return await r.fulfill(json={"paper_control": True, "enabled": False,
                                                "scan_top": 5, "orders_today": 0, "max_orders_per_day": 10})
                if request.url.endswith("/api/state"):
                    state_proof = (await request.all_headers())["x-init-data"]
                    state_reads.append(state_proof)
                    if state_proof == new:
                        state_started.set()
                        await state_release.wait()
                        if outcome == "state_denied":
                            return await r.fulfill(status=403, json={"error": "synthetic account denial"})
                if not request.url.endswith("/api/lab"):
                    return await r.continue_()
                proof = (await request.all_headers())["x-init-data"]
                reads.append(proof)
                if proof == new:
                    return await r.fulfill(json={})
                assert proof == old
                old_started.set()
                await release.wait()
                if outcome == "disconnect":
                    return await r.abort()
                if outcome in {"403", "same"}:
                    return await r.fulfill(status=403, json={"error": "synthetic denial"})
                return await r.fulfill(json=old_report)

            try:
                await page.route("**/*", route)
                await page.goto(url)
                await page.click("body > nav [data-go=lab]")
                await page.locator("#labResearch > summary").click()
                await asyncio.wait_for(old_started.wait(), 3)
                await page.wait_for_function("window.scopeRefreshHeld && accountRequest === null && autopilotRequest === null")
                result = page.locator("#result")
                await page.evaluate("""() => {
                    const result = document.getElementById('result');
                    window.sawOldResult = false;
                    new MutationObserver(() => {
                      window.sawOldResult ||= result.textContent.includes('OLD_SAVED_RESULT');
                    }).observe(result, {childList:true, subtree:true});
                }""")
                if outcome != "same":
                    await page.evaluate("value => { Telegram.WebApp.initData = value; }", "" if outcome == "lost" else new)
                release.set()
                if outcome == "same":
                    await expect(page.locator("#gate")).to_be_visible(timeout=2200)
                    assert reads == [old] and new not in state_reads
                elif outcome == "lost":
                    await expect(result).to_be_empty(timeout=2200)
                    await expect(page.locator("#labInterval")).to_be_empty()
                    await expect(page.locator("#experiment")).to_be_disabled()
                    assert reads == [old] and new not in state_reads
                else:
                    await asyncio.wait_for(state_started.wait(), 2.2)
                    await expect(result).to_be_empty()
                    await expect(page.locator("#labInterval")).to_be_empty()
                    await expect(page.locator("#experiment")).to_be_disabled()
                    assert reads == [old]
                    state_release.set()
                    if outcome == "state_denied":
                        await expect(page.locator("#gate")).to_be_visible()
                        assert reads == [old] and state_reads.count(new) == 1
                    else:
                        await expect(result).to_contain_text("Здесь появится результат первого исследования", timeout=2200)
                        assert reads == [old, new] and state_reads.count(new) == 1
                        await expect(page.locator("#gate")).to_be_hidden()
                assert not await page.evaluate("window.sawOldResult")
                assert not writes and not errors and not engine.ex.positions()
            finally:
                release.set()
                state_release.set()
                await browser.close()


async def check_settled(width, outcome):
    """A rendered report and its history must retire when the proof changes."""
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"])
            page = await browser.new_page(viewport={"width": width, "height": 790}, is_mobile=True, has_touch=True)
            page.set_default_timeout(4000)
            old, new = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
            old_report, new_report = reading("BTCUSDT"), reading("BTCUSDT")
            old_report["report"]["summary"] = "fixture\nOLD_SETTLED_REPORT\n"
            new_report["report"]["summary"] = "fixture\nNEW_SETTLED_REPORT\n"
            old_report["previous"] = [reading("BTCUSDT")]
            reads, writes, errors = [], [], []
            requested, release = asyncio.Event(), asyncio.Event()
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def route(r):
                request = r.request
                if request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(old) + "}}")
                if not request.url.startswith(url):
                    return await r.abort()
                if request.method != "GET":
                    writes.append(request.url)
                    return await r.abort()
                if request.url.endswith("/api/autopilot"):
                    return await r.fulfill(json={"paper_control": True, "enabled": False,
                                                "scan_top": 5, "orders_today": 0, "max_orders_per_day": 10})
                if not request.url.endswith("/api/lab"):
                    return await r.continue_()
                proof = (await request.all_headers())["x-init-data"]
                reads.append(proof)
                if proof == old:
                    if outcome == "retry":
                        return await r.fulfill(status=503, json={"error": "synthetic unavailable"})
                    return await r.fulfill(json=old_report)
                assert proof == new
                requested.set()
                await release.wait()
                if outcome == "denied":
                    return await r.fulfill(status=403, json={"error": "synthetic denial"})
                return await r.fulfill(json=new_report)

            try:
                await page.route("**/*", route)
                await page.goto(url)
                await page.click("body > nav [data-go=lab]")
                await page.locator("#labResearch > summary").click()
                result, history = page.locator("#result"), page.locator("#labHistory")
                if outcome == "retry":
                    await expect(result.get_by_role("button", name="Повторить чтение")).to_be_visible()
                    await expect(history.locator("button")).to_have_count(0)
                else:
                    await expect(result).to_contain_text("OLD_SETTLED_REPORT")
                    await expect(history.locator("button")).to_have_count(2)
                await page.evaluate("loadAutopilotStatus()")
                if outcome == "retry":
                    await expect(result.get_by_role("button", name="Повторить чтение")).to_be_visible()
                else:
                    await expect(result).to_contain_text("OLD_SETTLED_REPORT")
                assert reads == [old]
                if outcome == "restore":
                    await page.evaluate("async () => {Telegram.WebApp.initData = ''; await loadAutopilotStatus();}")
                    await expect(result).to_be_empty()
                    await expect(history.locator("button")).to_have_count(0)
                    assert reads == [old]
                if outcome == "retry":
                    # Same task: no focus/status poll can retire the stale control first.
                    old_button_retired = await page.evaluate("""proof => {
                        const button = document.querySelector('#result button');
                        Telegram.WebApp.initData = proof;
                        button.click();
                        return !button.isConnected;
                    }""", new)
                    assert old_button_retired, "one tap must retire the old retry without waiting for a poll"
                elif outcome == "history":
                    # Tap an already-rendered history action before timer/focus detection.
                    await page.evaluate("""proof => {
                        Telegram.WebApp.initData = proof;
                        document.querySelector('#labHistory button:nth-child(2)').click();
                    }""", new)
                elif outcome == "reselect":
                    await page.evaluate("""proof => {
                        Telegram.WebApp.initData = proof;
                        navigation("lab");
                    }""", new)
                else:
                    await page.evaluate("""async proof => {
                        Telegram.WebApp.initData = proof;
                        await loadAutopilotStatus();
                    }""", new)
                await expect(result).not_to_contain_text("OLD_SETTLED_REPORT")
                await expect(history.locator("button")).to_have_count(0)
                await asyncio.wait_for(requested.wait(), 2)
                release.set()
                if outcome == "denied":
                    await expect(page.locator("#gate")).to_be_visible()
                    await expect(result).not_to_contain_text("OLD_SETTLED_REPORT")
                else:
                    await expect(result).to_contain_text("NEW_SETTLED_REPORT")
                    await expect(page.locator("#gate")).to_be_hidden()
                assert reads == [old, new]
                assert not writes and not errors and not engine.ex.positions()
            finally:
                release.set()
                await browser.close()


async def main():
    for width, outcome in ((320, "403"), (390, "success"), (430, "disconnect"), (1280, "same"), (390, "lost"), (390, "state_denied")):
        if os.getenv("RESEARCH_SCOPE_CASE") not in (None, outcome):
            continue
        await check(width, outcome)
        print(f"OK {width}px, {outcome}, no writes")
    for width, outcome in ((320, "settled"), (390, "denied"), (430, "restore"), (320, "history"), (430, "reselect"), (320, "retry"), (390, "retry"), (430, "retry"), (1280, "retry")):
        if os.getenv("RESEARCH_SCOPE_CASE") not in (None, outcome):
            continue
        await check_settled(width, outcome)
        print(f"OK {width}px, settled {outcome}, no writes")


if __name__ == "__main__":
    asyncio.run(main())

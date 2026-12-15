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
            reads, writes, errors = [], [], []
            old, new = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
            old_report = reading("BTCUSDT")
            old_report["report"]["summary"] = "fixture\nOLD_SAVED_RESULT\n"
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
                    assert reads == [old]
                elif outcome == "lost":
                    await expect(result).to_be_empty(timeout=2200)
                    assert reads == [old]
                else:
                    await expect(result).to_contain_text("Здесь появится результат первого исследования", timeout=2200)
                    assert reads == [old, new]
                    await expect(page.locator("#gate")).to_be_hidden()
                assert not await page.evaluate("window.sawOldResult")
                assert not writes and not errors and not engine.ex.positions()
            finally:
                release.set()
                await browser.close()


async def main():
    for width, outcome in ((320, "403"), (390, "success"), (430, "disconnect"), (1280, "same"), (390, "lost")):
        if os.getenv("RESEARCH_SCOPE_CASE") not in (None, outcome):
            continue
        await check(width, outcome)
        print(f"OK {width}px, {outcome}, no writes")


if __name__ == "__main__":
    asyncio.run(main())

"""Signed browser check for retiring a saved-report read on background/restore."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import Error, async_playwright, expect

from test_terminal import header, terminal_app


async def main():
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            for width, kind in ((320, "visibility"), (390, "page"), (430, "visibility"), (1280, "page")):
                page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
                page.set_default_timeout(3500)
                started, release, finished = (asyncio.Event() for _ in range(3))
                reads, writes, errors = [], [], []
                run_background = width in (390, 430)
                pending_write, wake_write = asyncio.Event(), asyncio.Event()
                page.on("pageerror", lambda err: errors.append(str(err)))

                async def route(r):
                    req = r.request
                    if req.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                    if not req.url.startswith(url):
                        return await r.abort()
                    if req.method != "GET":
                        writes.append(req.url)
                        if run_background and req.method == "POST" and req.url.endswith("/api/lab"):
                            assert (await req.all_headers())["x-init-data"] == proof
                            assert req.post_data_json == {"symbol": "BTCUSDT"}
                            pending_write.set()
                            await wake_write.wait()
                            return await r.fulfill(status=502, json={"error": "unknown calculation outcome"})
                        return await r.abort()
                    if req.url.endswith("/api/autopilot"):
                        return await r.fulfill(json={"enabled": False, "paper_control": True,
                            "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6})
                    if not req.url.endswith("/api/lab"):
                        return await r.continue_()
                    assert (await req.all_headers())["x-init-data"] == proof
                    reads.append(req.method)
                    if len(reads) == 1:
                        started.set()
                        await release.wait()
                        try:
                            return await r.fulfill(status=403, json={"error": "old visit"})
                        except Error:
                            return
                        finally:
                            finished.set()
                    if len(reads) == (4 if run_background else 3):
                        return await r.fulfill(status=403, json={"error": "current visit"})
                    return await r.fulfill(json={})

                async def visibility(hidden):
                    await page.evaluate("""hidden => {
                        Object.defineProperty(document, "hidden", { configurable: true, value: hidden });
                        document.dispatchEvent(new Event("visibilitychange"));
                    }""", hidden)

                async def page_event(name):
                    await page.evaluate("name => dispatchEvent(new PageTransitionEvent(name, {persisted:true}))", name)

                try:
                    await page.route("**/*", route)
                    await page.goto(url)
                    await page.click('body > nav [data-go="lab"]')
                    summary = page.locator("#labResearch > summary")
                    await summary.click()
                    await asyncio.wait_for(started.wait(), 3)
                    await expect(page.locator("#result")).to_contain_text("Читаем сохранённый отчёт")
                    if kind == "visibility":
                        await visibility(True)
                    else:
                        await page_event("pagehide")
                    await expect(page.locator("#result")).to_be_empty(timeout=1200)
                    release.set()
                    await asyncio.wait_for(finished.wait(), 3)
                    await expect(page.locator("#gate")).to_be_hidden()
                    assert len(reads) == 1
                    if kind == "visibility":
                        await visibility(False)
                    else:
                        await page_event("pageshow")
                    await expect(page.get_by_text("Здесь появится результат первого исследования")).to_be_visible()
                    assert len(reads) == 2

                    if run_background:
                        # An already-admitted calculation keeps its deadline. Resume only reads.
                        await page.locator("#experiment").click()
                        await asyncio.wait_for(pending_write.wait(), 3)
                        if kind == "visibility":
                            await visibility(True)
                        else:
                            await page_event("pagehide")
                        await expect(page.locator("#result")).to_be_empty()
                        wake_write.set()
                        await page.wait_for_function("labRunningPair === null && labNeedsRead")
                        assert len(reads) == 2
                        if kind == "visibility":
                            await visibility(False)
                        else:
                            await page_event("pageshow")
                        await expect(page.locator("#result")).to_contain_text("не подтверждает завершение")
                        assert len(reads) == 3 and len(writes) == 1

                    # A collapsed panel is not fetched on restore. A truly current refusal still locks the view.
                    await summary.click()
                    if kind == "visibility":
                        await visibility(True)
                        await visibility(False)
                    else:
                        await page_event("pagehide")
                        await page_event("pageshow")
                    await expect(page.locator("#result")).to_be_empty()
                    assert len(reads) == (3 if run_background else 2)
                    await summary.click()
                    await expect(page.locator("#gate")).to_be_visible()
                    assert len(reads) == (4 if run_background else 3)
                    assert len(writes) == int(run_background) and not errors and not engine.ex.positions()
                finally:
                    release.set()
                    wake_write.set()
                    await page.close()
            await browser.close()
    print("OK — saved report retires in background; foreground refusal still locks, no calculation replay or trades")


if __name__ == "__main__":
    asyncio.run(main())

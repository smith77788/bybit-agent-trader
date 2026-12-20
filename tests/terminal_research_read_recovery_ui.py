"""Signed browser check: retry the saved report, never start a calculation."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import Error, async_playwright, expect

from test_terminal import header, terminal_app


async def main(ignore_abort=False):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ.get("CHROME_BIN") or shutil.which("chromium"))
            token = header()["X-Init-Data"]
            proof = json.dumps(token)
            for width in (320, 390, 430, 1280):
                page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
                page.set_default_timeout(2500)
                first, release, late, release_late = (asyncio.Event() for _ in range(4))
                reads, writes, errors = [], [], []
                page.on("pageerror", lambda error: errors.append(str(error)))
                await page.add_init_script("""
                    Object.defineProperty(AbortSignal, 'timeout', {value: undefined});
                    // Shorten the read deadline only for the reads the test holds open.
                    // Reads that must succeed keep their real deadline, so a slow CI
                    // runner cannot time them out and show Retry instead of the result.
                    window.shortenLabDeadline = false;
                    const realTimeout = window.setTimeout;
                    window.setTimeout = (fn, ms, ...args) =>
                      realTimeout(fn, window.shortenLabDeadline && ms === 12000 ? 230 : ms, ...args);
                """)

                if ignore_abort:
                    await page.add_init_script("""
                        const realFetch = window.fetch.bind(window);
                        window.fetch = (input, init) => {
                          if (input !== "/api/lab" || init?.method !== "GET") return realFetch(input, init);
                          const {signal, ...ignoredCancellation} = init;
                          return realFetch(input, ignoredCancellation).then(response => {
                            const json = response.json.bind(response);
                            response.json = async () => {
                              const body = await json();
                              if(response.status === 403) window.labLateDenialConsumed = true;
                              return body;
                            };
                            return response;
                          });
                        };
                    """)

                async def route(r):
                    if not r.request.url.startswith(url):
                        if r.request.url.startswith("https://telegram.org/"):
                            return await r.fulfill(content_type="application/javascript", body=(
                                "window.Telegram={WebApp:{ready(){},expand(){},initData:"+proof+"}}"
                            ))
                        return await r.abort()
                    if r.request.method != "GET":
                        writes.append(r.request.method)
                        return await r.abort()
                    if r.request.url.endswith("/api/lab"):
                        reads.append(r.request.method)
                        assert (await r.request.all_headers())["x-init-data"] == token
                        if len(reads) in (1, 3):
                            gate, unblock = (first, release) if len(reads) == 1 else (late, release_late)
                            gate.set()
                            await unblock.wait()
                            try:
                                return await r.fulfill(status=403, json={"error": "old response"})
                            except Error:
                                return  # Aborted reads need not accept a late fixture response.
                        return await r.fulfill(json={})
                    return await r.continue_()

                try:
                    await page.route("**/*", route)
                    await page.goto(url)
                    await page.click("body > nav [data-go=lab]")
                    summary = page.locator("#labResearch > summary")
                    await page.evaluate("window.shortenLabDeadline = true")
                    await summary.click()
                    await asyncio.wait_for(first.wait(), 2)
                    retry = page.get_by_role("button", name="Повторить чтение")
                    await expect(retry).to_be_visible(timeout=1500)
                    assert len(reads) == 1, "nothing should retry automatically"
                    if ignore_abort:
                        # The timed-out request returns before any retry changes generation.
                        # Its 403 must not lock the current Mini App or remove the Retry.
                        release.set()
                        await page.wait_for_function("window.labLateDenialConsumed === true")
                        await expect(page.locator("#gate")).to_be_hidden()
                        await expect(retry).to_be_visible()
                    await page.evaluate("window.shortenLabDeadline = false")
                    await retry.click()
                    await expect(page.get_by_text("Здесь появится результат первого исследования")).to_be_visible()
                    release.set()
                    await summary.click()
                    await expect(page.locator("#result")).to_be_empty()
                    await page.evaluate("window.shortenLabDeadline = true")
                    await summary.click()
                    await asyncio.wait_for(late.wait(), 2)
                    await summary.click()
                    await expect(page.locator("#result")).to_be_empty()
                    await page.evaluate("window.shortenLabDeadline = false")
                    await summary.click()
                    release_late.set()
                    await expect(page.get_by_text("Здесь появится результат первого исследования")).to_be_visible()
                    await expect(page.locator("#gate")).to_be_hidden()
                    assert len(reads) == 4 and not writes and not errors and not engine.ex.positions()
                finally:
                    release.set()
                    release_late.set()
                    await page.close()
            await browser.close()
    print("OK — saved research recovers at 320/390/430/1280, no run or replay")


if __name__ == "__main__":
    asyncio.run(main(ignore_abort=bool(os.getenv("LAB_TEST_IGNORE_ABORT"))))

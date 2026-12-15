"""Signed Mini App refuses partial reports and offers a read-only retry."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from terminal_research_pair_ui import reading
from test_terminal import Quotes, header, terminal_app
from tradebot import research


async def main():
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        generated = reading("BTCUSDT")
        generated["report"] = research.run(Quotes().candles("BTCUSDT", "15", 800), "BTCUSDT", "15",
                                            research.Assumptions(0.5, 20, 6, 2, 35040), 10)
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            for width in (320, 390, 430, 1280):
                page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
                page.set_default_timeout(3000)
                invalid = reading("BTCUSDT")
                r = invalid["report"]
                if width == 320:
                    del r["baseline"]["trades"]
                elif width == 390:
                    del r["last_ts"]
                elif width == 430:
                    r["check"] = {"ret_pct": 0, "trades": 0, "winrate": 0, "max_dd_pct": 0, "avg_r": 0}
                else:
                    r["trials"] = [{"regimes": ["calm"], "first": {"ret_pct": 0}}]
                unknown_interval = reading("BTCUSDT")
                unknown_interval["report"]["interval"] = "7"
                responses = [unknown_interval, invalid] if width == 320 else [invalid]
                repaired = reading("BTCUSDT")
                repaired["report"]["baseline"] = {"ret_pct": 0, "trades": 0}
                if width in (430, 1280):
                    stats = {"ret_pct": 0, "trades": 0, "winrate": 0, "max_dd_pct": 0, "avg_r": 0}
                    repaired["report"].update(selected=["calm"], check=stats, stress=stats,
                        trials=[{"regimes": ["calm"], "first": stats, "second": stats}])
                responses.extend([repaired, generated])
                reads, writes, errors = [], [], []
                recovery_started, release_recovery = asyncio.Event(), asyncio.Event()
                page.on("pageerror", lambda err: errors.append(str(err)))

                async def route(route):
                    req = route.request
                    if req.url.startswith("https://telegram.org/"):
                        return await route.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                    if not req.url.startswith(url):
                        return await route.abort()
                    if req.method != "GET":
                        writes.append(req.url)
                        return await route.abort()
                    if req.url.endswith("/api/autopilot"):
                        return await route.fulfill(json={"enabled": False, "paper_control": True,
                            "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6})
                    if req.url.endswith("/api/lab"):
                        assert (await req.all_headers())["x-init-data"] == proof
                        reads.append(req.url)
                        if width == 430 and len(reads) == 2:
                            recovery_started.set()
                            await release_recovery.wait()
                        return await route.fulfill(json=responses[len(reads) - 1])
                    return await route.continue_()

                try:
                    await page.route("**/*", route)
                    await page.goto(url)
                    await page.click('body > nav [data-go="lab"]')
                    await page.locator("#labResearch > summary").click()
                    report = page.locator("#result")
                    await expect(report).to_contain_text("Не удалось прочитать сохранённый отчёт.")
                    assert await report.get_by_role("heading").count() == 0
                    if width == 320:
                        await report.get_by_role("button", name="Повторить чтение").press("Enter")
                        await expect(report).to_contain_text("Не удалось прочитать сохранённый отчёт.")
                        assert len(reads) == 2
                        assert await report.get_by_role("heading").count() == 0
                        await expect(report.get_by_role("button", name="Повторить чтение")).to_be_focused()
                    await report.get_by_role("button", name="Повторить чтение").press("Enter")
                    if width == 430:
                        await asyncio.wait_for(recovery_started.wait(), 3)
                        await expect(report).to_be_focused()
                        await page.locator("#labResearch > summary").focus()
                        release_recovery.set()
                    await expect(report.get_by_role("heading")).to_contain_text("BTCUSDT")
                    if width == 430:
                        await expect(page.locator("#labResearch > summary")).to_be_focused()
                    else:
                        await expect(report.get_by_role("heading")).to_be_focused()
                    await expect(report).to_contain_text("0 сд.")
                    if width in (430, 1280):
                        await expect(report).to_contain_text("Выбранный вариант")
                        await expect(report).to_contain_text("Просадка")
                    if width == 1280:
                        summary = page.locator("#labResearch > summary")
                        await summary.click()
                        await expect(report).to_be_empty()
                        await summary.click()
                        await expect(report.get_by_role("heading")).to_contain_text("BTCUSDT")
                        await expect(report).to_contain_text("800 свечей")
                    assert len(reads) == (3 if width in (320, 1280) else 2)
                    assert not writes and not errors and not engine.ex.positions()
                finally:
                    await page.close()
            await browser.close()
    print("OK — incomplete figures refused, zero-result report survives, retry reads only")


if __name__ == "__main__":
    asyncio.run(main())

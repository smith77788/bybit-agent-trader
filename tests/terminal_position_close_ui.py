"""Signed Android-size close flow exercising a real Paper snapshot, not live orders."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


async def check(width):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        ex = engine.ex
        spot = ex.m.last_price("BTCUSDT")
        ex.market_order("BTCUSDT", "Sell", .01, spot + 4000, spot - 10000, "close-browser")
        opened = ex.positions()[0].opened
        ex.m.prices = {**ex.m.prices, "BTCUSDT": spot - 500}
        async with TestServer(app) as server, async_playwright() as pw:
            base = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=True)
            page.set_default_timeout(8000)
            posted = []

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.url.endswith("/api/close") and req.method == "POST":
                    assert (await req.all_headers())["x-init-data"] == proof
                    posted.append(req.post_data_json)
                return await r.continue_()

            await page.route("**/*", route)
            await page.goto(base)
            trade = page.locator('body > nav [data-go="agent"]')
            await expect(trade).to_have_text("Торговать")
            await trade.click()
            position = page.locator('[data-close-pos="BTCUSDT"]')
            await position.click()
            dlg = page.get_by_role("dialog")
            await expect(dlg.get_by_text("Нереализ. P&L", exact=True)).to_be_visible()
            await expect(dlg.get_by_text("Цена входа", exact=True)).to_be_visible()
            await expect(dlg.get_by_text("Шорт", exact=True)).to_be_visible()
            await expect(dlg.get_by_text("+5.00 USDT", exact=False)).to_be_visible()
            await dlg.get_by_text("Отмена", exact=True).click()
            assert not posted and ex.positions()
            await position.click()
            await dlg.get_by_role("button", name="Закрыть", exact=True).click()
            await expect(dlg.get_by_text("Демо-позиция закрыта", exact=True)).to_be_visible()
            await expect(dlg.get_by_text("Реализованный P&L", exact=True)).to_be_visible()
            await expect(dlg.get_by_text("Цена исполнения", exact=True)).to_be_visible()
            await expect(dlg.get_by_text("Комиссии (вход и выход)", exact=True)).to_be_visible()
            pnl = ex.closed_pnl(1)[0]["closedPnl"]
            await expect(dlg.get_by_text(f"{pnl:+.2f} USDT", exact=True)).to_be_visible()
            assert posted == [{"symbol": "BTCUSDT", "opened": opened}]
            assert not ex.positions()
            assert await dlg.evaluate("(el) => el.getBoundingClientRect().right <= innerWidth + 1")
            await dlg.get_by_role("button", name="Готово", exact=True).click()
            await expect(dlg).to_have_count(0)
            await browser.close()
    print(f"{width}px: signed close preview and committed net P&L receipt")


async def main():
    for width in (320, 390):
        await check(width)


if __name__ == "__main__":
    asyncio.run(main())

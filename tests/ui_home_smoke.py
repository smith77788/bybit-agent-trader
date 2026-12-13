"""Браузерный прогон экранов «Главная» и «Рынки» в paper-режиме.

Запуск: python tests/ui_home_smoke.py [папка_для_скриншотов]
Нужен playwright для Python и Chromium (CHROMIUM=/путь или chromium в PATH, иначе браузер playwright).
Проверяет: старт на «Главной», иконки монет (локальные SVG и запасные буквы), фильтры и сортировку
«Рынков», избранное, переход пары в терминал, отсутствие внешних запросов и ошибок JS, ширину 320–1280.
"""
import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]
from unittest.mock import AsyncMock  # noqa: E402

from test_terminal import header, terminal_app  # noqa: E402
from tradebot import mission_api  # noqa: E402

TICKERS = [
    ("BTCUSDT", "91234.5", "0.0123", "4210000000"),
    ("ETHUSDT", "3120.44", "-0.0211", "2100000000"),
    ("SOLUSDT", "182.31", "0.0542", "900000000"),
    ("XRPUSDT", "2.0412", "-0.0087", "610000000"),
    ("DOGEUSDT", "0.38121", "0.1024", "450000000"),
    ("1000PEPEUSDT", "0.012345", "0.1577", "380000000"),
    ("SUIUSDT", "4.1234", "-0.0645", "300000000"),
    ("LINKUSDT", "23.456", "0.0321", "120000000"),
    ("WIFUSDT", "2.345", "-0.1123", "95000000"),
    ("ADAUSDT", "0.9876", "0.0011", "90000000"),
    ("TONUSDT", "5.678", "0.0", "40000000"),
    ("UNKNOWNLONGTICKERUSDT", "0.0000001594", "-0.092", "3400000"),
    ("SHIB1000USDT", "0.02512", "0.0456", "2500000"),
]


def fake_markets(now):
    return {"time": now, "tickers": [dict(symbol=s, price=p, change=c, turnover=t) for s, p, c, t in TICKERS]}


async def check(shots: Path | None = None):
    with TemporaryDirectory() as root:
        app, engine, agent = terminal_app(Path(root))
        mission_api.register_routes(app, agent, AsyncMock())  # как в bot.py
        async with TestServer(app) as server, async_playwright() as pw:
            exe = os.environ.get("CHROMIUM") or shutil.which("chromium")
            browser = await pw.chromium.launch(**({"executable_path": exe} if exe else {}))
            page = await browser.new_page(viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                          has_touch=True, is_mobile=True)
            url = str(server.make_url("/"))
            auth = json.dumps(header()["X-Init-Data"])
            external, errors, icons = [], [], []
            page.on("pageerror", lambda e: errors.append(str(e)))

            async def route(r):
                u = r.request.url
                if u.startswith(url):
                    if "/coins/" in u:
                        icons.append(u.rsplit("/", 1)[1])
                    if "/api/markets" in u:
                        return await r.fulfill(json=fake_markets(await page.evaluate("Date.now()/1000")))
                    return await r.continue_()
                if u.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript",
                                           body="window.Telegram={WebApp:{ready(){},expand(){},initData:" + auth + "}}")
                external.append(u)
                await r.abort()

            await page.route("**/*", route)
            await page.goto(url)

            # Старт на «Главной»
            await page.wait_for_selector("#home:not([hidden]) .uh-equity")
            assert await page.locator("nav [data-go=home]").get_attribute("class") == "selected"
            assert "USDT" in await page.inner_text("#home .uh-equity")
            assert await page.locator("#home .uh-mode").inner_text() == "Демо"
            await page.wait_for_selector("#home .uh-mover")
            movers = await page.locator("#home .uh-mover b").all_inner_texts()
            assert movers[0] == "PEPE", movers  # 1000PEPE → PEPE, лидер роста
            await page.wait_for_selector("#home [data-uh-preset]")
            await page.wait_for_function("document.querySelectorAll('#home .uh-coin img').length > 0")
            if shots:
                await page.wait_for_timeout(300)
                await page.screenshot(path=str(shots / "home.png"), full_page=True)

            # Подтверждение миссии в два шага, отмена ничего не запускает
            await page.locator("#home [data-uh-preset]").first.click()
            await page.locator("#home [data-uh-cancel]").click()
            assert await page.locator("#home [data-uh-start]").count() == 0

            # Переход на «Рынки» из поиска с фокусом
            await page.click("#home .uh-searchbar")
            await page.wait_for_selector("#uiMarkets .uh-mrow")
            await page.wait_for_function("document.activeElement?.closest('#uiMarkets') != null", timeout=3000)
            assert not await page.locator("#instruments").is_visible(), "старый список должен быть скрыт"
            rows = page.locator("#uiMarkets .uh-mrow")
            assert await rows.count() == len(TICKERS)
            first = await rows.first.get_attribute("data-uh-sym")
            assert first == "BTCUSDT", first  # по обороту

            unknown = page.locator("#uiMarkets [data-uh-sym=UNKNOWNLONGTICKERUSDT] .uh-coin")
            assert await unknown.locator("img").count() == 0 and await unknown.inner_text() == "UNK"
            btc = page.locator("#uiMarkets [data-uh-sym=BTCUSDT] .uh-coin img")
            assert await btc.evaluate("i => i.complete && i.naturalWidth > 0"), "иконка BTC не загрузилась"
            shib = page.locator("#uiMarkets [data-uh-sym=SHIB1000USDT] .uh-name b")
            assert (await shib.inner_text()).startswith("SHIB")

            # Сортировка по изменению и фильтры
            await page.click("#uiMarkets [data-uh-sort=change]")
            assert await rows.first.get_attribute("data-uh-sym") == "1000PEPEUSDT"
            await page.click("#uiMarkets [data-uh-chip=down]")
            syms = [await r.get_attribute("data-uh-sym") for r in await rows.all()]
            assert syms and all(dict((s, float(c)) for s, _, c, _ in TICKERS)[s] < 0 for s in syms), syms
            await page.click("#uiMarkets [data-uh-chip=meme]")
            memes = {await r.get_attribute("data-uh-sym") for r in await rows.all()}
            assert memes == {"DOGEUSDT", "1000PEPEUSDT", "WIFUSDT", "SHIB1000USDT"}, memes
            await page.click("#uiMarkets [data-uh-chip=all]")
            await page.click("#uiMarkets [data-uh-sort=turnover]")
            assert await rows.first.get_attribute("data-uh-sym") == "BTCUSDT"
            await page.fill("#uiMarkets .uh-search input", "")
            await page.fill("#uiMarkets .uh-search input", "pepe")
            assert await rows.count() == 1

            # Избранное сохраняется на сервере
            await page.click("#uiMarkets [data-uh-fav=\"1000PEPEUSDT\"]")
            await page.wait_for_selector("#uiMarkets [data-uh-fav=\"1000PEPEUSDT\"][aria-pressed=true]")
            assert engine.j.get("favorites:42") == ["1000PEPEUSDT"] or "1000PEPEUSDT" in json.dumps(
                await page.evaluate("fetch('/api/favorites',{headers:{'X-Init-Data':Telegram.WebApp.initData}}).then(r=>r.json())"))
            await page.fill("#uiMarkets .uh-search input", "")
            if shots:
                await page.wait_for_timeout(300)
                await page.screenshot(path=str(shots / "markets.png"), full_page=False)

            for w, h in [(320, 667), (390, 844), (430, 932), (1280, 840)]:
                await page.set_viewport_size({"width": w, "height": h})
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"overflow at {w}"
            await page.set_viewport_size({"width": 390, "height": 844})

            # Пара из «Рынков» открывается в терминале
            await page.click("#uiMarkets [data-uh-sym=SOLUSDT]")
            await page.wait_for_selector("#trade:not([hidden])")
            assert "SOL" in await page.inner_text("#pair")

            # Возврат на «Главную» через нижнюю вкладку
            await page.click("nav [data-go=home]")
            await page.wait_for_selector("#home:not([hidden]) .uh-mrow")
            for w, h in [(320, 667), (430, 932)]:
                await page.set_viewport_size({"width": w, "height": h})
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"home overflow {w}"
            if shots:
                await page.set_viewport_size({"width": 390, "height": 844})
                await page.click("#home [data-uh-movers=down]")
                await page.wait_for_timeout(200)
                await page.screenshot(path=str(shots / "home-losers.png"), full_page=True)

            assert not errors, errors
            assert not external, external
            assert icons, "локальные иконки не запрашивались"
            assert not engine.ex.positions()
            await browser.close()
            print("OK — Главная, Рынки, иконки, фильтры, сортировка, избранное, переход в терминал, 320–1280")


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    asyncio.run(check(out))

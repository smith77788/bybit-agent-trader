"""Замер скорости чтения Mini App с имитацией задержек Bybit (без сети).

Настоящий BybitExchange, но его HTTP-клиент подменён: каждый вызов «ходит на биржу» с задержкой,
как в проде (тикер ~250 мс, свечи ~300 мс). В бумажном счёте открыты 3 позиции.
Сценарии: /api/state сам по себе, /api/state во время минутного сопровождения позиций (job_manage),
три графика разных пар одновременно. Запуск: python tests/perf_api.py
"""
import asyncio
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

sys.path[:0] = [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]

from aiohttp import ClientSession  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402

from test_agent_webapp import make_init_data  # noqa: E402
from tradebot import webapp  # noqa: E402
from tradebot.config import Settings  # noqa: E402
from tradebot.engine import Engine  # noqa: E402
from tradebot.exchange import BybitExchange, PaperExchange, Position  # noqa: E402
from tradebot.trader_agent import TraderAgent  # noqa: E402

PRICES = {"BTCUSDT": 67000.0, "ETHUSDT": 3200.0, "SOLUSDT": 150.0, "XRPUSDT": 0.5}
STEP = {"1": 60_000, "5": 300_000, "15": 900_000, "60": 3_600_000}


class SlowHTTP:
    """Заглушка pybit.HTTP с сетевыми задержками."""

    def __init__(self):
        self.calls = {}
        self.lock = threading.Lock()

    def _hit(self, name, delay):
        with self.lock:
            self.calls[name] = self.calls.get(name, 0) + 1
        time.sleep(delay)

    def get_tickers(self, category, symbol=None):
        self._hit("tickers", 0.25)
        rows = [{"symbol": s, "lastPrice": str(p), "price24hPcnt": "0.01", "turnover24h": "1e9",
                 "highPrice24h": str(p * 1.01), "lowPrice24h": str(p * .99), "fundingRate": ".0001",
                 "bid1Price": str(p - .1), "ask1Price": str(p + .1)}
                for s, p in PRICES.items() if symbol in (None, s)]
        return {"retCode": 0, "result": {"list": rows}}

    def get_kline(self, category, symbol, interval, limit, end=None):
        self._hit("kline", 0.30)
        step = STEP.get(interval, 900_000)
        now = (end or int(time.time() * 1000)) // step * step
        px = PRICES[symbol]
        rows = []
        for i in range(limit):
            ts = now - i * step
            c = px * (1 + 0.002 * ((i * 37) % 11 - 5) / 5)
            rows.append([str(ts), str(c), str(c * 1.001), str(c * 0.999), str(c), "10"])
        return {"retCode": 0, "result": {"list": rows}}

    def get_orderbook(self, category, symbol, limit):
        self._hit("orderbook", 0.2)
        px = PRICES[symbol]
        return {"retCode": 0, "result": {"b": [[str(px - i), "1"] for i in range(1, 25)],
                                          "a": [[str(px + i), "1"] for i in range(1, 25)]}}


def build(tmp: Path):
    s = Settings(telegram_token="perf", allowed_user_ids={42}, data_dir=tmp)
    market = BybitExchange.__new__(BybitExchange)
    market.testnet = False
    market.http = SlowHTTP()
    market._instruments = {}
    market._kline_lock = threading.Lock()
    market._kline_retry_at = 0.0
    if hasattr(BybitExchange, "_init_caches"):
        market._init_caches()
    ex = PaperExchange(market, tmp / "paper.json", 1000, s.fee_bps)
    now = int(time.time() * 1000)
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        px = PRICES[sym]
        ex.pos[sym] = Position(sym, "Buy", 0.01, px, px * 0.9, px * 1.1, opened=now - 3_600_000, entry_fee=0)
    ex.last_check = now - 120_000
    eng = Engine(s, ex)
    agent = TraderAgent(eng)
    app = webapp.build_app(s, eng, agent, AsyncMock(), "perf")
    return app, eng, market.http


async def timed(client, url, path):
    t = time.perf_counter()
    async with client.get(url(path)) as r:
        assert r.status == 200, (path, r.status, await r.text())
        await r.read()
    return (time.perf_counter() - t) * 1000


async def main():
    with TemporaryDirectory() as tmp:
        app, eng, http = build(Path(tmp))
        async with TestServer(app) as server:
            url = server.make_url
            async with ClientSession(headers={"X-Init-Data": make_init_data("perf", 42)}) as c:
                cold = []
                for _ in range(3):   # холодный кэш: ждём, пока истечёт кэш цен
                    cold.append(await timed(c, url, "/api/state"))
                    await asyncio.sleep(2.3)
                alone = [await timed(c, url, "/api/state") for _ in range(5)]
                manage = asyncio.create_task(asyncio.to_thread(eng.manage))
                await asyncio.sleep(0.05)
                busy = await timed(c, url, "/api/state")
                await manage
                t = time.perf_counter()
                await asyncio.gather(*(timed(c, url, f"/api/chart?symbol={s}&interval=15")
                                       for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")))
                charts = (time.perf_counter() - t) * 1000
                await asyncio.sleep(5.5)
                http.calls.clear()
                t = time.perf_counter()
                await asyncio.gather(*(timed(c, url, p) for p in ("/api/state", "/api/state", "/api/chart?symbol=BTCUSDT")))
                burst = (time.perf_counter() - t) * 1000
    alone.sort()
    cold.sort()
    print(f"/api/state, холодный (цены не в кэше): медиана {cold[1]:.0f} мс")
    print(f"/api/state, один запрос: медиана {alone[2]:.0f} мс, худший {alone[-1]:.0f} мс")
    print(f"/api/state во время сопровождения позиций: {busy:.0f} мс")
    print(f"3 графика разных пар одновременно: {charts:.0f} мс")
    print(f"холодный всплеск (2×state + график): {burst:.0f} мс, вызовов биржи: {dict(sorted(http.calls.items()))}")


if __name__ == "__main__":
    asyncio.run(main())

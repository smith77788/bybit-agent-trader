"""Живые данные Bybit для Mini App и запуск WebSocket-потоков (зона `bybit-api`).

Подключается из bot.py одной строкой: `market_api.register_routes(web_app, S, ENG)`. В webapp.py не пишет.

- запускает `bybit_ws.PublicStream` (всегда, ключи не нужны; выключить: BYBIT_WS=0) и, в режимах testnet/live
  при наличии ключей, `bybit_ws.PrivateStream`; подключает их к бирже через `attach_streams`;
- `GET /api/market/info?symbol=` — тикер (из WS, если жив), фильтры инструмента, история фандинга,
  открытый интерес и доля лонгов/шортов. Каждая часть падает отдельно (ключ `errors`), остальные отдаются;
- `GET /api/stream/status` — состояние потоков (для диагностики);
- WebSocket `/live-stream` — пуш тикеров выбранных пар (до 20) и текущей свечи без HTTP-опроса.
  Авторизация как у `/market-stream`: тот же origin и подписанный первый кадр `{init, symbols, interval?}`.

Только чтение рыночных данных и состояния: заявки, риск и режим счёта здесь не меняются.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

from . import bybit_ws, terminal

log = logging.getLogger(__name__)

LIVE_FIELDS = {"lastPrice": "last", "markPrice": "mark", "indexPrice": "index", "fundingRate": "funding",
               "nextFundingTime": "next_funding_ms", "openInterest": "oi", "openInterestValue": "oi_value",
               "bid1Price": "bid", "ask1Price": "ask", "price24hPcnt": "change", "highPrice24h": "high",
               "lowPrice24h": "low", "turnover24h": "turnover", "volume24h": "volume"}


def market_of(ex):
    """Настоящий клиент Bybit: у PaperExchange это `.m`."""
    return getattr(ex, "m", ex)


def short_ticker(t: dict) -> dict:
    out = {v: t.get(k) for k, v in LIVE_FIELDS.items() if t.get(k) not in (None, "")}
    try:
        bid, ask = float(out["bid"]), float(out["ask"])
        if bid > 0 and ask >= bid:
            out["spread_bps"] = round((ask - bid) / ((ask + bid) / 2) * 1e4, 2)
    except (KeyError, ValueError):
        pass
    out["source"] = t.get("source", "ws")
    return out


def instrument_info(inst) -> dict:
    def fin(x):
        return None if x in (float("inf"), 0.0) else x
    return {"tick": inst.tick, "qty_step": inst.qty_step, "min_qty": inst.min_qty, "min_notional": inst.min_notional,
            "max_qty": fin(inst.max_qty), "max_mkt_qty": fin(inst.max_mkt_qty),
            "max_leverage": fin(inst.max_leverage), "status": inst.status}


class Streams:
    """Владелец потоков: запуск, подключение к бирже, переподключение при смене ключей."""

    def __init__(self, S, ENG, public_url: str | None = None, private_url: str | None = None):
        self.S, self.ENG = S, ENG
        self.public_url, self.private_url = public_url, private_url
        self.enabled = os.environ.get("BYBIT_WS", "1") != "0"
        self.public: bybit_ws.PublicStream | None = None
        self.private: bybit_ws.PrivateStream | None = None

    def start(self):
        if not self.enabled:
            return
        m = market_of(self.ENG.ex)
        testnet = bool(getattr(m, "testnet", False))
        self.public = bybit_ws.PublicStream(testnet=testnet, url=self.public_url)
        self.public.start()
        self._attach(self.ENG.ex)
        self.ENG.on_exchange = self._attach

    def _attach(self, ex):
        m = market_of(ex)
        if not hasattr(m, "attach_streams"):
            return
        if self.private is not None:
            self.private.stop(2)
            self.private = None
        if self.S.mode != "paper" and self.S.bybit_key and self.S.bybit_secret and m is ex:
            self.private = bybit_ws.PrivateStream(self.S.bybit_key, self.S.bybit_secret,
                                                  testnet=bool(getattr(m, "testnet", False)), seed=m.stream_seed,
                                                  url=self.private_url, on_execution=self._execution)
            self.private.start()
        m.attach_streams(self.public, self.private)

    def _execution(self, r: dict):
        # Исполнения из приватного потока — в журнал (без ключей и персональных данных).
        self.ENG.j.log("execution", r.get("symbol", ""), side=r.get("side"), price=r.get("execPrice"),
                       qty=r.get("execQty"), fee=r.get("execFee"), exec_type=r.get("execType"),
                       order_id=r.get("orderId"), link_id=r.get("orderLinkId"), ts=r.get("execTime"))

    def stop(self):
        m = market_of(self.ENG.ex)
        if hasattr(m, "attach_streams"):
            m.attach_streams(None, None)
        for st in (self.private, self.public):
            if st is not None:
                st.stop(3)

    def status(self) -> dict:
        return {"enabled": self.enabled,
                "public": self.public.status() if self.public else None,
                "private": self.private.status() if self.private else None}


STREAMS = web.AppKey("bybit_streams", Streams)


def register_routes(app: web.Application, S, ENG, *, public_url: str | None = None,
                    private_url: str | None = None, verify=None) -> Streams:
    streams = Streams(S, ENG, public_url, private_url)
    app[STREAMS] = streams
    if verify is None:
        from .webapp import verify_init_data as verify
    cache: dict = {}

    async def startup(_app):
        await asyncio.to_thread(streams.start)

    async def cleanup(_app):
        await asyncio.to_thread(streams.stop)

    app.on_startup.append(startup)
    app.on_cleanup.append(cleanup)

    async def part(name, symbol, ttl, fn, *args):
        key = (name, symbol)
        item = cache.get(key)
        if item and item[0] > time.monotonic():
            return item[1]
        value = await asyncio.to_thread(fn, *args)
        if len(cache) > 256:
            cache.clear()
        cache[key] = (time.monotonic() + ttl, value)
        return value

    async def info(request):
        symbol = terminal.symbol_of(request.query.get("symbol"))
        m = market_of(ENG.ex)
        out, errors = {"symbol": symbol, "server_ts": int(time.time() * 1000)}, {}
        jobs = {
            "ticker": part("ticker", symbol, 1, lambda: short_ticker(m.ticker(symbol))),
            "instrument": part("instrument", symbol, 300, lambda: instrument_info(m.instrument(symbol))),
            "funding_history": part("funding", symbol, 60, m.funding_history, symbol, 24),
            "open_interest": part("oi", symbol, 60, m.open_interest, symbol, "1h", 24),
            "long_short": part("ls", symbol, 60, m.long_short_ratio, symbol, "1h", 24),
        }
        results = await asyncio.gather(*jobs.values(), return_exceptions=True)
        for name, res in zip(jobs, results):
            if isinstance(res, Exception):
                log.info("market info %s %s: %s", name, symbol, res)
                errors[name] = "нет данных от Bybit"
            else:
                out[name] = res
        out["live"] = bool(out.get("ticker", {}).get("source") == "ws")
        if errors:
            out["errors"] = errors
        return web.json_response(out)

    async def status(_request):
        return web.json_response(streams.status())

    sockets: set = set()

    async def live_socket(request):
        try:
            origin = urlsplit(request.headers.get("Origin", ""))
            if origin.netloc != request.host or origin.scheme not in {"https", "http"}:
                return web.Response(status=403)
        except ValueError:
            return web.Response(status=403)
        if len(sockets) >= 24:
            return web.Response(status=503)
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=8192)
        if not ws.can_prepare(request).ok:
            return web.Response(status=400)
        sockets.add(ws)
        try:
            await ws.prepare(request)
            msg = await ws.receive(timeout=3)
            if msg.type != WSMsgType.TEXT:
                return ws
            hello = json.loads(msg.data)
            if not isinstance(hello, dict) or not isinstance(hello.get("init"), str):
                return ws
            user = verify(hello["init"], S.telegram_token)
            if not user or user["id"] not in S.allowed_user_ids:
                await ws.close(code=1008)
                return ws
            raw = hello.get("symbols")
            if not isinstance(raw, list) or not 1 <= len(raw) <= 20:
                raise terminal.InputError("symbols")
            symbols = list(dict.fromkeys(terminal.symbol_of(s) for s in raw))
            interval = hello.get("interval")
            interval = interval if interval in bybit_ws.INTERVALS else None
            pub = streams.public
            if pub is None:
                await ws.send_json({"type": "unavailable"})
                await ws.close(code=1013)
                return ws
            for s in symbols:
                pub.watch(s, interval if s == symbols[0] else None)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 300   # как /market-stream: длинные сессии переоткрываются с новой подписью
            sent: dict = {}
            sent_bar = None
            was_live = None
            while loop.time() < deadline:
                changed = {}
                for s in symbols:
                    t = pub.ticker(s)
                    if t:
                        row = short_ticker(t)
                        if sent.get(s) != row:
                            changed[s] = sent[s] = row
                live = pub.healthy()
                if live != was_live and not live:
                    await asyncio.wait_for(ws.send_json({"type": "unavailable"}), 3)
                    sent.clear()
                was_live = live
                if changed:
                    await asyncio.wait_for(ws.send_json({"type": "tickers", "data": changed,
                                                         "server_ts": int(time.time() * 1000)}), 3)
                if interval:
                    bar = pub.kline(symbols[0], interval)
                    if bar and bar != sent_bar:
                        sent_bar = bar
                        await asyncio.wait_for(ws.send_json({"type": "kline", "symbol": symbols[0],
                                                             "interval": interval, "bar": bar}), 3)
                try:
                    msg = await ws.receive(timeout=0.25)
                except (TimeoutError, asyncio.TimeoutError):
                    continue
                if msg.type in {WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR}:
                    break
                await ws.close(code=1008)   # после выбора пар команды не принимаются
                break
        except (ValueError, TypeError, TimeoutError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            sockets.discard(ws)
            if ws.prepared and not ws.closed:
                await ws.close()
        return ws

    async def close_sockets(_app):
        await asyncio.gather(*(s.close(code=1001) for s in list(sockets)), return_exceptions=True)

    app.on_shutdown.append(close_sockets)
    app.router.add_get("/api/market/info", info)
    app.router.add_get("/api/stream/status", status)
    app.router.add_get("/live-stream", live_socket)
    return streams

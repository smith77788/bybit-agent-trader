"""Встроенный обмен (своп) криптовалют — только non-custodial (зона `swap`).

Модель: приложение опрашивает несколько внешних провайдеров/агрегаторов обмена, показывает лучшую цену, а сам
обмен идёт НАПРЯМУЮ между кошельком пользователя и провайдером. Средства никогда не проходят через кошельки
проекта: у нас нет адресов приёма, мы не храним и не пересылаем монеты, не держим ключей пользователя.
Доход — партнёрская (реферальная) комиссия, которую провайдер платит из своей маржи по нашему партнёрскому id.

Custodial-ветки (приём монет на наши адреса) здесь нет и быть не должно: агрегатор отказывается регистрировать
провайдера с `custodial = True`, а ответ `prepare` проверяется на отсутствие наших адресов.

Реальные провайдеры — в `swap_providers.py` (LI.FI без ключа; ChangeNOW и Exolix — при наличии партнёрских
ключей). Демо-провайдеры (`demo = True`, курс от цены Bybit с выдуманной комиссией, без адресов) включаются
переменной `SWAP_DEMO=1` — для локальной проверки без сети.

Эндпоинты регистрируются из bot.py (`swap.register_routes(app, ENG)`), не трогая webapp.py. Подпись Telegram
проверяет общий middleware build_app.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import asdict, dataclass, field

from aiohttp import web

log = logging.getLogger(__name__)

QUOTE_TIMEOUT_S = 6.0
CACHE_S = 10.0


@dataclass(frozen=True)
class Asset:
    code: str
    name: str
    network: str
    address: str  # регулярное выражение формата адреса в этой сети

    def valid_address(self, raw: str) -> bool:
        return bool(re.fullmatch(self.address, raw or ""))


_EVM = r"0x[0-9a-fA-F]{40}"
_B58 = "[1-9A-HJ-NP-Za-km-z]"
ASSETS: dict[str, Asset] = {a.code: a for a in (
    Asset("BTC", "Bitcoin", "Bitcoin", rf"(bc1[02-9ac-hj-np-z]{{11,71}}|[13]{_B58}{{25,34}})"),
    Asset("ETH", "Ethereum", "Ethereum (ERC20)", _EVM),
    Asset("USDT", "Tether", "Tron (TRC20)", rf"T{_B58}{{33}}"),
    Asset("USDC", "USD Coin", "Ethereum (ERC20)", _EVM),
    Asset("SOL", "Solana", "Solana", rf"{_B58}{{32,44}}"),
    Asset("BNB", "BNB", "BNB Smart Chain (BEP20)", _EVM),
    Asset("TON", "Toncoin", "TON", r"(EQ|UQ)[A-Za-z0-9_-]{46}"),
    Asset("TRX", "TRON", "Tron", rf"T{_B58}{{33}}"),
    Asset("XRP", "XRP", "XRP Ledger", rf"r{_B58}{{24,34}}"),
    Asset("LTC", "Litecoin", "Litecoin", rf"(ltc1[02-9ac-hj-np-z]{{11,71}}|[LM3]{_B58}{{26,33}})"),
    Asset("DOGE", "Dogecoin", "Dogecoin", rf"[DA9]{_B58}{{25,34}}"),
)}

# Опорные цены в USD на случай, если рынок недоступен (демо-режим без сети). Только для демо-котировок.
FALLBACK_USD = {"BTC": 95000.0, "ETH": 3500.0, "USDT": 1.0, "USDC": 1.0, "SOL": 180.0, "BNB": 650.0,
                "TON": 5.5, "TRX": 0.25, "XRP": 2.2, "LTC": 100.0, "DOGE": 0.35}
STABLE = {"USDT", "USDC"}


class SwapError(Exception):
    """Отказ с понятным пользователю текстом и HTTP-статусом."""

    def __init__(self, text: str, status: int = 400):
        super().__init__(text)
        self.status = status


@dataclass
class SwapRequest:
    src: str
    dst: str
    amount: float  # сколько монет src отдаёт пользователь


@dataclass
class Quote:
    provider: str
    name: str
    kind: str  # "dex" — сделка подписывается в кошельке пользователя; "instant" — пользователь сам шлёт провайдеру
    amount_in: float
    amount_out: float  # сколько получит пользователь после всех комиссий провайдера и сети
    rate: float  # dst за 1 src, эффективный
    fee_pct: float | None  # комиссия провайдера, %; None — уже включена в курс (так у мгновенных обменников)
    network_fee: float | None  # в монетах dst, вычтена из amount_out; None — неизвестна/включена
    eta_min: int
    fixed_rate: bool
    min_amount: float
    demo: bool
    best: bool = False
    gas_usd: float | None = None  # газ, который отправитель платит сам из кошелька (DEX/мосты)


@dataclass
class Handoff:
    """Что пользователь делает дальше — всегда напрямую с провайдером."""

    provider: str
    kind: str
    payout_address: str  # адрес пользователя, куда провайдер пришлёт dst
    refund_address: str | None
    deposit_address: str | None  # адрес ПРОВАЙДЕРА (instant) — никогда не наш; в демо всегда None
    redirect_url: str | None  # страница провайдера / deeplink кошелька
    steps: list[str] = field(default_factory=list)
    demo: bool = True
    deposit_extra_id: str | None = None  # memo/tag к адресу провайдера, если сеть его требует
    order_id: str | None = None  # номер заявки у провайдера
    status_url: str | None = None  # страница статуса заявки у провайдера
    transaction: dict | None = None  # готовая к подписи транзакция (DEX): пользователь подписывает её сам


class SwapProvider:
    """Общий интерфейс провайдера обмена. Подкласс задаёт id/name/kind и реализует quote/prepare."""

    id = "base"
    name = "Провайдер"
    kind = "instant"
    demo = False
    custodial = False  # True запрещено: агрегатор такого провайдера не примет

    def supports(self, src: str, dst: str) -> bool:
        return src in ASSETS and dst in ASSETS and src != dst

    async def quote(self, req: SwapRequest) -> Quote:
        raise NotImplementedError

    async def prepare(self, req: SwapRequest, payout: str, refund: str | None) -> Handoff:
        raise NotImplementedError


class MockProvider(SwapProvider):
    """Демо-провайдер: курс от рыночной цены с выдуманными спредом/комиссией. Адресов не выдаёт."""

    demo = True

    def __init__(self, pid, name, kind, *, fee_pct, spread_bps, net_fee_usd, eta_min, fixed, min_usd,
                 price, coins=None, delay=0.0):
        self.id, self.name, self.kind = pid, name, kind
        self.fee_pct, self.spread_bps, self.net_fee_usd = fee_pct, spread_bps, net_fee_usd
        self.eta_min, self.fixed, self.min_usd = eta_min, fixed, min_usd
        self.price, self.coins, self.delay = price, coins, delay

    def supports(self, src, dst):
        ok = super().supports(src, dst)
        return ok and (self.coins is None or (src in self.coins and dst in self.coins))

    async def quote(self, req):
        if self.delay:
            await asyncio.sleep(self.delay)
        p_src, p_dst = await asyncio.to_thread(self.price, req.src), await asyncio.to_thread(self.price, req.dst)
        min_amount = self.min_usd / p_src
        gross = req.amount * p_src / p_dst
        keep = 1 - self.fee_pct / 100 - self.spread_bps / 1e4
        net_fee = self.net_fee_usd / p_dst
        out = gross * keep - net_fee
        if req.amount < min_amount or out <= 0:
            raise SwapError(f"минимум {min_amount:.6g} {req.src}")
        return Quote(self.id, self.name, self.kind, req.amount, out, out / req.amount, self.fee_pct, net_fee,
                     self.eta_min, self.fixed, min_amount, True)

    async def prepare(self, req, payout, refund):
        if self.kind == "dex":
            steps = ["Откройте свой кошелёк через кнопку провайдера.",
                     f"Проверьте сумму и подпишите транзакцию обмена {req.src} → {req.dst} в кошельке.",
                     f"{req.dst} придут на ваш адрес напрямую из смарт-контракта провайдера."]
        else:
            steps = [f"Провайдер выдаст свой адрес для {req.amount:g} {req.src} — отправьте монеты со своего кошелька.",
                     f"Провайдер обменяет и пришлёт {req.dst} на ваш адрес.",
                     "Если обмен не состоится, провайдер вернёт монеты на адрес возврата."]
        steps.append("Демо: реальный провайдер не подключён, адрес и ссылка не выдаются — ничего не отправляйте.")
        return Handoff(self.id, self.kind, payout, refund, None, None, steps, True)


class Aggregator:
    """Опрашивает провайдеров параллельно, собирает котировки и отмечает лучшую."""

    def __init__(self, providers: list[SwapProvider]):
        for p in providers:
            if p.custodial:
                raise ValueError(f"{p.id}: custodial-провайдеры запрещены — средства не должны идти через нас")
        self.providers = {p.id: p for p in providers}
        self._cache: dict[tuple, tuple[float, dict]] = {}

    @property
    def demo(self) -> bool:
        return all(p.demo for p in self.providers.values())

    @staticmethod
    def request(src, dst, amount) -> SwapRequest:
        src, dst = str(src or "").upper().strip(), str(dst or "").upper().strip()
        if src not in ASSETS or dst not in ASSETS:
            raise SwapError("Монета не поддерживается")
        if src == dst:
            raise SwapError("Выберите разные монеты")
        try:
            value = float(str(amount).replace(",", ".").strip())
        except (TypeError, ValueError):
            raise SwapError("Сумма: нужно число") from None
        if not (value == value) or value <= 0 or value > 1e9:
            raise SwapError("Сумма вне допустимого диапазона")
        return SwapRequest(src, dst, value)

    async def quotes(self, req: SwapRequest) -> dict:
        key = (req.src, req.dst, req.amount)
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_S:
            return hit[1]
        active = [p for p in self.providers.values() if p.supports(req.src, req.dst)]

        async def ask(p):
            try:
                return await asyncio.wait_for(p.quote(req), QUOTE_TIMEOUT_S)
            except SwapError as e:
                return {"provider": p.id, "name": p.name, "error": str(e)}
            except asyncio.TimeoutError:
                return {"provider": p.id, "name": p.name, "error": "не ответил вовремя"}
            except Exception:
                log.exception("swap quote %s", p.id)
                return {"provider": p.id, "name": p.name, "error": "временно недоступен"}

        got = await asyncio.gather(*(ask(p) for p in active))
        quotes = sorted((q for q in got if isinstance(q, Quote)), key=lambda q: -q.amount_out)
        if quotes:
            quotes[0].best = True
        result = {"from": req.src, "to": req.dst, "amount": req.amount, "demo": self.demo,
                  "quotes": [asdict(q) for q in quotes], "unavailable": [x for x in got if isinstance(x, dict)],
                  "ttl": int(CACHE_S), "ts": int(time.time())}
        self._cache = {k: v for k, v in self._cache.items() if time.monotonic() - v[0] < CACHE_S}
        self._cache[key] = (time.monotonic(), result)
        return result

    async def prepare(self, pid: str, req: SwapRequest, payout: str, refund: str | None) -> dict:
        p = self.providers.get(str(pid or ""))
        if not p or not p.supports(req.src, req.dst):
            raise SwapError("Провайдер не найден для этой пары")
        dst, src = ASSETS[req.dst], ASSETS[req.src]
        payout, refund = str(payout or "").strip(), (str(refund or "").strip() or None)
        if not dst.valid_address(payout):
            raise SwapError(f"Адрес получения не похож на адрес {dst.code} в сети {dst.network}")
        if refund and not src.valid_address(refund):
            raise SwapError(f"Адрес возврата не похож на адрес {src.code} в сети {src.network}")
        quote = await p.quote(req)
        hand = await p.prepare(req, payout, refund)
        if hand.payout_address != payout or (hand.deposit_address and hand.deposit_address in OUR_ADDRESSES):
            raise SwapError("Провайдер вернул чужой адрес — обмен остановлен", 502)
        return {"quote": asdict(quote), "handoff": asdict(hand), "non_custodial": True}


# У проекта нет и не должно быть адресов приёма. Множество пустое намеренно — проверка в prepare на будущее.
OUR_ADDRESSES: frozenset[str] = frozenset()


def market_price(ENG):
    """Цена монеты в USD: Bybit (через движок, кэш 15 с), иначе опорная таблица."""
    cache: dict[str, tuple[float, float]] = {}

    def price(coin: str) -> float:
        if coin in STABLE:
            return 1.0
        hit = cache.get(coin)
        if hit and time.monotonic() - hit[0] < 15:
            return hit[1]
        try:
            value = float(ENG.ex.last_price(f"{coin}USDT"))
        except Exception:
            value = 0.0
        value = value if value > 0 else FALLBACK_USD[coin]
        cache[coin] = (time.monotonic(), value)
        return value
    return price


def demo_providers(price) -> list[SwapProvider]:
    """Демо-провайдеры без сети: для локальной проверки и тестов."""
    return [
        MockProvider("demo-dex", "Демо DEX-агрегатор", "dex", fee_pct=0.25, spread_bps=15, net_fee_usd=1.5,
                     eta_min=2, fixed=False, min_usd=10, price=price,
                     coins={"ETH", "USDT", "USDC", "BNB", "SOL"}),
        MockProvider("demo-instant", "Демо мгновенный обмен", "instant", fee_pct=0.5, spread_bps=20, net_fee_usd=0.8,
                     eta_min=15, fixed=False, min_usd=5, price=price),
        MockProvider("demo-fixed", "Демо фикс-курс", "instant", fee_pct=0.9, spread_bps=10, net_fee_usd=0.5,
                     eta_min=20, fixed=True, min_usd=20, price=price),
    ]


def build_providers(ENG, env=None) -> list[SwapProvider]:
    """Реальные провайдеры по переменным окружения (+ демо при SWAP_DEMO=1)."""
    import os

    from . import swap_providers

    env = os.environ if env is None else env
    out = swap_providers.from_env(env)
    if env.get("SWAP_DEMO", "").strip() in ("1", "true", "yes") or not out:
        out += demo_providers(market_price(ENG))
    return out


def register_routes(app, ENG, providers: list[SwapProvider] | None = None) -> Aggregator:
    agg = Aggregator(providers if providers is not None else build_providers(ENG))

    async def close_clients(_app):
        for p in agg.providers.values():
            closer = getattr(p, "close", None)
            if closer:
                await closer()
    app.on_cleanup.append(close_clients)

    def endpoint(fn):
        async def handler(request):
            try:
                return web.json_response(await fn(request))
            except SwapError as e:
                return web.json_response({"error": str(e)}, status=e.status)
        return handler

    @endpoint
    async def assets(request):
        return {"demo": agg.demo, "non_custodial": True,
                "assets": [{"code": a.code, "name": a.name, "network": a.network} for a in ASSETS.values()],
                "providers": [{"id": p.id, "name": p.name, "kind": p.kind, "demo": p.demo}
                              for p in agg.providers.values()]}

    @endpoint
    async def quotes(request):
        q = request.query
        return await agg.quotes(agg.request(q.get("from"), q.get("to"), q.get("amount")))

    @endpoint
    async def prepare(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            raise SwapError("Ожидается объект")
        req = agg.request(body.get("from"), body.get("to"), body.get("amount"))
        provider_id = str(body.get("provider") or "")
        provider = agg.providers.get(provider_id)
        # Creating a handoff can send addresses or create an order with a third party.
        # Read-only quotes and simulated handoffs remain available in Paper.
        mode = getattr(getattr(ENG, "s", None), "mode", None)
        if provider is not None and provider.demo is not True and mode not in ("testnet", "live"):
            raise SwapError("В демо-режиме для реального обмена доступны только котировки", 409)
        return await agg.prepare(provider_id, req, body.get("payout_address"), body.get("refund_address"))

    app.router.add_get("/api/swap/assets", assets)
    app.router.add_get("/api/swap/quotes", quotes)
    app.router.add_post("/api/swap/prepare", prepare)
    return agg

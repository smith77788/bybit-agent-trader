"""Реальные провайдеры обмена для `swap.py` — только non-custodial (зона `swap`).

Каждый провайдер получает монеты НАПРЯМУЮ от пользователя (адрес депозита провайдера или транзакция, которую
пользователь подписывает в своём кошельке) и отправляет результат НАПРЯМУЮ на адрес пользователя. Проект не
получает средства и не выдаёт своих адресов. Доход — партнёрская комиссия, которую провайдер начисляет по
нашему ключу/идентификатору.

Провайдеры и переменные окружения:
- LI.FI (агрегатор DEX и мостов, https://li.quest/v1) — работает без ключа. `LIFI_API_KEY` поднимает лимиты,
  `LIFI_INTEGRATOR` — имя интегратора из портала LI.FI, `LIFI_FEE` — наша доля (0.003 = 0,3%, нужен
  верифицированный интегратор). `SWAP_LIFI=0` выключает.
- ChangeNOW (мгновенный обмен, https://api.changenow.io/v2) — `CHANGENOW_API_KEY` (партнёрский ключ, без него
  провайдер не включается).
- Exolix (мгновенный обмен, https://exolix.com/api/v2) — включён всегда; `EXOLIX_API_KEY` привязывает обмены
  к партнёрскому аккаунту. `SWAP_EXOLIX=0` выключает.
"""
from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal
from urllib.parse import urlencode

import aiohttp

from .swap import SwapError, SwapProvider, Quote, Handoff, SwapRequest

log = logging.getLogger(__name__)

# Монета приложения → сеть/тикер у провайдера. Пары вне карты провайдер не предлагает.
LIFI_CHAIN = {  # chain id LI.FI, символ токена (адрес и decimals берём из /v1/token)
    "BTC": (20000000000001, "BTC"),
    "ETH": (1, "ETH"),
    "USDT": (728126428, "USDT"),  # Tron (TRC20)
    "USDC": (1, "USDC"),
    "SOL": (1151111081099710, "SOL"),
    "BNB": (56, "BNB"),
    "TRX": (728126428, "TRX"),
}
CHANGENOW = {  # (currency, network)
    "BTC": ("btc", "btc"), "ETH": ("eth", "eth"), "USDT": ("usdt", "trx"), "USDC": ("usdc", "eth"),
    "SOL": ("sol", "sol"), "BNB": ("bnb", "bsc"), "TON": ("ton", "ton"), "TRX": ("trx", "trx"),
    "XRP": ("xrp", "xrp"), "LTC": ("ltc", "ltc"), "DOGE": ("doge", "doge"),
}
EXOLIX = {  # (coin, network)
    "BTC": ("BTC", "BTC"), "ETH": ("ETH", "ETH"), "USDT": ("USDT", "TRX"), "USDC": ("USDC", "ETH"),
    "SOL": ("SOL", "SOL"), "BNB": ("BNB", "BSC"), "TON": ("TON", "TON"), "TRX": ("TRX", "TRX"),
    "XRP": ("XRP", "XRP"), "LTC": ("LTC", "LTC"), "DOGE": ("DOGE", "DOGE"),
}


def _f(v, default=None):
    try:
        out = float(v)
        return out if out == out else default
    except (TypeError, ValueError):
        return default


def _amount(x: float) -> str:
    """Сумма строкой без экспоненты (провайдеры не принимают 1e-05)."""
    return format(Decimal(str(x)).normalize(), "f")


class HttpProvider(SwapProvider):
    """Общая часть: одна aiohttp-сессия на провайдера, понятные ошибки."""

    base = ""
    timeout_s = 8.0

    def __init__(self, base: str | None = None):
        self.base = (base or self.base).rstrip("/")
        self._session: aiohttp.ClientSession | None = None

    def headers(self) -> dict:
        return {"Accept": "application/json"}

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout_s),
                                                  headers=self.headers())
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    async def call(self, method: str, path: str, *, params=None, json=None):
        """Возвращает (status, body). Сетевые сбои → SwapError «временно недоступен»."""
        try:
            s = await self.session()
            async with s.request(method, self.base + path, params=params, json=json) as r:
                try:
                    body = await r.json(content_type=None)
                except Exception:
                    body = {}
                return r.status, body
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            log.warning("swap %s %s: %s", self.id, path, e)
            raise SwapError("временно недоступен", 502) from None

    @staticmethod
    def message(body, default="временно недоступен") -> str:
        if isinstance(body, dict):
            for k in ("message", "error", "msg"):
                if isinstance(body.get(k), str) and body[k].strip():
                    return body[k].strip()[:160]
        return default


class LiFi(HttpProvider):
    """Агрегатор DEX и мостов. Пользователь подписывает транзакцию в своём кошельке, монеты идут из него напрямую
    в контракт LI.FI и на адрес получения. Котировка без адреса — POST /v1/advanced/routes."""

    id, name, kind = "lifi", "LI.FI", "dex"
    base = "https://li.quest/v1"
    TOKEN_TTL = 3600

    def __init__(self, api_key="", integrator="", fee: float | None = None, base=None):
        super().__init__(base)
        self.api_key, self.integrator, self.fee = api_key, integrator or "bybit-agent-trader", fee
        self._tokens: dict[str, tuple[float, dict]] = {}

    def headers(self):
        h = super().headers()
        if self.api_key:
            h["x-lifi-api-key"] = self.api_key
        return h

    def supports(self, src, dst):
        return super().supports(src, dst) and src in LIFI_CHAIN and dst in LIFI_CHAIN

    async def token(self, code: str) -> dict:
        hit = self._tokens.get(code)
        if hit and time.monotonic() - hit[0] < self.TOKEN_TTL:
            return hit[1]
        chain, symbol = LIFI_CHAIN[code]
        status, body = await self.call("GET", "/token", params={"chain": chain, "token": symbol})
        if isinstance(body, list):
            body = body[0] if body else {}
        if status != 200 or not isinstance(body, dict) or "address" not in body or "decimals" not in body:
            raise SwapError(self.message(body, f"{code} не найден"), 502)
        self._tokens[code] = (time.monotonic(), body)
        return body

    def options(self) -> dict:
        opt = {"integrator": self.integrator, "order": "CHEAPEST", "slippage": 0.005}
        if self.fee:
            opt["fee"] = self.fee
        return opt

    async def quote(self, req: SwapRequest) -> Quote:
        src, dst = await asyncio.gather(self.token(req.src), self.token(req.dst))
        units = int(Decimal(str(req.amount)) * (Decimal(10) ** int(src["decimals"])))
        if units <= 0:
            raise SwapError("сумма слишком мала")
        status, body = await self.call("POST", "/advanced/routes", json={
            "fromChainId": src["chainId"], "toChainId": dst["chainId"], "fromTokenAddress": src["address"],
            "toTokenAddress": dst["address"], "fromAmount": str(units), "options": self.options()})
        routes = body.get("routes") if isinstance(body, dict) else None
        if status != 200 or not routes:
            raise SwapError(self.message(body, "нет маршрута для этой суммы"))
        r = routes[0]
        out = int(r["toAmount"]) / 10 ** int(r.get("toToken", dst).get("decimals", dst["decimals"]))
        fees_usd = sum(_f(c.get("amountUSD"), 0) for st in r.get("steps", [])
                       for c in (st.get("estimate") or {}).get("feeCosts") or [])
        in_usd = _f(r.get("fromAmountUSD"), 0)
        eta = sum(_f((st.get("estimate") or {}).get("executionDuration"), 0) for st in r.get("steps", []))
        return Quote(self.id, self.name, self.kind, req.amount, out, out / req.amount,
                     round(fees_usd / in_usd * 100, 3) if in_usd else None, None, max(1, round(eta / 60)),
                     False, 0.0, False, gas_usd=_f(r.get("gasCostUSD")))

    async def prepare(self, req, payout, refund):
        if not refund:
            raise SwapError("Для DEX нужен адрес вашего кошелька-отправителя: с него подписывается обмен")
        src, dst = await asyncio.gather(self.token(req.src), self.token(req.dst))
        units = int(Decimal(str(req.amount)) * (Decimal(10) ** int(src["decimals"])))
        params = {"fromChain": src["chainId"], "toChain": dst["chainId"], "fromToken": src["address"],
                  "toToken": dst["address"], "fromAmount": str(units), "fromAddress": refund, "toAddress": payout,
                  **{k: v for k, v in self.options().items() if k != "order"}}
        status, body = await self.call("GET", "/quote", params=params)
        if status != 200 or not isinstance(body, dict) or not body.get("transactionRequest"):
            raise SwapError(self.message(body, "LI.FI не построил транзакцию"))
        if str((body.get("action") or {}).get("toAddress") or payout).lower() != payout.lower():
            raise SwapError("Провайдер вернул чужой адрес получения — обмен остановлен", 502)
        link = "https://jumper.exchange/?" + urlencode({
            "fromChain": src["chainId"], "fromToken": src["address"], "toChain": dst["chainId"],
            "toToken": dst["address"], "fromAmount": _amount(req.amount)})
        steps = ["Откройте обмен в своём кошельке по кнопке ниже (Jumper — интерфейс LI.FI) и подключите кошелёк "
                 "с адреса-отправителя.",
                 f"Проверьте сумму и подпишите транзакцию {req.src} → {req.dst}. Газ сети платится из кошелька.",
                 f"{req.dst} придут на ваш адрес напрямую — приложение средства не получает."]
        return Handoff(self.id, self.kind, payout, refund, None, link, steps, False,
                       order_id=body.get("id"), transaction=body["transactionRequest"])


class ChangeNow(HttpProvider):
    """Мгновенный обмен: провайдер выдаёт СВОЙ адрес депозита, пользователь шлёт туда монеты со своего кошелька,
    провайдер присылает результат на адрес пользователя."""

    id, name, kind = "changenow", "ChangeNOW", "instant"
    base = "https://api.changenow.io/v2"

    def __init__(self, api_key: str, base=None):
        super().__init__(base)
        self.api_key = api_key

    def headers(self):
        return {**super().headers(), "x-changenow-api-key": self.api_key}

    def supports(self, src, dst):
        return super().supports(src, dst) and src in CHANGENOW and dst in CHANGENOW

    def pair(self, req) -> dict:
        (fc, fn), (tc, tn) = CHANGENOW[req.src], CHANGENOW[req.dst]
        return {"fromCurrency": fc, "toCurrency": tc, "fromNetwork": fn, "toNetwork": tn, "flow": "standard"}

    async def quote(self, req):
        pair = self.pair(req)
        (s1, est), (s2, mn) = await asyncio.gather(
            self.call("GET", "/exchange/estimated-amount", params={**pair, "fromAmount": _amount(req.amount),
                                                                   "type": "direct"}),
            self.call("GET", "/exchange/min-amount", params=pair))
        min_amount = _f(mn.get("minAmount"), 0.0) if s2 == 200 and isinstance(mn, dict) else 0.0
        if min_amount and req.amount < min_amount:
            raise SwapError(f"минимум {min_amount:.6g} {req.src}")
        out = _f(est.get("toAmount")) if s1 == 200 and isinstance(est, dict) else None
        if not out or out <= 0:
            raise SwapError(self.message(est, "нет котировки для этой суммы"))
        eta = str(est.get("transactionSpeedForecast") or "")
        eta_min = int(_f(eta.split("-")[-1], 20)) if eta else 20
        return Quote(self.id, self.name, self.kind, req.amount, out, out / req.amount, None, None, eta_min,
                     False, min_amount, False)

    async def prepare(self, req, payout, refund):
        body = {**self.pair(req), "fromAmount": _amount(req.amount), "address": payout, "type": "direct"}
        if refund:
            body["refundAddress"] = refund
        status, r = await self.call("POST", "/exchange", json=body)
        if status not in (200, 201) or not isinstance(r, dict) or not r.get("payinAddress"):
            raise SwapError(self.message(r, "ChangeNOW не создал заявку"))
        if r.get("payoutAddress") and r["payoutAddress"] != payout:
            raise SwapError("Провайдер вернул чужой адрес получения — обмен остановлен", 502)
        oid = str(r.get("id") or "")
        steps = [f"Отправьте ровно {_amount(req.amount)} {req.src} со своего кошелька на адрес ChangeNOW ниже.",
                 f"ChangeNOW обменяет и пришлёт {req.dst} на ваш адрес. Статус — по ссылке заявки.",
                 "Если обмен не состоится, ChangeNOW вернёт монеты на адрес возврата."]
        return Handoff(self.id, self.kind, payout, refund, r["payinAddress"], None, steps, False,
                       deposit_extra_id=r.get("payinExtraId") or None, order_id=oid or None,
                       status_url=f"https://changenow.io/exchange/txs/{oid}" if oid else None)


class Exolix(HttpProvider):
    """Мгновенный обмен Exolix: та же схема, что у ChangeNOW (свой адрес депозита провайдера)."""

    id, name, kind = "exolix", "Exolix", "instant"
    base = "https://exolix.com/api/v2"

    def __init__(self, api_key: str = "", base=None):
        super().__init__(base)
        self.api_key = api_key

    def headers(self):
        h = {**super().headers(), "Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = self.api_key
        return h

    def supports(self, src, dst):
        return super().supports(src, dst) and src in EXOLIX and dst in EXOLIX

    def pair(self, req) -> dict:
        (fc, fn), (tc, tn) = EXOLIX[req.src], EXOLIX[req.dst]
        return {"coinFrom": fc, "networkFrom": fn, "coinTo": tc, "networkTo": tn, "rateType": "float"}

    async def quote(self, req):
        status, r = await self.call("GET", "/rate", params={**self.pair(req), "amount": _amount(req.amount)})
        r = r if isinstance(r, dict) else {}
        min_amount = _f(r.get("minAmount"), 0.0)
        if min_amount and req.amount < min_amount:
            raise SwapError(f"минимум {min_amount:.6g} {req.src}")
        out = _f(r.get("toAmount"))
        if status != 200 or not out or out <= 0:
            raise SwapError(self.message(r, "нет котировки для этой суммы"))
        return Quote(self.id, self.name, self.kind, req.amount, out, out / req.amount, None, None, 20, False,
                     min_amount, False)

    async def prepare(self, req, payout, refund):
        body = {**self.pair(req), "amount": _amount(req.amount), "withdrawalAddress": payout}
        if refund:
            body["refundAddress"] = refund
        status, r = await self.call("POST", "/transactions", json=body)
        if status not in (200, 201) or not isinstance(r, dict) or not r.get("depositAddress"):
            raise SwapError(self.message(r, "Exolix не создал заявку"))
        if r.get("withdrawalAddress") and r["withdrawalAddress"] != payout:
            raise SwapError("Провайдер вернул чужой адрес получения — обмен остановлен", 502)
        oid = str(r.get("id") or "")
        steps = [f"Отправьте ровно {_amount(req.amount)} {req.src} со своего кошелька на адрес Exolix ниже.",
                 f"Exolix обменяет и пришлёт {req.dst} на ваш адрес. Статус — по ссылке заявки.",
                 "Если обмен не состоится, Exolix вернёт монеты на адрес возврата."]
        return Handoff(self.id, self.kind, payout, refund, r["depositAddress"], None, steps, False,
                       deposit_extra_id=r.get("depositExtraId") or None, order_id=oid or None,
                       status_url=f"https://exolix.com/transaction/{oid}" if oid else None)


def from_env(env) -> list[SwapProvider]:
    off = lambda name: str(env.get(name, "1")).strip().lower() in ("0", "false", "no", "off")  # noqa: E731
    out: list[SwapProvider] = []
    if not off("SWAP_LIFI"):
        out.append(LiFi(env.get("LIFI_API_KEY", ""), env.get("LIFI_INTEGRATOR", ""), _f(env.get("LIFI_FEE"))))
    if env.get("CHANGENOW_API_KEY"):
        out.append(ChangeNow(env["CHANGENOW_API_KEY"]))
    if not off("SWAP_EXOLIX"):
        out.append(Exolix(env.get("EXOLIX_API_KEY", "")))
    return out

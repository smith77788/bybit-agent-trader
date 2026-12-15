"""Read-only Bybit desk. Adapted from @51bodila's desk/judge.py and laws.py.
The optional OpenAI opinion receives only public indicators. No account or order tools.
"""
from __future__ import annotations

import json
import math
import os
import time
from typing import Literal

import aiohttp
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .. import agents
from .rules import combine, continuous


def snapshot(ex, symbol, interval, minutes, fee_bps):
    bars = ex.candles(symbol, interval, 401)
    step = minutes * 60000
    now = time.time()
    bars = [b for b in bars if b.ts + step <= now * 1000][-400:]
    if len(bars) < 250 or not continuous(bars, step) or bars[-1].ts + 2 * step <= now * 1000:
        raise ValueError("Для разбора нужны свежие закрытые свечи без пропусков")
    reg = agents.detect_regime(bars)
    sig, note, snap = agents.strategist(symbol, bars, reg.regime)
    book = ex.orderbook(symbol, 25)
    try:
        bids, asks = [[(float(p), float(q)) for p, q in book[side][:10]] for side in ("b", "a")]
        bid, ask = bids[0][0], asks[0][0]
        if (not all(math.isfinite(v) and v > 0 for row in bids + asks for v in row)
                or ask <= bid or (book.get("ts") and abs(time.time() - float(book["ts"]) / 1000) > 15)):
            raise ValueError
    except (KeyError, IndexError, ValueError, TypeError):
        raise ValueError("Стакан недоступен или устарел") from None
    buy = sum(p * q for p, q in bids)
    sell = sum(p * q for p, q in asks)
    spread = (ask - bid) / ((bid + ask) / 2) * 10000
    share = buy / (buy + sell)
    reasons = []
    if not sig:
        reasons.append(note)
    if spread > 10:
        reasons.append("Спред больше 10 базисных пунктов")
    if snap.atr <= 0 or not bars[-1].volume:
        reasons.append("Недостаточно данных о волатильности или объёме")
    idea = None
    if sig:
        price = ask if sig.side == "Buy" else bid
        sign = 1 if sig.side == "Buy" else -1
        loss = sign * (price - sig.stop) + (price + sig.stop) * fee_bps / 1e4
        gain = sign * (sig.t2 - price) - (price + sig.t2) * fee_bps / 1e4
        if abs(price - sig.entry) > snap.atr * .5:
            reasons.append("Цена ушла дальше половины ATR от точки входа")
        if sign * (price - sig.stop) <= 0 or gain <= 0 or gain < 1.5 * loss:
            reasons.append("После комиссий отношение прибыли к риску ниже 1,5")
        idea = dict(side=sig.side, stop=sig.stop, target=sig.t2, entry=price,
                    rr=gain / loss if loss > 0 else None, thesis=sig.reasons)
    verdict = "NO-GO" if reasons else "GO"
    return dict(symbol=symbol, interval=interval, time=int(now), closed=(bars[-1].ts + step)//1000,
                regime=agents.REGIMES_RU[reg.regime], regime_reason=reg.why,
                close=snap.close, ema50=snap.ema50, ema200=snap.ema200,
                atr=snap.atr, rsi=snap.rsi, change=snap.ret_24*100,
                bid_share=share, bid_value=buy, ask_value=sell, spread=spread,
                levels=min(len(bids), len(asks)), idea=idea, verdict=verdict, reasons=reasons)


class Opinion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bull: str = Field(min_length=1, max_length=450)
    bear: str = Field(min_length=1, max_length=450)
    invalidation: str = Field(min_length=1, max_length=350)
    verdict: Literal["GO", "GO SMALLER", "NO-GO"]


def configured():
    return bool(os.getenv("DESK_OPENAI_MODEL", "").strip() and os.getenv("OPENAI_API_KEY", "").strip())


async def review(data):
    if not configured():
        raise ValueError("Внешний разбор отключён")
    body = dict(model=os.environ["DESK_OPENAI_MODEL"], store=False, max_output_tokens=2500,
                instructions="Разбери данные Bybit по-русски. Дай аргументы за рост и за падение и условие "
                "отмены идеи. Используй только числа из ввода. Без сигнала выбери NO-GO. "
                "Не давай поручений исполнить сделку и не обещай доходность.",
                input=json.dumps(data, ensure_ascii=False, allow_nan=False),
                text={"format": {"type": "json_schema", "name": "review",
                                 "strict": True, "schema": Opinion.model_json_schema()}})
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=55)) as session:
            async with session.post("https://api.openai.com/v1/responses", json=body,
                                    headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
                                    allow_redirects=False) as res:
                if res.status != 200:
                    raise ValueError
                response = await res.json()
        if response.get("status") != "completed":
            raise ValueError
        raw, = [part["text"] for item in response["output"] if item["type"] == "message"
                for part in item["content"] if part["type"] == "output_text"]
        result = Opinion.model_validate_json(raw)
        return dict(**result.model_dump(), final=combine(data["verdict"], result.verdict))
    except (aiohttp.ClientError, TimeoutError, KeyError, ValueError, TypeError, ValidationError):
        raise ValueError("Не получен полный ответ модели. Оценка не подтверждена") from None

"""Команда агентов.

REGIME     определяет режим рынка: calm (тренд), ranging (боковик), nervous (нервный), free_fall (обвал).
STRATEGIST по режиму выбирает стратегию и даёт точку входа, стоп и две цели.
COMMITTEE  (Claude, если задан ANTHROPIC_API_KEY) спорит «бык против медведя» и может только ВЕТО или урезать размер.
RISK       (в risk.py) считает размер и проверяет жёсткие лимиты. Обойти его нельзя: ордер создаётся только через него.

Идеи стратегий взяты как данные из открытых материалов (трендследование по скользящим, торговля от границ
канала, «режимы рынка»); код написан заново.
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass, field
from typing import Literal

from .indicators import Candle, atr, bollinger, efficiency_ratio, ema, returns, rsi, stdev

log = logging.getLogger(__name__)

REGIMES_RU = {"calm": "спокойный тренд", "ranging": "боковик", "nervous": "нервный", "free_fall": "обвал"}


# ---------------------------------------------------------------- REGIME
@dataclass
class RegimeReport:
    regime: str
    raw_last: list[str]
    vol_pct: float
    er: float
    z20: float
    why: str


def _raw_regime(closes: list[float]) -> tuple[str, float, float, float]:
    r = returns(closes)
    if len(r) < 120:
        return "ranging", 0.5, 0.0, 0.0
    win = 24
    vol_now = stdev(r[-win:])
    hist = [stdev(r[i - win:i]) for i in range(max(win, len(r) - 300), len(r) + 1, 4)]
    vol_pct = sum(1 for v in hist if v <= vol_now) / len(hist)
    er = efficiency_ratio(closes, 20)
    ret20 = closes[-1] / closes[-21] - 1
    z20 = ret20 / (vol_now * math.sqrt(20)) if vol_now else 0.0
    if vol_pct >= 0.85 and z20 <= -1.5:
        reg = "free_fall"
    elif vol_pct >= 0.80:
        reg = "nervous"
    elif er >= 0.30:
        reg = "calm"
    else:
        reg = "ranging"
    return reg, vol_pct, er, z20


def detect_regime(candles: list[Candle], confirm_bars: int = 3) -> RegimeReport:
    """Режим меняется только после `confirm_bars` одинаковых сырых оценок подряд (не по одной шумной свече).
    Исключение: обвал подтверждается сразу — в обвал лучше выйти лишний раз, чем опоздать."""
    closes = [c.close for c in candles]
    lookback = 30
    confirmed = None
    raws: list[str] = []
    last = (0.5, 0.0, 0.0)
    for k in range(lookback, 0, -1):
        sub = closes[: len(closes) - k + 1]
        reg, vp, er, z = _raw_regime(sub)
        raws.append(reg)
        last = (vp, er, z)
        if confirmed is None:
            confirmed = reg
        elif reg == "free_fall" or (len(raws) >= confirm_bars and len(set(raws[-confirm_bars:])) == 1):
            confirmed = reg
    vp, er, z = last
    why = (f"волатильность выше {vp:.0%} истории, эффективность тренда ER={er:.2f}, "
           f"движение за 20 свечей {z:+.1f}σ")
    return RegimeReport(confirmed or "ranging", raws[-5:], vp, er, z, why)


# ---------------------------------------------------------------- STRATEGIST
@dataclass
class Signal:
    symbol: str
    side: Literal["Buy", "Sell"]
    strategy: str
    entry: float
    stop: float
    t1: float
    t2: float
    atr: float
    size_mult: float = 1.0
    reasons: list[str] = field(default_factory=list)
    regime: str = ""
    bar_ts: int = 0

    @property
    def risk_per_unit(self) -> float:
        return abs(self.entry - self.stop)

    @property
    def reward_risk(self) -> float:
        return abs(self.t2 - self.entry) / self.risk_per_unit if self.risk_per_unit else 0.0


@dataclass
class Snapshot:
    """Пакет данных о рынке для агентов (только закрытые свечи)."""
    symbol: str
    close: float
    ema20: float
    ema50: float
    ema200: float
    ema50_slope: float
    atr: float
    rsi: float
    bb: tuple[float, float, float]
    ret_24: float
    ret_120: float
    bar_ts: int

    @classmethod
    def build(cls, symbol: str, c: list[Candle]) -> "Snapshot":
        cl = [x.close for x in c]
        e20, e50, e200 = ema(cl, 20), ema(cl, 50), ema(cl, 200)
        a = atr(c, 14)
        rs = rsi(cl, 14)
        return cls(symbol, cl[-1], e20[-1], e50[-1], e200[-1], (e50[-1] - e50[-6]) / e50[-6],
                   a[-1], rs[-1], bollinger(cl, 20, 2.0), cl[-1] / cl[-25] - 1, cl[-1] / cl[-121] - 1, c[-1].ts)


def strategist(symbol: str, candles: list[Candle], regime: str) -> tuple[Signal | None, str, Snapshot]:
    s = Snapshot.build(symbol, candles)
    px, a = s.close, s.atr
    if regime == "free_fall":
        return None, "Режим «обвал»: новые сделки не открываем, только сопровождаем открытые.", s

    if regime in ("calm", "nervous"):
        wide = 3.0 if regime == "nervous" else 2.0
        mult = 0.5 if regime == "nervous" else 1.0
        up = px > s.ema50 > s.ema200 and s.ema50_slope > 0
        dn = px < s.ema50 < s.ema200 and s.ema50_slope < 0
        if up or dn:
            if abs(px - s.ema20) > 2.0 * a:
                return None, "Тренд есть, но цена ушла от EMA20 больше чем на 2 ATR: не догоняем.", s
            side = "Buy" if up else "Sell"
            sgn = 1 if up else -1
            stop = px - sgn * wide * a
            r = abs(px - stop)
            sig = Signal(symbol, side, f"trend_{regime}", px, stop, px + sgn * 1.5 * r, px + sgn * 3.0 * r, a, mult,
                         [f"цена {'выше' if up else 'ниже'} EMA50 и EMA200, EMA50 {'растёт' if up else 'падает'}",
                          f"стоп {wide} ATR, цели 1.5R и 3R" + (", половинный размер (нервный рынок)" if mult < 1 else "")],
                         regime, s.bar_ts)
            return sig, "Трендовый сигнал", s
        return None, "Режим трендовый, но направление не подтверждено EMA50/EMA200.", s

    # ranging: торговля от границ полосы Боллинджера с фильтром RSI
    lo, mid, hi = s.bb
    if px <= lo and s.rsi < 35:
        stop = px - 1.5 * a
        sig = Signal(symbol, "Buy", "range_edge", px, stop, mid, hi, a, 1.0,
                     [f"цена у нижней границы полосы ({lo:.4g}), RSI {s.rsi:.0f}", "цели: середина и верх полосы"],
                     regime, s.bar_ts)
        return sig, "Сигнал от нижней границы боковика", s
    if px >= hi and s.rsi > 65:
        stop = px + 1.5 * a
        sig = Signal(symbol, "Sell", "range_edge", px, stop, mid, lo, a, 1.0,
                     [f"цена у верхней границы полосы ({hi:.4g}), RSI {s.rsi:.0f}", "цели: середина и низ полосы"],
                     regime, s.bar_ts)
        return sig, "Сигнал от верхней границы боковика", s
    return None, "Боковик: цена внутри полосы, ждём границу.", s


# ---------------------------------------------------------------- COMMITTEE (Claude)
COMMITTEE_SYSTEM = """Ты комитет по сделкам крипто-хедж-фонда из трёх ролей: БЫК, МЕДВЕДЬ и СУДЬЯ.
Тебе дают снимок рынка (только посчитанные кодом числа) и предложенную сделку по USDT-перпетуалу Bybit.
Правила:
- Используй только присланные числа. Не выдумывай цены, новости, события или результаты.
- Ты можешь только ОДОБРИТЬ (GO), УРЕЗАТЬ размер (GO_SMALLER) или ОТКЛОНИТЬ (NO_GO). Увеличить размер, сдвинуть стоп
  дальше или поменять направление нельзя: это решает код.
- Если сомневаешься, выбирай GO_SMALLER или NO_GO. Без сделки лучше, чем плохая сделка.
- Пиши кратко и по-русски."""


def _committee_schema():
    from pydantic import BaseModel, Field

    class Verdict(BaseModel):
        bull_case: str = Field(description="2-3 самых сильных аргумента ЗА, кратко")
        bear_case: str = Field(description="2-3 самых сильных аргумента ПРОТИВ, кратко")
        verdict: Literal["GO", "GO_SMALLER", "NO_GO"]
        confidence: float = Field(description="0..1, насколько судья уверен в своём вердикте")
        summary: str = Field(description="одно предложение итога для трейдера")

    return Verdict


@dataclass
class CommitteeResult:
    verdict: str
    size_mult: float
    summary: str
    bull: str = ""
    bear: str = ""
    by_llm: bool = False
    received_verdict: bool = False


def committee(sig: Signal, snap: Snapshot, regime: RegimeReport, funding: float | None,
              enabled: bool, model: str, effort: str) -> CommitteeResult:
    if not enabled:
        return CommitteeResult("GO", 1.0, "Комитет Claude выключен: решают правила и риск-менеджер.")
    try:
        import anthropic
        Verdict = _committee_schema()
        pack = {"symbol": sig.symbol, "regime": regime.regime, "regime_why": regime.why,
                "snapshot": {k: (round(v, 6) if isinstance(v, float) else v) for k, v in asdict(snap).items()},
                "funding_rate_8h": funding,
                "proposed_trade": {"side": sig.side, "strategy": sig.strategy, "entry": sig.entry, "stop": sig.stop,
                                   "target1": sig.t1, "target2": sig.t2, "reward_risk_t2": round(sig.reward_risk, 2),
                                   "rule_reasons": sig.reasons}}
        client = anthropic.Anthropic(max_retries=2, timeout=120)
        resp = client.messages.parse(
            model=model,
            max_tokens=4000,
            output_config={"effort": effort},
            system=COMMITTEE_SYSTEM,
            messages=[{"role": "user", "content": "Данные (JSON):\n" + json.dumps(pack, ensure_ascii=False)}],
            output_format=Verdict,
        )
        if resp.stop_reason == "refusal" or resp.parsed_output is None:
            return CommitteeResult("NO_GO", 0.0, "Claude не дал вердикт, сделка отклонена по умолчанию.", by_llm=True)
        v = resp.parsed_output
        mult = {"GO": 1.0, "GO_SMALLER": 0.5, "NO_GO": 0.0}[v.verdict]
        return CommitteeResult(v.verdict, mult, v.summary, v.bull_case, v.bear_case, True, True)
    except Exception as e:  # сбой LLM не должен открывать сделку
        log.exception("committee failed")
        return CommitteeResult("NO_GO", 0.0, f"Ошибка комитета Claude ({type(e).__name__}), сделка отклонена.", by_llm=True)

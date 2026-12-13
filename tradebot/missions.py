"""Миссии: «возьми 10$ и попробуй сделать 100».

Миссия получает бюджет. Код гарантирует, что миссия не может потерять больше бюджета:
перед каждым новым ордером  убыток_если_все_стопы_сработают + уже_реализованный_убыток ≤ бюджет.
Одновременно активна одна миссия; её позиции не пересекаются с остальными позициями счёта."""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

from .journal import Journal


@dataclass
class Mission:
    id: int
    goal: str
    budget: float
    target: float
    created: float
    deadline: float
    status: str = "active"          # active | done | failed | stopped | expired
    realized: float = 0.0
    fees: float = 0.0
    symbols: list[str] = field(default_factory=list)
    opened_at: dict = field(default_factory=dict)   # symbol -> время открытия, мс
    plan: str = ""
    log: list[dict] = field(default_factory=list)
    seen: list[str] = field(default_factory=list)
    llm_cost: float = 0.0

    def add_log(self, who: str, text: str) -> None:
        self.log.append({"ts": time.time(), "who": who, "text": text[:2000]})
        self.log = self.log[-300:]


class Missions:
    def __init__(self, j: Journal):
        self.j = j

    def active(self) -> Mission | None:
        d = self.j.get("mission")
        if d and d.get("status") == "active":
            return Mission(**d)
        return None

    def last(self) -> Mission | None:
        d = self.j.get("mission")
        return Mission(**d) if d else None

    def save(self, m: Mission) -> None:
        self.j.set("mission", asdict(m))

    def create(self, goal: str, budget: float, target: float, days: float, plan: str = "") -> Mission:
        if self.active():
            raise ValueError("уже есть активная миссия: сначала завершите её")
        mid = (self.j.get("mission_seq", 0) or 0) + 1
        self.j.set("mission_seq", mid)
        m = Mission(mid, goal, budget, target, time.time(), time.time() + days * 86400, plan=plan)
        m.add_log("system", f"Миссия создана: бюджет {budget:g} USDT, цель {target:g} USDT, срок {days:g} дн.")
        self.save(m)
        self.j.log("mission_start", budget=budget, target=target, goal=goal)
        return m

    @staticmethod
    def open_risk(m: Mission, positions) -> float:
        """Сколько миссия потеряет, если сработают все стопы её позиций (без учёта прибыли сверх стопа)."""
        r = 0.0
        for p in positions:
            if p.symbol not in m.symbols:
                continue
            if not p.stop:
                r += p.qty * p.entry   # позиция без стопа = весь номинал под риском
                continue
            loss = (p.entry - p.stop) * p.qty if p.side == "Buy" else (p.stop - p.entry) * p.qty
            r += max(0.0, loss)
        return r

    @staticmethod
    def equity(m: Mission, positions) -> float:
        return m.budget + m.realized + sum(p.unrealized for p in positions if p.symbol in m.symbols)

    def risk_room(self, m: Mission, positions, fee_rate: float) -> float:
        """Сколько ещё можно поставить под риск новой сделкой."""
        return m.budget + m.realized - self.open_risk(m, positions) - 0.0 * fee_rate

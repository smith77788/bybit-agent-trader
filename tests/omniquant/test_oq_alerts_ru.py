"""Telegram alert text: plain Russian, no raw dicts, model versions or English engine titles."""
from __future__ import annotations

import re

import pytest

from omniquant.ops.alerts_ru import humanize_alert, money

RAW = re.compile(r"[{}\[\]]|@|\bheuristic\b|\bincumbent\b|\bSharpe\b|\bp95\b")


def test_engine_started_paper_note():
    text = humanize_alert("info", "Engine started (observe, mainnet)", {
        "strategies": ["funding", "pairs", "mm", "triangular"],
        "models": ["fill_probability@fill_probability-20261218T204237",
                   "adverse_selection@adverse_selection-20261217T202750"],
        "locked": False, "equity": "1000"}, note="бумажный, только наблюдение за рынком, сделки не открываются")
    assert text.startswith("ℹ️ Движок Omni-Quant запущен. Режим: бумажный")
    assert "фандинг, парная торговля, маркет-мейкинг, треугольный арбитраж" in text
    assert "Баланс: 1000 USDT." in text
    assert "прогноз исполнения заявок" in text and "20261218" not in text
    assert "Делать ничего не нужно." in text
    assert not RAW.search(text)


def test_engine_started_locked_and_no_models():
    text = humanize_alert("info", "Engine started (trade, testnet)",
                          {"strategies": ["funding"], "models": ["heuristic"], "locked": True, "equity": "12.3456"})
    assert "тестовой сети" in text and "простые правила" in text
    assert "12.35 USDT" in text and "/oq unlock" in text


def test_latency_regime_and_retrain():
    lat = humanize_alert("warning", "Latency-critical strategies paused", {"p95_ms": 538.6, "limit_ms": 250})
    assert lat.startswith("⚠️ Связь с биржей замедлилась: задержка 539 мс при норме до 250 мс.")
    reg = humanize_alert("info", "Regime: low_vol_range → funding_spike",
                         {"weights": {"funding": 0.7, "pairs": 0.15, "mm": 0.1, "triangular": 0.05}, "scale": 1.0})
    assert "«спокойный рынок без тренда»" in reg and "«всплеск ставок финансирования»" in reg
    assert "фандинг 70%" in reg and not RAW.search(reg)
    cas = humanize_alert("critical", "Regime: high_vol_trend → liquidation_cascade",
                         {"weights": {"funding": 1.0, "mm": 0.0}, "scale": 0.25})
    assert "снижен до 25%" in cas and "маркет-мейкинг" not in cas
    tr = humanize_alert("info", "Daily retrain finished", {
        "funding_persistence": "rejected: decision Sharpe 171.93 < heuristic 176.12",
        "fill_probability": "promoted: AUC 0.702 (min 0.650), Brier 0.2000",
        "adverse_selection": "skipped: 10 rows (need 500) or one class"})
    assert "• прогноз фандинга: новая версия не прошла проверку" in tr
    assert "• прогноз исполнения заявок: обновлена" in tr
    assert "• защита от невыгодных сделок: пока мало данных" in tr
    assert not RAW.search(tr)


@pytest.mark.parametrize("level,title,payload,expect", [
    ("critical", "Engine task 'watchdog' crashed", {"error": "RuntimeError('x')"}, "/oq unlock"),
    ("critical", "Engine task 'tickers' crashed", {"error": "x"}, "продолжается"),
    ("warning", "Risk level NORMAL → CAUTION", {"why": "drawdown 3.10%"}, "просадка от максимума 3.10%"),
    ("critical", "Risk level CAUTION → DEFENSIVE", {"why": "drawdown 6.00%"}, "кроме фандинга"),
    ("critical", "Margin Guard: reducing exposure", {"mmr": "72.00%", "cut": "25%"}, "сокращает позиции на 25%"),
    ("critical", "Kill-Switch executed", {"reason": "hard stop: risk equity", "cycles": 2, "positions": ["A"],
                                         "coins": [], "errors": ["e"]}, "аварийного предела"),
    ("critical", "Reconciliation: BTC spot shortfall", {"expected": "1", "held": "0.5"}, "монет BTC"),
    ("warning", "Reconciliation re-hedge ETHUSDT", {"diff_base": "0.1"}, "позиция ETHUSDT"),
    ("warning", "Model fill_probability could not be loaded, using heuristic", {"path": "/x"},
     "«прогноз исполнения заявок» не загрузилась"),
    ("warning", "Model funding_persistence rolled back to heuristic", {"reason": "Brier"}, "«прогноз фандинга»"),
    ("critical", "Emergency Unwind c-1", {"reason": "hedge timeout", "strategy": "pairs"}, "«парная торговля»"),
    ("critical", "Unwind incomplete c-1", {"legs": [{"symbol": "BTCUSDT"}, {"symbol": "BTCUSDT"}]},
     "Инструменты: BTCUSDT."),
    ("critical", "Recovery failed c-1", {"error": "boom"}, "не удалось восстановить"),
    ("warning", "Execution failed: triangular BTC-ETH-USDT", {"error": "x"}, "«треугольный арбитраж»"),
    ("warning", "SYSTEM_LOCKED cleared", {"by": "telegram:1"}, "Блокировка движка снята"),
    ("warning", "Recovered open cycles after restart", {"cycles": ["a:HEDGED", "b:OPEN"]}, "(2)"),
    ("info", "Latency back to normal", {"p95_ms": 90.2, "limit_ms": 250}, "снова в норме (90 мс)"),
])
def test_every_engine_alert_is_russian(level, title, payload, expect):
    text = humanize_alert(level, title, payload)
    assert expect in text
    assert title not in text and not RAW.search(text)


def test_unknown_title_and_bad_payload_still_readable():
    assert humanize_alert("warning", "Something new", {"a": {"b": 1}}) == \
        "⚠️ Движок Omni-Quant: служебное событие «Something new».\nПодробности: /oq"
    assert humanize_alert("warning", "Latency-critical strategies paused", {"p95_ms": "nan?"}).startswith(
        "⚠️ Движок Omni-Quant: служебное событие")


def test_money():
    assert money("1000") == "1000 USDT" and money("1000.10") == "1000.1 USDT" and money("x") == "x USDT"

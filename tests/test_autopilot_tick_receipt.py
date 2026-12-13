"""Observable paper ticks on disposable state; never hit a provider."""
from types import SimpleNamespace

import pytest

from test_autopilot import auto, FakePlan  # noqa: F401
from test_bot import settings  # noqa: F401
from tradebot.autopilot import Autopilot
from tradebot.journal import Journal


def test_setting_is_not_a_receipt_but_no_signal_is_persisted(auto, monkeypatch):
    ap, engine, _ = auto
    ap.set_config({"enabled": True})
    assert ap.status().get("last_tick") is None
    monkeypatch.setattr(engine, "analyze", lambda *_a, **_kw: SimpleNamespace(plan=None))
    assert ap.tick() == []
    done = ap.status()["last_tick"]
    assert done["outcome"] == "no_entry" and done["candidates"] == 2 and done["checked"] == 2
    assert done["finished_at"] >= done["started_at"] > 0
    restarted = Autopilot(engine, ap.a)
    restarted.j = Journal(engine.s.data_dir / "journal.sqlite")
    try:
        assert restarted.status()["last_tick"] == done
    finally:
        restarted.j.db.close()


@pytest.mark.parametrize("gate,expected", [
    ({"enabled": False}, "disabled"),
    ({"max_orders_per_day": 0}, "daily_limit"),
    ({"max_positions": 0}, "position_limit"),
    ({"scan_top": 0}, "no_candidates"),
])
def test_skips_have_distinct_receipts_and_never_execute(auto, monkeypatch, gate, expected):
    ap, engine, _ = auto
    ap.set_config({"enabled": True, **gate})
    monkeypatch.setattr(engine, "execute", lambda *_: pytest.fail("skip reached execution"))
    assert ap.tick() == []
    done = ap.status()["last_tick"]
    assert done["outcome"] == expected and done["checked"] == 0


def test_after_admission_failure_is_not_a_completed_trade_or_retried(auto, monkeypatch):
    ap, engine, _ = auto
    ap.set_config({"enabled": True})
    monkeypatch.setattr(engine, "analyze", lambda *_a, **_kw: SimpleNamespace(plan=object()))
    calls = []

    def simulated_write(symbol):
        calls.append(symbol)
        raise OSError("fixture private diagnostic")

    monkeypatch.setattr(engine, "execute", simulated_write)
    assert ap.tick() == [] and calls == ["SOLUSDT"]
    done = ap.status()["last_tick"]
    assert done["outcome"] == "outcome_unknown" and done["checked"] == 1
    assert "fixture private diagnostic" not in repr(done)


def test_confirmed_order_not_promoted_before_existing_journal_ack(auto, monkeypatch):
    ap, engine, _ = auto
    ap.set_config({"enabled": True})
    monkeypatch.setattr(engine, "analyze", lambda *_a, **_kw: SimpleNamespace(plan=object()))
    monkeypatch.setattr(engine, "execute", lambda symbol: (FakePlan(symbol), []))
    assert ap.tick() and engine.j.count_today("autopilot_order") == 1
    assert ap.status()["last_tick"]["outcome"] == "recorded_order"
    engine.s.mode = "live"
    assert ap.tick() == [] and ap.status().get("last_tick") is None


def test_receipt_write_failure_does_not_reclassify_existing_order(auto, monkeypatch):
    ap, engine, _ = auto
    ap.set_config({"enabled": True})
    monkeypatch.setattr(engine, "analyze", lambda *_a, **_kw: SimpleNamespace(plan=object()))
    monkeypatch.setattr(engine, "execute", lambda symbol: (FakePlan(symbol), []))
    real_set = engine.j.set

    def set_value(key, value):
        if key == "autopilot:last_tick":
            raise OSError("fixture receipt unavailable")
        return real_set(key, value)

    monkeypatch.setattr(engine.j, "set", set_value)
    assert ap.tick() and engine.j.count_today("autopilot_order") == 1
    assert ap.status().get("last_tick") is None

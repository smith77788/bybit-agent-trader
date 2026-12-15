"""Engine configuration: every tunable comes from the environment (prefix ``OQ_``), validated once at start.

Safety rails are expressed as fractions of live account equity so that the engine sizes itself from whatever
capital sits in the trading sub-account. Values outside the hard ceilings below are rejected, never clamped
silently, so a typo cannot loosen a protection.
"""
from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LIVE_CONFIRM_PHRASE = "I_ACCEPT_REAL_MONEY_RISK"


class StrategyName(StrEnum):
    FUNDING = "funding"
    PAIRS = "pairs"
    MM = "mm"
    TRIANGULAR = "triangular"


Fraction = Annotated[float, Field(gt=0.0, le=1.0)]
PositiveMs = Annotated[int, Field(gt=0, le=600_000)]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OQ_", env_file=".env", extra="ignore", frozen=True)

    # ---------------- exchange & credentials
    exchange: str = "bybit"
    testnet: bool = False
    live_confirm: str = ""
    api_key: SecretStr = Field(default=SecretStr(""), validation_alias="BYBIT_API_KEY")
    api_secret: SecretStr = Field(default=SecretStr(""), validation_alias="BYBIT_API_SECRET")
    recv_window_ms: Annotated[int, Field(ge=1000, le=10_000)] = 5000

    # ---------------- capital (autonomous sizing; all rails are fractions of live equity)
    capital_limit_usdt: Annotated[Decimal, Field(ge=0)] = Decimal(0)   # 0 = use full account equity
    max_asset_weight: Annotated[float, Field(gt=0.0, le=0.25)] = 0.15
    min_free_margin_reserve: Annotated[float, Field(ge=0.10, lt=1.0)] = 0.20
    # graduated drawdown ladder on hedge-adjusted equity vs its high-water mark (percent)
    dd_pause_pct: Annotated[float, Field(gt=0.0, le=5.0)] = 0.5          # no new entries
    dd_defensive_pct: Annotated[float, Field(gt=0.0, le=8.0)] = 1.5      # close directional strategies
    dd_hard_stop_pct: Annotated[float, Field(gt=0.0, le=10.0)] = 3.0     # kill + manual unlock
    risk_cooldown_s: Annotated[float, Field(ge=0, le=86_400)] = 3600.0  # recovered time before auto-resume
    max_unhedged_delta_frac: Annotated[float, Field(gt=0.0, le=0.25)] = 0.05
    unhedged_grace_s: Annotated[float, Field(gt=0, le=600)] = 60.0
    max_single_order_equity_frac: Annotated[float, Field(gt=0.0, le=0.10)] = 0.05
    max_single_order_book_frac: Annotated[float, Field(gt=0.0, le=0.5)] = 0.10
    max_orders_per_minute: Annotated[int, Field(gt=0, le=60)] = 6          # ENTRY orders per symbol
    max_actions_per_minute: Annotated[int, Field(gt=0, le=600)] = 120      # amend/cancel/hedge/quote per symbol
    min_ev_bps: Annotated[float, Field(ge=0.0)] = 5.0

    # ---------------- strategies
    strategies: tuple[StrategyName, ...] = (
        StrategyName.FUNDING, StrategyName.PAIRS, StrategyName.MM, StrategyName.TRIANGULAR)
    funding_min_cycles_k: Annotated[int, Field(ge=1, le=48)] = 3
    funding_min_persistence_prob: Fraction = 0.6
    rotation_margin: Annotated[float, Field(ge=1.0)] = 1.5
    min_24h_turnover_usdt: Annotated[float, Field(ge=0)] = 20_000_000.0
    max_spread_bps: Annotated[float, Field(gt=0)] = 5.0
    pairs_z_entry: Annotated[float, Field(gt=0)] = 2.2
    pairs_z_exit: Annotated[float, Field(ge=0)] = 0.3
    pairs_z_stop: Annotated[float, Field(gt=0)] = 4.0
    pairs_hurst_max: Annotated[float, Field(gt=0, lt=1)] = 0.45
    pairs_adf_pvalue: Annotated[float, Field(gt=0, lt=1)] = 0.05
    mm_gamma: Annotated[float, Field(gt=0)] = 0.1
    mm_k: Annotated[float, Field(gt=0)] = 1.5
    mm_horizon_s: Annotated[float, Field(gt=0)] = 60.0
    mm_max_inventory_frac: Fraction = 0.25            # of the MM allocation
    vpin_bucket_usdt: Annotated[float, Field(gt=0)] = 50_000.0
    vpin_window: Annotated[int, Field(ge=5, le=500)] = 50
    vpin_crit: Fraction = 0.75
    ofi_crit: Annotated[float, Field(gt=0)] = 3.0     # |standardised OFI| that pulls quotes

    # ---------------- execution
    chase_step_ms: PositiveMs = 120
    chase_max_ms: PositiveMs = 3000
    hedge_timeout_ms: PositiveMs = 200
    latency_safety_ms: Annotated[int, Field(ge=0, le=1000)] = 30

    # ---------------- risk loops
    time_sync_s: Annotated[float, Field(gt=0, le=300)] = 30.0
    cb_max_drift_ms: PositiveMs = 250
    cb_max_ping_ms: PositiveMs = 250
    cb_vol_sigma: Annotated[float, Field(gt=0)] = 4.0
    cb_neg_funding_guard_s: Annotated[int, Field(ge=0)] = 300
    recon_interval_s: Annotated[float, Field(gt=0, le=60)] = 5.0
    dust_usdt: Annotated[Decimal, Field(ge=0)] = Decimal(5)
    watchdog_interval_ms: Annotated[int, Field(ge=100, le=10_000)] = 1000
    margin_warn_mmr: Fraction = 0.5
    margin_crit_mmr: Fraction = 0.7

    # ---------------- capital by proof: risky strategies earn capital with real results
    probation_strategies: tuple[StrategyName, ...] = (StrategyName.PAIRS, StrategyName.MM, StrategyName.TRIANGULAR)
    probation_weight: Annotated[float, Field(gt=0.0, le=0.1)] = 0.02
    promote_confidence: Annotated[float, Field(gt=0.5, lt=1.0)] = 0.9
    promote_min_cycles: Annotated[int, Field(ge=5, le=1000)] = 30
    demote_confidence: Annotated[float, Field(gt=0.0, lt=0.5)] = 0.2

    # ---------------- ML / self-learning
    retrain_interval_h: Annotated[float, Field(gt=0)] = 24.0
    walk_forward_folds: Annotated[int, Field(ge=2, le=50)] = 5
    min_model_auc: Annotated[float, Field(gt=0.5, lt=1.0)] = 0.55

    # ---------------- storage & ops
    db_path: Path = Path("data/omniquant.sqlite")
    data_dir: Path = Path("data/market")
    model_dir: Path = Path("data/models")
    kill_file: Path = Path("data/OQ_KILL")
    telegram_token: SecretStr = SecretStr("")
    telegram_chat_id: str = ""
    webhook_url: str = ""
    log_level: str = "INFO"

    @model_validator(mode="after")
    def _coherent(self) -> Settings:
        if self.pairs_z_stop <= self.pairs_z_entry or self.pairs_z_exit >= self.pairs_z_entry:
            raise ValueError("pairs thresholds must satisfy z_exit < z_entry < z_stop")
        if not self.dd_pause_pct < self.dd_defensive_pct < self.dd_hard_stop_pct:
            raise ValueError("drawdown ladder must satisfy pause < defensive < hard stop")
        if self.margin_crit_mmr <= self.margin_warn_mmr:
            raise ValueError("margin_crit_mmr must exceed margin_warn_mmr")
        if self.chase_step_ms > self.chase_max_ms:
            raise ValueError("chase_step_ms must not exceed chase_max_ms")
        if self.exchange != "bybit":
            raise ValueError("only the bybit gateway is implemented")
        return self

    @property
    def live_enabled(self) -> bool:
        """Orders reach the exchange only with credentials and the explicit confirmation phrase."""
        return (self.live_confirm == LIVE_CONFIRM_PHRASE and bool(self.api_key.get_secret_value())
                and bool(self.api_secret.get_secret_value()))

    def enabled(self, name: StrategyName) -> bool:
        return name in self.strategies

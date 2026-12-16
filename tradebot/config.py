"""Настройки бота. Всё читается из переменных окружения (.env), ничего секретного в коде нет."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


def _load_dotenv(path: Path) -> None:
    """Минимальный загрузчик .env (KEY=VALUE), без внешних зависимостей. Уже заданные переменные не перезаписывает."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _webapp_url() -> str:
    """На Railway кнопки всегда ведут на текущий публичный домен сервиса."""
    railway = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip().strip("/")
    raw = (railway or os.getenv("WEBAPP_URL", "")).strip().strip('"').strip("'")
    if not raw:
        return ""
    try:
        url = urlsplit(raw if "://" in raw else "https://" + raw)
        if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
                or any(c.isspace() for c in url.netloc) or url.query or url.fragment):
            return ""
        # После переименования домена в Networking Railway продолжает отдавать
        # старое имя этому сервису. Не меняем адреса других экземпляров.
        if url.hostname == "tradebot-production-4b705f62.up.railway.app":
            return "https://my-balance.up.railway.app"
        if railway:
            return f"https://{url.hostname}"
        return url.geturl().rstrip("/")
    except ValueError:
        return ""


def _f(name: str, default: float) -> float:
    v = os.environ.get(name, "").strip()
    return float(v) if v else default


def _i(name: str, default: int) -> int:
    v = os.environ.get(name, "").strip()
    return int(v) if v else default


def _list(name: str, default: str) -> list[str]:
    return [x.strip().upper() for x in os.environ.get(name, default).split(",") if x.strip()]


@dataclass
class RiskLimits:
    risk_per_trade_pct: float = 0.5      # максимум потерь на стопе в одной сделке, % капитала
    max_position_pct: float = 20.0        # номинал позиции, % капитала
    max_leverage: float = 2.0             # плечо на всю книгу (сумма номиналов / капитал)
    daily_loss_pct: float = 2.0           # дневной лимит убытка -> пауза до следующих суток UTC
    max_drawdown_pct: float = 10.0        # просадка от пика -> полная остановка до ручного /resume
    max_open_positions: int = 2
    max_orders_per_day: int = 6
    min_reward_risk: float = 1.5          # минимальное отношение прибыль/риск (по цели 2)
    min_stop_atr: float = 0.7             # стоп не ближе стольких ATR от входа
    max_data_age_min: float = 90.0        # данные не старше, минут
    cooloff_losses: int = 3               # столько убыточных сделок подряд -> перерыв
    cooloff_hours: float = 12.0
    max_notional_usdt: float = 0.0        # 0 = без абсолютного потолка; иначе жёсткий потолок номинала в USDT


@dataclass
class Settings:
    mode: str = "paper"                   # paper | testnet | live
    live_confirm: bool = False
    telegram_token: str = ""
    allowed_user_ids: set[int] = field(default_factory=set)
    bybit_key: str = ""
    bybit_secret: str = ""
    anthropic_enabled: bool = False
    claude_model: str = "claude-opus-5-5"
    claude_effort: str = "medium"
    symbols: list[str] = field(default_factory=lambda: ["BTCUSDT", "ETHUSDT"])
    interval: str = "60"                  # минуты свечи Bybit: 15, 60, 240, D
    scan_every_min: int = 60
    # Направленные авто-входы старого бота (демо-автотрейд, миссии, автоскан). В проде выключены
    # (LEGACY_DIRECTIONAL=0): новые сделки открывает только дельта-нейтральный Omni-Quant.
    legacy_directional: bool = True
    autotrade: bool = False               # False = бот присылает сигнал и ждёт кнопку «Исполнить»
    paper_start_equity: float = 1000.0
    fee_bps: float = 5.5                  # taker-комиссия Bybit linear, б.п. на сторону
    data_dir: Path = Path("data")
    mission_max_budget: float = 50.0      # максимальный бюджет одной миссии, USDT
    mission_max_leverage: float = 10.0    # номинал позиций миссии ≤ капитал миссии × это
    mission_tick_min: int = 30            # как часто агенты сами работают над миссией
    chat_max_loss_pct: float = 2.0        # вне миссии: макс. убыток по стопу на сделку, % капитала
    chat_max_leverage: float = 5.0
    webapp_url: str = ""                  # публичный https-адрес Mini App (Railway выдаёт сам)
    port: int = 8080
    risk: RiskLimits = field(default_factory=RiskLimits)
    demo_user_ids: set[int] = field(default_factory=set)
    personal_demo: bool = False

    @property
    def is_live(self) -> bool:
        return self.mode == "live"


def load(env_file: str | os.PathLike = ".env") -> Settings:
    _load_dotenv(Path(env_file))
    mode = os.environ.get("TRADING_MODE", "paper").strip().lower()
    if mode not in {"paper", "testnet", "live"}:
        raise SystemExit(f"TRADING_MODE={mode!r}: допустимо paper, testnet или live")
    ids = {int(x) for x in os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x}
    try:
        demos = {int(x.strip()) for x in os.environ.get("TELEGRAM_DEMO_USER_IDS", "").split(",") if x.strip()}
    except ValueError:
        raise SystemExit("TELEGRAM_DEMO_USER_IDS должен содержать числа через запятую") from None
    if any(uid <= 0 for uid in demos) or ids & demos:
        raise SystemExit("TELEGRAM_DEMO_USER_IDS принимает только положительные ID, отсутствующие в TELEGRAM_ALLOWED_USER_IDS")
    r = RiskLimits(
        risk_per_trade_pct=_f("RISK_PER_TRADE_PCT", 0.5),
        max_position_pct=_f("MAX_POSITION_PCT", 20.0),
        max_leverage=_f("MAX_LEVERAGE", 2.0),
        daily_loss_pct=_f("DAILY_LOSS_PCT", 2.0),
        max_drawdown_pct=_f("MAX_DRAWDOWN_PCT", 10.0),
        max_open_positions=_i("MAX_OPEN_POSITIONS", 2),
        max_orders_per_day=_i("MAX_ORDERS_PER_DAY", 6),
        min_reward_risk=_f("MIN_REWARD_RISK", 1.5),
        min_stop_atr=_f("MIN_STOP_ATR", 0.7),
        max_data_age_min=_f("MAX_DATA_AGE_MIN", 90.0),
        cooloff_losses=_i("COOLOFF_LOSSES", 3),
        cooloff_hours=_f("COOLOFF_HOURS", 12.0),
        max_notional_usdt=_f("MAX_NOTIONAL_USDT", 0.0),
    )
    # Защита от опечаток: лимиты нельзя ослабить сверх разумных потолков.
    r.risk_per_trade_pct = min(r.risk_per_trade_pct, 2.0)
    r.max_leverage = min(r.max_leverage, 5.0)
    r.daily_loss_pct = min(r.daily_loss_pct, 5.0)
    r.max_drawdown_pct = min(r.max_drawdown_pct, 25.0)
    return Settings(
        mode=mode,
        live_confirm=os.environ.get("LIVE_TRADING_CONFIRM", "") == "I_ACCEPT_REAL_MONEY_RISK",
        telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        allowed_user_ids=ids,
        demo_user_ids=demos,
        bybit_key=os.environ.get("BYBIT_API_KEY", ""),
        bybit_secret=os.environ.get("BYBIT_API_SECRET", ""),
        anthropic_enabled=bool(os.environ.get("ANTHROPIC_API_KEY")) and os.environ.get("USE_CLAUDE", "1") != "0",
        claude_model=os.environ.get("CLAUDE_MODEL", "claude-opus-5-5"),
        claude_effort=os.environ.get("CLAUDE_EFFORT", "medium"),
        symbols=_list("SYMBOLS", "BTCUSDT,ETHUSDT"),
        interval=os.environ.get("INTERVAL", "60"),
        scan_every_min=_i("SCAN_EVERY_MIN", 60),
        legacy_directional=os.environ.get("LEGACY_DIRECTIONAL", "0") == "1",
        autotrade=os.environ.get("AUTOTRADE", "0") == "1",
        paper_start_equity=_f("PAPER_START_EQUITY", 1000.0),
        fee_bps=_f("FEE_BPS", 5.5),
        data_dir=Path(os.environ.get("DATA_DIR", "data")),
        mission_max_budget=_f("MISSION_MAX_BUDGET", 50.0),
        mission_max_leverage=min(_f("MISSION_MAX_LEVERAGE", 10.0), 25.0),
        mission_tick_min=max(5, _i("MISSION_TICK_MIN", 30)),
        chat_max_loss_pct=min(_f("CHAT_MAX_LOSS_PCT", 2.0), 10.0),
        chat_max_leverage=min(_f("CHAT_MAX_LEVERAGE", 5.0), 20.0),
        webapp_url=_webapp_url(),
        port=_i("PORT", 8080),
        risk=r,
    )

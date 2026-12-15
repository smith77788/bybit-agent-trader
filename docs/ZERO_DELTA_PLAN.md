# Zero-Delta Autonomous Engine: аудит и план интеграции (Этап 1)

Статус: черновик на согласование. Реализация начнётся после согласования плана и ответа на вопросы: биржа, лимит капитала, место запуска.

## 1. Что есть в репозитории сейчас

`bybit-agent-trader` — это Telegram-бот с Mini App («BITCHANGE»): направленная торговля USDT-перпетуалами Bybit (category=`linear`) по индикаторным стратегиям (EMA/ATR/Боллинджер), комитет Claude, стоп-ориентированный риск-менеджер, paper-брокер, бэктест на свечах, своп-провайдеры.

| Слой | Файлы | Как устроено |
|---|---|---|
| REST биржи | `tradebot/exchange.py` (878 стр.) | `pybit.unified_trading.HTTP` (синхронный `requests`), `max_retries=3, retry_delay=2`, `recv_window=10000`. Только `linear`. |
| WebSocket | `tradebot/bybit_ws.py`, `tradebot/book_stream.py` | aiohttp, но в **отдельном потоке со своим event loop**; кэш под `threading.RLock`; ping 20 с, «мёртвое» соединение детектируется через 45 с. `book_stream` — read-only стакан для UI. |
| Оркестрация | `engine.py`, `autopilot.py`, `bot.py`, `webapp.py` | python-telegram-bot + aiohttp; синхронная логика вызывается через `asyncio.to_thread` (~40 мест). |
| Риск | `risk.py`, `config.py` (`RiskLimits`) | Риск от стопа, дневной лимит, просадка, cool-off. Модель для направленных сделок, не для дельта-нейтральных связок. |
| Хранилище | `journal.py` | Один `sqlite3`-коннект + Python-lock, без WAL, `commit` на каждое событие; таблицы `kv` и `events`. Paper-состояние — в `paper.json`. |
| Фандинг | `desk/funding.py` + `bybit-client/` (Go) | Подпроцесс Go-бинарника, только последние 8 ставок, таймаут 7 с. |
| Бэктест | `backtest.py`, `bt_report.py`, `research.py` | На свечах одного инструмента; фандинг, стакан, округления не моделируются (сказано в README). |
| Тесты | `tests/test_*.py` (+ Playwright UI) | `pytest -q`: **278 passed** за 18 с (UI-тесты `*_ui.py` не входили). |

Спота, связок Spot+Perp, машины состояний ордеров, сверки и L2-симуляции в коде нет. Для нового движка из текущего кода переиспользуемы только идеи и тестовые подходы; торговое ядро нужно писать с нуля.

## 2. Архитектурные недостатки (по коду)

**Синхронный I/O и латентность**
1. Все REST-вызовы блокирующие (`requests` внутри pybit) и уходят в пул потоков через `asyncio.to_thread`. Для Chase-Limit с шагом 100–150 мс и хедж-таймаутом 200 мс это неприемлемо: задержка пула + GIL + 250 мс типичного RTT.
2. WebSocket живёт в отдельном потоке с собственным loop (`bybit_ws._Runner.start`), данные отдаются через lock-защищённый кэш. Событие `FILLED` не может синхронно запустить вторую ногу — его кто-то должен «опросить».
3. Обрыв WS обнаруживается только через `STALE_S = 45` с. Backoff экспоненциальный (1→30 с), но **без джиттера** (`bybit_ws.py:125`).

**Обработка ошибок API и риск зависания ордеров**
4. `max_retries=3, retry_delay=2`: один вызов `place_order` может висеть 6+ секунд — в это время первая нога связки не захеджирована.
5. `close_all()` (`exchange.py:396`) шлёт рыночные ордера **без `orderLinkId`**: при таймауте и повторе возможен дубль. Исключение на одной позиции прерывает цикл, остальные позиции остаются открытыми.
6. `orderLinkId` генерируется через `uuid4` (`engine.py:252`, `trader_agent.py:336`) — недетерминированно, после краша процесса нельзя сопоставить ордер с намерением.
7. Нет машины состояний и crash recovery: в момент падения между отправкой ордера и записью в журнал позиция теряется из учёта.
8. 49 мест с `except Exception`, часть из них молча возвращает `None` (например, `funding_rate`), что для решения о входе равносильно «данных нет, но торгуем».
9. Нет Rate Limiter (есть только пауза 10 мин на 403 для свечей и короткие TTL-кэши); нет приоритета закрывающих ордеров.
10. Нет контроля рассинхрона часов: `server_time_ms()` реализован, но нигде не используется; `recv_window=10000` маскирует дрейф до 10 с.

**Точность и модель затрат**
11. Округление на `float` (`Instrument.round_qty`: `math.floor(q / step + 1e-9)`) — для мелких шагов (`1e-8`) и больших объёмов даёт ошибки, недопустимые для выравнивания двух ног. Нужен `Decimal`.
12. Комиссия — одна константа `FEE_BPS=5.5` (taker). Нет maker/taker, VIP-тира, валюты комиссии (на споте Bybit комиссия покупки списывается в базовой монете).
13. Нет учёта `fundingInterval` (1/2/4/8 ч) и `nextFundingTime`; история фандинга ограничена 8 точками через Go-подпроцесс.
14. Стакан (`book_stream.py`) проверяет монотонность `u/seq`, но при разрыве просто сбрасывается; торговля парой не блокируется (он только для UI).

**Хардкод и инфраструктура**
15. Захардкожены: комиссии, `PING_S/STALE_S`, `INSTRUMENT_TTL=6h`, `DEPTH=50`, regex `[A-Z0-9]{1,24}USDT`, домен Railway в `config.py`, потолки риска.
16. SQLite без WAL и с `commit` на каждую запись; один коннект на весь процесс.
17. Нет структурированных логов и `trace_id`; нет `uvloop`/`orjson`; нет зависимостей для ML (`lightgbm`, `pyarrow`).
18. Деплой на Railway (регион нестабилен, IP меняется). Для таймаутов 100–200 мс критично размещение рядом с биржей (см. вопрос 3).

## 3. Важная оговорка по постановке

Дельта-нейтральность убирает направленный риск, но не все риски. Остаются: смена знака фандинга, базисный риск на выходе, ликвидация шорта при пампе (если не хватает маржи в UTA), ADL, риск контрагента (биржа), задержки API. Поэтому `EV > 0` будет **ex-ante оценкой с консервативными допущениями** (худший сценарий по комиссиям/проскальзыванию, дисконт прогноза фандинга по вероятности модели), а не математической гарантией. Все эти риски явно закрываются подсистемами 3 и 5, а тесты проверяют именно инварианты (дельта ≈ 0 после округлений и комиссий, сброс ноги по таймауту, восстановление после SIGKILL).

## 4. Целевая архитектура

**Решение:** новый пакет `zerodelta/` рядом с `tradebot/`, отдельный процесс (`python -m zerodelta run`). Текущий бот и Mini App не трогаем; из общего — только Telegram-токен для алертов. Один asyncio-loop на `uvloop`, все сетевые операции нативно асинхронные (aiohttp — уже в зависимостях — для REST и WS), без потоков в торговом пути.

```
zerodelta/
├── __main__.py              CLI: run | shadow | backtest | collect | train | kill | status
├── app.py                   Супервизор: asyncio.TaskGroup, порядок старта (recovery → streams → loops)
├── config.py                pydantic-settings v2, валидация и потолки всех параметров из env
├── core/
│   ├── types.py             Decimal-модели (pydantic v2, frozen): Instrument, Book, Order, Fill, Bundle
│   ├── ids.py               Детерминированный clientOrderId: zd-{bundle}-{leg}-{purpose}-{attempt} (≤36 симв.)
│   ├── clock.py             Серверное время, дрейф, монотонные таймеры
│   └── errors.py            Типизированные ошибки биржи (retryable / fatal / rate-limited / unknown-state)
├── exchange/
│   ├── base.py              Protocol ExchangeGateway (REST + WS-события), общий для live/shadow/backtest
│   ├── ratelimit.py         Token bucket: раздельно REST/WS, приоритеты HEDGE/UNWIND > ENTRY > INFO
│   ├── bybit/
│   │   ├── signer.py        HMAC-подпись V5, recv_window из конфига
│   │   ├── rest.py          Асинхронный REST: instruments, tickers, orderbook, wallet, positions, orders
│   │   ├── ws_public.py     orderbook.{50|200}, publicTrade, tickers (spot + linear)
│   │   ├── ws_private.py    order, execution, position, wallet
│   │   ├── ws_trade.py      Отправка ордеров через WS Trade API (ниже латентность, чем REST)
│   │   └── symbols.py       Сопоставление spot↔perp (включая 1000PEPEUSDT ↔ PEPEUSDT, множители)
│   └── sim.py               Симулятор исполнения по L2 (для SHADOW_LIVE и бэктеста; не мок, боевой код)
├── market/
│   ├── orderbook.py         L2-книга с контролем u/seq; при разрыве: pair LOCKED → ресабскрайб/REST-снапшот
│   ├── instruments.py       Синхронизация tick/step/minQty/minNotional/fundingInterval spot+perp
│   ├── funding.py           Текущая/предсказанная ставка, интервал, nextFundingTime, история
│   └── scanner.py           Скрининг всех пар Spot+Perp, фильтры ликвидности, Opportunity Score
├── pricing/
│   ├── lots.py              Выравнивание объёмов двух ног к общему шагу, нулевая «пыль»
│   ├── fees.py              Maker/taker по тиру аккаунта, комиссия в базовой монете → net qty для шорта
│   ├── slippage.py          Проход объёма по уровням bids/asks обеих книг (VWAP, impact)
│   └── gatekeeper.py        Net_EV = F̂·K̂ + Entry_Spread − Fees_roundtrip − Slippage_L2 > Min_EV
├── execution/
│   ├── store.py             SQLite WAL (aiosqlite), транзакции, оптимистичная версия строки
│   ├── state_machine.py     Таблица допустимых переходов, append-only журнал переходов
│   ├── executor.py          Chase-Limit менее ликвидной ноги → хедж по FILLED → Emergency Unwind
│   ├── maker_exit.py        Пассивный выход на краю спреда с учётом OBI
│   └── recovery.py          Старт: незавершённые связки из БД → сверка с биржей → дохедж/закрытие
├── risk/
│   ├── allocator.py         Лимит на тикер (15%), резерв маржи (20%), ротация при доходности ×2 net
│   ├── margin_guard.py      Collateral/MMR в UTA, пропорциональное сокращение обеих ног
│   ├── reconciliation.py    Каждые 5 с: локальный стейт vs REST, дохедж сверх порога пыли
│   └── circuit_breaker.py   Пинг > 250 мс, дрейф > 500 мс, волатильность > 4σ, окно до отриц. фандинга
├── ml/
│   ├── collector.py         Фандинг, премия индекса, OI, сделки, L2-снапшоты → Parquet (партиции по дате)
│   ├── features.py          OBI(1/5/10), CVD(1/5/15м), скорость/ускорение базиса, OI, funding momentum
│   ├── dataset.py           Point-in-time join, метки без утечки (горизонт K интервалов)
│   ├── train.py             LightGBM, walk-forward, сохранение артефактов и метрик
│   ├── registry.py          Версии моделей; авто-откат на эвристику при деградации
│   └── predictor.py         Инференс P(funding>0 на K интервалах), ожидаемое удержание, maker-спред
├── backtest/
│   ├── replay.py            Событийный прогон L2 + сделок с задержкой сети (по умолчанию 50 мс)
│   └── report.py            PnL, проскальзывание, срабатывания риска
├── shadow/runner.py         SHADOW_LIVE: живые потоки, исполнение через sim.py, виртуальный PnL
└── ops/
    ├── logging.py           structlog → JSON (orjson), trace_id на каждую связку
    ├── alerts.py            Telegram/Webhook, очередь с дедупликацией, дневной отчёт
    └── killswitch.py        Отмена всех ордеров, закрытие всех связок, конвертация в 100% USDT
tests/zerodelta/             unit + integration (см. раздел 6)
```

### Машина состояний связки

```
INIT → LEG1_PENDING → LEG1_FILLED → HEDGING → HEDGED → (ROTATING | EXITING) → CLOSED
          │               │            │          │
          └───────────────┴────────────┴──────────┴──→ EMERGENCY_UNWIND → CLOSED
```
Каждый переход — одна транзакция SQLite (обновление `bundles` + строка в `transitions`). Ордер сначала записывается в БД с детерминированным `clientOrderId`, затем отправляется; при неизвестном исходе (таймаут) повторная отправка невозможна — только запрос статуса по `orderLinkId`.

## 5. Схема базы данных (SQLite, WAL, `synchronous=NORMAL`)

| Таблица | Ключевые поля |
|---|---|
| `bundles` | `id` PK, `trace_id`, `mode` (LIVE/SHADOW/BACKTEST), `spot_symbol`, `perp_symbol`, `state`, `target_base_qty`, `spot_qty`, `perp_qty`, `entry_ev_bps`, `model_version`, `opened_ms`, `updated_ms`, `version` |
| `transitions` | `id` PK, `bundle_id`, `from_state`, `to_state`, `reason`, `ts_ms` (append-only) |
| `orders` | `client_order_id` PK, `bundle_id`, `leg` (SPOT/PERP), `purpose` (ENTRY/HEDGE/EXIT/UNWIND/REBALANCE/KILL), `side`, `type`, `price`, `qty`, `filled_qty`, `avg_price`, `status`, `exchange_order_id`, `attempt`, `created_ms`, `updated_ms` |
| `fills` | `exec_id` PK, `client_order_id`, `bundle_id`, `price`, `qty`, `fee`, `fee_ccy`, `is_maker`, `ts_ms` |
| `funding_payments` | `id` PK, `bundle_id`, `symbol`, `rate`, `amount`, `ts_ms` |
| `instruments` | (`category`, `symbol`) PK, `tick`, `step`, `min_qty`, `min_notional`, `funding_interval_min`, `multiplier`, `status`, `updated_ms` |
| `recon_runs` | `id` PK, `ts_ms`, `local_delta`, `exchange_delta`, `diff`, `action` |
| `risk_events` | `id` PK, `ts_ms`, `kind` (CB/MARGIN/RECON/UNWIND/KILL), `severity`, `payload` JSON |
| `models` | `version` PK, `trained_ms`, `metrics` JSON, `path`, `active` |
| `kv` | состояние CB, флаг kill, последний heartbeat |

Исторические данные для ML: `data/market/{kind}/symbol=…/date=…/*.parquet`.

## 6. Порядок реализации и тесты

Каждый шаг заканчивается прогоном `pytest` (новые тесты + существующие 278).

1. Каркас: `config`, `core/types`, `ids`, `ops/logging`, зависимости.
2. `pricing/*`: тест нулевой дельты с учётом `stepSize` и комиссии в базовой монете, L2-слиппедж, гейткипер.
3. `market/orderbook` + `exchange/ratelimit` + WS-клиенты: тест пропуска `u` → блокировка пары → восстановление снапшота; backoff с джиттером.
4. `execution/store` + `state_machine` + `recovery`: тест SIGKILL дочернего процесса посреди связки и восстановление.
5. `execution/executor` + `sim`: тесты Leg Risk и Emergency Unwind по таймауту хеджа, идемпотентность при таймаутах.
6. `risk/*` + `ops/killswitch`: Margin Guard, Reconciliation, Circuit Breaker, тест Kill-Switch.
7. `market/scanner` + `risk/allocator`: ранжирование, лимиты, ротация.
8. `ml/*`: сбор, фичи без утечки, walk-forward, откат на эвристику.
9. `backtest/*` + `shadow/runner` + алерты, Dockerfile/entrypoint.

Новые зависимости: `uvloop`, `orjson`, `pydantic-settings`, `structlog`, `aiosqlite`, `numpy`, `pyarrow`, `lightgbm`, `hypothesis` (dev, property-тесты округлений).

## 7. Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `ZD_MODE` | `SHADOW_LIVE` | `LIVE` / `SHADOW_LIVE` / `BACKTEST` |
| `ZD_LIVE_CONFIRM` | — | Для LIVE обязательно `I_ACCEPT_REAL_MONEY_RISK` |
| `ZD_EXCHANGE` | `bybit` | Целевая биржа |
| `ZD_TESTNET` | `0` | Testnet Bybit |
| `BYBIT_API_KEY` / `BYBIT_API_SECRET` | — | Ключ UTA: Spot + Derivatives trade, **без Withdraw** |
| `ZD_RECV_WINDOW_MS` | `5000` | Окно подписи |
| `ZD_CAPITAL_LIMIT_USDT` | см. вопрос 2 | Жёсткий потолок капитала движка |
| `ZD_MAX_TICKER_PCT` | `15` | Доля депозита на один тикер |
| `ZD_MARGIN_RESERVE_PCT` | `20` | Резерв свободной маржи |
| `ZD_MAX_BUNDLES` | `5` | Число одновременных связок |
| `ZD_MIN_EV_BPS` | `5` | Порог Net_EV |
| `ZD_MIN_24H_TURNOVER_USDT` | `20000000` | Фильтр ликвидности |
| `ZD_MAX_SPREAD_BPS` | `5` | Фильтр спреда |
| `ZD_ROTATION_MULTIPLIER` | `2.0` | Ротация при доходности ×N после затрат |
| `ZD_CHASE_STEP_MS` | `150` | Перестановка лимитки |
| `ZD_CHASE_MAX_MS` | `3000` | Общий лимит Chase-Limit первой ноги |
| `ZD_HEDGE_TIMEOUT_MS` | `200` | Таймаут второй ноги → Emergency Unwind |
| `ZD_RECON_INTERVAL_S` | `5` | Период сверки |
| `ZD_DUST_TOLERANCE_USDT` | `5` | Порог пыли для дохеджа |
| `ZD_MARGIN_WARN_RATIO` / `ZD_MARGIN_CRIT_RATIO` | `0.5` / `0.7` | Пороги MMR UTA для сокращения ног |
| `ZD_CB_MAX_PING_MS` | `250` | Circuit Breaker: латентность |
| `ZD_CB_MAX_DRIFT_MS` | `500` | Circuit Breaker: дрейф часов |
| `ZD_CB_VOL_SIGMA` | `4` | Circuit Breaker: всплеск волатильности |
| `ZD_CB_NEG_FUNDING_GUARD_S` | `300` | Пауза входов до клиринга отрицательного фандинга |
| `ZD_SIM_LATENCY_MS` | `50` | Задержка в бэктесте/shadow |
| `ZD_DB_PATH` | `data/zerodelta.sqlite` | БД состояний |
| `ZD_DATA_DIR` | `data/market` | Parquet для ML |
| `ZD_MODEL_DIR` | `data/models` | Артефакты моделей |
| `ZD_FUNDING_HORIZON_K` | `3` | Горизонт прогноза, интервалов |
| `ZD_LOG_LEVEL` | `INFO` | Уровень логов |
| `ZD_TELEGRAM_TOKEN` / `ZD_TELEGRAM_CHAT_ID` | — | Алерты (можно тот же токен бота) |
| `ZD_WEBHOOK_URL` | — | Альтернативный канал алертов |
| `ZD_KILL_FILE` | `data/ZD_KILL` | Файловый kill-switch |

## 8. Решения по умолчанию (меняются по слову владельца)

- v1 торгует только **cash-and-carry**: long spot + short perp при положительном фандинге. Обратная связка (short spot через заём в UTA) — за флагом после стабилизации, так как добавляет процентный риск заимствования.
- Хранилище: SQLite WAL (без внешней инфраструктуры); интерфейс `store` позволяет позже перейти на PostgreSQL.
- Модель: LightGBM (легче CatBoost по зависимостям и времени обучения).
- Режим по умолчанию: `SHADOW_LIVE`; `LIVE` только с явным подтверждением.

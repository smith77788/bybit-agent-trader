# Omni-Quant Autonomous Engine: аудит и план интеграции (Этап 1)

Статус: черновик на согласование, редакция 2 (мандат Omni-Quant, 15.12.2026). Решения зафиксированы в разделе 10, идёт реализация.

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
18. Деплой на Railway (регион нестабилен, IP меняется). Для таймаутов 100–200 мс критично размещение рядом с биржей (см. раздел 10).


## 3. Риски, которые нейтральность не убирает (по стратегиям)

`Net Portfolio Delta ≈ 0` достижима, но «нулевой рыночный риск» и «абсолютная защита» — это цели контура безопасности, а не свойства стратегий. Gatekeeper считает EV ex-ante с консервативными допущениями; гарантией прибыли он не является.

| Стратегия | Остаточный риск | Чем закрываем |
|---|---|---|
| Funding (spot long + perp short) | Смена знака фандинга, базис на выходе, ликвидация шорта при пампе, ADL | Модель 1 (persistence), резерв маржи 20%, Margin Guard, CB перед отрицательным клирингом |
| Kalman Pairs | Слом коинтеграции (β уходит), гэп по одной ноге | ADF + Hurst на входе, стоп по \|Z\| > 4, β-хедж по Калману, лимит на пару |
| Market Making | Инвентарный риск, adverse selection. Для MM вне колокации это главный источник убытков | Инвентарный сдвиг Авелланеды-Стойкова, снятие котировок по VPIN/OFI, Модель 2, жёсткий лимит инвентаря с автохеджем перпом |
| Triangular | При taker 0.1% на споте Bybit цикл из 3 ног стоит ~30 б.п. Реальные возможности редки и забираются колоцированными участниками за миллисекунды | Bellman-Ford по L2 с полной стоимостью, исполнение только при Net_EV > порога; ожидаемая частота сделок близка к нулю без VIP-тира |

## 4. Матрица миграции

| Компонент | Решение | Причина |
|---|---|---|
| `bybit_ws.PrivateStream.signature`, схемы тем V5 | **Переиспользуем** логику (переносим в `core/exchange/bybit/signer.py`) | Проверенная подпись и карта тем |
| `book_stream.Book._side` (валидация уровней, Decimal) | **Переиспользуем** как основу | Строгая валидация уровней; добавляем `u/seq`-guard и REST-ресинк |
| `vault.py` (Fernet-хранение ключей) | **Переиспользуем** без изменений | Не зависит от торговой модели |
| `config._load_dotenv` и потолки лимитов | **Переписываем** на pydantic-settings | Нужны типы, валидация и единый источник параметров |
| `exchange.py` (`BybitExchange`, `PaperExchange`) | **Заменяем** | Синхронный pybit, только `linear`, float-округление, без идемпотентности |
| `bybit_ws._Runner` (поток + свой loop) | **Заменяем** | Торговый путь должен жить в одном uvloop без lock-кэша |
| `desk/funding.py` + `bybit-client/` (Go) | **Удаляем** из торгового пути | Подпроцесс на 8 точек; заменяется async REST + коллектором |
| `engine.py`, `agents.py`, `strategies/*`, `desk/committee.py`, `desk/rules.py`, `risk.py`, `autopilot.py`, `backtest.py`, `research.py`, `bt_report.py` | **Удаляем** из нового движка | Направленный риск (EMA/ATR/стоп), Claude-комитет не нужен для нейтральных стратегий |
| `indicators.py` | **Не используем** | Свечные индикаторы; признаки ML считаются из L2/тиков |
| `journal.py`, `trade_log.py`, `paper_cycles.py` | **Заменяем** | Нет WAL, нет состояний, paper-журнал |
| `bot.py`, `webapp.py`, Mini App, `swap*`, `services_api.py`, `voice.py`, `pilots.py` | **Оставляем как есть, отдельно** | Не входят в торговый путь; Telegram остаётся каналом алертов и ручной разблокировки |
| Тесты `tests/test_*.py` (278) | **Оставляем зелёными** | Новые тесты в `tests/omniquant/` |

Направленный бот продолжает работать независимо. Если нужно его полностью выключить и удалить код — решено оставить (раздел 10).

## 5. Файловая структура

Новый пакет `omniquant/`, отдельный процесс `python -m omniquant`. Один uvloop, без потоков в торговом пути.

```
omniquant/
├── __main__.py                     CLI: run | collect | train | status | unlock | kill
├── app.py                          Супервизор (TaskGroup): recovery → time sync → streams → strategies → watchdog
├── config.py                       pydantic-settings v2, потолки и межпараметрические проверки
├── core/
│   ├── types.py                    Decimal-модели: Instrument, Level, Order, Fill, Cycle, AlphaOpportunity
│   ├── ids.py                      clientOrderId = {cycle_id}_{leg}_{attempt} (≤36 симв., [A-Za-z0-9_-])
│   ├── errors.py                   Классы ошибок: retryable / rate-limited / unknown-state / fatal
│   ├── exchange/
│   │   ├── gateway.py              Protocol биржевого шлюза (REST + приватные события)
│   │   └── bybit/
│   │       ├── signer.py           HMAC V5
│   │       ├── rest.py             Async REST (aiohttp): instruments, tickers, orderbook, wallet, positions, borrow
│   │       ├── ws_trade.py         Ордера через WS Trade API (create/amend/cancel, батчи)
│   │       ├── ws_private.py       order / execution / position / wallet
│   │       └── symbols.py          spot↔perp↔quarterly, множители 1000x
│   ├── market_data/
│   │   ├── multiplexer.py          WS-мультиплексор: подписки, reconnect (backoff + jitter), маршрутизация
│   │   ├── sequence_guard.py       u/seq/pu контроль → LOCK пары → сброс → REST-снапшот → UNLOCK
│   │   ├── orderbook.py            L2-книга на предвыделенных массивах; simulate_execution(side, qty)
│   │   ├── ofi.py                  Multi-level OFI (Cont-Kukanov-Stoikov), L ∈ {1,3,5,10}
│   │   ├── vpin.py                 Объёмные корзины, классификация по агрессору, VPIN
│   │   ├── kalman.py               Kalman β_t, спред, скользящий Z-score
│   │   ├── stationarity.py         ADF-тест (MacKinnon p-values), экспонента Хёрста
│   │   ├── rate_limiter.py         Token bucket: пулы REST / WS-ордера, PriorityQueue (UNWIND > HEDGE > EXIT > ENTRY > INFO)
│   │   └── time_sync.py            Синхронизация каждые 30 с, |drift| > 250 мс → CB
│   └── math/
│       ├── precision.py            tick/step/minQty/minNotional/maxLeverage/collateralRatio, LCM-выравнивание
│       ├── fees.py                 Тир аккаунта, maker/taker, комиссия в базовой монете → Q_net
│       ├── slippage.py             Слиппедж по L2 на всех ногах
│       └── gatekeeper.py           Net_EV = E[Alpha] − Fees − Slippage − BorrowCost > Min_bps
├── strategies/
│   ├── base.py                     BaseAlphaStrategy, AlphaOpportunity
│   ├── funding.py                  DeltaNeutralFundingStrategy + ротация капитала
│   ├── pairs.py                    KalmanPairsArbitrageStrategy
│   ├── market_maker.py             ToxicAwareMarketMakerStrategy (Avellaneda-Stoikov)
│   └── triangular.py               TriangularArbitrageStrategy (Bellman-Ford по −log, глубина L2)
├── ml/
│   ├── collector.py                Тики, L2, OI, фандинг → Parquet (партиции symbol/date)
│   ├── features.py                 Лаги OFI, динамика VPIN, наклон базиса, ускорение OI, Parkinson vol
│   ├── labels.py                   Метки без утечки (горизонт N периодов / 500 мс)
│   ├── funding_model.py            Модель 1: Funding Persistence (LightGBM)
│   ├── fill_model.py               Модель 2: Fill Probability / Adverse Selection (LightGBM)
│   ├── walk_forward.py             Скользящая валидация, ROC-AUC/Sharpe, порог деградации
│   ├── registry.py                 Артефакты, активная версия, откат на эвристику
│   └── meta_allocator.py           Детектор режима + контекстный бандит (Thompson) → лимиты стратегий
├── execution/
│   ├── store.py                    SQLite WAL (aiosqlite), транзакции, версия строки
│   ├── state_machine.py            Допустимые переходы, журнал переходов
│   ├── executor.py                 Chase-Limit (1 тик / 120 мс) → хедж по FILLED → Emergency Unwind (200 мс)
│   ├── maker_exit.py               Passive Maker Exit, переход в Taker только по сигналу риска
│   └── recovery.py                 Незакрытые циклы из БД → сверка с биржей → дохедж/закрытие
├── risk/
│   ├── watchdog.py                 HardRiskWatchdog: Equity каждые 1000 мс, −0.5% от дневного пика → SYSTEM_LOCKED
│   ├── margin_guard.py             MMR/collateral UTA, пропорциональное сокращение ног
│   ├── fat_finger.py               MAX_SINGLE_ORDER_USDT, MAX_ORDERS_PER_MINUTE на пару
│   ├── reconciliation.py           Сверка позиций/балансов каждые 5 с, дохедж сверх пыли
│   ├── circuit_breaker.py          Латентность, дрейф часов, волатильность > 4σ, окно отриц. фандинга
│   └── killswitch.py               Отмена ордеров, закрытие всех позиций, конвертация в USDT, SYSTEM_LOCKED
└── ops/
    ├── logging.py                  structlog + orjson, trace_id на цикл
    └── alerts.py                   Telegram / Webhook, дедупликация, дневной отчёт
tests/omniquant/                    unit + integration
```

## 6. Схема БД (SQLite WAL, `synchronous=NORMAL`, `foreign_keys=ON`)

| Таблица | Поля |
|---|---|
| `arbitrage_cycles` | `cycle_id` PK, `strategy` (FUNDING/PAIRS/MM/TRIANGULAR), `trace_id`, `state`, `legs` JSON (символ, категория, сторона, целевой qty), `entry_ev_bps`, `model_version`, `opened_ms`, `updated_ms`, `closed_ms`, `realized_pnl`, `version` |
| `cycle_transitions` | `id` PK, `cycle_id` FK, `from_state`, `to_state`, `reason`, `ts_ms` (append-only) |
| `orders_ledger` | `client_order_id` PK, `cycle_id` FK, `leg`, `attempt`, `purpose` (ENTRY/HEDGE/EXIT/UNWIND/REBALANCE/KILL/QUOTE), `category`, `symbol`, `side`, `type`, `price`, `qty`, `filled_qty`, `avg_price`, `fee`, `fee_ccy`, `status`, `exchange_order_id`, `created_ms`, `updated_ms` |
| `fills` | `exec_id` PK, `client_order_id` FK, `price`, `qty`, `fee`, `fee_ccy`, `is_maker`, `ts_ms` |
| `funding_payments` | `id` PK, `cycle_id` FK, `symbol`, `rate`, `position_qty`, `amount`, `ts_ms` |
| `equity_snapshots` | `ts_ms` PK, `equity`, `available`, `mmr`, `imr`, `net_delta_usdt`, `day_peak` |
| `system_state` | `key` PK, `value` JSON, `updated_ms` (SYSTEM_LOCKED, причина, кто разблокировал, CB-флаги) |
| `instruments` | (`category`, `symbol`) PK, `tick`, `step`, `min_qty`, `min_notional`, `max_leverage`, `collateral_ratio`, `funding_interval_min`, `multiplier`, `updated_ms` |
| `risk_events` | `id` PK, `ts_ms`, `kind`, `severity`, `payload` JSON |
| `reconciliation_runs` | `id` PK, `ts_ms`, `local` JSON, `exchange` JSON, `diff_usdt`, `action` |
| `models` | `name`, `version` PK, `trained_ms`, `metrics` JSON, `path`, `active` |

Рыночные данные для ML: `data/market/{stream}/symbol=…/date=…/*.parquet`.

## 7. Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `OQ_LIVE_CONFIRM` | — | Обязательно `I_ACCEPT_REAL_MONEY_RISK`, иначе ордера не отправляются |
| `OQ_EXCHANGE` / `OQ_TESTNET` | `bybit` / `0` | Биржа и сеть |
| `BYBIT_API_KEY` / `BYBIT_API_SECRET` | — | UTA-субаккаунт: Spot + Derivatives, **без Withdraw** |
| `OQ_RECV_WINDOW_MS` | `5000` | Окно подписи |
| `OQ_CAPITAL_LIMIT_USDT` | авто (раздел 10) | Жёсткий потолок капитала |
| `OQ_MAX_ASSET_WEIGHT` | `0.15` | Доля на один тикер |
| `OQ_MIN_FREE_MARGIN_RESERVE` | `0.20` | Резерв маржи |
| `OQ_MAX_DAILY_LOSS_PCT` | `0.5` | Drawdown kill-switch от дневного пика |
| `OQ_MAX_SINGLE_ORDER_USDT` | авто (раздел 10) | Fat-finger лимит |
| `OQ_MAX_ORDERS_PER_MINUTE` | `6` | На пару (только ENTRY, раздел 10) |
| `OQ_MIN_EV_BPS` | `5` | Порог Gatekeeper |
| `OQ_STRATEGIES` | `funding` | Включённые стратегии: `funding,pairs,mm,triangular` |
| `OQ_FUNDING_MIN_CYCLES_K` | `3` | Удержание положительного фандинга |
| `OQ_ROTATION_MARGIN` | `1.5` | Запас доходности для ротации сверх затрат |
| `OQ_PAIRS_Z_ENTRY` / `OQ_PAIRS_Z_STOP` / `OQ_PAIRS_HURST_MAX` | `2.2` / `4.0` / `0.45` | Stat-arb |
| `OQ_MM_GAMMA` / `OQ_MM_K` / `OQ_MM_MAX_INVENTORY_USDT` | `0.1` / `1.5` / авто | Avellaneda-Stoikov |
| `OQ_VPIN_BUCKET_USDT` / `OQ_VPIN_CRIT` | `50000` / `0.75` | Токсичность |
| `OQ_CHASE_STEP_MS` / `OQ_HEDGE_TIMEOUT_MS` | `120` / `200` | Исполнение |
| `OQ_TIME_SYNC_S` / `OQ_CB_MAX_DRIFT_MS` / `OQ_CB_MAX_PING_MS` | `30` / `250` / `250` | Сеть |
| `OQ_CB_VOL_SIGMA` / `OQ_CB_NEG_FUNDING_GUARD_S` | `4` / `300` | Circuit Breaker |
| `OQ_RECON_INTERVAL_S` / `OQ_DUST_USDT` | `5` / `5` | Сверка |
| `OQ_WATCHDOG_INTERVAL_MS` | `1000` | Частота HardRiskWatchdog |
| `OQ_DB_PATH` / `OQ_DATA_DIR` / `OQ_MODEL_DIR` | `data/omniquant.sqlite` / `data/market` / `data/models` | Хранилища |
| `OQ_TELEGRAM_TOKEN` / `OQ_TELEGRAM_CHAT_ID` / `OQ_WEBHOOK_URL` | — | Алерты |
| `OQ_LOG_LEVEL` | `INFO` | Логи |

## 8. Порядок реализации (каждый шаг с прогоном pytest)

1. Каркас: config, core/types, ids, errors, logging, зависимости.
2. `core/math`: precision + LCM, Fee Compensation, slippage, gatekeeper. Тест нулевой дельты.
3. `core/market_data`: orderbook + simulate_execution, sequence_guard, rate_limiter, time_sync, multiplexer. Тест пропуска `u` и ресинка.
4. Микроструктура: OFI, VPIN, Kalman, ADF/Hurst. Тесты на эталонных рядах.
5. `execution`: store, state_machine, recovery. Тест SIGKILL.
6. `execution/executor` + Bybit-шлюз. Тесты Leg Risk / Emergency Unwind / идемпотентности на тестовом шлюзе в tests/ (в боевом коде симуляций нет).
7. `risk`: watchdog, margin, fat-finger, recon, CB, kill-switch. Тест Kill-Switch и SYSTEM_LOCKED.
8. `strategies/funding.py` — первая боевая стратегия.
9. `ml`: collector, features, Модель 1, walk-forward, registry.
10. `strategies/pairs.py`, затем `market_maker.py` + Модель 2, затем `triangular.py`.
11. `meta_allocator`, алерты, Dockerfile/entrypoint.

Зависимости: `uvloop`, `orjson`, `pydantic-settings`, `structlog`, `aiosqlite`, `numpy`, `scipy`, `pyarrow`, `lightgbm`, `hypothesis` (dev).

## 9. Решения по умолчанию

- Новый пакет `omniquant/` отдельным процессом; текущий бот не трогаем.
- SQLite WAL; интерфейс `store` допускает переход на PostgreSQL.
- LightGBM для обеих моделей.
- Стратегии включаются флагом `OQ_STRATEGIES`; по умолчанию только funding, остальные включаются по одной после проверки на малом капитале.
- Режима «бумажной» торговли в коде нет (по мандату). Первый запуск — testnet Bybit (`OQ_TESTNET=1`), затем live с минимальным лимитом.

## 10. Решения (владелец делегировал все решения системе, 15.12.2026)

1. **Биржа:** Bybit UTA (V5, spot + linear), выбрано владельцем.
2. **Бюджет определяет система сама.** Капитал = фактический Equity UTA-счёта (рекомендуется отдельный субаккаунт: сколько на нём лежит, столько и под управлением). Мета-аллокатор распределяет его между стратегиями; размер каждой сделки выводится из Equity, ликвидности стакана L2 и предсказанного EV. Неотключаемые рельсы безопасности задаются долями Equity: ≤15% на тикер, ≥20% свободной маржи, −0.5% дневной убыток → `SYSTEM_LOCKED`, размер одного ордера ≤ min(5% Equity, 10% видимой ликвидности на 5 уровнях). Абсолютный потолок `OQ_CAPITAL_LIMIT_USDT` опционален (0 = без потолка).
3. **Латентность — самокалибровка.** Движок постоянно измеряет RTT до Bybit (p50/p95). Таймауты Chase-Limit и хеджа = max(значение из спецификации, 2·p95 + 30 мс). Если p95 > 250 мс, Circuit Breaker блокирует стратегии, которым латентность критична (MM, треугольный арбитраж), а фандинг продолжает работать с адаптированными таймаутами. Рекомендуемое размещение — Сингапур (AWS ap-southeast-1).
4. **Лимит ордеров:** 6/мин на пару считает только новые входы (ENTRY); amend/cancel/хедж/unwind/котирования — отдельный потолок 120/мин на пару.
5. **`tradebot/` не трогаем**, он работает независимо.
6. **Слой 6** в мастер-промпте отсутствует; наблюдаемость (структурные логи, алерты, статус, kill-switch) реализуется в `ops/`.
7. **Самообучение:** коллектор пишет данные непрерывно; переобучение моделей по расписанию (каждые 24 ч) с walk-forward; новая модель активируется только если превосходит текущую на валидации, иначе остаётся прежняя или эвристика. Мета-аллокатор обновляет апостериорные распределения бандита по реализованному PnL каждой стратегии после каждого закрытого цикла.
8. **Стратегии включены все четыре**, но мета-аллокатор стартует с консервативных априорных весов (funding 70%, pairs 15%, MM 10%, triangular 5%) и сдвигает их по фактическим результатам.

## 11. Что реализовано и как запустить

Все шесть слоёв написаны, полный набор тестов: 392 passed (278 старых тестов бота + 114 тестов `tests/omniquant/`).

**Самообучение (`omniquant/ml/`).**
- `history.py` докачивает с Bybit историю funding, premium index (базис), open interest и часовые свечи и хранит её в Parquet.
- `collector.py` пишет микроструктуру (OFI, VPIN, спред, сделки) часовыми Parquet-чанками и держит их 14 дней.
- `features.py` строит признаки только из данных с меткой времени ≤ t. Обучение и живой инференс используют одну и ту же функцию.
- Модель 1 (LightGBM) оценивает P(следующие k выплат funding ≥ break-even). Порог break-even сам является признаком.
- Модель 2 состоит из двух частей: P(заполнения пассивной заявки за 500 мс) и P(adverse selection | заполнение).
- Валидация (`models.py`): purged walk-forward. Строки, чья метка известна только после начала тестового окна, вырезаются.
- Новая модель выходит в бой (`promotion_gate`), только если выполнены все условия: AUC ≥ `OQ_MIN_MODEL_AUC`, ни один фолд не ниже 0.5, Brier не хуже эвристики, decision-Sharpe не хуже эвристики, AUC не хуже текущей модели.
- Откат на эвристику (`registry.py`, `trainer.py`) срабатывает в трёх случаях:
  - live-Brier модели хуже эвристики на ≥ 60 разрешённых прогнозах;
  - модель хуже эвристики на данных после даты её обучения;
  - файл модели повреждён.
- `meta_allocator.py`:
  - определяет режим рынка: low-vol range, high-vol trend, funding spike, liquidation cascade (с гистерезисом);
  - распределяет капитал Thompson-бандитом с Normal-Inverse-Gamma по реальному PnL циклов, со старением наблюдений (half-life 14 дней);
  - смешивает результат с приорами 70/15/10/5;
  - в режиме cascade масштаб риска 0.25, MM, пары и треугольный арбитраж отключены.

**Оркестратор (`omniquant/app.py`).**
- Порядок старта: хранилище → инструменты, комиссии, часы → потоки → recovery открытых циклов → риск-контуры → контуры данных и обучения → цикл стратегий.
- Режим `observe` ищет возможности и не отправляет ордеров. Режим `trade` торгует.
- Падение watchdog, сверки или цикла стратегий ставит `SYSTEM_LOCKED`.
- Funding-выплаты берутся из transaction log и распределяются по циклам. PnL циклов (в bps) идёт в бандит.

**CLI:**
- `python -m omniquant run [--observe]`
- `status`
- `unlock --operator NAME`
- `kill [--reason]`
- `backfill`
- `train`

**Интеграция с ботом (`tradebot/omniquant_bridge.py`).**
- Движок стартует в `post_init` бота, в том же event loop.
- Режим зависит от `TRADING_MODE`:
  - `paper` → observe;
  - `testnet` → торговля на testnet;
  - `live` → реальная торговля только при `LIVE_TRADING_CONFIRM` и `OQ_LIVE_CONFIRM=I_ACCEPT_REAL_MONEY_RISK`.
- Команда `/oq` показывает статус. `/oq unlock` снимает блокировку, `/oq kill` закрывает позиции движка.
- `/kill` бота закрывает и позиции движка.
- Mini App получает статус по `GET /api/oq/status`. Алерты приходят в Telegram.
- **Отдельный суб-аккаунт обязателен.** Движок торгует только ключами `OQ_BYBIT_API_KEY` / `OQ_BYBIT_API_SECRET` (или `oq_bybit_key` / `oq_bybit_secret` в Vault). Основные ключи бота он не берёт. Watchdog, сверка и kill-switch движка считают весь аккаунт своим.
- Без ключей суб-аккаунта движок работает только в режиме observe.
- `OQ_ENABLED=0` выключает движок. `OQ_MODE=observe` запрещает торговлю принудительно.

**Docker/Railway.** В образ добавлены `omniquant/` и `libgomp1` (нужен LightGBM). Зависимости закреплены в `requirements.txt`. Данные и модели лежат в `$DATA_DIR/omniquant/` на volume Railway.

**Что не проверено.** Работа против живого Bybit не проверялась: из среды разработки хосты `api.bybit.com` и `stream.bybit.com` недоступны. Первый запуск стоит сделать на testnet с суб-аккаунтом.

## 12. Пересмотр модели риска (15.12.2026)

Замечание владельца: правило «−0.5% от дневного пика → закрыть всё и заблокироваться» само создаёт убытки, а система должна продолжать работать сама.

**Почему старое правило вредное**
- Рыночная оценка захеджированной позиции колеблется из-за базиса. Закрытие по рынку на таком шуме платит комиссии на двух ногах и фиксирует временный минус.
- Пик считался внутри дня, поэтому откат после прибыльного дня выглядел как убыток.
- После срабатывания движок стоял до ручного снятия.

**Как устроено теперь**
1. **Риск-капитал** = капитал аккаунта минус нереализованная рыночная оценка полностью захеджированных carry-циклов. Отсчёт ведётся от **исторического максимума** (high-water mark), без дневного сброса.
2. **Лестница вместо рубильника** (`OQ_DD_PAUSE_PCT` / `OQ_DD_DEFENSIVE_PCT` / `OQ_DD_HARD_STOP_PCT`, по умолчанию 0.5 / 1.5 / 3 %):
   - CAUTION: новые сделки на паузе, открытые циклы работают. Снимается сам ниже 0.25 %.
   - DEFENSIVE: направленные стратегии (пары, MM, треугольник) закрываются и ставятся на паузу, carry продолжает зарабатывать. Снимается сам, если просадка ниже 0.75 % держится `OQ_RISK_COOLDOWN_S`.
   - HARD: kill-switch и ручной unlock. После unlock точка отсчёта переносится на текущий капитал.
3. **Катастрофа вне зависимости от просадки:** незахеджированная дельта больше 5 % капитала дольше 60 с ведёт к kill-switch.
4. **Капитал по доказательству.** Пары, MM и треугольник стартуют с весом 2 %. Полный доступ к капиталу стратегия получает после ≥ 30 реальных циклов при P(средний PnL > 0) ≥ 0.9. Если уверенность падает ниже 0.5, вес снова 2 %. Любая стратегия, которая явно теряет в конкретном режиме рынка (P < 0.2 при ≥ 10 исходах), получает 2 % в этом режиме. Освобождённый капитал уходит доказанным стратегиям.
5. **Выход из carry только в плюсе.** Ротация или падение персистентности закрывают цикл, только если реализованный PnL + полученный funding + рыночная оценка − комиссии выхода ≥ 0. Funding ниже нуля две выплаты подряд или глубже точки безубыточности закрывает цикл в любом случае, чтобы не терять дальше.
6. `/oq rebase` сбрасывает максимум капитала после вывода средств с суб-аккаунта.

«Никогда не уходить в минус» не может гарантировать ни одна система. Цель: убытки редкие и небольшие, без фиксации шума, а капитал достаётся только тому, что доказало доходность.

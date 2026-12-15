# Договор об API между фронтендом Mini App и бэкендом

Это шов между зонами (см. `docs/COLLAB.md`). Фронтенд (`static/**`) зависит только от этих эндпоинтов, бэкенд
обязан их держать. Менять — согласованно: сперва правим этот файл, потом обе стороны.

Общее:
- Все `/api/*` требуют заголовок `X-Init-Data` (Telegram WebApp initData). Проверка подписи и списка
  разрешённых id — в middleware `webapp.build_app`. Без доступа — `403 {"error": "нет доступа"}`.
- Ошибки: `400` (неверный ввод), `403` (нет доступа), `409` (занято/конфликт), `503` (биржа недоступна),
  `500` (прочее). Тело ошибки: `{"error": "<текст>"}`.
- Данные счёта/сделок/чата не кэшируются (`Cache-Control: private, no-store`). Публичные рыночные — кэш 2–5 c.

## Эндпоинты (ведёт фронтенд, в `webapp.py`)

| Метод | Путь | Назначение |
|---|---|---|
| GET | `/` | HTML оболочки Mini App |
| GET | `/health` | проверка живости (`X-Tradebot-Version`) |
| GET | `/api/state` | полное состояние: счёт, позиции, миссия, лимиты, история капитала, чат, активность |
| GET | `/api/markets` | список пар с ценой, изменением 24ч, оборотом (публичное) |
| GET | `/api/book?symbol=` | стакан (12 уровней, публичное) |
| GET | `/api/chart?symbol=&interval=` | свечи + маркеры входов/выходов + текущая позиция |
| GET | `/api/symbols` | символы: открытые позиции + из настроек |
| GET/POST | `/api/favorites` | избранные пары пользователя |
| POST | `/api/demo/preview`, `/api/demo/confirm` | демо-заявка: расчёт и подтверждение по токену |
| GET/POST | `/api/lab` | сравнение стратегий на истории (кандидат на удаление — см. COLLAB) |
| POST | `/api/chat`, `/api/chat/clear` | сообщение агенту / очистка истории |
| POST | `/api/close` | закрыть позицию `{symbol}` |
| POST | `/api/mission/stop` | остановить миссию |
| POST | `/api/kill` | аварийная остановка |
| POST | `/api/resume` | снять паузу |
| POST | `/api/keys` | сохранить ключи Bybit `{key, secret}` (проверяются, без Withdraw) |
| GET | `/api/settings` | режим, статус vault, подсказка по ключу |

## Эндпоинты бэкенда (ведёт бэкенд, регистрируются из своих модулей)

Регистрируются на уже собранном приложении из `bot.py` (`autopilot.register_routes(app, ...)`), не правя
список маршрутов `webapp.py`.

### Автотрейдинг — `GET/POST /api/autopilot`

Режим «агенты сами ищут лучшие пары и торгуют». Ордера идут через риск-менеджер (размер от стопа, стоп
обязателен, лимиты в силе).

`GET` → текущее состояние:
```json
{ "enabled": false, "max_positions": 2, "max_orders_per_day": 6, "scan_top": 8,
  "min_turnover_musd": 50.0, "max_spread_bps": 8.0,
  "positions": ["SOLUSDT"], "orders_today": 1 }
```

`POST` с частичными настройками (любые поля из `GET`, кроме `positions`/`orders_today`) → применяет и
возвращает новое состояние. `max_positions` обрезается до лимита риска, `scan_top` ≤ 25. Пример:
```json
{ "enabled": true, "max_positions": 2 }
```
Поле `enabled: true` включает фоновый поиск пар и автоторговлю в рамках лимитов. В реальном режиме требует,
чтобы реальная торговля была подтверждена (иначе риск-менеджер отклонит сами сделки).

Для демо-кнопок сервер подтверждает `paper_control: true` только в paper. Клиент не разрешает менять
настройку без этого поля; `POST` вне paper отклоняется. Успешный POST возвращает сохранённое состояние,
а не подтверждение запуска такта или сделки. Остановка блокирует допуск новых действий; одна
ранее начатая виртуальная операция может завершиться, открытые позиции не закрываются этой командой.

Состояние автотрейда также видно в `GET /api/state` в поле `autotrade` (общий флаг) — фронтенд может показывать
переключатель и там.

### Шаблонные миссии «возьми X → сделай Y» — `POST /api/mission/start`, `GET /api/mission/presets`

Запуск миссии кнопкой, без Claude. Бюджет = максимальный убыток миссии, цель = целевой капитал миссии.
Команда агентов (режим рынка → стратег → риск-менеджер) сама ведёт миссию к цели; суммарный убыток ≤ бюджет.

`GET /api/mission/presets` → список шаблонов для кнопок:
```json
{ "presets": [ {"budget": 5, "target": 50}, {"budget": 10, "target": 100},
               {"budget": 20, "target": 200}, {"budget": 50, "target": 500} ],
  "max_budget": 50.0 }
```
Пресеты уже отфильтрованы по лимиту `max_budget` — показывай их как есть.

`POST /api/mission/start` с телом `{ "budget": 10, "target": 100, "days": 7 }` (`days` необязателен, по
умолчанию 7) → `{ "ok": true, "mission_id": 1, "goal": "...", "budget": 10, "target": 100, "days": 7 }`,
либо `{ "error": "..." }` со статусом 400 (цель ≤ бюджета, бюджет больше лимита, уже есть активная миссия).

Прогресс и статус миссии приходят в `GET /api/state` (поле `mission` / `mission_full`). Остановка — существующий
`POST /api/mission/stop`.

### Журнал сделок и статистика — `GET /api/stats?days=N&limit=M` (зона `trade-stats`, `trade_log.register_routes`)
Только закрытые сделки из журнала. `days` — 1…3650 или не задан (всё время), `limit` — сколько последних сделок (1…200, по умолчанию 50).
```json
{"days": 30, "mode": "paper", "note": "…",
 "stats": {"trades": 5, "wins": 3, "losses": 2, "flat": 0, "winrate_pct": 60.0, "net_pnl": 23.09,
           "gross_profit": 29.49, "gross_loss": -6.4, "profit_factor": 4.61, "avg_win": 9.83, "avg_loss": -3.2,
           "expectancy": 4.62, "avg_r": 0.75, "r_trades": 5, "max_dd_usdt": 4.2, "max_dd_pct": 0.43,
           "max_win_streak": 1, "max_loss_streak": 1, "best": {…}, "worst": {…}, "first_ts": 0, "last_ts": 0,
           "by_day": [{"period": "2026-12-13", "trades": 1, "wins": 1, "losses": 0, "pnl": 4.9}],
           "by_week": [{"period": "2026-W50", …}], "by_source": [{"source": "agent", …}]},
 "recent": [{"id": 1, "symbol": "BTCUSDT", "side": "Buy", "qty": 1, "entry": 100, "exit": 110, "pnl": 9.79,
             "opened": 0, "closed": 0, "exit_reason": "take_profit", "source": "agent", "reason": "…",
             "stop": 95, "target": 110, "risk_usdt": 5, "r": 1.96, "mission": null}]}
```
`r = pnl / (qty × |entry − stop|)`; если стоп входа не найден, `r`/`risk_usdt` = null и сделка не входит в `avg_r`.
`max_dd_*` — по кривой реализованного P&L. `source`: signal | autopilot | agent | manual_demo | unknown.

## Услуги, профиль, настройки (зона `ui-services`, регистрируются из `services_api.register_routes`)

Подпись Telegram проверяет общий middleware. Ошибки — `{"error": "..."}`: `400` ввод, `403` неверный PIN/блокировка,
`409` недоступно в текущем режиме (например, перевод в демо). Деньги: в `paper` двигается только виртуальный кэш;
в `testnet/live` — Bybit V5 asset API ключами бота (ключи без права Withdraw, вывод на внешний адрес не делается).
Ввод/вывод средств сдвигает базу риск-менеджера (`peak_equity`, `day_start_equity`, `last_equity`) на ту же сумму.

| Метод | Путь | Назначение |
|---|---|---|
| GET | `/api/me` | профиль: `user` (из Telegram), `mode`, `keys_set`, `key_hint`, `operators`, `fee_bps`, `limits`, `pin_set`, `prefs`, `exchange` (live/testnet: `uid`, `vip`, `permissions`, `ips`, `withdraw`, `fees`) |
| GET/POST | `/api/prefs` | личные настройки: `nickname`, `colors` (`green-up`/`red-up`), `wake_lock`, `quick` (до 8 id услуг), `alerts_on`, `report`, `report_hour`, `tz_offset_min` |
| POST | `/api/pin` | `{pin, old?}` — включить/сменить финансовый PIN (4–8 цифр); `pin: ""` — отключить |
| GET | `/api/wallet` | счета и монеты: paper — `PAPER`; live — `UNIFIED` + `FUND` |
| POST | `/api/funds/paper` | `{action: deposit|withdraw|reset, amount?, pin?}` — только paper |
| GET | `/api/funds/deposit?coin=` | адреса депозита по сетям (testnet/live) |
| POST | `/api/funds/transfer` | `{coin, amount, from, to, pin?}`, счета `FUND`/`UNIFIED` (testnet/live) |
| POST | `/api/convert/quote`, `/api/convert/confirm` | `{from, to, amount}` → `{quote_id, rate, to_amount, expires}`; `{quote_id, pin?}` → `{ok, status}` |
| GET/POST | `/api/alerts` | ценовые оповещения: `{symbol, price, note?}` — создать, `{delete: id}` — удалить. Проверка каждые 20 c, сообщение в личный чат один раз |
| POST | `/api/export` | CSV закрытых сделок — бот присылает файлом в личный чат |
| POST | `/api/report` | сводка счёта в личный чат; ежедневная — по `prefs.report`/`report_hour` |

Фронт: `window.Services.open(id, opts)` из `static/services.js` открывает рабочий экран любой услуги
(`deposit`, `withdraw`, `transfer`, `convert`, `alerts` с `{symbol}`, `calc`, `pulse`, `export`, `report`, `profile`,
`security`, `settings`, `notifications`, `fees`, `keys`, `pin`, `help`, `about`, `services`).

## Обмен (своп), только non-custodial (зона `swap`, регистрируются из `swap.register_routes`)

Средства пользователя не проходят через проект: котировки и передача — к внешним провайдерам. Ошибки — `{"error": "..."}`
со статусом `400`. Провайдеры: LI.FI (`kind: dex`, транзакцию подписывает кошелёк пользователя), ChangeNOW и Exolix
(`kind: instant`, адрес депозита — провайдера). `demo: true` — только когда все провайдеры демо (`SWAP_DEMO=1` или нет ни одного реального).

| Метод | Путь | Назначение |
|---|---|---|
| GET | `/api/swap/assets` | `{demo, non_custodial, assets: [{code, name, network}], providers: [{id, name, kind, demo}]}` |
| GET | `/api/swap/quotes?from=&to=&amount=` | `{from, to, amount, demo, quotes: [Quote], unavailable: [{provider, name, error}], ttl, ts}`; `quotes` по убыванию `amount_out`, у первой `best: true`. `Quote = {provider, name, kind: dex|instant, amount_in, amount_out, rate, fee_pct (null — в курсе), network_fee (null — в курсе), gas_usd (газ отправителя, DEX), eta_min, fixed_rate, min_amount, demo, best}` |
| POST | `/api/swap/prepare` | `{provider, from, to, amount, payout_address, refund_address?}` → `{quote, handoff: {provider, kind, payout_address, refund_address, deposit_address (адрес провайдера, в демо null), deposit_extra_id, order_id, status_url, redirect_url, transaction (DEX: к подписи кошельком), steps, demo}, non_custodial: true}`. Адреса проверяются по формату сети монеты; для `dex` `refund_address` — обязательный кошелёк-отправитель. У `instant` вызов создаёт заявку у провайдера |

Фронт: `window.Swap.open({from, to, amount})` из `static/swap/swap.js`.

## Живые данные Bybit (зона `bybit-api`, регистрируются из `market_api.register_routes`)

Только чтение. Источник — WebSocket Bybit V5 (`tradebot/bybit_ws.py`), при его недоступности — REST.
Числа тикера — строки Bybit как есть (точность не теряется). Выключить потоки: `BYBIT_WS=0`.

| Метод | Путь | Назначение |
|---|---|---|
| GET | `/api/market/info?symbol=BTCUSDT` | `{symbol, server_ts, live, ticker, instrument, funding_history, open_interest, long_short, errors?}`. `ticker = {last, mark, index, funding, next_funding_ms, oi, oi_value, bid, ask, spread_bps, change, high, low, turnover, volume, source: ws\|rest}`; `instrument = {tick, qty_step, min_qty, min_notional, max_qty, max_mkt_qty, max_leverage, status}` (`null` — лимит неизвестен); `funding_history = [{ts, rate}]` (24 последних), `open_interest = [{ts, oi}]` (1 ч, 24), `long_short = [{ts, buy, sell}]` (доли аккаунтов, 1 ч, 24). Часть без данных попадает в `errors: {часть: текст}`, остальные отдаются. `live: true` — тикер из WebSocket |
| GET | `/api/stream/status` | `{enabled, public: {connected, topics, tickers, klines, connects, last_error, last_frame_age_s}, private: {connected, authed, seeded, positions, open_orders, executions} \| null}` — диагностика |
| WS | `/live-stream` | Пуш тикеров без опроса. Тот же origin; первый кадр `{init: <Telegram initData>, symbols: ["BTCUSDT", ...] (1–20), interval?: "1"\|"5"\|"15"\|"60"\|"240"\|"D"...}`. Сервер шлёт `{type: "tickers", data: {SYM: ticker}, server_ts}` — только изменившиеся пары; при `interval` — `{type: "kline", symbol, interval, bar: {start, end, open, high, low, close, volume, turnover, confirm}}` для первой пары; `{type: "unavailable"}` — поток Bybit прервался (показывайте прочерк, не старую цену). Других команд после первого кадра нет (закрытие 1008). Сессия до 300 с, затем откройте новую с свежей подписью |

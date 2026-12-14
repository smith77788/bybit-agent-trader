# Bybit V5: карта возможностей и что из неё есть в проекте

Справочник — Go SDK [hirokisan/bybit](https://github.com/hirokisan/bybit) (файлы `v5_*_service.go`, `v5_ws_*.go`)
и официальная документация [Bybit V5](https://bybit-exchange.github.io/docs/v5/intro). Код SDK не подключён (у нас Python и
официальный `pybit`), SDK служит полной картой маршрутов, тем WebSocket и форматов ответов.

Обозначения: ✅ есть в проекте · 🆕 добавлено в зоне `bybit-api` · ⏸ сознательно не берём (причина) · ○ кандидат на потом.

## WebSocket (главное: живые данные вместо HTTP-опроса)

| Тема | Где | Статус |
|---|---|---|
| `tickers.{SYM}` (linear) — last/mark/index, фандинг, OI, bid1/ask1, 24ч | `bybit_ws.PublicStream` | 🆕 подписка по требованию: первый `last_price`/`ticker` идёт в REST и ставит символ в подписку, дальше цена из потока без HTTP. Простой 15 мин — отписка, до 120 тем |
| `kline.{INT}.{SYM}` — текущая свеча | `bybit_ws.PublicStream` | 🆕 для пуша в Mini App (`/live-stream`) |
| `orderbook.50.{SYM}` | `book_stream.py` (GPT dots, `/market-stream`) | ✅ уже было, не трогаем |
| `publicTrade.{SYM}`, `liquidation`/`allLiquidation.{SYM}` | — | ○ лента сделок и ликвидаций для аналитики |
| `position.linear`, `order.linear`, `execution.linear`, `wallet` (приватные) | `bybit_ws.PrivateStream` | 🆕 только testnet/live с ключами. Авторизация HMAC (`GET/realtime{expires}`), после подписки — засев из REST, сообщения на время засева буферизуются. `positions()`, `equity()`, `available_balance()`, `open_orders()`, `executions()` берут данные из потока, пока он здоров; иначе REST. Исполнения пишутся в журнал (`execution`) |
| Trade WebSocket (`order.create` по WS) | — | ⏸ заявки только через REST и риск-менеджер; скорость входа здесь не узкое место |

Правила свежести: значение отдаётся, только пока соединение живо (кадр от биржи не старше 45 с, ping каждые 20 с) и по
символу пришёл снапшот в этом соединении. Дельта без снапшота игнорируется. При разрыве кэш очищается, вызовы
возвращаются к REST, переподключение с паузой 1→30 с, подписки восстанавливаются сами. Выключить: `BYBIT_WS=0`.

## REST: market (публичные, ключи не нужны)

| Маршрут | Метод в `exchange.py` | Статус |
|---|---|---|
| `/v5/market/kline` | `candles` | ✅ (пауза при 403) |
| `/v5/market/tickers` | `tickers`, `ticker`, `last_price`, `funding_rate` | ✅ / 🆕 `ticker` — полный тикер, из WS при наличии |
| `/v5/market/orderbook` | `orderbook` | ✅ |
| `/v5/market/instruments-info` | `instrument`, `instruments_all` | 🆕 полные фильтры: `maxOrderQty`, `maxMktOrderQty`, `maxLeverage`, `min/maxPrice`, `status`; кэш 6 ч (раньше вечный); `instruments_all` — все пары постранично. `round_qty` не превышает `maxMktOrderQty`, иначе Bybit отклонил бы весь ордер |
| `/v5/market/funding/history` | `funding_history` | 🆕 |
| `/v5/market/open-interest` | `open_interest` | 🆕 |
| `/v5/market/account-ratio` | `long_short_ratio` | 🆕 доля лонгов/шортов |
| `/v5/market/recent-trade` | `recent_trades` | 🆕 |
| `/v5/market/risk-limit` | `risk_limits` | 🆕 |
| `/v5/market/mark-price-kline` | `mark_candles` | 🆕 цена маркировки (по ней срабатывают стопы и ликвидации) |
| `/v5/market/time` | `server_time_ms` | 🆕 |
| `index-price-kline`, `premium-index-price-kline`, `historical-volatility`, `insurance` | — | ○ |

## REST: trade / position / account (приватные)

| Маршрут | Метод | Статус |
|---|---|---|
| `/v5/order/create`, `cancel`, `cancel-all`, `realtime` | `market_order`, `place`, `cancel_order`, `cancel_all`, `open_orders` | ✅ |
| `/v5/order/amend` | — | ⏸ изменение заявки в обход `RiskManager.plan()`; добавлять только через риск-менеджер |
| `/v5/order/history` | `order_history` | 🆕 |
| `/v5/execution/list` | `executions` | 🆕 исполнения с комиссиями |
| `/v5/position/list`, `set-leverage`, `trading-stop`, `closed-pnl` | `positions`, `ensure_leverage`, `set_tpsl`, `closed_pnl` | ✅ |
| `switch-mode`, `switch-isolated`, `set-tpsl-mode`, `set-risk-limit` | — | ⏸ меняют настройки счёта; только явным решением владельца |
| `/v5/account/wallet-balance` | `equity`, `available_balance` | ✅ (из WS при наличии) |
| `/v5/account/fee-rate` | `fee_rates` | 🆕 настоящие комиссии счёта (в paper — `FEE_BPS`) |
| `/v5/account/info`, `transaction-log`, `collateral-info` | — | ○ |
| `/v5/user/query-api` | `key_permissions` | ✅ проверка ключа (без права вывода) |

## REST: asset

Депозит, перевод между счетами, информация о монетах ведёт зона `ui-services` (`services_api.py`, через `query`).
Вывод (`/v5/asset/withdraw/create`) ⏸ запрещён: ключ с правом вывода отклоняется при подключении.

## Для фронтенда

`GET /api/market/info`, `GET /api/stream/status`, WebSocket `/live-stream` — формы в `docs/API_CONTRACT.md`.
Экраны могут заменить периодический опрос `/api/markets` и цены выбранной пары на `/live-stream`.

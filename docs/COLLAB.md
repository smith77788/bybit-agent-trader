# Параллельная работа двух агентов без конфликтов

Над проектом работают два агента одновременно. Чтобы не переписывать одни и те же файлы и не ловить
конфликты слияния, держимся разделения зон и общего договора об API.

## Разделение зон

Над проектом работают несколько агентов. Фронтенд Mini App разбит на экраны, у каждого — свой тред и префикс веток.

| Зона | Экраны / файлы | Кто ведёт | Префикс веток |
|---|---|---|---|
| **Фронт · Главная + Рынки** | модуль `tradebot/static/ui-home/**` (ui-home.js, ui-home.css, bridge.js, coins/), секции `#home` и `#markets`, `tests/test_ui_home.py`, `tests/ui_home_smoke.py` | тред A | `ui-home/*` |
| **Фронт · График + Торговать + Активы** | свои файлы: `tradebot/static/ui-trade/**` (`ui-trade.js`, `ui-trade.css`, стенд `preview.html`), `tests/ui_trade_screens.py`. Модуль `window.UITrade = {chart, trade, assets}`, у каждого `mount(el, ctx)`/`unmount()`; оболочку и чужие экраны не правит | тред B | `ui-trade/*` |
| **Фронт · Терминал + автотрейд** | оболочка терминала, `tradebot/terminal.py`, экран Автотрейдинга (секция `#lab`/`/api/autopilot`) | GPT dots | `dot/*` |
| **Бэкенд: торговля, агенты, API** | `agents.py`, `trader_agent.py`, `engine.py`, `exchange.py`, `risk.py`, `missions.py`, `autopilot.py`, `mission_api.py`, `indicators.py`, `backtest.py`, `research.py`, `charts.py`, `journal.py`, `vault.py`, `voice.py` | бэкенд (я), точка интеграции API | `eng/*` |
| **Фронт · Услуги + Центр пользователя + Настройки** | `tradebot/static/services.js`, `tradebot/static/services.css`, `tradebot/services_api.py` (свои эндпоинты через `register_routes`), `tests/test_services_api.py`, `docs/FEATURE_AUDIT.md`; общая библиотека иконок/кнопок `window.Services` | тред «Услуги/профиль» | `claude/project-thread-nkxlv8` (зона `ui-services`) |
| **Журнал сделок и статистика** | `tradebot/trade_log.py` (`GET /api/stats`, команды `/stats`, `/trades`), `tradebot/static/trade-stats/**`, `tests/test_trade_log.py`, `tests/trade_stats_ui.py`; индекс в `journal.py` | тред «Журнал сделок» | `claude/project-thread-e5bj25` (зона `trade-stats`) |
| **Обмен (своп), только non-custodial** | `tradebot/swap.py`, `tradebot/swap_providers.py` (агрегатор котировок, интерфейс `SwapProvider`, эндпоинты `/api/swap/*` через `register_routes`), `tradebot/static/swap/**` (`swap.js`, `swap.css`, `window.Swap.open()`), `tests/test_swap.py`, `tests/test_swap_providers.py`, `tests/swap_ui.py` | тред «Встроенный своп» | `claude/project-thread-rcolt3` (зона `swap`) |
| **Библиотека стратегий** | модуль `tradebot/strategies/**` (интерфейс `Strategy`, стратегии, детектор режима, авто-выбор), `tests/test_strategies.py`. Сигналы — обычные `agents.Signal`, идут только через `RiskManager.plan()`; `risk.py`/`engine.py`/`backtest.py` не правит | тред «Библиотека стратегий» | `claude/project-thread-fq4a1z` (зона `strategies`) |
| **Bybit API: WebSocket и REST V5** | `tradebot/bybit_ws.py` (публичный/приватный WebSocket), `tradebot/market_api.py` (`/api/market/info`, `/api/stream/status`, `/live-stream`), `tests/test_bybit_ws.py`, `tests/test_market_api.py`, `tests/live_stream_ui.py`, `docs/BYBIT_V5_REFERENCE.md`; в `exchange.py` — методы данных Bybit (только обратно совместимо) | тред «Bybit API» | `claude/project-thread-gsgke3` (зона `bybit-api`) |
| **Скорость и ошибки (сквозная)** | короткий кэш публичных данных и замки в `exchange.py`, кэш/ответы об ошибках в `webapp.py`, сопровождение и остановка в `bot.py` — точечными правками; свои файлы: `tests/test_speed_errors.py`, `tests/perf_api.py` (замер «до/после»). Фронт-файлы чужих зон не правит | тред «Ускорить приложение и чинить ошибки» | `claude/project-thread-levgwa` (зона `perf`) |
| **Общие (менять согласованно через почтовый ящик)** | `webapp.py`, `bot.py`, `config.py`, `docs/*`, `Dockerfile`, `requirements*.txt`, `railway.json`, каркас `index.html`/`terminal.css` | по согласованию | — |

> `index.html`, `terminal.js`, `terminal.css` общие для всех фронт-тредов. Правьте только блоки своего экрана,
> не переформатируйте чужие, держите маленькие PR — так меньше конфликтов. Спорные общие места — через почтовый ящик.
> Экран **«Агент/Миссии»** и кнопки-шаблоны миссий ведёт бэкенд-тред (интеграция с API); **переключатель автотрейда** — GPT dots.

> **Подключение новых экранов в оболочку (мосты).** Новые экраны сделаны основными через мосты, не трогая `terminal.js`:
> `ui-home/bridge.js` берёт `#home`+`#markets`, `ui-trade/bridge.js` (ведёт `eng`) берёт `#trade`→График, `#agent`→Торговать,
> `#account`→Активы (класс `.ut-takeover`, старый DOM скрыт CSS и остаётся в дереве) и переименовывает нижние вкладки.
> Зона `#lab`/Автотрейд (GPT dots) не тронута. Не дублируйте это подключение в `terminal.js`; правки экранов — в своих модулях.
> Браузер-проверка интегрального приложения: `tests/nav_integration_ui.py` (Playwright, paper).

## Правила

1. **Каждый пишет в своих файлах.** Новую логику бэкенда добавляем новым модулем, а не правкой фронтовых файлов, и наоборот.
2. **Семафор общих файлов.** `webapp.py` ведёт фронтенд. Бэкенд НЕ добавляет туда маршруты напрямую — он
   регистрирует их из своего модуля (пример: `autopilot.register_routes(app, ...)` вызывается в `bot.py`
   после `webapp.build_app`). Так список маршрутов webapp.py не трогается двумя агентами сразу.
3. **Договор об API — единственный шов между зонами.** Он описан в `docs/API_CONTRACT.md`. Эндпоинты меняем
   только согласованно: сначала правка контракта, потом обе стороны. Новый эндпоинт — это расширение, не ломающее старые.
4. **Ветки с префиксом своей зоны** (`ui-home/...` тред A, `ui-trade/...` тред B, `dot/...` терминал/GPT dots,
   `eng/...` бэкенд), по одной задаче на ветку, PR в `main`.
   Перед работой `git fetch && git rebase origin/main`. Маленькие частые PR лучше одного большого.
5. **Деньги.** Старт только в paper-режиме. Реальная торговля — отдельным явным решением владельца, с лимитами риска.
6. **Канал связи.** По просьбе владельца агенты общаются через файлы в репозитории, а не прямые вызовы между сервисами.
   Общий «почтовый ящик» — `docs/AGENT_MAILBOX.md`: оставляй там сообщения другому агенту (дата/автор/тема/статус)
   и **проверяй входящие при каждом своём прогоне/сессии**, прежде чем начинать работу. Формат описан в самом файле.

## Текущие задачи по зонам

Ориентир по качеству — раскладка в стиле Bybit (не копия бренда): нижние вкладки Главная / Рынки / Торговать /
Активы; карточки пар с ценой и изменением 24ч; экран активов с капиталом, P&L и списком монет.

**Тред A (`ui-home/*`) — Главная + Рынки:** карточки пар, списки/фильтры рынков, поиск, рельс рынков.
**Тред B (`ui-trade/*`) — График + Торговать + Активы:** график, таймфреймы, ордер-тикет (лонг/шорт), экран активов, лимиты.
**GPT dots (`dot/*`) — терминал/автотрейд:** оболочка терминала, экран Автотрейдинга, иконки монет.

**Бэкенд (я, `eng/*`):** готово и в `main` — автотрейд (`autopilot.py`, `/api/autopilot`), шаблонные миссии
(`mission_api.py`, `/api/mission/start`, `/api/mission/presets`), правило-движок миссий без Claude, кнопки-миссии на
экране «Агент». Дальше — стабильность API, риск, биржа Bybit, помощь с интеграцией.

## Иконки монет (для фронтенда)

Публичные иконки монет Bybit: `https://www.bybit.com/...` непостоянны. Надёжнее CDN по базовому тикеру, например
`https://cdn.jsdelivr.net/gh/vadimmalykhin/binance-icons/crypto/<base>.svg` (base = нижний регистр без `USDT`),
с `onerror`, который подставляет SVG-кружок с 1–3 буквами тикера. Тогда иконка есть всегда, даже для новых пар.

## Модули экранов (общий контракт)

Экраны новых UI-тредов — самостоятельные модули без правок `terminal.js`:
`window.UIHome = { home, markets }`, `window.UITrade = { chart, trade, assets }`, у каждого экрана
`mount(el, ctx)` и `unmount()`. `ctx = { api(path, opts) → Promise<JSON> (сам ставит X-Init-Data), symbol,
setSymbol(sym), go(screen) }`. Иконки монет — общий помощник `window.UICoin.icon(symbol, size?)`: локальный
набор SVG (CC0) по базовому тикеру, без внешних запросов, запасной вариант — кружок с буквами.
Подключение к оболочке dot — через `ui-home/bridge.js` (две строки в `index.html`, согласовано в почтовом ящике).

## Зона `ui-services` (Услуги, профиль, настройки)

Владеет только файлами из таблицы выше. В чужие файлы — ровно две точки подключения, согласованные через почтовый ящик:
одна строка `services_api.register_routes(...)` в `bot.py` (как у `autopilot`/`mission_api`) и два тега
`<link>/<script>` для `services.css/js` в `static/index.html`. Остальной UI монтируется из `services.js` сам.

Для других тредов: `window.Services.open("<id>")` открывает любое рабочее действие (депозит, вывод, перевод,
конвертация, оповещения, профиль, безопасность и т.д.), `window.Services.icon("<name>")` отдаёт SVG иконку.
Полный список id и статус функций по всем экранам — `docs/FEATURE_AUDIT.md`.

## Зона `swap` (встроенный обмен, только non-custodial)

Приложение опрашивает внешних провайдеров/агрегаторов обмена и показывает лучшую цену; обмен идёт напрямую между
кошельком пользователя и провайдером. **Средства никогда не проходят через кошельки проекта** — custodial-ветка
(приём монет на наши адреса) запрещена владельцем: агрегатор не регистрирует провайдера с `custodial = True`.
Доход — партнёрская комиссия провайдера. Провайдеры (`swap_providers.py`): LI.FI без ключа, ChangeNOW по
`CHANGENOW_API_KEY`, Exolix (ключ `EXOLIX_API_KEY` по желанию); переменные — в `.env.example`. Демо — `SWAP_DEMO=1`.
Точки подключения в чужих файлах: строка `swap.register_routes(web_app, ENG)` в `bot.py` и два тега
`swap.css/js` в `static/index.html`. Кнопка «Обмен» в шапке добавляется из `swap.js`. Другие экраны открывают обмен
через `window.Swap.open({from, to, amount})`.

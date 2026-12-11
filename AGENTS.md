# AGENTS.md — расширенный контекст проекта Breakout Desk

Этот файл — **первый**, который должен прочитать ИИ-агент или новый разработчик. Он даёт
полную картину без чтения ~69 тыс. строк кода. Подробный посемодульный справочник —
[`docs/CODE_MAP.md`](docs/CODE_MAP.md), API/CLI — [`docs/API_REFERENCE.md`](docs/API_REFERENCE.md),
эксплуатация — [`docs/OPERATIONS.md`](docs/OPERATIONS.md).

Версия: `1.0.0rc1` (`pyproject.toml`, `src/walt_breakout/__init__.py`).
Репозиторий: публичный `https://github.com/vi13x/breakout-desk`, ветка `master`.
Рабочая директория: корень проекта. ОС пользователя: Windows.

---

## 1. Что это за проект

Breakout Desk — десктопный терминал для paper-торговли на Hyperliquid с **опциональным**
реальным исполнением через официальный Walt MCP и **owner-only пультом в Telegram**.

Три независимых режима:

1. **Paper** — виртуальный счёт, стратегии пробоя/отката/диапазона/adaptive/extra, движок + SQLite-ledger.
2. **Live (Walt)** — реальные сделки только после явного подтверждения владельца; плечо 1×, fail-closed при неясном ответе, жёсткие лимиты.
3. **Telegram-пульт** — команды и HTML-карточки для управления десктопом с телефона; бот стартует вместе с приложением.

Приложение запускается **обычным видимым окном**, без системного трея и без браузера.

---

## 2. Жёсткие запреты и ограничения

- ❌ **Не добавлять веб-версию/локальный браузерный пульт.** `launch_web.pyw`, `docs/LOCAL_WEB.md`,
  `scripts/miniapp_tunnel.ps1`, флаги `--open-browser`, `--miniapp-port` и открытие браузера
  удалены намеренно. Не восстанавливать.
- ❌ **Не возвращать системный трей/автозапуск в трее** (`tray.py`, `autostart.py`,
  `--start-minimized`, RPC `set_tray_autostart`) — удалено по просьбе пользователя.
- ❌ **Не вставлять токен бота, ключи Walt или секреты в исходники/доки/логи.** Токен хранится
  в DPAPI (`settings.json` → `token_dpapi`), в Go/tgauth — только в памяти.
- ❌ **Не использовать эмодзи в `telegram_control.py`**: тест требует отсутствия символов `>= 0x1F000`.
  Использовать типографику: `◆ ● ○ ◇ ▣ ◈ ◎ ▤ ▾ ↻ ⚖ ✋ ⏳`.
- ❌ Не убирать `html_module.escape` из `_h()` — данные Walt/Engine должны экранироваться
  перед `parse_mode=HTML`.
- ❌ Не включать webhook для бота: пульт работает на long polling и проверяет `getWebhookInfo`.
- ❌ Не запускать две копии с одним каталогом данных (`ProcessLock`).
- ⚠️ Изменение `strategy`/`risk` меняет `Config.state_identity`; старый ledger отклоняется
  `ValueError: Ledger schema/config mismatch`. После правок обновить identity в БД и заново
  авторизовать исполнителя. Подробности — [OUTPUTS](docs/OPERATIONS.md).

---

## 3. Структура репозитория (255 файлов, 69 094 строки)

| Путь | Строк | Что внутри |
|---|---:|---|
| `src/walt_breakout/` | 35 042 | 66 Python-модулей ядра + UI (HTML/CSS/JS) + resources. |
| `tests/` | 22 262 | 91 файл: pytest + node:test (`.cjs`). |
| `config/` | 4 813 | Канонические TOML/JSON, включая снимок каталога Walt. |
| `network/` | 3 858 | Go-шлюз, tgauth, egress, Mini App, лицензии. |
| `docs/` | 1 248 | ARCHITECTURE, DESKTOP, WALLET_INTEGRATION, VALIDATION, TELEGRAM_CONTROL, TESTING, CODE_MAP, API_REFERENCE, OPERATIONS. |
| корень | 961 | README, AGENTS, pyproject, launchers, requirements, Docker. |
| `packaging/`, `.github/`, `scripts/`, `examples/`, `assets/` | 910 | Упаковка, CI/CD, sync-утилита, демо-данные. |

`config/` — канонический источник; `src/walt_breakout/resources/config/` — зеркало для
setuptools/PyInstaller. После правки запустить `python scripts/sync_resources.py`, проверить
`--check`.

---

## 4. Архитектура и потоки

### 4.1 Paper-цикл

```
Hyperliquid WS/REST или CatalogPaperFeed
  → feed.py / catalog_feed.py (CandleBuffer, только ЗАКРЫТЫЕ бары)
  → engine.py / adaptive_engine.py / strategies_extra.py (сигнал)
  → strategy.py + risk.py + analysis.py (гейты, RSI/эффективность/тренд)
  → adapters/paper.py → store.py (SQLite, WAL, synchronous=FULL, ProcessLock)
  → TerminalApi.get_state → UI / TelegramNotifier
```

- `engine.py::Engine.on_signal`.emit signal-событие с `setup_blockers`, `filters_enabled`, `source_ready`.
- `risk.py::size_position` — Decimal-сайзинг, лимиты, резерв, комиссии, проскальзывание.
- `store.py::Store` — транзакции, identity ledger, event log, блокировка процесса.
- `runtime.py::run_bot` — async-цикл CLI/headless, health-файл.

### 4.2 Live (Walt MCP)

```
signal event → live_execution.py::LiveExecution.on_signal (только blockers=[] и filters=true)
  → live_planning.py::plan_open (чистый сайзинг, slippage, min_size, лимиты)
  → prepare_open → pending (nonce/TTL) → execute → Walt MCP → сверка позиций
```

- `walt_mcp.py` — OAuth PKCE S256, state, localhost callback, vault в DPAPI/keyring, scopes
  `perps.readonly`, `perps.trade`.
- `live_execution.py` (~1958 строк) — критический файл: монитор, синхронизация счёта, recovery,
  position loop, автоматические входы и выходы, early exit.
- `protection_math.py` — конвертация PnL в % от маржи, SL/TP intent.
- `position_policy.py` / `executor_state.py` — привязка политики к открытой позиции и
  долгосрочное разрешение исполнителя.
- При неясном ответе — **fail-closed** `_has_uncertain()`, `reconcile_uncertain()`.
- Ранний выход: `_refresh_readback` читает `perps_latest_rate` в `self._marks`;
  `_inspect_position` после 60 сек закрывает позицию при возврате цены к entry
  (`long ≤ ref×0.998`, `short ≥ ref×1.002`), причина `thesis_invalidated`.

### 4.3 Telegram-пульт

```
DesktopController / TerminalApi
  └─ TelegramControl (owner-only, long polling, HTML-карточки)
       ↓ Go egress → Telegram Bot API
```

- `_menu()` — inline-клавиатура; `_send_html()` + `_h()` — HTML-карточки; `_button()` —
  одноразовые callback-алиасы с привязкой к политике.
- `/run` или кнопка «Автостарт Walt» → `autobot_preview` → `start_autobot` (one-click).
- `setMyCommands`, `setChatMenuButton` — регистрация команд и кнопки меню.
- Owner ID: `1068362930`; только личный чат, свежесть 120 с, `from.id == chat.id == owner`.
- Токен бота публиковался в чате — рекомендован `/revoke` у BotFather и ввод нового в UI.

### 4.4 Go-шлюз и сеть

- `go_server.py::GoApiServer` = приватный `ApiServer` (Starlette, loopback) + `GoRuntime`.
- `go_transport.py` — приватный stdin/loopback-канал, capability-токены, без fallback на
  второй внешний запрос из Python.
- `network/internal/gateway/gateway.go` — frontend/egress/miniapp/session/rpc/events,
  whitelist `miniMethods`, проверка `Host`/`Origin`.
- `network/internal/tgauth` — проверка `initData` (HMAC `WebAppData`), owner-only, сессии 6 ч.
- Mini App-код в `network/web/miniapp/` остаётся в репозитории, но не включён без публичного HTTPS.

### 4.5 Desktop UI

- `native_app.py::NativeApplication` — webview-окно, loopback-сервер, миграции, pairing.
- `terminal.py::TerminalApi` — RPC-фасад (1565 строк), все действия UI.
- `ui/*.js|css|html` — vanilla JS: app, desk, exchange, product_ui, strategy picker,
  decision league, research workbench, heatmap, analysis.
- `product_ui.js::quickStart()` — one-click автозапуск Walt с проверками.

---

## 5. Модули по подсистемам

Полный посемодульный список со всеми классами и функциями — `docs/CODE_MAP.md`. Кратко:

| Подсистема | Модули |
|---|---|
| Ядро paper | `models`, `config`, `strategy`, `adaptive_engine`, `strategies_extra`, `strategy_catalog`, `analysis`, `risk`, `engine`, `store`, `runtime`, `adapters/*` |
| Live Walt | `live_execution`, `live_planning`, `protection_math`, `position_loop`, `position_policy`, `executor_state`, `walt_mcp`, `exchange_service`, `manual_execution`, `manual_ideas` |
| Сеть | `go_server`, `go_transport`, `http`, `peer_transport`, `network/*` |
| Telegram | `telegram_control`, `notify`, `remote` |
| API/UI | `api_server`, `api_security`, `native_app`, `terminal`, `desktop_core`, `desktop_gui`, `ui/*` |
| Исследования | `analytics`, `research_lab`, `research_services`, `workbench`, `paper_league`, `portfolio_insights`, `price_alerts`, `trade_journal`, `workspace`, `simulation`, `replay` |
| Хранение/безопасность | `app_paths`, `secret_store`, `trading_settings`, `strategy_preferences`, `risk_profiles`, `wallet_settings`, `catalog` |
| Утилиты | `cli`, `logging_setup`, `service_unavailable`, `approval_demo` |

---

## 6. Ключевые типы и данные

- `models.py`: `Candle`, `Quote`, `Signal` (Decimal), `Position`, `Account`, `MarketRules`, `dec()`, `jsonable()`.
- `config.py`: `Config` + `StrategyConfig`, `AdvancedConfig`, `RiskConfig`, `FeedConfig`, `ExternalConfig`.
  `state_identity` — хеш конфигурации для проверки ledger.
- `live_planning.py::LiveBlocked` — единственный тип ошибки сайзинга.
- `api_server.py`: `METHODS`, `READ_ONLY`, `LOCAL_ONLY`, `MINI_METHODS`, `CommandRegistry`, `SessionGate`.
- `executor_state.py`: `authorization` (policy fingerprint + grant + HMAC) в `executor-policy.json`.

---

## 7. Текущие пользовательские настройки (важно!)

Хранятся в `%LOCALAPPDATA%\BreakoutDesk\state\`:

- `settings.json` — DPAPI-токен Telegram, `remember_token`, `chat_id`, profile.
- `telegram-control.json` — `enabled`, `owner_id`, `offset`.
- `trading-preferences.json` (revision 7+):
  - `capital_limit = 10` (фактический баланс Walt ~10,77);
  - profiles: low 2,5%, medium 5%, high 10% (`per_trade_pct`);
  - `manual_per_trade_pct` 2,5/5/15%; `total_risk_pct` 5/10/20%;
  - `max_notional_pct = 0.7` (~7 USDT на позицию); `min_position_quote = 6` у high;
  - `daily_loss_pct = 0`, `max_entries_per_day = 0`, `max_consecutive_losses = 0` (всё «без лимита»);
  - `cooldown_seconds = 1800` (пауза 30 мин между входами ещё активна).
- `config/walt_catalog.json` — `price_slippage` снижен с 0,01 до 0,003 в 128 контрактах.
- `executor-policy.json` — authorization переподписывается после каждой смены политики.

Проверка на исторических сигналах после этих настроек: **40 из 42** проходят sizing.

---

## 8. CLI, RPC, env

Подробности — `docs/API_REFERENCE.md`. Кратко:

- `walt-breakout` (CLI paper), `walt-breakout-remote`, `walt-breakout-server`,
  `walt-breakout-desktop`, `walt-breakout-migrate`.
- `launch_desktop.pyw` — запуск из исходников; установленное приложение —
  `C:\Users\Vladislav\Desktop\BreakoutDesk\BreakoutDesk.exe`.
- Env: `BREAKOUT_DATA_DIR`, `BREAKOUT_GATEWAY_BIN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`,
  `PYTHONUTF8=1` в CI.
- API: `/launch/{token}`, `/api/v1/session|state|rpc/{method}|pair|controllers|events`,
  `/internal/go/rpc/{method}`, Mini App `/mini/v1/*`.

---

## 9. Сборка, CI/CD, деплой

```powershell
python -m pip install -e ".[dev,desktop]"
python -m pip install pyinstaller
powershell -ExecutionPolicy Bypass -File network\build.ps1
powershell -ExecutionPolicy Bypass -File packaging\windows\build.ps1
```

- Результат: `dist/windows/BreakoutDesk` → копируется в Desktop-папку.
- Inno Setup на машине отсутствует → инсталлятор не собирается (exit 2 у build.ps1 — норма).
- CI `.github/workflows/tests.yml`: Python 3.11–3.13 × Ubuntu/Windows, ruff, format,
  mypy, bandit, parity, pytest, CLI validate; job `go` (vet/test/-race); job `ui` (node --test).
  **Последний прогон зелёный** (`aa772c4`, run `45658772097`).
- CD `.github/workflows/build.yml`: сборка Windows-артефакта, upload-artifact, release по тегу `v*`.
- Dependabot: pip/gomod/github-actions.

---

## 10. Тесты

- `python -m pytest -q --basetemp=.pytest-tmp` — 1760 тестов.
- `node --test tests/*.cjs` — 200 тестов (портативный Node 22 во временном каталоге).
- `go test ./...` из `network/`.
- ruff check/format, mypy (8 модулей), bandit `-ll`.
- Без `--basetemp` на Windows возможен `PermissionError` в `%TEMP%\pytest-of-<user>`.

---

## 11. Известные грабли

1. `%TEMP%` и pytest → всегда `--basetemp=.pytest-tmp`.
2. PowerShell 5.1 читает `.ps1` как ANSI → сохранять UTF-8 с BOM.
3. Go build: из `network/` писать `-o bin/...`, не `-o network/bin/...` (иначе вложенный каталог).
4. Конфиг-зеркало — `scripts/sync_resources.py`.
5. Смена strategy/risk → обновить `state_identity` в БД `pro.sqlite3` и переподписать executor.
6. HTML-карточки: любая динамическая вставка только через `_h()`.
7. Бот-токен был в чате → `/revoke`, новый ввести в UI.
8. Тайминги в CI: допуски расширены (`test_position_loop`, `test_telegram_startup`).
9. На Windows тесты читают UTF-8 → `PYTHONUTF8=1` в workflow.
10. DPAPI-тесты подменяют `_use_dpapi()`, не `os.name` (иначе lxml/pathlib ломается на Linux).

---

## 12. История последних изменений

- Увеличен `reward_risk` 2,5 → 8, добавлен `min_target_distance_pct = 0.02`.
- Внедрено оформление бота через HTML + экранирование; эмодзи запрещены.
- Кнопка «Автостарт Walt» в шапке — one-click preview → start.
- Добавлен early exit по `thesis_invalidated`, событие `live_exit_queued`.
- Риск-профили ×5; дневные/последовательные лимиты отключены (0 = без лимита).
- Каталог slippage 0,01 → 0,003; capital 10, notional 0,7, min pos 6.
- Трей и браузер удалены; приложение запускается нормальным окном.
- CI починен и зелёный.
- Сигнал больше не теряется при кратковременной несвежести снимка Walt: `_auto_thread` ждёт
  до 15 сек; пропуски и выходы приходят в Telegram как `live_signal_skipped`/`live_exit_queued`.
- Транзиентный сбой чтения Walt больше не роняет сигнал: `live_execution._read` повторяет
  read-only запрос один раз, а `WaltConnectionError` теперь содержит класс и текст ошибки.

---

## 13. Куда идти

| Задача | Файл / документ |
|---|---|
| Понять любой модуль | `docs/CODE_MAP.md` |
| RPC/CLI/конфиг | `docs/API_REFERENCE.md` |
| Состояние/деплой/проблемы | `docs/OPERATIONS.md` |
| Текст/кнопки бота | `telegram_control.py`, `tests/test_telegram_*.py` |
| Сайзинг/риск | `live_planning.py`, `risk.py`, `trading_settings.py` |
| Paper-движок | `engine.py`, `store.py`, `strategy.py` |
| UI окна | `ui/*.js|css|html`, `terminal.py`, `native_app.py` |
| Сеть | `network/internal/*`, `go_transport.py`, `api_server.py` |
| Сборка | `network/build.ps1`, `packaging/windows/*` |

Правило: правим минимально → гоняем `ruff + pytest` → при изменении собранного приложения
пересобираем и копируем в Desktop → запушить в `vi13x/breakout-desk`.

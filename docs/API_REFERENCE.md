# API_REFERENCE — CLI, RPC, конфиг, переменные окружения

Справочник по **всем внешним контрактам** проекта. Внутреннюю архитектуру смотрите в
[`CODE_MAP.md`](CODE_MAP.md), запреты и состояние — в [`AGENTS.md`](../AGENTS.md).

---

## 1. CLI-команды (`pyproject.toml`)

| Команда | Точка входа | Назначение |
|---|---|---|
| `walt-breakout` | `walt_breakout.cli:main` | Paper-бот: `run`, `validate`, `status`, `health`, `export`, `replay`, `demo-approval`. |
| `walt-breakout-remote` | `walt_breakout.remote:main` | Headless Telegram-executor с тем же auto-resume. |
| `walt-breakout-server` | `walt_breakout.go_server:main` | Go-шлюз + приватный Python ApiServer (`--port`, `--public-origin`, `--gateway-bin`). |
| `walt-breakout-python-server` | `walt_breakout.api_server:main` | Только Python ApiServer без Go. |
| `walt-breakout-migrate` | `walt_breakout.app_paths:migration_main` | Явная миграция legacy-каталога. |
| `walt-breakout-desktop` (gui-script) | `walt_breakout.terminal:main` | Обычное окно терминала. |

Локальные лаунчеры: `launch_desktop.pyw` (исходники), установленное приложение —
`C:\Users\Vladislav\Desktop\BreakoutDesk\BreakoutDesk.exe` (запускается видимым окном,
без трея и браузера).

---

## 2. Переменные окружения

| Переменная | Где читается | Назначение |
|---|---|---|
| `BREAKOUT_DATA_DIR` | `app_paths.py` | Явный каталог состояния вместо `%LOCALAPPDATA%\BreakoutDesk\state`. |
| `BREAKOUT_GATEWAY_BIN` | `go_transport.binary_path()` | Путь к `breakout-gateway.exe`. |
| `TELEGRAM_BOT_TOKEN` | `remote.py` | Токен бота для headless-пульта (в UI — DPAPI). |
| `TELEGRAM_CHAT_ID` | `remote.py` | Числовой ID владельца. |
| `PYTHONUTF8`, `PYTHONIOENCODING` | CI | Принудительный UTF-8 на Windows. |

Никогда не передавайте секреты через argv/файлы репозитория.

---

## 3. HTTP/WS (`api_server.py`)

| Endpoint | Метод | Назначение |
|---|---|---|
| `/launch/{token}` | GET | Одноразовый bootstrap-токен → Set-Cookie + 303 на `/`. |
| `/api/v1/session` | GET | CSRF-токен и версия сессии. |
| `/api/v1/state` | GET | Полный снимок терминала. |
| `/api/v1/rpc/{method}` | POST | Вызов метода из `METHODS` с nonce для записи. |
| `/api/v1/pair` | POST | Сопряжение контроллера/исполнителя. |
| `/api/v1/controllers` | GET/POST/DELETE | Управление сопряжёнными устройствами. |
| `/api/v1/events` | WS | Поток состояния. |
| `/internal/go/rpc/{method}` | POST | Приватный вызов от Go: `X-Breakout-Internal` + `X-Breakout-Request`. |
| `/`, `/{name}` | GET | Статические ассеты UI. |
| `/miniapp/`, `/mini/v1/*` | Go | Mini App (код есть, включается публичным HTTPS). |

Безопасность: `Host`/`Origin` проверки, `hmac.compare_digest`, `SessionGate`, `LOCAL_ONLY`,
`MINI_METHODS`, `_json_tree` (глубина/размер), CSP в Go-шлюзе.

---

## 4. RPC-методы (`METHODS`)

### 4.1 Состояние и настройки
`bootstrap`, `get_state`, `get_strategies`, `trading_settings`, `save_trading_settings`,
`save_policy`, `strategy_parameters`, `save_strategy_parameters`, `reset_strategy_parameters`,
`profile_config`, `executor_settings`, `save_executor_settings`, `onboarding_state`,
`migration_status`, `migrate_legacy`.

### 4.2 Исследования и записи
`decision_list`, `decision_detail`, `decision_chart`, `league_start`, `league_stop`,
`league_state`, `league_detail`, `research_analytics`, `research_export`,
`research_open_export`, `research_note`, `research_notes`, `research_lab_start`,
`research_lab_status`, `research_lab_cancel`, `research_lab_export`, `research_risk`,
`research_stress`, `research_portfolio`, `research_quality`, `research_correlations`,
`workspace_action`, `alert_action`, `get_history`, `tradingview`.

### 4.3 Торговля (paper + Walt)
`exchange_preview`, `exchange_confirm`, `exchange_cancel`, `exchange_orders`,
`exchange_connect`, `exchange_funding`, `exchange_enable`, `start_analysis`,
`autobot_preview`, `start_autobot`, `stop_autobot`, `pause_entries`, `connect_walt`,
`disconnect_walt`, `live_action`, `manual_idea_preview`, `manual_idea_confirm`,
`manual_idea_cancel`, `start_bot`, `stop_bot`, `run_demo`, `recover_walt_operations`,
`refresh_walt_account`, `get_history`.

### 4.4 Telegram и безопасность
`telegram_control`, `telegram_check`, `telegram_find_chat`, `telegram_send_test`,
`save_settings`, `wallet_settings`, `save_wallet_settings`, `validate_wallet_settings`,
`open_reference`, `risk_profiles`, `select_risk_profile`, `save_risk_profile`,
`reset_risk_profile`, `recover_risk_defaults`, `prepare_executor_transfer`,
`complete_executor_transfer`, `create_controller_pairing`, `paired_controllers`,
`revoke_controller`, `controller_connect`, `controller_disconnect`.

### 4.5 Классы доступа

- `READ_ONLY`: `bootstrap get_state get_strategies trading_settings decision_list decision_detail
  decision_chart league_state league_detail strategy_parameters research_analytics research_notes
  research_lab_status research_risk research_stress research_portfolio research_quality
  research_correlations exchange_orders profile_config get_history wallet_settings
  validate_wallet_settings risk_profiles executor_settings onboarding_state migration_status
  autobot_preview refresh_walt_account`.
- `LOCAL_ONLY` (никогда не через Mini App): `migrate_legacy migration_status
  create_controller_pairing paired_controllers revoke_controller controller_connect
  controller_disconnect`.
- `MINI_METHODS` (разрешены Go-шлюзом): `bootstrap get_state get_strategies get_history
  trading_settings risk_profiles executor_settings onboarding_state exchange_orders
  autobot_preview start_autobot stop_autobot pause_entries start_analysis exchange_preview
  exchange_confirm exchange_cancel exchange_enable select_risk_profile save_risk_profile
  reset_risk_profile save_policy strategy_parameters save_strategy_parameters
  reset_strategy_parameters refresh_walt_account`.

---

## 5. Telegram-команды (`telegram_control.py`)

`/start`, `/menu`, `/app`, `/trade`, `/cancel`, `/analyze`, `/status`, `/run`, `/stop`,
`/pause`, `/positions`, `/markets`, `/market BTC`, `/risk`, `/slots N`, `/pending`, `/history`.

Правила: только личный чат, `chat.id == from.id == owner`, свежесть 120 с, webhook запрещён,
callback-алиасы одноразовые и привязаны к политике.

---

## 6. Конфиг (`config/*.toml`, `config.py`)

Секции: `[bot]`, `[strategy]`, `[advanced]`, `[risk]`, `[feed]`, `[external]`, `[markets]`,
`[telegram]`. Загрузка через `section()` в dataclasses; валидация в `validate()`.

### 6.1 Стратегия (`StrategyConfig`)
`mode`, `lookback`, `atr_period`, `volume_multiplier`, `buffer_atr`, `stop_atr`,
`reward_risk` (сейчас 8 по умолчанию), `min_target_distance_pct` (0.02),
`min_atr_pct`, `max_atr_pct`, `min_body_fraction`, `ema_fast`, `ema_slow`.

### 6.2 Риск (`RiskConfig`)
`capital_limit`, `per_trade_pct`, `manual_per_trade_pct`, `total_risk_pct`,
`daily_loss_pct`, `max_drawdown_pct`, `max_notional_pct`, `reserve_quote`,
`min_position_quote`, `fee_rate`, `slippage_bps`, `funding_hourly`,
`max_spread_bps`, `max_entry_deviation_bps`, `min_net_reward_risk`, `leverage`,
`max_positions`, `max_entries_per_day`, `max_consecutive_losses`, `cooldown_seconds`,
`max_hold_minutes`.

### 6.3 Допустимые диапазоны (`risk_profiles.py`)

| Поле | min | max | дефолт |
|---|---:|---:|---:|
| `per_trade_pct` | 0.0005 | 0.20 | 0.005 |
| `manual_per_trade_pct` | 0.0005 | 0.30 | 0.005 |
| `total_risk_pct` | 0.001 | 0.50 | 0.01 |
| `daily_loss_pct` | 0 | 0.10 | 0.02 |
| `max_drawdown_pct` | 0.005 | 0.25 | 0.05 |
| `max_notional_pct` | 0.01 | 0.95 | 0.25 |
| `min_position_quote` | 0 | 1000 | 1.2 |
| `reserve_quote` | 0 | 1000 | 0.5 |
| `capital_limit` | 0.5 | 1000 | 5 |
| `min_net_reward_risk` | 1 | 5 | 1.2 |
| `max_positions` | 1 | 10 | 1 |
| `max_entries_per_day` | 0 | 100 | 3 |
| `max_consecutive_losses` | 0 | 10 | 2 |
| `cooldown_seconds` | 0 | 86400 | 1800 |
| `max_hold_minutes` | 1 | 1440 | 60 |

Ноль в `daily_loss_pct`, `max_entries_per_day`, `max_consecutive_losses` означает
«проверку пропустить» — явно обработано в `risk.py`, `analysis.py`, `live_execution.py`.

### 6.4 Каталог Walt
`config/walt_catalog.json` — 130 контрактов; `price_slippage` снижен до `0.003`;
поля `min_size_quote`, `min_size_base`, `step_size`, `taker_fee_pct`, `funding_rate_hourly`,
`venue_status`, `is_active`. Зеркало — `src/walt_breakout/resources/config/`.

---

## 7. Go control API (`network/internal/gateway`)

| Endpoint | Назначение |
|---|---|
| `/control/telegram` | Регистрация токена/владельца, публикация `miniapp_url`. |
| `/control/telegram-egress` | Только отправка уведомлений, не включает Mini App. |
| `/mini/v1/session` | Обмен `initData` на сессионный Bearer. |
| `/mini/v1/rpc/{method}` | `MINI_METHODS` + nonce. |
| `/mini/v1/events` | WebSocket состояния, до 8 соединений. |

Go слушает только `127.0.0.1`; внешний TLS — задача reverse proxy. `Host` и `Origin`
должны совпадать с публичным origin.

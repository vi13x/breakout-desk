# CODE_MAP — карта всего кода

Этот файл — полный справочник по **всем** Python-модулям `src/walt_breakout`.
Для каждого модуля указаны размер, назначение (из docstring), классы и функции верхнего уровня.
Для архитектуры и запретов читайте `AGENTS.md`, для API — `API_REFERENCE.md`.

## Как читать

- `CLASSES` / `FUNCTIONS` — только верхний уровень; методы классов смотрите в исходнике.
- Модули без docstring дополнены описанием в скобках.
- Порядок группировки — по подсистемам, не по алфавиту.

## Ядро paper-торговли

### `src/walt_breakout/models.py` — 203 строк

**Назначение:** Типы данных с Decimal-деньгами и JSON-сериализация.

**Классы:** `Candle`, `Quote`, `Signal`, `MarketRules`, `Position`, `Account`.

**Функции верхнего уровня:** `dec`, `jsonable`.

### `src/walt_breakout/config.py` — 366 строк

**Назначение:** Загрузка и валидация TOML-конфигов, identity ledger.

**Классы:** `StrategyConfig`, `AdvancedConfig`, `RiskConfig`, `FeedConfig`, `ExternalConfig`, `Config`.

**Функции верхнего уровня:** `section`, `load_config`, `validate`.

### `src/walt_breakout/engine.py` — 544 строк

**Назначение:** Paper-движок: сигнал → вход → journal → счёт.

**Классы:** `Engine`.

### `src/walt_breakout/strategy.py` — 524 строк

**Назначение:** Правила пробоя/отката/диапазона/adaptive и фильтр минимальной цели.

**Классы:** `BreakoutStrategy`.

**Функции верхнего уровня:** `ema`.

### `src/walt_breakout/adaptive_engine.py` — 162 строк

**Назначение:** Детерминированный выбор правил без вероятностных заявок.

**Классы:** `AdaptiveResult`.

**Функции верхнего уровня:** `_median`, `_spike`, `_rule`, `_gross_ratio`, `evaluate_adaptive`.

### `src/walt_breakout/strategies_extra.py` — 368 строк

**Назначение:** Дополнительные закрытые стратегии в общем риск-контуре.

**Классы:** `Context`.

**Функции верхнего уровня:** `_context`, `_result`, `_donchian`, `_squeeze`, `_cross`, `_vwap`, `_momentum`, `_failed`, `evaluate_extra`.

### `src/walt_breakout/strategy_catalog.py` — 188 строк

**Назначение:** Каталог выбираемых стратегий и описаний правил.

**Функции верхнего уровня:** `get_strategy_catalog`, `strategy_description`.

### `src/walt_breakout/analysis.py` — 611 строк

**Назначение:** Диагностика по закрытым барам, blockers и readiness.

**Классы:** `ClosedBarAnalysis`, `_AnalysisAccount`, `_AnalysisBatch`, `AnalysisWorker`.

**Функции верхнего уровня:** `_rounded`, `_rsi`, `_score`.

### `src/walt_breakout/risk.py` — 183 строк

**Назначение:** Гейты входа и Decimal-сайзинг paper-позиции.

**Функции верхнего уровня:** `roll_day`, `update_limits`, `entry_gate`, `size_position`.

### `src/walt_breakout/store.py` — 151 строк

**Назначение:** SQLite-ledger: WAL, FULL sync, ProcessLock, events.

**Классы:** `ProcessLock`, `Store`.

**Функции верхнего уровня:** `read_status`, `read_events`.

### `src/walt_breakout/runtime.py` — 179 строк

**Назначение:** Async-цикл paper-бота и health-файл.

**Функции верхнего уровня:** `write_health`, `run_bot`, `check_health`.

### `src/walt_breakout/adapters/__init__.py` — 2 строк

**Назначение:** Адаптеры исполнения: paper/walt boundary.

### `src/walt_breakout/catalog.py` — 162 строк

**Назначение:** Снимок каталога Walt и проверенные соответствия фидов.

**Функции верхнего уровня:** `_category`, `load_catalog`.

### `src/walt_breakout/catalog_feed.py` — 398 строк

**Назначение:** Широкий paper-сканер с прогретом по символам.

**Классы:** `CatalogPaperFeed`.

**Функции верхнего уровня:** `_failure_code`.

### `src/walt_breakout/feed.py` — 278 строк

**Назначение:** Hyperliquid WS/REST, CandleBuffer, закрытые свечи.

**Классы:** `FeedGap`, `CandleBuffer`, `HyperliquidFeed`.

**Функции верхнего уровня:** `now_ms`, `parse_message`, `bootstrap`.

## Live Walt и исполнение

### `src/walt_breakout/live_execution.py` — 1958 строк

**Назначение:** Живые операции Walt: preview, approval, monitor, recovery, early exit.

**Классы:** `LiveExecution`.

### `src/walt_breakout/live_planning.py` — 202 строк

**Назначение:** Чистый расчёт размера Walt-заявки без I/O.

**Классы:** `LiveBlocked`.

**Функции верхнего уровня:** `millis`, `expiry_ms`, `available_balance`, `plan_open`.

### `src/walt_breakout/protection_math.py` — 419 строк

**Назначение:** Конвертация PnL в процент от маржи/защита SL/TP.

**Функции верхнего уровня:** `canonical`, `percent`, `protection_intent`, `convert_margin_roi`, `_manual_amount_roi_open`, `plan_margin_roi_open`, `validate_frozen_roi_open`.

### `src/walt_breakout/position_loop.py` — 255 строк

**Назначение:** Периодические локальные проверки позиций в пуле потоков.

**Классы:** `PositionCheckLoop`.

**Функции верхнего уровня:** `_millis`.

### `src/walt_breakout/position_policy.py` — 65 строк

**Назначение:** Неизменяемые доказательства политики для открытой позиции.

**Функции верхнего уровня:** `policy_context`, `capture_position_policy`, `recorded_position_policy`.

### `src/walt_breakout/executor_state.py` — 281 строк

**Назначение:** Долгосрочное grant-bound разрешение исполнителя.

**Классы:** `ExecutorState`.

**Функции верхнего уровня:** `policy_fingerprint`.

### `src/walt_breakout/walt_mcp.py` — 873 строк

**Назначение:** Официальный MCP-транспорт Walt с OAuth PKCE и vault.

**Классы:** `WaltConnectionError`, `OAuthAuthorizationRequired`, `OAuthVault`, `OAuthCallback`, `WaltMcpService`.

**Функции верхнего уровня:** `trusted_walt_url`, `_check_oauth_request`, `_authorization_required`, `restore_oauth_context`, `unpack_result`.

### `src/walt_breakout/exchange_service.py` — 569 строк

**Назначение:** Ручные рыночные заявки поверх Walt/paper риск-движков.

**Классы:** `ExchangeService`.

**Функции верхнего уровня:** `millis`, `positive`.

### `src/walt_breakout/manual_execution.py` — 220 строк

**Назначение:** Ручные предпросмотры с TTL, только по явному клику.

**Классы:** `ManualExecution`.

**Функции верхнего уровня:** `millis`, `public_quote`.

### `src/walt_breakout/manual_ideas.py` — 181 строк

**Назначение:** Ограниченные по времени ручные идеи, без исполнения.

**Классы:** `_Idea`, `ManualIdeaBook`.

**Функции верхнего уровня:** `_millis`.

## Сеть и безопасность

### `src/walt_breakout/go_server.py` — 126 строк

**Назначение:** Мост: приватный Python ApiServer + GoRuntime.

**Классы:** `GoApiServer`.

**Функции верхнего уровня:** `main`.

### `src/walt_breakout/go_transport.py` — 330 строк

**Назначение:** Приватный stdin/loopback канал к Go, capability-токены.

**Классы:** `_NoRedirect`, `GoRuntime`.

**Функции верхнего уровня:** `activate`, `deactivate`, `current`, `snapshot`, `loopback_url`, `_local_json`, `post_json`, `configure_telegram`, `connect`, `httpx_transport_options`, `binary_path`.

### `src/walt_breakout/http.py` — 36 строк

**Назначение:** Обёртки HTTP POST и read-only info-запроса.

**Функции верхнего уровня:** `post_json`, `info`.

### `src/walt_breakout/peer_transport.py` — 267 строк

**Назначение:** Pinned TLS клиенты управления, ключи не покидают executor.

**Классы:** `PinnedClient`, `ControllerProxy`, `RemoteConnection`.

**Функции верхнего уровня:** `_fingerprint`, `tls_server_context`, `_load_server_identity`.

### `src/walt_breakout/api_server.py` — 581 строк

**Назначение:** HTTP/WS boundary, allowlist методов, CSRF/nonce, сессии.

**Классы:** `CommandRegistry`, `ApiApplication`, `ApiServer`.

**Функции верхнего уровня:** `_json_tree`, `main`.

### `src/walt_breakout/api_security.py` — 283 строк

**Назначение:** SessionGate, pairing, safe_origin.

**Классы:** `AccessDenied`, `SessionGate`, `PairedControllers`.

**Функции верхнего уровня:** `safe_origin`, `digest`.

### `src/walt_breakout/secret_store.py` — 340 строк

**Назначение:** DPAPI / keyring / systemd-user / session бэкенды секретов.

**Классы:** `SecretStoreError`, `SessionBackend`, `DpapiBackend`, `CredentialKeyBackend`, `SystemdUserBackend`, `SecretStore`.

**Функции верхнего уровня:** `dpapi`, `_private_parent`, `atomic_private_write`, `read_private`, `default_backend`.

### `src/walt_breakout/wallet_settings.py` — 255 строк

**Назначение:** Локальный заглушечный кошелёк, реальные операции отключены.

**Классы:** `WalletSettingsStore`, `WalletIntegrationBlocked`, `WalletTradingAdapter`.

**Функции верхнего уровня:** `secure_storage_supported`, `_use_dpapi`, `_credential`, `_public_url`.

### `src/walt_breakout/app_paths.py` — 397 строк

**Назначение:** Пользовательские каталоги, ресурсы и миграция legacy.

**Классы:** `AppPaths`, `LegacyMigration`.

**Функции верхнего уровня:** `_package_path`, `resources_root`, `resource_path`, `ui_path`, `data_directory`, `_legacy_directory`, `_known_entries`, `_read_legacy_file`, `_source_active`, `migration_main`.

### `src/walt_breakout/trading_settings.py` — 422 строк

**Назначение:** Версионные риск-профили с CAS-ревизией.

**Классы:** `PolicyError`, `PolicyConflict`, `TradingSettingsStore`.

**Функции верхнего уровня:** `_unique_object`, `_revision`, `_defaults`, `_flat`, `_same_risk`, `_snapshot`.

### `src/walt_breakout/strategy_preferences.py` — 343 строк

**Назначение:** Настройки индикаторов по стратегиям.

**Классы:** `StrategyParameterConflict`, `StrategyParameterStore`.

**Функции верхнего уровня:** `_mode`, `_integer`, `_decimal`, `validate_parameters`, `_defaults`, `_revision`.

### `src/walt_breakout/risk_profiles.py` — 186 строк

**Назначение:** Пресеты риска и допустимые диапазоны полей.

**Функции верхнего уровня:** `profile_id`, `profile_defaults`, `default_policy`, `legacy_default_policy`, `_decimal_setting`, `_integer_setting`, `position_limit`, `validate_policy`.

## Telegram и десктоп

### `src/walt_breakout/telegram_control.py` — 1853 строк

**Назначение:** Owner-only Telegram пульт, HTML-карточки, кнопки, long polling.

**Классы:** `_TelegramRequestError`, `TelegramControl`.

**Функции верхнего уровня:** `configure_go_telegram`, `public_miniapp_url`.

### `src/walt_breakout/notify.py` — 77 строк

**Назначение:** Best-effort уведомления в Telegram.

**Классы:** `TelegramNotifier`.

### `src/walt_breakout/remote.py` — 64 строк

**Назначение:** Headless executor с тем же politics resume.

**Функции верхнего уровня:** `main`.

### `src/walt_breakout/native_app.py` — 422 строк

**Назначение:** Webview-оболочка, локальный сервер, миграции, запуск.

**Классы:** `NativeStartupError`, `_Cancelled`, `_Parser`, `NativeApplication`.

**Функции верхнего уровня:** `startup_diagnostic`, `parse_arguments`, `legacy_candidates`, `confirm_migration`, `show_error`, `local_backend`, `main`.

### `src/walt_breakout/terminal.py` — 1565 строк

**Назначение:** RPC-фасад всех действий UI и автобота.

**Классы:** `TerminalApi`.

**Функции верхнего уровня:** `main`.

### `src/walt_breakout/desktop_core.py` — 723 строк

**Назначение:** Потоки сканера и paper-счетов, DPAPI-хелпер.

**Классы:** `DesktopController`.

**Функции верхнего уровня:** `project_directory`, `_dpapi`, `valid_token`, `valid_chat_id`.

### `src/walt_breakout/desktop_gui.py` — 632 строк

**Назначение:** Tkinter paper-интерфейс без реальных ордеров.

**Классы:** `DesktopApp`.

**Функции верхнего уровня:** `money`, `main`.

### `src/walt_breakout/cli.py` — 115 строк

**Назначение:** Консольный paper-бот и review-команды.

**Функции верхнего уровня:** `supervised`, `main`.

### `src/walt_breakout/logging_setup.py` — 51 строк

**Назначение:** JSON-логи с redaction секретов.

**Классы:** `JsonFormatter`.

**Функции верхнего уровня:** `redact`, `setup_logging`.

## Исследования и данные

### `src/walt_breakout/analytics.py` — 739 строк

**Назначение:** Метрики закрытых сделок и CSV-экспорт.

**Классы:** `TradeAnalytics`.

**Функции верхнего уровня:** `_precise`, `_decimal`, `_money`, `_timestamp`, `_label`, `_bounded_rows`, `_utc`, `_stable_id`, `_signal_metadata`, `_event`, `normalize_paper_events`, `_normal_trade`, `_validated_trades`, `_date_limit`, `_filter_values`, `_select`, `filter_trades`, `_ratio`, `_summary`, `_equity`, `_groups`, `_periods`, `analyse_execution_history`, `safe_csv_cell`, `export_trades_csv`.

### `src/walt_breakout/research_lab.py` — 829 строк

**Назначение:** Локальные исследования на закрытых свечах, изолированные счета.

**Классы:** `ResearchLab`.

**Функции верхнего уровня:** `validate_candles`, `read_csv`, `demo_candles`, `_costs`, `_study_config`, `run_backtest`, `_parameters`, `_specification`, `run_research`.

### `src/walt_breakout/research_services.py` — 68 строк

**Назначение:** Сервисы просмотра решений и Paper-лиги.

**Классы:** `ResearchServices`.

### `src/walt_breakout/workbench.py` — 336 строк

**Назначение:** Исследования, записи и ценовые алерты.

**Классы:** `Workbench`.

**Функции верхнего уровня:** `now_ms`.

### `src/walt_breakout/paper_league.py` — 920 строк

**Назначение:** Изолированные forward paper-счета.

**Классы:** `_MemoryStore`, `LeagueService`.

**Функции верхнего уровня:** `now_ms`, `_number`, `_read_json`, `_write_json`.

### `src/walt_breakout/portfolio_insights.py` — 363 строк

**Назначение:** Сценарии портфеля и качество данных.

**Функции верхнего уровня:** `number`, `fresh_price`, `market_quality`, `portfolio_report`, `correlation_matrix`.

### `src/walt_breakout/price_alerts.py` — 427 строк

**Назначение:** Локальные ценовые алерты без сети.

**Классы:** `PriceAlertStore`.

**Функции верхнего уровня:** `_millis`, `_decimal`, `_number`, `_ident`.

### `src/walt_breakout/trade_journal.py` — 459 строк

**Назначение:** Заметки и метки сделок, независимые от execution ledger.

**Классы:** `JournalConflict`, `TradeJournal`.

**Функции верхнего уровня:** `_trade_id`, `_revision`, `_tag`, `_tags`, `_patch`, `_like`.

### `src/walt_breakout/workspace.py` — 358 строк

**Назначение:** Личные раскладки и watchlist.

**Классы:** `WorkspaceStore`.

**Функции верхнего уровня:** `_text`, `_identifier`, `_boolean`.

### `src/walt_breakout/simulation.py` — 345 строк

**Назначение:** Детерминированные локальные сценарии и Монте-Карло.

**Классы:** `SimulationCancelled`.

**Функции верхнего уровня:** `bounded_number`, `bounded_integer`, `quantile`, `equity_statistics`, `summarize_trades`, `monte_carlo`, `risk_scenario`, `finite_json`.

### `src/walt_breakout/replay.py` — 149 строк

**Назначение:** CSV replay и демо-данные.

**Функции верхнего уровня:** `load_csv`, `aggregate_5m`, `replay`, `make_demo`.

### `src/walt_breakout/approval_demo.py` — 105 строк

**Назначение:** Офлайн-демо автоматического одобрения для виртуальных ордеров.

**Функции верхнего уровня:** `run_approval_demo`.

### `src/walt_breakout/service_unavailable.py` — 25 строк

**Назначение:** Заглушка на случай, когда research недоступен.

**Классы:** `ServiceUnavailable`.

## Прочее

### `src/walt_breakout/__init__.py` — 4 строк

**Назначение:** Paper trading only. No real order routing exists in this package.

### `src/walt_breakout/__main__.py` — 4 строк

**Назначение:** см. исходник

### `src/walt_breakout/decision_cards.py` — 1140 строк

**Назначение:** Read-only decision histories. Venue acknowledgements are never invented fills.

**Классы:** `DecisionCards`.

**Функции верхнего уровня:** `_number`, `_stamp`, `_numeric_fields`, `_symbol`, `_strategy`, `_adaptive_evidence`, `_signal`, `_signal_key`, `_link`, `_card_id`, `paper_card_id`, `walt_card_id`, `signal_key_from_fields`, `_captured_candles`, `_context`, `decision_metadata`, `capture_decision_context`, `_base`, `_timeline`, `_conditions`, `_paper_event`, `_finish`.

### `src/walt_breakout/market_service.py` — 472 строк

**Назначение:** Independent public Hyperliquid market display; no account or order access.

**Классы:** `MarketService`.

**Функции верхнего уровня:** `_number`, `_millis`, `normalize_history`.

### `src/walt_breakout/adapters/base.py` — 21 строк

**Назначение:** см. исходник

**Классы:** `ExecutionAdapter`.

### `src/walt_breakout/adapters/paper.py` — 137 строк

**Назначение:** см. исходник

**Классы:** `PaperBroker`.

### `src/walt_breakout/adapters/walt.py` — 18 строк

**Назначение:** см. исходник

**Классы:** `WaltIntegrationBlocked`, `WaltExecutionAdapter`.

## UI (vanilla JS / HTML / CSS)

| Файл | Роль |
|---|---|
| `ui/app.js` | Bootstrap терминала, RPC-хелпер, рендер состояния, клавиши. |
| `ui/desk.js` | Панель Walt/paper, редактор риска, ручные идеи, Telegram-настройки. |
| `ui/product_ui.js` | Онбординг Walt, preview/start автобота (`quickStart`), executor. |
| `ui/exchange.js` | Ручная заявка, позиции, заявки Walt. |
| `ui/strategy_picker.js` | Выбор стратегии и параметров. |
| `ui/decision_league.js` | Карточки решений и Paper-лига. |
| `ui/workbench.js` | Исследования, алерты, workspace. |
| `ui/analysis.js`, `ui/heatmap.js` | Анализ и тепловая карта. |
| `ui/transport.js` | Общий RPC-транспорт браузера. |
| `ui/index.html`, `ui/*.css` | Разметка и стили, включая `.desk-quick-start`. |

## Go-модуль (`network/`)

| Файл | Роль |
|---|---|
| `cmd/breakout-gateway/main.go` | Читает JSON-конфиг из stdin, запускает gateway. |
| `internal/gateway/gateway.go` | Ingress/egress/miniapp/session/RPC/events, whitelist, Host/Origin. |
| `internal/gateway/config.go` | Валидация конфига: loopback backend, HTTPS public origin. |
| `internal/tgauth/*` | Проверка Telegram initData, owner, сессии, nonce. |
| `internal/egress/*` | Внешний egress с allowlist и capability. |
| `web/assets.go`, `web/miniapp/*` | Встроенные статические файлы Mini App. |

## Тесты

- `tests/test_live_*.py` — живой контур: сайзинг, портфель, восстановление, early exit.
- `tests/test_strategy*.py`, `test_adaptive_engine.py` — стратегии и фильтры.
- `tests/test_telegram_*.py` — бот, кнопки, startup, miniapp.
- `tests/test_native_app.py`, `test_desktop_core.py` — desktop-оболочка.
- `tests/test_api_*.py`, `test_go_*.py` — API и Go-bridge.
- `tests/*_ui.cjs` — 200 JS-тестов интерфейса (node:test).

Полный список test-файлов можно получить командой `Get-ChildItem tests`.


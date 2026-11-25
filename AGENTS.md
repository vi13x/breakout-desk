# AGENTS.md — быстрый контекст проекта Breakout Desk

Этот файл для ИИ-агентов и новых разработчиков: прочитайте его **первым**, чтобы не
перечитывать 68 тыс. строк кода. Версия проекта `1.0.0rc1` (`pyproject.toml`,
`src/walt_breakout/__init__.py`). Рабочий каталог — корень репозитория.

---

## 1. TL;DR

Breakout Desk — десктопный терминал для paper-торговли на Hyperliquid с **опциональным**
реальным исполнением через официальный Walt MCP и **owner-only пультом в Telegram**.

Три независимых режима:

1. **Paper** — виртуальный счёт, стратегии пробоя/отката/диапазона/adaptive, движок + SQLite-LEDGER.
2. **Live (Walt)** — реальные сделки только после явного подтверждения владельца; 1× плечо, жёсткие лимиты, fail-closed при неясном ответе.
3. **Telegram-пульт** — команды и кнопки для управления десктопом с телефона; бот стартует вместе с приложением.

**Главное пожелание пользователя сейчас:** красивое оформление **в боте**, никакой веб-версии.
Проект «paper/research» и «bot UI» — приоритет. Не добавлять браузерные лаунчеры,
не открывать браузер при запуске, не писать новую веб-обёртку — это уже было удалено по просьбе пользователя.

---

## 2. Жёсткие запреты / ограничения

- ❌ **Не добавлять веб-версию/локальный браузерный пульт.** `launch_web.pyw`, `docs/LOCAL_WEB.md`, `scripts/miniapp_tunnel.ps1`, флаги `--open-browser`, `--miniapp-port` и открытие браузера в `native_app.py` удалены намеренно. Не восстанавливать.
- ❌ **Не вставлять токен бота, ключи Walt или секреты в исходники/доки/логи.** Токен хранится только в DPAPI (`settings.json` → `token_dpapi`) и в памяти Go/TelegramControl. При отладке печатать только ID/маску.
- ❌ **Не использовать эмодзи в `telegram_control.py`**: тест `tests/test_telegram_exchange.py::test_no_secret_or_emoji_is_exposed` требует отсутствия символов `>= 0x1F000`. Вместо них — типографика (`◆ ● ◇ ▣ ◈ ▤ ▾ ↻ ✋ ⚙`).
- ❌ Не убирать `html_module.escape` из `_h()` при изменении карточек: данные Walt/Engine должны экранироваться перед `parse_mode=HTML`.
- ❌ Не включать webhook для бота: пульт работает на long polling и проверяет `getWebhookInfo`.
- ❌ Не запускать две копии с одним каталогом данных (`ProcessLock` → `Another bot already owns this ledger`).
- ⚠️ Репозиторий **не является git-репозиторием** — коммиты/история недоступны, изменения применяются напрямую к файлам.

---

## 3. Структура (253 файла, 68,6 тыс. строк)

| Путь | Что внутри |
|---|---|
| `src/walt_breakout/` | ~35 тыс. строк Python, 95 файлов. Ядро, движок, риск, адаптеры, API, Telegram, MCP. |
| `tests/` | ~22,2 тыс. строк, 91 файл: pytest (`.py`) + node:test (`.cjs`). |
| `config/` | Канонические TOML/JSON (`paper*.toml`, `walt_catalog.json`, `market_mappings.json`). |
| `src/walt_breakout/resources/config/` | Зеркало `config/` для setuptools/PyInstaller. **Должно совпадать побайтово.** |
| `network/` | Go-шлюз (`cmd/breakout-gateway`, `internal/gateway`, `internal/egress`, `internal/tgauth`) и статический Mini App (`web/miniapp`). |
| `docs/` | ARCHITECTURE, DESKTOP, WALLET_INTEGRATION, VALIDATION, TELEGRAM_CONTROL, TESTING. |
| `packaging/windows/` | PyInstaller spec, entrypoint, build.ps1, Inno Setup script. |
| `scripts/` | `sync_resources.py` (синхронизация конфигов). |
| `launch_desktop.pyw` | Стартовый лаунчер из исходников. |
| `AGENTS.md` | Этот файл. |

---

## 4. Архитектура и потоки

### Paper-цикл

```
Hyperliquid WS/REST → feed.py (CandleBuffer, закрытые бары)
   → engine.py (сигнал → вход → ledger)
   → strategy.py + risk.py (гейты и сайзинг)
   → adapters/paper.py → store.py (SQLite, WAL, synchronous=FULL, ProcessLock)
   → UI (src/walt_breakout/ui/*) / Telegram-уведомления
```

Ключевые модули: `engine.py`, `strategy.py`, `risk.py`, `store.py`, `models.py` (Decimal-деньги),
`analysis.py` (диагностика по закрытым барам без сети), `runtime.py` (async-цикл).

### Live (Walt MCP)

```
signal → live_execution.py::prepare_open → live_planning.py::plan_open (чистый сайзинг)
   → одноразовое подтверждение (nonce/TTL) → walt_mcp.py (OAuth PKCE + MCP 2.3)
   → execute → сверка позиций; при неясном ответе — fail-closed
```

- `live_execution.py` — самый критичный файл (~1900 строк); `plan_open` вынесен в `live_planning.py`.
- `protection_math.py`, `position_loop.py`, `position_policy.py` — защита и фоновые проверки.
- `walt_mcp.py` — OAuth (`perps.readonly`, `perps.trade`), токены в DPAPI/keyring.
- Идемпотентность по `signal_key`/nonce, плечо 1×, резерв 0.5, лимиты риска.

### Telegram-пульт

```
DesktopController/TerminalApi
   └─ TelegramControl (telegram_control.py, owner-only, long polling)
        ├─ inline-клавиатура _menu() / команды
        └─ HTML-карточки (_send_html + _h)
   ↓ через Go egress → Telegram Bot API
```

- `TelegramControl.__init__` читает `telegram-control.json` (`enabled`, `owner_id`, `offset`).
- Токен **не** сохраняется в этом файле; он в DPAPI (`DesktopController.load_settings()`).
- Автозапуск: `native_app.py` → `TerminalApi._start_market()` → если `settings["token"]` и
  `remote.snapshot()["enabled"]` → `TelegramControl.enable(token, owner_id)`.
- Бот регистрирует `setMyCommands`, при наличии публичного origin ставит `setChatMenuButton`.
-`/start`, `/menu`, `/status` → `_status()` + HTML-карточка + `_menu()`.
- `/app` без публичного HTTPS объясняет, что нужен `--miniapp-origin`.

### Go-шлюз и Mini App (код есть, без веб-лаунче!)

- `go_server.py`: `GoApiServer` = приватный `ApiServer` (Starlette, loopback) + `GoRuntime` (дочерний бинарник).
- `go_transport.py`: приватный stdin/loopback-канал, capability-токены, **без fallback на второй внешний запрос из Python**.
- `network/internal/gateway/gateway.go`: `/miniapp/*` (стати embed), `/mini/v1/session`, `/mini/v1/rpc/*`, `/mini/v1/events`, приватный `/control/telegram`. Go слушает только `127.0.0.1`; внешний TLS — задача reverse proxy.
- `network/internal/tgauth`: проверка `initData` (HMAC `WebAppData`), только owner, сессии 6 ч в памяти, одноразовые nonce.
- `api_server.py`: `MINI_METHODS` (26 имён) — whitelist для Mini App; `LOCAL_ONLY` недоступны remotely.
- Mini App **не включён по умолчанию**: нужен `--miniapp-origin https://...`. Диалог про «Условия использования» — нативный UI Telegram, не код проекта.

---

## 5. Оформление бота (последняя задача пользователя)

Файл `src/walt_breakout/telegram_control.py`:

- `_h(value)` = `html.escape(str(value), quote=False)`;
- `_send_html(markup, keyboard=None)` шлёт `parse_mode: "HTML"`, `protect_content: True`, маскирует токен как `&lt;скрыто&gt;`, обрезает до 3900 символов;
- HTML-карточки: `_status()` (для `/menu`, `/status`), `/account`, `/autobot`, `/risk`, `/help`, стартовое сообщение;
- символы вместо эмодзи: `◆ ● ○ ◇ ▣ ◍ ◈ ◎ ▤ ▾ ⚖ ↻ ⏳ ✋ ⚙`;
- кнопки остаются с **прежними подписями** — на них есть тесты (например, «Автобот», «Подтвердить Paper», «Пополнить в Walt», «Открыть терминал»). Не переименовывать без обновления тестов.
- Проверка: `tests/test_telegram_control.py::test_status_card_is_html_and_escapes_backend_values`.

---

## 6. Конфиги, состояние, сборка

**Конфиги:** канонический источник — `config/`. Копия в `src/walt_breakout/resources/config/` создаётся `python scripts/sync_resources.py`. Проверка паритета — `python scripts/sync_resources.py --check` и `tests/test_resource_config_parity.py`.

**Состояние пользователя (Windows):** `%LOCALAPPDATA%\BreakoutDesk\state` — `settings.json` (DPAPI), `telegram-control.json`, `*sqlite3`, логи. Установленное приложение: `C:\Users\Vladislav\Desktop\BreakoutDesk\BreakoutDesk.exe`.

**Сборка (Windows):**
```powershell
python -m pip install -e .[dev]
python -m pip install -e .[desktop]
python -m pip install pyinstaller        # уже установлен 6.22.3
powershell -ExecutionPolicy Bypass -File network\build.ps1        # Go 1.27.4, манифест в network/bin
powershell -ExecutionPolicy Bypass -File packaging\windows\build.ps1   # PyInstaller → dist/windows/BreakoutDesk
```
Inno Setup (`ISCC.exe`) **не установлен**, поэтому `.exe`-инсталлятор не собирается:
результат — папка `dist/windows/BreakoutDesk`. Её копируют в `C:\Users\Vladislav\Desktop\BreakoutDesk`.

### Ежедневные команды

```powershell
python -m ruff check .
python -m ruff format --check .
python -m mypy                      # 8 критических модулей, platform=linux
python -m bandit -c pyproject.toml -r src -ll -q
python scripts/sync_resources.py --check
python -m pytest -q --basetemp=.pytest-tmp        # 1753 passed
node --test tests/*.cjs                          # 200 passed (Node 22)
go test ./...                                    # из network/
```

Node в системе отсутствует; для локальной проверки использовался портативный Node 22 во временном каталоге. CI (` .github/workflows/tests.yml`) запускает Python 3.11–3.13 × Ubuntu/Windows, отдельные job Go (`vet`, `test`, `-race`) и UI (`node --test`).

---

## 7. Известные грабли

1. **Windows `%TEMP%`**: без `--basetemp` pytest может упасть `PermissionError` при очистке `pytest-of-<user>`. Всегда `--basetemp=.pytest-tmp`.
2. **PowerShell 5.1 читает `.ps1` как ANSI**: новые `.ps1` с кириллицей сохранять в **UTF-8 с BOM**, иначе `Parser` ругается на `?`.
3. **Go build output**: из каталога `network/` писать `-o bin/breakout-gateway.exe`; `-o network/bin/...` создаёт лишний вложенный `network/network`.
4. **Конфиг-зеркало**: после правки `config/*.toml|json` обязателен `scripts/sync_resources.py`, иначе падает тест паритета.
5. **`pytest` считает 1753 теста** — если цифра другая, значит что-то добавлено/удалено; сверить с `docs/VALIDATION.md`.
6. **Дублирование версий**: README/docs должны говорить `1.0.0rc1`; в архивном разделе `docs/VALIDATION.md` историческое «0.5» допустимо.
7. **HTML-карточки**: любая новая динамическая подстановка в `_send_html` обязана проходить через `_h()`.
8. **Смена `strategy`/`risk` меняет `Config.state_identity`** — старый `pro.sqlite3` начинает
   отклоняться с `ValueError: Ledger schema/config mismatch`, paper-воркер падает и автобот
   отключается. После таких правок обновите identity в БД текущим `DesktopController._config('pro').state_identity`
   (баланс и позиции сохраняются) и заново подтвердите авторизацию исполнителя.
9. **Секреты в чате**: бот-токен ранее был опубликован пользователем в диалоге; рекомендовано `/revoke` у BotFather и повторный ввод в UI. Не хранить его в новых файлах.

---

## 8. Что делали последнее (и что НЕ переделывать)

- Внедрено оформление бота через `parse_mode=HTML` + экранирование; эмодзи запрещены тестом.
- Бот запускается автоматически вместе с десктопом (DPAPI + `telegram-control.json`).
- Удалены по требованию пользователя: локальная веб-версия, автозапуск браузера, Mini App-доки и туннель.
- Пересобрано и установлено приложение в `C:\Users\Vladislav\Desktop\BreakoutDesk`; smoke-тест запуска проходит.
- Добавлена выделенная кнопка «Автостарт Walt» в шапке окна: один клик выполняет
  `autobot_preview` → `start_autobot` без отдельного модального подтверждения (проверки
  политики и готовности Walt сохранены). Код — `ui/product_ui.js::quickStart`,
  биндинг — `ui/app.js`, стиль — `.desk-quick-start` в `ui/styles.css`.
- Увеличен целевой R strategy: `reward_risk` 2.5 → 8, добавлен фильтр `min_target_distance_pct = 0.02` (сигналы с TP ближе 2% не создаются). Код — `config.py`, `strategy.py::evaluate`, `strategy_catalog.py`, `config/paper.toml`.
- Добавлены системный трей (`tray.py`, pystray+Pillow), сворачивание по X/minimize в трей и автозапуск с ноутбука (`autostart.py`, галка в настройках, RPC `set_tray_autostart`, флаг `--start-minimized`).
- Минимальная сумма автоматической позиции Walt — `min_position_quote` (`RiskConfig`,
  `live_planning.plan_open`); ручная явно заданная сумма остаётся приоритетной.
- Профиль `high` после пополнения счёта: `capital_limit = 15`, `max_notional_pct = 0.5`,
  `min_position_quote = 6` (≈7,5 USDT на сделку). `min_position_quote` теперь поле политики
  риска (`risk_profiles.py`), хранится в `trading-preferences.json`, миграция v3 заполняет
  старые файлы значением 1.2.
- Ранний выход по invalidate тезиса: `_refresh_readback` читает `perps_latest_rate` и кладёт
  цены в `self._marks` → `_inspection_context` → `_inspect_position`. Если после 60 сек
  цена вернулась к уровню входа (long ≤ reference×0.998 / short ≥ ×1.002), позиция ставится
  в очередь закрытия с причиной `thesis_invalidated` — не ждём жёсткого SL. Событие
  `live_exit_queued` уходит в журнал/уведомления.
- Риск-профили умножены на 5 в пользовательских настройках: low 2,5%, medium 5%, high 10%
  (`per_trade_pct`; `manual_per_trade_pct` 2,5/5/15%, `total_risk_pct` 5/10/20%). В коде
  увеличены только верхи допустимых диапазонов (`risk_profiles.DECIMAL_LIMITS`), дефолты для
  новых установок остались консервативными.
- Дневные ограничения сняты для всех профилей: `daily_loss_pct = 0`, `max_entries_per_day = 0`.
  Ноль означает «без лимита» — проверки в `risk.py`, `analysis.py`, `live_execution.py` явно
  пропускаются при нуле; поля в UI допускают 0.
- Лимит последовательных убытков снят: `max_consecutive_losses = 0` для всех профилей,
  проверки в `risk.py`/`live_execution.py` пропускаются при нуле. Счётчики `losses` в БД
  остаются, но больше не блокируют входы.
- Каталог Walt: `price_slippage` снижен 0.01 → 0.003 в 128 контрактах; mirrors синхронизированы.
  Профили: `capital_limit = 10` (фактический баланс), `max_notional_pct = 0.7`, у high
  `min_position_quote = 6`. Проверка на исторических сигналах: 40 из 42 проходят sizing.
- **Не предлагать снова веб/Mini App/браузер**, пока пользователь явно не попросит обратно.

---

## 9. Карта файлов для быстрого старта

| Задача | Файл(ы) |
|---|---|
| Изменить текст/кнопки бота | `src/walt_breakout/telegram_control.py`, тесты `tests/test_telegram_*.py` |
| Изменить риск/сайзинг live | `live_planning.py`, `live_execution.py`, `protection_math.py` |
| Изменить структуру счёта/paper | `engine.py`, `store.py`, `models.py`, `adapters/paper.py` |
| Изменить стратегии | `strategy.py`, `strategy_catalog.py`, `analysis.py` |
| Изменить UI окна | `src/walt_breakout/ui/*.js|css|html`, `desktop_core.py`, `native_app.py` |
| Сеть/Mini App/авторизация | `network/internal/gateway/gateway.go`, `network/internal/tgauth/*`, `go_transport.py`, `api_server.py` |
| Сборка/упаковка | `network/build.ps1`, `packaging/windows/*` |
| Тесты/CI | `tests/`, `.github/workflows/tests.yml`, `pyproject.toml` |

Если нужно что-то изменить — правим минимально, гоняем `ruff + pytest`, при изменении собранного приложения — пересобираем `packaging/windows/build.ps1` и копируем папку в Desktop.

# OPERATIONS — эксплуатация, состояние и восстановление

Документ описывает, **где живут данные**, как запускается приложение, как собирать/деплоить
и что делать при типовых сбоях. Архитектура — [`AGENTS.md`](../AGENTS.md), API —
[`API_REFERENCE.md`](API_REFERENCE.md), код — [`CODE_MAP.md`](CODE_MAP.md).

---

## 1. Каталоги состояние

### Пользовательское состояние (Windows)

`%LOCALAPPDATA%\BreakoutDesk\state\`:

| Файл | Содержимое | Правило |
|---|---|---|
| `settings.json` | `profile`, `telegram_enabled`, `chat_id`, `remember_token`, DPAPI-шифрованный токен. | Токен never в открытом виде. |
| `telegram-control.json` | `enabled`, `owner_id`, `offset` long polling. | Не хранит токен. |
| `trading-preferences.json` | Риск-профили low/medium/high, CAS `revision`. | Все изменения только через `TradingSettingsStore`. |
| `strategy-parameters*.json` | Параметры индикаторов по стратегиям. | Отдельная ревизия. |
| `executor-policy.json` | `authorization` (policy fingerprint + grant + HMAC), `auto_resume`. | Переподписывается после смены политики. |
| `executor-policy.approval-secret.json` | Секретный HMAC-ключ для receipt. | 0600-эквивалент. |
| `walt-oauth.json` (+ `.identity.json`) | OAuth-vault Walt в DPAPI-конверте. | Доступен только локально. |
| `secret_store` / `telegram-secrets.json` | Резервный бэкенд секретов. | Используется на Linux. |
| `pro.sqlite3` (+ `-wal`, `-shm`, `.lock`, `.health.json`) | Paper-ledger, события, health. | `state_identity` проверяется при каждом открытии. |
| `live-actions.sqlite3` | Intent-log Walt: `actions`, `limits`. | Идемпотентность и счётчики. |
| `live-skips.jsonl` | Причины пропущенных live-сигналов с классом ошибки. | Диагностика, не влияет на торговлю. |
| `workbench/`, `paper-league/`, `logs/`, `webview-sessions/` | Исследования, лига, логи, профили webview. | Не трогать вручную без нужды. |

### Репозиторий

- `config/` — канонические TOML/JSON; `src/walt_breakout/resources/config/` — зеркало.
- `network/bin/` — собранный Go-шлюз (gitignored, собирается `network/build.ps1`).
- `dist/windows/BreakoutDesk` — результат PyInstaller (gitignored).
- `build/`, `.pytest-tmp/`, кэши — gitignored.

---

## 2. Текущие рабочие настройки пользователя

| Параметр | Значение |
|---|---|
| Owner ID Telegram | `1068362930` |
| Баланс Walt (на момент последней проверки) | ~10,77 USDT |
| `capital_limit` | 10 |
| `max_notional_pct` | 0.7 (~7 USDT на позицию) |
| `min_position_quote` (high) | 6 |
| `per_trade_pct` low/medium/high | 2.5% / 5% / 10% |
| `manual_per_trade_pct` | 2.5% / 5% / 15% |
| `total_risk_pct` | 5% / 10% / 20% |
| `daily_loss_pct`, `max_entries_per_day`, `max_consecutive_losses` | 0 (лимиты сняты) |
| `cooldown_seconds` | 1800 (пауза 30 мин между входами активна) |
| `price_slippage` в каталоге Walt | 0.003 |
| `reward_risk` / `min_target_distance_pct` | 8 / 0.02 |

Проверка на исторических сигналах: 40 из 42 проходят сайзинг.

---

## 3. Запуск

### Обычный (пользовательский)

1. Ярлык/exe: `C:\Users\Vladislav\Desktop\BreakoutDesk\BreakoutDesk.exe`.
2. Из исходников: `python launch_desktop.pyw`.
3. Headless: `walt-breakout-remote` с env `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
4. Paper CLI: `walt-breakout --config config/paper.toml run`.

### Что происходит при старте

1. `AppPaths.create()` → каталог состояния, миграции.
2. `ProcessLock` на `.runtime-owner.lock` (защита от второй копии).
3. `TerminalApi` создаёт `DesktopController`, `TelegramControl`, сервисы.
4. `GoApiServer` поднимает приватный ApiServer + GoRuntime (loopback).
5. `native_app` создаёт webview-окно и загружает `launch_url()`.
6. `_start_market()` запускает paper-сканер.
7. `trading_preferences.apply()` восстанавливает риск-профиль; `_schedule_resume()`
   при `auto_resume=True` и валидном receipt повторно запускает автобот.

Бот Telegram стартует автоматически, если в `settings.json` есть токен и в
`telegram-control.json` `enabled=true`.

---

## 4. Сборка и деплой

```powershell
python -m pip install -e ".[dev,desktop]"
python -m pip install pyinstaller
powershell -ExecutionPolicy Bypass -File network\build.ps1
powershell -ExecutionPolicy Bypass -File packaging\windows\build.ps1
```

1. `network/build.ps1` — проверяет Go 1.27.4, `go vet`, `go test`, `go build`, пишет
   `network/bin/breakout-gateway.exe` + `.build.json` с SHA-256.
2. `packaging/windows/build.ps1` — PyInstaller по `BreakoutDesk.spec`, результат
   `dist/windows/BreakoutDesk`. Exit 2 = «инсталлятор не собран (нет Inno Setup)» — норма.
3. Копировать `dist/windows/BreakoutDesk` → `C:\Users\Vladislav\Desktop\BreakoutDesk`.
4. Перезапустить приложение.

CI/CD:
- `.github/workflows/tests.yml` — 6 Python-матриц + go + ui, **зелёный** на `aa772c4`.
- `.github/workflows/build.yml` — Windows-артефакт и release по тегу `v*`.
- `.github/dependabot.yml` — pip/gomod/github-actions.

---

## 5. Процедура смены strategy/risk (identity)

Если после правки конфига/профиля paper-воркер падает с
`ValueError: Ledger schema/config mismatch`:

```python
from walt_breakout.desktop_core import DesktopController
from walt_breakout.executor_state import ExecutorState, policy_fingerprint
from walt_breakout.trading_settings import TradingSettingsStore
from walt_breakout.models import jsonable
import walt_breakout as app

c = DesktopController()
identity = c._config("pro").state_identity
# UPDATE state SET identity=? WHERE id=1 в pro.sqlite3

store = TradingSettingsStore(path_to_trading_preferences)
cfg = c._config("pro")
policy = {
    **store.get(),
    "strategy_parameters": jsonable(cfg.strategy),
    "advanced_parameters": jsonable(cfg.advanced),
    "algorithm_version": app.__version__,
}
ExecutorState(path_to_executor_policy).authorize(
    policy, existing_grant_from_authorization
)
```

Баланс и позиции сохраняются. После этого перезапустить приложение и один раз нажать
«Автостарт Walt».

---

## 6. Типовые проблемы

| Симптом | Причина / решение |
|---|---|
| «Вход отклонён» в карточках Paper | Нормально при активном live-автоботе: `AUTO_ENTRY_PAUSE`. Paper не дублирует сделки. |
| «Сканер работает · входы заблокированы» | `entry_blocker()`: нет номинала/баланса/свежести. Проверить открытые позиции и лимит. |
| «Лимит суммы 0,02 ниже минимальной маржи Walt 1» | Почти весь `max_notional_pct` занят открытой позицией. Дождаться закрытия или увеличить лимит в UI. |
| «Потенциал после комиссий и проскальзывания ниже лимита» | slippage + fee + min_net_reward_risk. Проверить `price_slippage` и TP. |
| «Достигнут лимит последовательных убытков» | Счётчик в `limits`; сейчас отключён (`max_consecutive_losses=0`). |
| «Сеанс истёк / откройте из Telegram» | Сессии живут 6 ч в памяти и сбрасываются при рестарте. |
| `PermissionError` pytest | Использовать `--basetemp=.pytest-tmp`. |
| `Ledger schema/config mismatch` | См. раздел 5. |
| Зелёный локально, красный CI | Проверить dev-зависимости, `PYTHONUTF8`, платформенные тесты. |
| Две копии не запускаются | `ProcessLock`; закрыть первую. |

---

## 7. Безопасность

- Внешние сокеты и пулы принадлежат Go; Python — приватный worker.
- Секреты: DPAPI (Windows), keyring/systemd-user/session (Linux), только в пользовательском каталоге.
- Пinned TLS для peer-контроллеров, credentials never leave executor.
- Owner-only Telegram, nonce на запись, CAS-ревизии настроек, HMAC-подпись executor receipt.
- Не публиковать `settings.json`, `walt-oauth.json`, `executor-policy.approval-secret.json`.
- Токен бота был опубликован в чате — выполнить `/revoke` у BotFather и ввести новый в UI.

---

## 8. Полезные команды

```powershell
python -m pytest -q --basetemp=.pytest-tmp
node --test tests/*.cjs
cd network; go test ./...
python -m ruff check . ; python -m mypy ; python -m bandit -c pyproject.toml -r src -ll -q
python scripts/sync_resources.py --check
git status --short
gh run list --repo vi13x/breakout-desk --limit 5
```

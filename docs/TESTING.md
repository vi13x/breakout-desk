# Проверка проекта

## Python

```powershell
python -m pip install -e .[dev]
python -m ruff check .
python -m ruff format --check .
python -m mypy
python -m bandit -c pyproject.toml -r src -ll -q
python scripts/sync_resources.py --check
python -m pytest -q --basetemp=.pytest-tmp
```

`--basetemp=.pytest-tmp` обязателен на Windows: без него pytest пытается
очистить `%TEMP%\pytest-of-<user>` и при чужих правах на этот каталог падает с
`PermissionError` ещё до выполнения тестов. Каталог `build/` уже в `.gitignore`.

Если `%TEMP%` в порядке, обычный `python -m pytest -q` тоже работает.

## Go

```powershell
cd network
go vet ./...
go test ./...
go test -race ./...
```

Полная сборка шлюза с проверкой версии тулчейна и манифестом:

```powershell
.\network\build.ps1
```

Бинарники пишутся в `network/bin/`, который исключён из репозитория: их нужно
собрать перед упаковкой (`packaging/windows/build.ps1` и
`packaging/linux/build-offline.sh` вызывают сборку сами).

## JavaScript

```bash
node --test tests/*.cjs
```

Нужен Node.js 22+. Тесты используют встроенный `node:test` и не требуют
`npm install`.

## Конфигурация

`config/` — единственный источник правды. Копия для setuptools лежит в
`src/walt_breakout/resources/config/`; после правки конфигов выполните:

```powershell
python scripts/sync_resources.py
```

`--check` (и тест `tests/test_resource_config_parity.py`) завершается ошибкой при
любом расхождении.

## Что проверяет CI

`.github/workflows/tests.yml`:

- Python 3.11/3.12/3.13 на Ubuntu и Windows: ruff, формат, паритет конфигов,
  mypy, bandit, pytest (с собранным Go-шлюзом), CLI validate;
- Go: `go vet`, `go test`, `go test -race`;
- UI: `node --test tests/*.cjs`.

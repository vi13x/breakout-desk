"""Native shell over an authenticated loopback HTTP boundary, without a Python JS API."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
from pathlib import Path
from uuid import uuid4

from .api_security import safe_origin
from .api_server import ApiServer
from .app_paths import AppPaths, LegacyMigration, ui_path
from .go_server import GoApiServer
from .peer_transport import RemoteConnection
from .store import ProcessLock


class NativeStartupError(RuntimeError):
    pass


class _Cancelled(Exception):
    pass


def startup_diagnostic(error, stage="initialization"):
    """Return code locations only, never exception messages, locals or absolute paths."""
    stages = {
        "initialization": "инициализация",
        "paths": "подготовка хранилища",
        "owner": "проверка запущенной копии",
        "migration": "проверка переноса данных",
        "backend": "инициализация приложения",
        "api_create": "создание локального API",
        "api_start": "запуск локального API",
        "webview_import": "загрузка интерфейса",
        "profile": "подготовка профиля интерфейса",
        "window": "создание окна",
        "webview_start": "запуск интерфейса",
    }
    stage = stage if stage in stages else "initialization"

    def identifier(value, limit=80):
        return re.sub(r"[^A-Za-z0-9_.-]", "", str(value))[:limit] or "unknown"

    errors, locations, seen = [], [], set()
    for _ in range(3):
        if error is None or id(error) in seen:
            break
        seen.add(id(error))
        errors.append(identifier(type(error).__name__, 64))
        frames = []
        trace = error.__traceback__
        while trace is not None:
            code = trace.tb_frame.f_code
            filename = re.split(r"[/\\]", code.co_filename)[-1]
            frames.append(f"{identifier(filename)}:{trace.tb_lineno} {identifier(code.co_name)}")
            trace = trace.tb_next
        locations.extend(frames[-4:])
        error = error.__cause__
    return (
        f"Этап: {stages[stage]} ({stage}).\n"
        f"Класс ошибки: {' → '.join(errors) or 'unknown'}.\n"
        "Код: " + "; ".join(locations[-8:])
    )


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Unknown CLI arguments can themselves contain an accidental credential.
        super().error("Некорректные параметры запуска. Используйте --help")


def parse_arguments(argv=None):
    parser = _Parser(description="Breakout Desk: локальный терминал или защищённый пульт")
    parser.add_argument(
        "--start-minimized",
        action="store_true",
        help="Запустить окно сразу свёрнутым в системный трей",
    )
    parser.add_argument("--data-dir", help="Отдельный пользовательский каталог данных")
    parser.add_argument("--gateway-bin", help="Путь к сетевому модулю Go")
    parser.add_argument("--miniapp-origin", default="", help="Публичный HTTPS-адрес Mini App")
    parser.add_argument("--migrate-from", help="Явно перенести прежний data/desktop до запуска")
    parser.add_argument("--connect", help="HTTPS-адрес уже работающего исполнителя")
    parser.add_argument("--fingerprint", help="Проверенный вне приложения SHA-256 сертификата")
    parser.add_argument("--pair-code", help="Одноразовый код нового сопряжения")
    parser.add_argument(
        "--pair-label", default="Настольный пульт", help="Название этого устройства"
    )
    options = parser.parse_args(argv)
    if options.miniapp_origin:
        try:
            options.miniapp_origin = safe_origin(options.miniapp_origin)
        except ValueError:
            parser.error("miniapp origin")
    if options.connect:
        try:
            options.connect = safe_origin(options.connect)
        except ValueError:
            parser.error("origin")
        fingerprint = str(options.fingerprint or "").replace(":", "").lower()
        if not re.fullmatch(r"[a-f0-9]{64}", fingerprint) or options.migrate_from:
            parser.error("fingerprint")
        options.fingerprint = fingerprint
    elif options.fingerprint or options.pair_code:
        parser.error("remote")
    if (
        not isinstance(options.pair_label, str)
        or not 1 <= len(options.pair_label.strip()) <= 60
        or any(ord(char) < 32 for char in options.pair_label)
    ):
        parser.error("label")
    if options.pair_code is not None and (
        not 1 <= len(options.pair_code) <= 128 or any(ord(char) < 32 for char in options.pair_code)
    ):
        parser.error("code")
    return options


def legacy_candidates(target, roots=None):
    """Discover directory names only. Credential payloads are not read here."""
    if roots is None:
        roots = (
            Path.cwd(),
            Path(sys.argv[0]).resolve().parent,
            Path(__file__).resolve().parents[2],
        )
    found = []
    target = Path(target).resolve()
    for root in roots:
        root = Path(root).resolve()
        folder = root / "data" / "desktop"
        if folder == target or folder in target.parents or target in folder.parents:
            continue
        # A random data/desktop elsewhere is not sufficient evidence of this app.
        if (root / "config" / "paper.toml").is_file() and folder.is_dir() and folder not in found:
            found.append(folder)
    return found


def confirm_migration(source, target):
    import tkinter as tk
    from tkinter import messagebox

    dialog = tk.Tk()
    dialog.withdraw()
    try:
        return messagebox.askyesno(
            "Breakout Desk — перенос прежней установки",
            "Найдены прежние данные Breakout Desk. Перенести счета, настройки и исходную "
            "авторизацию Walt в пользовательское хранилище?\n\n"
            f"Откуда: {source}\nКуда: {target}\n\n"
            "Исходные файлы сохранятся. Торговля при переносе не запускается. "
            "«Нет» закроет приложение без создания нового подключения.",
            parent=dialog,
        )
    finally:
        dialog.destroy()


def show_error(message):
    try:
        import tkinter as tk
        from tkinter import messagebox

        dialog = tk.Tk()
        dialog.withdraw()
        try:
            messagebox.showerror("Breakout Desk", message, parent=dialog)
        finally:
            dialog.destroy()
    except Exception:
        if sys.stderr is not None:
            print(message, file=sys.stderr)


def local_backend(paths):
    # Construct no account, vault or worker until the migration decision completes.
    from .desktop_core import DesktopController
    from .terminal import TerminalApi

    return TerminalApi(controller=DesktopController(data_dir=paths.data_dir))


class NativeApplication:
    def __init__(
        self,
        options,
        *,
        paths=None,
        view=None,
        backend_factory=None,
        server_factory=None,
        owner_factory=None,
        migration_factory=None,
        remote_factory=None,
        confirm=None,
        discovery_roots=None,
    ):
        self.options = options
        self.paths = paths or AppPaths.create(data_dir=options.data_dir)
        self.view = view
        self.backend_factory = backend_factory or local_backend
        self.server_factory = server_factory or (ApiServer if options.connect else GoApiServer)
        self.owner_factory = owner_factory or ProcessLock
        self.migration_factory = migration_factory or LegacyMigration
        self.remote_factory = remote_factory or RemoteConnection
        self.confirm = confirm or confirm_migration
        self.discovery_roots = discovery_roots
        self.backend = self.server = self.owner = self.connection = self.window = None
        self.webview_profile = None
        self._tray = None
        self._tray_quit_requested = False
        self._remote = bool(options.connect)
        self._closed = False
        self._started = False
        self._lock = threading.RLock()
        self.stage = "initialization"
        self.failure_stage = None

    def _migration(self):
        if self._remote:
            return
        migration = self.migration_factory(self.paths.data_dir)
        source = self.options.migrate_from
        if source is not None:
            status = migration.status(source)
            if not status.get("can_migrate"):
                if status.get("state") == "target_not_empty":
                    raise NativeStartupError(
                        "Новый каталог уже содержит данные. Чтобы сохранить прежний счёт Walt, "
                        "запустите приложение с --data-dir ПУСТОЙ_КАТАЛОГ "
                        "--migrate-from КАТАЛОГ_ПРЕЖНЕЙ_УСТАНОВКИ. Файлы не изменены"
                    )
                raise NativeStartupError(status.get("message", "Перенос не разрешён"))
            migration.migrate(source, owner_lock=self.owner)
            return
        candidates = legacy_candidates(self.paths.data_dir, self.discovery_roots)
        ready, blocked = [], []
        for candidate in candidates:
            status = migration.status(candidate)
            if status.get("state") == "target_not_empty":
                # A prior half-start can create only live-actions.sqlite3 here.
                # Never treat that as evidence that the funded OAuth was moved.
                manifest = self.paths.data_dir / "migration.json"
                try:
                    if manifest.is_file() and manifest.stat().st_size <= 16384:
                        migrated = json.loads(manifest.read_text(encoding="utf-8"))
                        if (
                            isinstance(migrated, dict)
                            and migrated.get("version") == 1
                            and Path(migrated.get("source", "")).resolve() == candidate.resolve()
                        ):
                            return
                except (OSError, ValueError, TypeError):
                    pass
                raise NativeStartupError(
                    "Обнаружена прежняя установка, но новый каталог уже не пуст и перенос "
                    "не подтверждён. Чтобы сохранить счёт Walt, используйте --data-dir "
                    "ПУСТОЙ_КАТАЛОГ --migrate-from КАТАЛОГ_ПРЕЖНЕЙ_УСТАНОВКИ. "
                    "Новая авторизация не создана; существующие файлы сохранены"
                )
            if status.get("can_migrate"):
                ready.append(candidate)
            elif status.get("state") == "source_active":
                blocked.append(candidate)
        if len(ready) + len(blocked) > 1:
            raise NativeStartupError(
                "Найдено несколько прежних установок. Укажите нужную через --migrate-from"
            )
        if blocked:
            raise NativeStartupError(
                "Сначала остановите прежнюю установку. Новая авторизация не создана"
            )
        if ready:
            if not self.confirm(ready[0], self.paths.data_dir):
                raise _Cancelled()
            migration.migrate(ready[0], owner_lock=self.owner)

    def _backend(self):
        if not self._remote:
            return self.backend_factory(self.paths)
        self.connection = self.remote_factory(self.paths.data_dir / "controller-connection.json")
        if self.options.pair_code:
            return self.connection.connect(
                self.options.connect,
                self.options.fingerprint,
                self.options.pair_code,
                self.options.pair_label,
            )
        proxy = self.connection.restore()
        if proxy is None:
            raise NativeStartupError(
                "Для первого подключения нужен одноразовый --pair-code исполнителя"
            )
        client = getattr(proxy, "client", None)
        if (
            client is None
            or client.origin != self.options.connect
            or client.fingerprint != self.options.fingerprint
        ):
            raise NativeStartupError(
                "Сохранённое сопряжение относится к другому исполнителю. Нужно новое сопряжение"
            )
        return proxy

    def _start_runtime(self):
        with self._lock:
            if self._closed or self._started or self._remote:
                return
            self._started = True
            self.backend._start_market()

    def run(self):
        try:
            self.stage = "paths"
            self.paths.data_dir.mkdir(
                parents=True, exist_ok=True, mode=0o777 if os.name == "nt" else 0o700
            )
            self.stage = "owner"
            try:
                self.owner = self.owner_factory(self.paths.data_dir / ".runtime-owner.lock")
            except RuntimeError:
                raise NativeStartupError(
                    "Другая копия Breakout Desk уже использует это хранилище"
                ) from None
            self.stage = "migration"
            self._migration()
            self.stage = "backend"
            self.backend = self._backend()
            self.stage = "api_create"
            network_options = {}
            if self.server_factory is GoApiServer:
                network_options = {
                    "binary": self.options.gateway_bin,
                    "public_origin": self.options.miniapp_origin,
                }
            self.server = self.server_factory(
                self.backend, host="127.0.0.1", port=0, **network_options
            )
            self.server.application.ui_dir = ui_path()
            self.stage = "api_start"
            self.server.start()
            self.stage = "webview_import"
            native_view = self.view is None
            if native_view:
                import webview

                self.view = webview
            self.stage = "profile"
            profile = (self.paths.data_dir / "webview-sessions" / uuid4().hex).resolve()
            if not profile.is_relative_to(self.paths.data_dir.resolve()):
                raise NativeStartupError("Некорректный каталог пользовательского интерфейса")
            profile.mkdir(parents=True, mode=0o777 if os.name == "nt" else 0o700)
            self.webview_profile = profile
            self.stage = "window"
            self.window = self.view.create_window(
                "Breakout Desk · Пульт исполнителя" if self._remote else "Breakout Desk · Walt",
                self.server.launch_url(),
                width=1460,
                height=940,
                min_size=(1120, 760),
                background_color="#0b0f17",
                text_select=True,
                hidden=self.options.start_minimized,
            )
            self.window.events.closed += self.close
            if native_view and not self._remote:
                self._setup_tray()
            self.stage = "webview_start"
            self.view.start(
                self._start_runtime,
                gui="edgechromium" if os.name == "nt" else None,
                private_mode=True,
                storage_path=str(profile),
            )
            return 0
        except _Cancelled:
            return 0
        except Exception:
            self.failure_stage = self.stage
            raise
        finally:
            self.close()

    def _setup_tray(self):
        from .tray import TrayIcon, icon_path

        self._tray = TrayIcon(self._tray_show, self._tray_quit, icon_path())
        self._tray.start()
        self.window.events.minimized += self._tray_hide
        self.window.events.closing += self._tray_closing

    def _tray_hide(self):
        if self.window is not None:
            self.window.hide()

    def _tray_show(self):
        if self.window is not None:
            self.window.restore()
            self.window.show()

    def _tray_quit(self):
        self._tray_quit_requested = True
        if self.window is not None:
            self.window.destroy()

    def _tray_closing(self):
        if self._tray_quit_requested:
            return True
        if self._tray is not None:
            self.window.hide()
            return False
        return True

    def close(self, *_args):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            # A controller window never shuts down the remote executor.
            if self.backend is not None and not self._remote:
                self.backend._shutdown()
        finally:
            try:
                if self.server is not None:
                    self.server.close()
            finally:
                if self.owner is not None:
                    self.owner.close()
                if self._tray is not None:
                    self._tray.stop()


def main(argv=None):
    options = parse_arguments(argv)
    application = None
    try:
        application = NativeApplication(options)
        return application.run()
    except NativeStartupError as error:
        show_error(str(error))
    except Exception as error:
        # Pairing codes, endpoint diagnostics and credential payloads are not logs.
        show_error(
            "Не удалось запустить Breakout Desk. Данные и подключение Walt "
            "сохранены. Передайте эту диагностику для исправления запуска.\n\n"
            + startup_diagnostic(
                error,
                getattr(application, "failure_stage", None)
                or getattr(application, "stage", "initialization"),
            )
        )
    return 1


if __name__ == "__main__":
    main()

"""Native integration uses inert backends and isolated state, never browsers or venues."""

import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from walt_breakout import native_app
from walt_breakout.app_paths import AppPaths
from walt_breakout.native_app import (
    NativeApplication,
    NativeStartupError,
    legacy_candidates,
    parse_arguments,
)
from walt_breakout.store import ProcessLock


class Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def fire(self):
        for handler in self.handlers:
            handler()


class Backend:
    def __init__(self, order):
        self.order = order
        self.starts = self.stops = 0

    def _start_market(self):
        self.starts += 1
        self.order.append("market-start")

    def _shutdown(self):
        self.stops += 1
        self.order.append("backend-stop")


class View:
    def __init__(self, order, *, fail=False):
        self.order, self.fail = order, fail
        self.window = SimpleNamespace(events=SimpleNamespace(closed=Event()))
        self.created = self.started = None

    def create_window(self, *args, **kwargs):
        self.order.append("window")
        self.created = args, kwargs
        return self.window

    def start(self, callback, **kwargs):
        self.order.append("view-start")
        self.started = callback, kwargs
        callback()
        callback()  # Native start callback must be idempotent.
        if self.fail:
            raise RuntimeError("fake-private-runtime-error")
        self.window.events.closed.fire()


class Server:
    def __init__(self, backend, order, **kwargs):
        self.backend, self.order, self.options = backend, order, kwargs
        self.application = SimpleNamespace(ui_dir=None)
        self.starts = self.stops = 0
        order.append("server-create")

    def start(self):
        self.starts += 1
        self.order.append("server-start")
        return self

    def launch_url(self):
        return "http://127.0.0.1:12345/launch/fake-one-use-bootstrap"

    def close(self):
        self.stops += 1
        self.order.append("server-stop")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "index.html").write_text("<!doctype html><title>Isolated fake UI</title>")
    monkeypatch.setattr(native_app, "ui_path", lambda: ui)
    paths = AppPaths(tmp_path / "resources", tmp_path / "state", tmp_path / "state/logs", False)
    order, servers, backends = [], [], []

    def backend_factory(actual):
        assert actual == paths
        order.append("backend-create")
        backend = Backend(order)
        backends.append(backend)
        return backend

    def server_factory(backend, **kwargs):
        value = Server(backend, order, **kwargs)
        servers.append(value)
        return value

    def application(argv=(), **kwargs):
        return NativeApplication(
            parse_arguments(argv),
            paths=paths,
            view=View(order),
            backend_factory=backend_factory,
            server_factory=server_factory,
            discovery_roots=[],
            **kwargs,
        )

    return SimpleNamespace(
        paths=paths,
        ui=ui,
        order=order,
        servers=servers,
        backends=backends,
        application=application,
        backend_factory=backend_factory,
        server_factory=server_factory,
    )


def legacy(tmp_path):
    root = tmp_path / "legacy"
    (root / "config").mkdir(parents=True)
    (root / "config/paper.toml").write_text("# synthetic old installation")
    source = root / "data/desktop"
    source.mkdir(parents=True)
    (source / "trading-preferences.json").write_text('{"version":1,"max_positions":2}')
    return root, source


def test_native_shell_uses_loopback_session_url_and_never_exposes_python_api(setup):
    app = setup.application()
    assert app.run() == 0
    backend, server = setup.backends[0], setup.servers[0]
    args, options = app.view.created
    assert args[1] == server.launch_url() and "js_api" not in options
    assert server.options == {"host": "127.0.0.1", "port": 0}
    assert server.application.ui_dir == setup.ui
    assert backend.starts == backend.stops == server.starts == server.stops == 1
    assert setup.order.index("server-start") < setup.order.index("window")
    assert app.view.started[1]["private_mode"] is True
    assert Path(app.view.started[1]["storage_path"]).is_relative_to(setup.paths.data_dir)
    app._start_runtime()
    app.close()
    assert backend.starts == backend.stops == 1


def test_owner_lease_is_acquired_before_account_or_window_initialization(setup):
    setup.paths.data_dir.mkdir()
    lock = ProcessLock(setup.paths.data_dir / ".runtime-owner.lock")
    try:
        with pytest.raises(NativeStartupError, match="Другая копия"):
            setup.application().run()
        assert not setup.backends and not setup.servers
    finally:
        lock.close()


def test_window_start_failure_still_shuts_down_backend_server_and_releases_owner(setup):
    app = setup.application()
    app.view.fail = True
    with pytest.raises(RuntimeError, match="fake-private"):
        app.run()
    assert setup.backends[0].stops == setup.servers[0].stops == 1
    lock = ProcessLock(setup.paths.data_dir / ".runtime-owner.lock")
    lock.close()


def test_explicit_migration_completes_before_backend_and_preserves_source(setup, tmp_path):
    _, source = legacy(tmp_path)
    before = (source / "trading-preferences.json").read_bytes()

    def backend(paths):
        assert (paths.data_dir / "migration.json").is_file()
        assert (paths.data_dir / "trading-preferences.json").read_bytes() == before
        return setup.backend_factory(paths)

    app = setup.application(
        ("--migrate-from", str(source)),
        confirm=lambda *_: pytest.fail("CLI migration is already explicit"),
    )
    app.backend_factory = backend
    assert app.run() == 0
    assert (source / "trading-preferences.json").read_bytes() == before
    assert setup.backends[0].starts == 1


def test_detected_legacy_requires_native_consent_before_any_account_is_initialized(setup, tmp_path):
    root, source = legacy(tmp_path)
    prompts = []
    app = setup.application(confirm=lambda *args: prompts.append(args) or False)
    app.discovery_roots = [root]
    assert app.run() == 0
    assert prompts == [(source, setup.paths.data_dir)]
    assert setup.backends == setup.servers == []
    assert not (setup.paths.data_dir / "webview-sessions").exists()
    assert not (setup.paths.data_dir / "trading-preferences.json").exists()


def test_native_consent_migrates_and_next_restart_recognizes_completed_manifest(setup, tmp_path):
    root, source = legacy(tmp_path)
    app = setup.application(confirm=lambda *_: True)
    app.discovery_roots = [root]
    assert app.run() == 0
    assert json.loads((setup.paths.data_dir / "migration.json").read_text())["source"] == str(
        source
    )
    restarted = setup.application(
        confirm=lambda *_: pytest.fail("Completed migration must not prompt again")
    )
    restarted.discovery_roots = [root]
    assert restarted.run() == 0
    assert len(setup.backends) == 2


def test_partially_created_target_database_never_silently_creates_new_oauth_identity(
    setup, tmp_path
):
    root, _ = legacy(tmp_path)
    setup.paths.data_dir.mkdir()
    database = setup.paths.data_dir / "live-actions.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE actions(id TEXT PRIMARY KEY,summary TEXT)")
    before = database.read_bytes()
    app = setup.application()
    app.discovery_roots = [root]
    with pytest.raises(NativeStartupError, match="--data-dir"):
        app.run()
    assert database.read_bytes() == before
    assert setup.backends == setup.servers == []
    assert not (setup.paths.data_dir / "walt-oauth.json").exists()


def test_explicit_migration_refuses_nonempty_destination_without_changing_files(setup, tmp_path):
    root, _ = legacy(tmp_path)
    setup.paths.data_dir.mkdir()
    existing = setup.paths.data_dir / "unrelated.json"
    existing.write_text('{"keep":true}')
    with pytest.raises(NativeStartupError, match="--migrate-from"):
        setup.application(("--migrate-from", str(root))).run()
    assert existing.read_text() == '{"keep":true}' and not setup.backends


def test_active_legacy_process_blocks_migration_before_backend_initialization(setup, tmp_path):
    root, source = legacy(tmp_path)
    old_owner = ProcessLock(source / ".runtime-owner.lock")
    app = setup.application(confirm=lambda *_: pytest.fail("Stop old process first"))
    app.discovery_roots = [root]
    try:
        with pytest.raises(NativeStartupError, match="остановите"):
            app.run()
        assert not setup.backends
    finally:
        old_owner.close()


def test_legacy_detection_is_bounded_deduplicated_and_does_not_read_credentials(tmp_path):
    root, source = legacy(tmp_path)
    (source / "walt-oauth.json").write_bytes(b"not-json-test-private-data")
    unrelated = tmp_path / "unrelated"
    (unrelated / "data/desktop").mkdir(parents=True)
    assert legacy_candidates(tmp_path / "target", [root, root, unrelated]) == [source]
    assert legacy_candidates(source, [root]) == []


def test_multiple_legacy_sources_require_explicit_choice(setup, tmp_path):
    first, _ = legacy(tmp_path)
    second, _ = legacy(tmp_path / "other")
    app = setup.application(confirm=lambda *_: pytest.fail("Ambiguous source"))
    app.discovery_roots = [first, second]
    with pytest.raises(NativeStartupError, match="несколько"):
        app.run()
    assert not setup.backends


def test_remote_native_controller_uses_paired_proxy_without_local_runtime_or_remote_shutdown(setup):
    fingerprint, calls = "a" * 64, []
    proxy = SimpleNamespace(
        client=SimpleNamespace(origin="https://executor.invalid", fingerprint=fingerprint)
    )

    class Connection:
        def __init__(self, path):
            assert path == setup.paths.data_dir / "controller-connection.json"

        def connect(self, *arguments):
            calls.append(arguments)
            return proxy

        def clear(self):
            pytest.fail("Closing a controller must not delete its pairing")

    app = setup.application(
        (
            "--connect",
            "https://executor.invalid",
            "--fingerprint",
            fingerprint,
            "--pair-code",
            "fake-private-code",
        ),
        remote_factory=Connection,
    )
    app.backend_factory = lambda *_: pytest.fail("A controller cannot initialize a local executor")
    assert app.run() == 0
    assert len(calls) == 1 and setup.servers[0].backend is proxy
    assert not setup.backends and "Пульт" in app.view.created[0][0]


def test_remote_restored_pairing_must_match_requested_origin_and_fingerprint(setup):
    class Connection:
        def __init__(self, path):
            pass

        def restore(self):
            return SimpleNamespace(
                client=SimpleNamespace(origin="https://wrong.invalid", fingerprint="b" * 64)
            )

    app = setup.application(
        ("--connect", "https://executor.invalid", "--fingerprint", "a" * 64),
        remote_factory=Connection,
    )
    with pytest.raises(NativeStartupError, match="другому исполнителю"):
        app.run()
    assert not setup.backends and not setup.servers


@pytest.mark.parametrize(
    "arguments",
    [
        ["--connect", "http://executor.invalid", "--fingerprint", "a" * 64],
        ["--pair-code", "fake-private-code"],
        [
            "--connect",
            "https://executor.invalid",
            "--fingerprint",
            "bad-pin",
            "--pair-code",
            "fake-private-code",
        ],
    ],
)
def test_invalid_remote_options_are_rejected_without_echoing_pairing_code(arguments, capsys):
    with pytest.raises(SystemExit):
        parse_arguments(arguments)
    assert "fake-private-code" not in capsys.readouterr().err


def test_main_errors_do_not_log_remote_codes_or_raw_credential_diagnostics(monkeypatch):
    messages = []
    monkeypatch.setattr(native_app, "show_error", messages.append)

    class Broken:
        def __init__(self, options):
            pass

        def run(self):
            raise RuntimeError("fake-private-code private-bearer-token")

    monkeypatch.setattr(native_app, "NativeApplication", Broken)
    assert native_app.main([]) == 1
    assert len(messages) == 1 and "private" not in messages[0]


def test_terminal_main_is_only_a_delegation_and_never_creates_legacy_js_api(monkeypatch):
    from walt_breakout import terminal

    calls = []
    monkeypatch.setattr(native_app, "main", lambda argv=None: calls.append(argv) or 37)
    assert terminal.main(["--data-dir", "isolated"]) == 37
    assert calls == [["--data-dir", "isolated"]]


def test_windowed_native_starts_actual_loopback_api_with_no_console_streams(setup, monkeypatch):
    """Exercise pythonw semantics; no HTTP clients, credentials or market workers."""
    from walt_breakout.api_server import ApiServer

    app = setup.application()
    app.server_factory = ApiServer
    with monkeypatch.context() as windowed:
        windowed.setattr(sys, "stdout", None)
        windowed.setattr(sys, "stderr", None)
        assert app.run() == 0
    assert app.server._server.started
    assert not app.server._thread.is_alive()
    assert setup.backends[0].starts == setup.backends[0].stops == 1
    assert app.view.created[0][1].startswith("http://127.0.0.1:")
    assert "js_api" not in app.view.created[1]


def test_main_reports_safe_stage_and_code_locations_without_exception_contents(setup, monkeypatch):
    app = setup.application()

    def broken_backend(_paths):
        raise RuntimeError("pair-code-private /absolute/private/user-data bearer-private")

    app.backend_factory = broken_backend
    messages = []
    monkeypatch.setattr(native_app, "NativeApplication", lambda _options: app)
    monkeypatch.setattr(native_app, "show_error", messages.append)
    assert native_app.main([]) == 1
    assert app.failure_stage == "backend"
    message = messages[0]
    assert "backend" in message and "RuntimeError" in message
    assert "test_native_app.py:" in message and "native_app.py:" in message
    for forbidden in [
        "pair-code-private",
        "bearer-private",
        "/absolute",
        str(setup.paths.data_dir),
    ]:
        assert forbidden not in message


def test_startup_diagnostic_bounds_chain_and_omits_messages_and_full_paths():
    try:
        try:
            raise AttributeError("private-secret-value")
        except AttributeError as cause:
            raise ValueError("private-data-path") from cause
    except ValueError as error:
        result = native_app.startup_diagnostic(error, "api_start")
    assert "ValueError → AttributeError" in result
    assert "запуск локального API (api_start)" in result
    assert "private-secret-value" not in result and "private-data-path" not in result
    assert str(Path(__file__).parent) not in result

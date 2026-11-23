import json
import sqlite3
from pathlib import Path

import pytest

from walt_breakout.app_paths import (
    AppPaths,
    LegacyMigration,
    data_directory,
    resource_path,
    ui_path,
)
from walt_breakout.config import load_config
from walt_breakout.secret_store import CredentialKeyBackend, SecretStore, SessionBackend
from walt_breakout.store import ProcessLock


def test_installed_resources_include_all_configs_catalogs_and_ui():
    for filename in ("paper.toml", "paper-pro.toml", "paper-isolated.toml", "paper-catalog.toml"):
        path = resource_path("config/" + filename)
        assert path.is_file() and "resources" in path.parts
        load_config(path)
    assert resource_path("config/walt_catalog.json").is_file()
    assert resource_path("config/market_mappings.json").is_file()
    assert (ui_path() / "index.html").is_file()


@pytest.mark.parametrize("relative", ["../secrets", "config/../../data", "/etc/passwd"])
def test_resource_paths_cannot_escape_package(relative):
    with pytest.raises((ValueError, FileNotFoundError)):
        resource_path(relative)


def test_per_os_data_directory_and_explicit_overrides(tmp_path):
    assert (
        data_directory(platform="win32", environment={"LOCALAPPDATA": str(tmp_path)}, home=tmp_path)
        == tmp_path / "BreakoutDesk/state"
    )
    assert (
        data_directory(
            platform="linux", environment={"XDG_STATE_HOME": str(tmp_path)}, home=tmp_path
        )
        == tmp_path / "breakout-desk"
    )
    assert (
        data_directory(platform="linux", environment={"XDG_STATE_HOME": "relative"}, home=tmp_path)
        == tmp_path / ".local/state/breakout-desk"
    )
    assert (
        data_directory(
            tmp_path / "explicit", environment={"BREAKOUT_DATA_DIR": str(tmp_path / "env")}
        )
        == tmp_path / "explicit"
    )


def test_explicit_project_compatibility_and_data_override(tmp_path, monkeypatch):
    monkeypatch.delenv("BREAKOUT_DATA_DIR", raising=False)
    paths = AppPaths.create(tmp_path)
    assert paths.data_dir == tmp_path / "data/desktop"
    assert paths.log_dir == tmp_path / "logs/desktop"
    override = AppPaths.create(tmp_path, data_dir=tmp_path / "user")
    assert override.data_dir == tmp_path / "user"
    assert override.log_dir == override.data_dir / "logs"


def legacy_source(tmp_path, *, oauth=True):
    source = tmp_path / "legacy/data/desktop"
    source.mkdir(parents=True)
    (source / "trading-preferences.json").write_text('{"strategy_mode":"breakout"}')
    with sqlite3.connect(source / "isolated.sqlite3") as connection:
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('preserved-position-record')")
    if oauth:
        path = source / "walt-oauth.json"
        path.write_text(
            json.dumps(
                {
                    "client": {
                        "client_id": "same-funded-agent",
                        "issuer": "https://walletbot.me/bot-relay/public-api",
                    },
                    "tokens": {
                        "access_token": "private-access",
                        "refresh_token": "private-refresh",
                    },
                }
            )
        )
        path.chmod(0o600)
    return source


def test_migration_is_explicit_transactional_and_preserves_oauth_client(tmp_path):
    source = legacy_source(tmp_path)
    target = tmp_path / "new-data"
    backend = CredentialKeyBackend(b"k" * 32)
    migration = LegacyMigration(target, secret_backend=backend)
    assert migration.status(source)["can_migrate"]
    assert not target.exists()
    result = migration.migrate(source)
    assert result["oauth_preserved"]
    stored = SecretStore(target / "walt-oauth.json", backend=backend).load()
    assert stored["client"]["client_id"] == "same-funded-agent"
    assert stored["tokens"]["refresh_token"] == "private-refresh"
    assert "private-access" not in (target / "walt-oauth.json").read_text()
    with sqlite3.connect(target / "isolated.sqlite3") as connection:
        assert (
            connection.execute("SELECT value FROM sample").fetchone()[0]
            == "preserved-position-record"
        )
    assert (source / "walt-oauth.json").exists()
    assert not migration.status(source)["can_migrate"]


def test_migration_never_reads_credentials_while_legacy_ledger_is_owned(tmp_path, monkeypatch):
    source = legacy_source(tmp_path)
    migration = LegacyMigration(tmp_path / "new", secret_backend=CredentialKeyBackend(b"k" * 32))
    lock = ProcessLock(source / "isolated.sqlite3.lock")
    try:
        monkeypatch.setattr(
            migration,
            "_oauth",
            lambda *_a: pytest.fail("credentials read before acquiring ownership"),
        )
        assert migration.status(source)["state"] == "source_active"
        with pytest.raises(ValueError, match="остановите"):
            migration.migrate(source)
    finally:
        lock.close()


def test_migration_requires_secure_destination_and_does_not_copy_plaintext_fallback(tmp_path):
    source = legacy_source(tmp_path)
    target = tmp_path / "new"
    with pytest.raises(ValueError, match="защищённый ключ"):
        LegacyMigration(target, secret_backend=SessionBackend()).migrate(source)
    assert not (target / "walt-oauth.json").exists()
    assert "private-access" in (source / "walt-oauth.json").read_text()


def test_migration_refuses_merging_and_ambiguous_oauth_clients(tmp_path):
    source = legacy_source(tmp_path, oauth=False)
    for name, client in (
        ("walt-oauth-readonly.json", "one-agent"),
        ("walt-oauth-trade.json", "another-agent"),
    ):
        path = source / name
        path.write_text(json.dumps({"client": {"client_id": client}, "tokens": {}}))
        path.chmod(0o600)
    target = tmp_path / "new"
    migration = LegacyMigration(target, secret_backend=CredentialKeyBackend(b"k" * 32))
    with pytest.raises(ValueError, match="разные OAuth"):
        migration.migrate(source)
    target.mkdir(exist_ok=True)
    (target / "existing.json").write_text("{}")
    with pytest.raises(ValueError):
        migration.migrate(source)
    assert (target / "existing.json").read_text() == "{}"


def test_migration_rolls_back_before_releasing_destination_ownership(tmp_path, monkeypatch):
    source, target = legacy_source(tmp_path), tmp_path / "new"
    migration = LegacyMigration(target, secret_backend=CredentialKeyBackend(b"k" * 32))
    replace = Path.replace
    removed = []
    remove = migration._remove_created

    def fail_commit(path, destination):
        if path.name == "migration.json" and Path(destination).parent == target:
            raise OSError("injected commit failure")
        return replace(path, destination)

    def rollback(path):
        with pytest.raises(RuntimeError):
            ProcessLock(target / ".runtime-owner.lock")
        removed.append(path.name)
        return remove(path)

    monkeypatch.setattr(Path, "replace", fail_commit)
    monkeypatch.setattr(migration, "_remove_created", rollback)
    with pytest.raises(OSError, match="commit failure"):
        migration.migrate(source)
    assert removed and not (target / "walt-oauth.json").exists()
    assert not (target / "isolated.sqlite3").exists()


def test_packaging_templates_do_not_start_services_or_remove_user_data():
    project = Path(__file__).resolve().parents[1]
    unit = (project / "packaging/linux/breakout-desk.service").read_text()
    assert "User=breakout-desk" in unit
    assert "LoadCredentialEncrypted=" in unit and "NoNewPrivileges=true" in unit
    assert "PrivateTmp=true" in unit and "ProtectSystem=strict" in unit
    installer = (project / "packaging/windows/BreakoutDesk.iss").read_text()
    assert "PrivilegesRequired=lowest" in installer
    assert "[Run]" not in installer and "[UninstallDelete]" not in installer
    script = (project / "packaging/linux/install-offline.sh").read_text()
    assert "--no-index" in script
    assert "\nsystemctl enable" not in script and "\nsystemctl start" not in script

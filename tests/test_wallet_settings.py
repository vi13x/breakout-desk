import base64
import json
import os
import socket

import pytest

from walt_breakout.wallet_settings import (
    WalletIntegrationBlocked,
    WalletSettingsStore,
    WalletTradingAdapter,
)

KEY = "key-not-a-real-wallet-credential-012345"
SECRET = "secret-not-a-real-wallet-credential-67890"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr("walt_breakout.wallet_settings.secure_storage_supported", lambda: False)
    return WalletSettingsStore(tmp_path / "wallet-settings.json")


def settings(**overrides):
    return {
        "provider": "walt",
        "base_url": "https://api.example.com/v1",
        "docs_url": "https://docs.example.com/wallet",
        "api_key": KEY,
        "api_secret": SECRET,
        "remember_secrets": False,
        **overrides,
    }


def test_session_credentials_work_without_persistence_or_network(store, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("No socket may be opened for wallet settings")

    monkeypatch.setattr(socket, "socket", forbidden)
    result = store.save_settings(settings(remember_secrets=True))
    assert result["configured"] and result["api_key_saved"] and result["api_secret_saved"]
    assert result["secret_storage"] == "session" and not result["remember_secrets"]
    assert not result["execution_enabled"] and not result["api_verified"]
    assert result["mode"] == "paper" and result["state"] == "integration_blocked"
    assert KEY not in json.dumps(result) and SECRET not in json.dumps(result)
    disk = store.path.read_text(encoding="utf-8")
    assert KEY not in disk and SECRET not in disk and "credentials_dpapi" not in disk
    assert not WalletSettingsStore(store.path).snapshot()["api_key_saved"]


def test_blank_fields_preserve_session_secret_and_shutdown_discards_it(store):
    store.save_settings(settings())
    result = store.save_settings({"api_key": "", "api_secret": "", "docs_url": ""})
    assert result["api_key_saved"] and result["api_secret_saved"]
    store.clear_session()
    assert not store.snapshot()["api_key_saved"] and not store.snapshot()["configured"]
    assert store.path.exists()


def test_changing_provider_does_not_reuse_old_provider_credentials(store):
    store.save_settings(settings())
    result = store.save_settings({"provider": "telegram_wallet"})
    assert not result["api_key_saved"] and not result["api_secret_saved"]
    assert not result["configured"]


def test_validation_is_local_and_does_not_save_or_cache_credentials(store, monkeypatch):
    monkeypatch.setattr(socket, "socket", lambda *a, **k: pytest.fail("Unexpected network"))
    result = store.validate_settings(settings())
    assert result["local_validated"] and result["configured"]
    assert not result["api_verified"] and not result["execution_enabled"]
    assert not store.path.exists() and not store.snapshot()["api_key_saved"]
    assert KEY not in json.dumps(result) and SECRET not in json.dumps(result)


def test_dpapi_roundtrip_and_corruption_fail_closed(store, monkeypatch):
    monkeypatch.setattr("walt_breakout.wallet_settings._use_dpapi", lambda: True)
    monkeypatch.setattr("walt_breakout.wallet_settings.secure_storage_supported", lambda: True)

    # A deterministic reversible stand-in proves data flow, not OS cryptography.
    def crypt(data, decrypt=False):
        return bytes(b ^ 173 for b in data)

    monkeypatch.setattr("walt_breakout.wallet_settings._dpapi", crypt)
    saved = store.save_settings(settings(remember_secrets=True))
    assert saved["secret_storage"] == "dpapi" and saved["remember_secrets"]
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    assert KEY not in json.dumps(raw) and SECRET not in json.dumps(raw)
    restored = WalletSettingsStore(store.path)
    assert restored.snapshot()["api_key_saved"] and restored.snapshot()["configured"]
    raw["credentials_dpapi"] = "not base64!"
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    assert not WalletSettingsStore(store.path).snapshot()["api_key_saved"]
    assert not WalletSettingsStore(store.path).snapshot()["execution_enabled"]


def test_failed_encryption_never_writes_plaintext_or_changes_session(store, monkeypatch):
    monkeypatch.setattr("walt_breakout.wallet_settings._use_dpapi", lambda: True)
    monkeypatch.setattr("walt_breakout.wallet_settings.secure_storage_supported", lambda: True)

    def fail(*args, **kwargs):
        raise OSError(SECRET)

    monkeypatch.setattr("walt_breakout.wallet_settings._dpapi", fail)
    with pytest.raises(RuntimeError) as caught:
        store.save_settings(settings(remember_secrets=True))
    assert SECRET not in str(caught.value) and KEY not in str(caught.value)
    assert not store.path.exists() and not store.snapshot()["api_key_saved"]


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI roundtrip")
def test_real_windows_dpapi_restores_only_public_presence_flags(store, monkeypatch):
    monkeypatch.setattr("walt_breakout.wallet_settings.secure_storage_supported", lambda: True)
    store.save_settings(settings(remember_secrets=True))
    raw = store.path.read_text(encoding="utf-8")
    assert "credentials_dpapi" in raw and KEY not in raw and SECRET not in raw
    restored = WalletSettingsStore(store.path)
    public = restored.snapshot()
    assert public["api_key_saved"] and public["api_secret_saved"]
    assert public["secret_storage"] == "dpapi" and not public["api_verified"]
    assert KEY not in json.dumps(public) and SECRET not in json.dumps(public)


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com",
        "https://localhost",
        "https://127.0.0.1",
        "https://192.168.1.1",
        "https://[::1]",
        "https://169.254.169.254",
        "https://user:password@api.example.com",
        "https://api.example.com?key=secret",
        "https://api.example.com#secret",
        "https://api.local",
        "https://api.example.com/\x00",
    ],
)
def test_nonpublic_or_credential_bearing_url_rejected_without_echo(store, url):
    with pytest.raises(ValueError) as caught:
        store.save_settings(settings(base_url=url))
    assert url not in str(caught.value) and not store.path.exists()


def test_credentials_cannot_be_leaked_through_public_url(store):
    with pytest.raises(ValueError, match="URL"):
        store.save_settings(settings(base_url="https://api.example.com/" + KEY))
    assert not store.path.exists()


@pytest.mark.parametrize(
    "values",
    [
        {"execution_enabled": True},
        {"mode": "live"},
        {"provider": "unknown"},
        {"provider": []},
        {"remember_secrets": "true"},
        {"api_key": "key\nvalue"},
    ],
)
def test_unknown_fields_or_invalid_settings_never_enable_execution(store, values):
    with pytest.raises(ValueError):
        store.save_settings(values)
    assert not store.snapshot()["execution_enabled"]


def test_plaintext_credentials_in_disk_file_ignored(store):
    store.path.write_text(
        json.dumps(
            {
                "provider": "walt",
                "base_url": "https://api.example.com",
                "api_key": KEY,
                "api_secret": SECRET,
            }
        ),
        encoding="utf-8",
    )
    result = WalletSettingsStore(store.path).snapshot()
    assert not result["api_key_saved"] and KEY not in json.dumps(result)


def test_wrong_dpapi_payload_shape_cannot_smuggle_public_credentials(store, monkeypatch):
    monkeypatch.setattr("walt_breakout.wallet_settings._use_dpapi", lambda: True)
    monkeypatch.setattr("walt_breakout.wallet_settings.secure_storage_supported", lambda: True)
    monkeypatch.setattr("walt_breakout.wallet_settings._dpapi", lambda *a, **k: b'"unexpected"')
    store.path.write_text(
        json.dumps(
            {
                "remember_secrets": True,
                "credentials_dpapi": base64.b64encode(b"opaque").decode("ascii"),
            }
        ),
        encoding="utf-8",
    )
    assert not WalletSettingsStore(store.path).snapshot()["api_key_saved"]


def test_future_adapter_always_blocks_prepare_and_execute_without_network(monkeypatch):
    monkeypatch.setattr(socket, "socket", lambda *a, **k: pytest.fail("Unexpected network"))
    adapter = WalletTradingAdapter()
    for method in (adapter.prepare_order, adapter.execute_order):
        with pytest.raises(WalletIntegrationBlocked):
            method(symbol="BTC", api_key=KEY)

import json
from types import SimpleNamespace

import pytest

from walt_breakout import secret_store
from walt_breakout.secret_store import (
    CredentialKeyBackend,
    DpapiBackend,
    SecretStore,
    SecretStoreError,
    SessionBackend,
    SystemdUserBackend,
    default_backend,
)


def test_secret_envelope_authenticates_and_contains_no_plaintext(tmp_path):
    path = tmp_path / "oauth.json"
    backend = CredentialKeyBackend(b"k" * 32)
    assert SecretStore(path, backend=backend).save({"access_token": "private-test-value"})
    assert "private-test-value" not in path.read_text()
    restored = SecretStore(path, backend=backend)
    assert restored.load() == {"access_token": "private-test-value"}
    assert restored.status()["auto_resume_available"]


def test_wrong_host_key_corruption_and_renamed_vault_fail_closed(tmp_path):
    path = tmp_path / "oauth.json"
    key = CredentialKeyBackend(b"a" * 32)
    SecretStore(path, backend=key).save({"token": "secret-marker"})
    with pytest.raises(SecretStoreError):
        SecretStore(path, backend=CredentialKeyBackend(b"b" * 32)).load()
    renamed = tmp_path / "another.json"
    renamed.write_bytes(path.read_bytes())
    with pytest.raises(SecretStoreError):
        SecretStore(renamed, backend=key).load()
    path.write_text('{"version":2,"backend":"systemd-credential-key","ciphertext":"invalid"}')
    corrupt = SecretStore(path, backend=key)
    with pytest.raises(SecretStoreError):
        corrupt.load()
    original = path.read_bytes()
    with pytest.raises(SecretStoreError):
        corrupt.save({"replacement": "must-not-overwrite"})
    assert path.read_bytes() == original
    assert not corrupt.status()["auto_resume_available"]


def test_unsupported_secure_storage_is_session_only_with_no_disk_token(tmp_path):
    path = tmp_path / "oauth.json"
    store = SecretStore(path, backend=SessionBackend())
    assert not store.save({"refresh_token": "memory-secret"})
    assert not path.exists()
    assert store.load() == {"refresh_token": "memory-secret"}
    assert not store.status()["auto_resume_available"]
    store.clear_session()
    assert store.load() is None


def test_dpapi_backend_binds_encrypted_payload_to_vault_context():
    def crypt(data, decrypt=False):
        return data.removeprefix(b"opaque:") if decrypt else b"opaque:" + data

    backend = DpapiBackend(crypt)
    encrypted = backend.encrypt(b"test-payload", b"oauth")
    assert backend.decrypt(encrypted, b"oauth") == b"test-payload"
    with pytest.raises(SecretStoreError):
        backend.decrypt(encrypted, b"another-vault")


def test_systemd_user_encryption_is_host_bound_noninteractive_and_uses_pipes():
    calls = []

    def runner(arguments, **kwargs):
        calls.append((arguments, kwargs))
        if "--version" in arguments:
            return SimpleNamespace(returncode=0, stdout=b"systemd 257 (257.1)")
        return SimpleNamespace(
            returncode=0,
            stdout=b"encrypted-blob" if "encrypt" in arguments else b"test-secret",
        )

    backend = SystemdUserBackend("/usr/bin/systemd-creds", runner)
    assert backend.encrypt(b"test-secret", b"oauth-context") == b"encrypted-blob"
    command = calls[1][0]
    assert "--user" in command and "--with-key=host" in command
    assert "--no-ask-password" in command and command[-2:] == ["-", "-"]
    assert all("test-secret" not in argument for argument in command)
    assert calls[1][1]["input"] == b"test-secret"
    assert calls[1][1]["timeout"] == 10


def test_old_systemd_without_loaded_credential_is_session_only(monkeypatch):
    monkeypatch.setattr(secret_store.shutil, "which", lambda _name: "/usr/bin/systemd-creds")
    backend = default_backend(
        platform="linux",
        environment={},
        runner=lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=b"systemd 255 (255.4)"),
    )
    assert not backend.available


def test_systemd_credential_key_is_read_only_from_explicit_runtime_directory(tmp_path):
    folder = tmp_path / "credentials"
    folder.mkdir()
    key = folder / "breakout-key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    environment = {"CREDENTIALS_DIRECTORY": str(folder), "BREAKOUT_CREDENTIALS_KEY_FILE": str(key)}
    backend = default_backend(platform="linux", environment=environment)
    assert backend.name == "systemd-credential-key"
    assert backend.decrypt(backend.encrypt(b"sample", b"context"), b"context") == b"sample"
    outside = tmp_path / "breakout-key"
    outside.write_bytes(b"x" * 32)
    with pytest.raises(SecretStoreError):
        CredentialKeyBackend.from_environment(
            {**environment, "BREAKOUT_CREDENTIALS_KEY_FILE": str(outside)}
        )


@pytest.mark.parametrize("size", [0, 16, 31, 33, 64])
def test_invalid_runtime_key_size_is_rejected(size):
    with pytest.raises(SecretStoreError):
        CredentialKeyBackend(b"x" * size)


def test_public_status_does_not_contain_secret_data(tmp_path):
    store = SecretStore(tmp_path / "oauth.json", backend=CredentialKeyBackend(b"k" * 32))
    store.save({"client_secret": "sensitive-marker", "refresh_token": "refresh-marker"})
    public = json.dumps(store.status())
    assert "sensitive-marker" not in public and "refresh-marker" not in public


def test_legacy_plaintext_vault_is_not_implicitly_accepted_or_overwritten(tmp_path):
    path = tmp_path / "old.json"
    path.write_text('{"tokens":{"access_token":"old-secret"}}')
    store = SecretStore(path, backend=CredentialKeyBackend(b"k" * 32))
    with pytest.raises(SecretStoreError):
        store.load()
    with pytest.raises(SecretStoreError):
        store.save({"tokens": {}})
    assert "old-secret" in path.read_text()

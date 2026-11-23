import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from walt_breakout.peer_transport import ControllerProxy, PinnedClient, tls_server_context
from walt_breakout.secret_store import CredentialKeyBackend, SecretStore


def certificate(*, expired=False):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Executor test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=2))
        .not_valid_after(now - timedelta(days=1) if expired else now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.DER)


def fake_connection(der, *, response=None):
    objects = []

    class Connection:
        def __init__(self, host, port, **kwargs):
            self.host, self.port, self.options = host, port, kwargs
            self.calls, self.closed = [], False
            self.sock = SimpleNamespace(getpeercert=lambda **_kw: der)
            objects.append(self)

        def connect(self):
            self.calls.append("TLS")

        def request(self, method, path, body, headers):
            self.calls.append((method, path, body, headers))

        def getresponse(self):
            return SimpleNamespace(
                status=200,
                read=lambda _limit: json.dumps(response or {"ok": True, "result": {}}).encode(),
            )

        def close(self):
            self.closed = True

    return Connection, objects


def test_tls_pin_is_verified_before_pairing_code_or_bearer_http_bytes_are_sent():
    der = certificate()
    factory, objects = fake_connection(der)
    client = PinnedClient(
        "https://executor.invalid:8765", "0" * 64, token="bearer-marker", connection_factory=factory
    )
    with pytest.raises(ValueError, match="Отпечаток"):
        client.request("/api/v1/pair", {"code": "private-code"}, authenticated=False)
    assert objects[0].calls == ["TLS"] and objects[0].closed


def test_expired_pinned_certificate_is_rejected_before_http_request():
    der = certificate(expired=True)
    factory, objects = fake_connection(der)
    client = PinnedClient(
        "https://executor.invalid",
        hashlib.sha256(der).hexdigest(),
        token="bearer",
        connection_factory=factory,
    )
    with pytest.raises(ValueError, match="истёк"):
        client.request("/api/v1/rpc/get_state", {"args": []})
    assert objects[0].calls == ["TLS"] and objects[0].closed


def test_correct_pin_sends_exact_origin_bearer_and_fresh_request_identifier_once():
    der = certificate()
    factory, objects = fake_connection(der)
    client = PinnedClient(
        "https://executor.invalid:8765",
        hashlib.sha256(der).hexdigest(),
        token="bearer-marker",
        connection_factory=factory,
    )
    assert client.request("/api/v1/rpc/get_state", {"args": []})["ok"]
    assert len(objects) == 1 and objects[0].closed
    method, path, body, headers = objects[0].calls[1]
    assert method == "POST" and path == "/api/v1/rpc/get_state"
    assert headers["Origin"] == "https://executor.invalid:8765"
    assert headers["Authorization"] == "Bearer bearer-marker"
    assert len(headers["X-Breakout-Request"]) >= 16
    assert b"bearer-marker" not in body


def test_invalid_command_paths_and_reflection_are_rejected_without_network():
    der = certificate()
    factory, objects = fake_connection(der)
    client = PinnedClient(
        "https://executor.invalid",
        hashlib.sha256(der).hexdigest(),
        token="bearer",
        connection_factory=factory,
    )
    for path in (
        "https://evil.invalid/api/v1/rpc",
        "/outside",
        "/api/v1/../secret",
        "/api/v1/rpc?secret=value",
    ):
        with pytest.raises(ValueError):
            client.request(path, {})
    proxy = ControllerProxy(client)
    for name in ("_shutdown", "migrate_legacy", "__dict__not_a_method"):
        with pytest.raises(AttributeError):
            getattr(proxy, name)
    with pytest.raises(ValueError):
        client.invoke("invented_python_method", [])
    assert not objects


def test_server_certificate_is_restored_from_encrypted_vault_without_leftover_pem(
    tmp_path, monkeypatch
):
    import walt_breakout.secret_store as module

    backend = CredentialKeyBackend(b"k" * 32)
    monkeypatch.setattr(module, "SecretStore", lambda path: SecretStore(path, backend=backend))
    _, first = tls_server_context(tmp_path, "https://executor.invalid:8765")
    _, restored = tls_server_context(tmp_path, "https://executor.invalid:8765")
    assert restored == first
    raw = (tmp_path / "transport/server-identity.json").read_text()
    assert "PRIVATE KEY" not in raw
    assert not list((tmp_path / "transport").glob("tls-*"))


def test_linux_tls_identity_uses_memory_descriptors_instead_of_persistent_pem(
    tmp_path, monkeypatch
):
    import os

    import walt_breakout.peer_transport as module

    created, written, closed, loaded = [], [], [], []
    fake_os = SimpleNamespace(
        **{name: getattr(os, name) for name in dir(os) if not name.startswith("__")}
    )
    fake_os.name = "posix"
    fake_os.memfd_create = lambda *_args: created.append(100 + len(created)) or created[-1]
    fake_os.write = lambda descriptor, data: written.append((descriptor, data)) or len(data)
    fake_os.lseek = lambda *_args: 0
    fake_os.close = lambda descriptor: closed.append(descriptor)
    monkeypatch.setattr(module, "os", fake_os)
    original = module.Path.is_dir
    monkeypatch.setattr(
        module.Path,
        "is_dir",
        lambda path: True if str(path).replace("\\", "/") == "/proc/self/fd" else original(path),
    )
    context = SimpleNamespace(load_cert_chain=lambda *paths: loaded.append(paths))
    module._load_server_identity(
        context, tmp_path, {"certificate_pem": "certificate", "private_key_pem": "private-key"}
    )
    assert loaded == [("/proc/self/fd/100", "/proc/self/fd/101")]
    assert closed == created and len(written) == 2
    assert not list(tmp_path.iterdir())

import json

import pytest

from walt_breakout.api_security import AccessDenied, PairedControllers, SessionGate, safe_origin


def test_launch_token_is_single_use_short_lived_and_session_is_opaque():
    clock = [100.0]
    gate = SessionGate(clock=lambda: clock[0], lifetime=10)
    launch = gate.bootstrap_token()
    session = gate.redeem(launch)
    assert session != launch and gate.check(session)
    with pytest.raises(AccessDenied):
        gate.redeem(launch)
    clock[0] += 11
    with pytest.raises(AccessDenied):
        gate.check(session)
    old = gate.bootstrap_token()
    clock[0] += 61
    with pytest.raises(AccessDenied):
        gate.redeem(old)


def test_mutating_session_requires_csrf_and_fresh_request_id_without_replay():
    gate = SessionGate()
    token = gate.redeem(gate.bootstrap_token())
    csrf = gate.check(token)
    with pytest.raises(AccessDenied):
        gate.check(token, mutate=True, csrf="incorrect", request_id="a" * 20)
    with pytest.raises(AccessDenied):
        gate.check(token, mutate=True, csrf=csrf)
    assert gate.check(token, mutate=True, csrf=csrf, request_id="a" * 20) == csrf
    with pytest.raises(AccessDenied, match="Повтор"):
        gate.check(token, mutate=True, csrf=csrf, request_id="a" * 20)
    gate.close()
    with pytest.raises(AccessDenied):
        gate.check(token)


def test_session_read_rate_is_bounded_and_recovers_after_window():
    clock = [10.0]
    gate = SessionGate(clock=lambda: clock[0])
    token = gate.redeem(gate.bootstrap_token())
    for _ in range(120):
        gate.check(token)
    with pytest.raises(AccessDenied, match="много"):
        gate.check(token)
    clock[0] += 1.1
    assert gate.check(token)


def test_pairing_persists_only_token_hashes_and_supports_expiry_revoke(tmp_path):
    clock = [100.0]
    path = tmp_path / "devices.json"
    devices = PairedControllers(path, clock=lambda: clock[0])
    code = devices.create_code()["code"]
    paired = devices.pair(code, "Личный ноутбук")
    token = paired["access_token"]
    assert token not in path.read_text() and code not in path.read_text()
    assert "token_hash" not in json.dumps(devices.list())
    assert devices.authorize(token) == paired["device_id"]
    devices.authorize(token, request_id="request-id-1234567")
    with pytest.raises(AccessDenied, match="Повтор"):
        devices.authorize(token, request_id="request-id-1234567")
    with pytest.raises(AccessDenied):
        devices.pair(code, "Повтор")
    restored = PairedControllers(path, clock=lambda: clock[0])
    assert restored.authorize(token) == paired["device_id"]
    restored.revoke(paired["device_id"])
    with pytest.raises(AccessDenied):
        restored.authorize(token)
    assert not PairedControllers(path).list()


def test_pair_code_expiration_and_remote_attempt_limit_are_enforced(tmp_path):
    clock = [100.0]
    devices = PairedControllers(tmp_path / "devices.json", clock=lambda: clock[0])
    code = devices.create_code()["code"]
    clock[0] += 301
    with pytest.raises(AccessDenied):
        devices.pair(code, "Notebook")
    code = devices.create_code()["code"]
    for _ in range(5):
        with pytest.raises(AccessDenied):
            devices.pair("wrong", "Notebook", remote_address="192.0.2.1")
    with pytest.raises(AccessDenied, match="много"):
        devices.pair(code, "Notebook", remote_address="192.0.2.1")
    paired = devices.pair(code, "Notebook", remote_address="192.0.2.2")
    clock[0] += 30 * 86400 + 1
    with pytest.raises(AccessDenied):
        devices.authorize(paired["access_token"])


@pytest.mark.parametrize(
    "origin",
    [
        "http://remote.example",
        "https://user:password@example.org",
        "https://example.org/path",
        "https://example.org?token=secret",
        "https://example.org#fragment",
        "https://example.org:99999",
        "https://example.org\\evil",
    ],
)
def test_remote_origins_require_exact_https_authority(origin):
    with pytest.raises(ValueError):
        safe_origin(origin)


def test_loopback_http_is_only_allowed_explicitly():
    with pytest.raises(ValueError):
        safe_origin("http://127.0.0.1:8765")
    assert safe_origin("http://127.0.0.1:8765", allow_http_loopback=True) == "http://127.0.0.1:8765"


def test_failed_pair_persistence_does_not_leave_an_authorized_device(tmp_path, monkeypatch):
    devices = PairedControllers(tmp_path / "devices.json")
    code = devices.create_code()["code"]
    monkeypatch.setattr(devices, "_save", lambda: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        devices.pair(code, "Notebook")
    assert devices.list() == []

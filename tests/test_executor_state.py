import json

import pytest

from walt_breakout.executor_state import ExecutorState, policy_fingerprint
from walt_breakout.secret_store import CredentialKeyBackend, SecretStore, SessionBackend


def policy():
    return {
        "profile_id": "conservative",
        "revision": 2,
        "strategy_mode": "breakout",
        "risk": {"capital_limit": "5", "per_trade_pct": ".005", "max_positions": 1},
    }


def executor(tmp_path, *, session=False):
    store = SecretStore(
        tmp_path / "approval-secret.json",
        backend=SessionBackend() if session else CredentialKeyBackend(b"k" * 32),
    )
    return ExecutorState(tmp_path / "executor.json", secret_store=store)


def test_new_executor_cannot_resume_without_explicit_authorization(tmp_path):
    state = executor(tmp_path)
    assert not state.snapshot(secure_available=True)["authorized"]
    assert not state.resume_allowed(policy(), "g" * 64, secure_available=True)


def test_resume_binds_exact_policy_and_authorization_generation(tmp_path):
    state = executor(tmp_path)
    state.authorize(policy(), "g" * 64)
    assert state.resume_allowed(policy(), "g" * 64, secure_available=True)
    assert not state.resume_allowed(policy(), "different-grant" * 4, secure_available=True)
    assert not state.resume_allowed({**policy(), "revision": 3}, "g" * 64, secure_available=True)
    changed = {**policy(), "risk": {**policy()["risk"], "capital_limit": "100"}}
    assert not state.resume_allowed(changed, "g" * 64, secure_available=True)
    assert not state.resume_allowed(policy(), "g" * 64, secure_available=False)


def test_modified_public_receipt_without_secret_hmac_key_is_rejected(tmp_path):
    state = executor(tmp_path)
    state.authorize(policy(), "g" * 64)
    raw = json.loads(state.path.read_text())
    raw["authorization"]["grant"] = "attacker-selected-grant" * 2
    state.path.write_text(json.dumps(raw))
    assert not state.resume_allowed(policy(), raw["authorization"]["grant"], secure_available=True)
    assert not state.snapshot(secure_available=True)["authorized"]
    assert "key" not in state.path.read_text()


def test_invalidation_generation_prevents_restoring_an_old_receipt_file(tmp_path):
    state = executor(tmp_path)
    state.authorize(policy(), "g" * 64)
    previous = state.path.read_bytes()
    state.invalidate("User stopped")
    state.path.write_bytes(previous)
    assert not state.resume_allowed(policy(), "g" * 64, secure_available=True)


def test_session_only_secret_store_can_never_enable_automatic_resume(tmp_path):
    state = executor(tmp_path, session=True)
    state.authorize(policy(), "g" * 64)
    assert not state.snapshot(secure_available=True)["resume_available"]
    assert not state.resume_allowed(policy(), "g" * 64, secure_available=True)


@pytest.mark.parametrize("role_method", ["retire", "set_controller"])
def test_controller_and_retired_roles_cannot_reactivate_authorized_executor(tmp_path, role_method):
    state = executor(tmp_path)
    state.authorize(policy(), "g" * 64)
    getattr(state, role_method)()
    assert not state.resume_allowed(policy(), "g" * 64, secure_available=True)
    with pytest.raises(ValueError, match="исполнителем"):
        state.authorize(policy(), "g" * 64)


def test_configure_uses_revision_and_invalidates_previous_receipt(tmp_path):
    state = executor(tmp_path)
    state.authorize(policy(), "g" * 64)
    revision = state.raw()["revision"]
    with pytest.raises(ValueError, match="изменились"):
        state.configure({"auto_resume": False}, revision - 1)
    state.configure({"auto_resume": False}, revision)
    assert not state.raw()["auto_resume"]
    assert not state.resume_allowed(policy(), "g" * 64, secure_available=True)


def test_corrupt_receipt_fails_closed_and_policy_fingerprint_is_order_independent(tmp_path):
    state = executor(tmp_path)
    state.path.write_text("not-json")
    assert not state.resume_allowed(policy(), "g" * 64, secure_available=True)
    assert state.snapshot()["status"] == "corrupt"
    assert policy_fingerprint(policy()) == policy_fingerprint(
        dict(reversed(list(policy().items())))
    )


@pytest.mark.parametrize(
    "field,value",
    [("key", "g" * 64), ("generation", "g" * 32), ("key", " " * 64), ("generation", " " * 32)],
)
def test_a_malformed_secret_hmac_key_never_mints_or_replaces_a_receipt(tmp_path, field, value):
    state = executor(tmp_path)
    state.authorize(policy(), "g" * 64)
    old_receipt = state.path.read_bytes()
    invalid = {**state.secrets.load(), field: value}
    state.secrets.save(invalid)
    sealed_invalid = state.secrets.path.read_bytes()
    assert not state.resume_allowed(policy(), "g" * 64, secure_available=True)
    assert not state.snapshot(secure_available=True)["authorized"]
    with pytest.raises(ValueError, match="Ключ"):
        state.authorize(policy(), "g" * 64)
    assert state.path.read_bytes() == old_receipt
    assert state.secrets.path.read_bytes() == sealed_invalid


@pytest.mark.parametrize("duplicate", ["role", "grant"])
def test_duplicate_json_keys_cannot_reinterpret_a_signed_executor_receipt(tmp_path, duplicate):
    state = executor(tmp_path)
    state.authorize(policy(), "g" * 64)
    text = state.path.read_text()
    if duplicate == "role":
        corrupt = text.replace('"role": "executor"', '"role": "controller", "role": "executor"')
    else:
        corrupt = text.replace(
            '"grant": "' + "g" * 64 + '"',
            '"grant": "different-grant-0123456789", "grant": "' + "g" * 64 + '"',
        )
    assert corrupt != text
    state.path.write_text(corrupt)
    assert state.snapshot(secure_available=True)["status"] == "corrupt"
    assert not state.resume_allowed(policy(), "g" * 64, secure_available=True)
    with pytest.raises(ValueError):
        state.authorize(policy(), "g" * 64)
    assert state.path.read_text() == corrupt

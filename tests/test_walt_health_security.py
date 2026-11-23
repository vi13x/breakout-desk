import asyncio
import io
import json
import threading
from email.message import Message
from types import SimpleNamespace

import pytest

from walt_breakout import walt_mcp
from walt_breakout.secret_store import CredentialKeyBackend, SecretStore, SessionBackend
from walt_breakout.walt_mcp import (
    OAuthAuthorizationRequired,
    OAuthCallback,
    OAuthVault,
    WaltConnectionError,
    WaltMcpService,
    trusted_walt_url,
)


def populated_vault(path, backend):
    pytest.importorskip("mcp")
    from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

    vault = OAuthVault(path, secret_store=SecretStore(path, backend=backend))
    asyncio.run(
        vault.set_client_info(
            OAuthClientInformationFull(
                client_id="same-funded-agent",
                issuer="https://walletbot.me/bot-relay/public-api",
                redirect_uris=["http://127.0.0.1:8766/callback"],
            )
        )
    )
    asyncio.run(
        vault.set_tokens(
            OAuthToken(
                access_token="access-marker",
                refresh_token="refresh-marker",
                token_type="Bearer",
                scope="perps.trade",
                expires_in=900,
            )
        )
    )
    return vault


def test_authorization_binding_survives_refresh_and_restart_but_rotates_on_new_login(tmp_path):
    from mcp.shared.auth import OAuthToken

    path, backend = tmp_path / "oauth.json", CredentialKeyBackend(b"k" * 32)
    vault = populated_vault(path, backend)
    binding = vault.authorization_binding()
    assert binding and len(binding) == 64
    asyncio.run(
        vault.set_tokens(
            OAuthToken(
                access_token="new-access",
                refresh_token="new-refresh",
                token_type="Bearer",
                scope="perps.trade",
                expires_in=900,
            )
        )
    )
    restored = OAuthVault(path, secret_store=SecretStore(path, backend=backend))
    assert restored.authorization_binding() == binding
    restored.rotate_authorization_generation()
    assert restored.authorization_binding() != binding
    public = json.dumps(restored.status())
    assert "same-funded-agent" not in public and "new-refresh" not in public


def test_session_only_identity_marker_prevents_silent_new_agent_after_restart(tmp_path):
    path = tmp_path / "oauth.json"
    vault = populated_vault(path, SessionBackend())
    assert not path.exists() and vault.identity_path.exists()
    restored = OAuthVault(path, secret_store=SecretStore(path, backend=SessionBackend()))
    assert restored.status()["restore_required"]
    with pytest.raises(OAuthAuthorizationRequired):
        asyncio.run(restored.get_client_info())


def test_legacy_vault_requires_explicit_migration_instead_of_client_registration(tmp_path):
    path = tmp_path / "oauth.json"
    path.write_text('{"tokens":{"access_token":"legacy-secret"}}')
    vault = OAuthVault(path)
    assert vault._data == {} and vault.status()["restore_required"]
    with pytest.raises(OAuthAuthorizationRequired):
        asyncio.run(vault.get_tokens())
    assert "legacy-secret" in path.read_text()


def test_rpc_health_records_bounded_sanitized_errors_and_success_without_repeating_writes(tmp_path):
    client = WaltMcpService(tmp_path)
    client._tools = {"balance_get": {"type": "object"}}
    client._state.update(connected=True, status="connected")

    class FailingSession:
        async def call_tool(self, *_args):
            raise OSError("refresh-marker https://example.invalid/?access_token=private")

    class SuccessfulSession:
        async def call_tool(self, *_args):
            return SimpleNamespace(is_error=False, structured_content={"ok": True})

    async def run():
        client._session = FailingSession()
        for _ in range(3):
            with pytest.raises(OSError):
                await client._call("balance_get", {})
        health = client.health_snapshot()
        assert health["consecutive_failures"] == 3
        assert health["last_error_class"] == "OSError"
        assert client.snapshot()["status"] == "degraded"
        assert "refresh-marker" not in json.dumps(client.snapshot())
        client._session = SuccessfulSession()
        assert await client._call("balance_get", {}) == {"ok": True}

    asyncio.run(run())
    assert client.health_snapshot()["consecutive_failures"] == 0
    assert client.health_snapshot()["last_success_ms"] is not None
    assert client.snapshot()["status"] == "connected"


def test_recovery_is_singleflight_cooldown_and_keeps_the_authorized_trade_scope(
    tmp_path, monkeypatch
):
    client = WaltMcpService(tmp_path)
    client._vault = populated_vault(tmp_path / "test-oauth.json", CredentialKeyBackend(b"k" * 32))
    client._last_trading = True
    entered, release = threading.Event(), threading.Event()
    calls = []

    def recover(generation):
        calls.append((generation, client._last_trading, client._vault._data["client"]["client_id"]))
        entered.set()
        assert release.wait(2)

    monkeypatch.setattr(client, "_recover_worker", recover)
    assert client.recover_connection(read_only=True)["started"]
    assert entered.wait(1)
    assert client.recover_connection(read_only=True)["status"] == "in_progress"
    release.set()
    client._recovery_thread.join(2)
    assert client.recover_connection(read_only=True)["status"] == "cooldown"
    assert calls == [(0, True, "same-funded-agent")]
    assert not client.snapshot()["account_identity_verified"]
    assert client.snapshot()["authorization_binding"]


def test_recovery_without_previous_authorization_never_opens_browser_or_registers(
    tmp_path, monkeypatch
):
    client = WaltMcpService(tmp_path)
    monkeypatch.setattr(walt_mcp.webbrowser, "open", lambda *_a: pytest.fail("browser opened"))
    assert client.recover_connection()["status"] == "auth_required"
    assert client._recovery_thread is None


def test_recovery_transport_uses_the_same_scope_and_never_constructs_callback(
    tmp_path, monkeypatch
):
    client = WaltMcpService(tmp_path)
    client._vault = populated_vault(tmp_path / "oauth.json", CredentialKeyBackend(b"k" * 32))
    monkeypatch.setattr(
        walt_mcp, "OAuthCallback", lambda *_a: pytest.fail("interactive callback created")
    )
    monkeypatch.setattr(walt_mcp.webbrowser, "open", lambda *_a: pytest.fail("browser opened"))

    async def requires_owner(auth, vault):
        assert auth.context.client_metadata.scope == "perps.trade"
        assert vault._data["client"]["client_id"] == "same-funded-agent"
        raise OAuthAuthorizationRequired("owner required")

    monkeypatch.setattr(walt_mcp, "restore_oauth_context", requires_owner)
    with pytest.raises(OAuthAuthorizationRequired):
        asyncio.run(client._run(True, interactive=False))


@pytest.mark.parametrize(
    "url",
    [
        "http://walletbot.me/endpoint",
        "https://walletbot.me.evil.invalid/oauth",
        "https://walletbot.me@evil.invalid/oauth",
        "https://127.0.0.1/oauth",
        "https://walletbot.me:8443/oauth",
        "https://walletbot.me/bot-relay/%2e%2e/admin",
        "https://walletbot.me/endpoint#fragment",
        "https://walletbot.me/evil\\path",
    ],
)
def test_oauth_requests_are_restricted_to_pinned_https_origin(url):
    assert not trusted_walt_url(url)


def test_connect_saved_restores_exact_grant_without_interactive_callback(tmp_path, monkeypatch):
    client = WaltMcpService(tmp_path)
    client._vault = populated_vault(tmp_path / "oauth.json", CredentialKeyBackend(b"k" * 32))
    calls, completed = [], threading.Event()

    def worker(trading, interactive):
        calls.append((trading, interactive, client._vault._data["client"]["client_id"]))
        completed.set()

    monkeypatch.setattr(client, "_worker", worker)
    monkeypatch.setattr(walt_mcp.webbrowser, "open", lambda *_a: pytest.fail("browser opened"))
    assert client.connect_saved(trading=True)
    assert completed.wait(1)
    client._thread.join(1)
    assert calls == [(True, False, "same-funded-agent")]
    empty = WaltMcpService(tmp_path / "empty")
    assert not empty.connect_saved(trading=True)
    assert empty.snapshot()["status"] == "auth_required"


def test_nested_transport_auth_errors_require_owner_without_reconnect_loop(tmp_path, monkeypatch):
    client = WaltMcpService(tmp_path)

    async def rejected(_trading, *, interactive=True):
        raise ExceptionGroup("transport cleanup", [OAuthAuthorizationRequired("owner required")])

    monkeypatch.setattr(client, "_run", rejected)
    client._worker(False, False)
    assert client.snapshot()["status"] == "auth_required"
    assert client.health_snapshot()["recovery"]["status"] == "auth_required"
    assert client.recover_connection()["status"] == "auth_required"


class DummyCallbackServer:
    def __init__(self, address, handler):
        self.RequestHandlerClass = handler

    def serve_forever(self):
        pass

    def shutdown(self):
        pass

    def server_close(self):
        pass


def callback_get(callback, path, host="127.0.0.1:8766"):
    handler = callback.server.RequestHandlerClass.__new__(callback.server.RequestHandlerClass)
    handler.path = path
    handler.headers = Message()
    handler.headers["Host"] = host
    handler.client_address = ("127.0.0.1", 12345)
    handler.request_version = "HTTP/1.1"
    handler.requestline = "GET /callback HTTP/1.1"
    handler.wfile = io.BytesIO()
    handler.do_GET()
    return handler.wfile.getvalue()


def test_callback_requires_host_state_pkce_expiry_and_is_consumed_once(monkeypatch):
    monkeypatch.setattr(walt_mcp, "ThreadingHTTPServer", DummyCallbackServer)
    opened = []
    monkeypatch.setattr(walt_mcp.webbrowser, "open", lambda url: opened.append(url))

    async def run():
        callback = OAuthCallback(asyncio.get_running_loop())
        state = "s" * 32
        url = (
            "https://walletbot.me/bot-relay/public-api/oauth/authorize?state="
            + state
            + "&code_challenge_method=S256&code_challenge="
            + "c" * 43
        )
        await callback.redirect(url)
        assert callback_get(
            callback, "/callback?state=" + state + "&code=code-secret", "evil.invalid"
        ).startswith(b"HTTP/1.0 400")
        assert callback_get(callback, "/wrong?state=" + state + "&code=code-secret").startswith(
            b"HTTP/1.0 400"
        )
        response = callback_get(callback, "/callback?state=" + state + "&code=code-secret")
        assert response.startswith(b"HTTP/1.0 200") and b"code-secret" not in response
        await asyncio.sleep(0)
        result = await callback.result()
        assert result.code == "code-secret" and result.state == state
        assert callback_get(callback, "/callback?state=" + state + "&code=code-secret").startswith(
            b"HTTP/1.0 400"
        )
        await callback.close()

    asyncio.run(run())
    assert len(opened) == 1


def test_callback_rejects_missing_pkce_and_expired_or_rate_limited_attempts(monkeypatch):
    monkeypatch.setattr(walt_mcp, "ThreadingHTTPServer", DummyCallbackServer)
    monkeypatch.setattr(
        walt_mcp.webbrowser, "open", lambda *_a: pytest.fail("invalid auth opened browser")
    )

    async def run():
        callback = OAuthCallback(asyncio.get_running_loop())
        with pytest.raises(WaltConnectionError, match="PKCE"):
            await callback.redirect(
                "https://walletbot.me/bot-relay/public-api/oauth/authorize?state=" + "s" * 32
            )
        callback.expected_state = "s" * 32
        callback.deadline = 0
        assert callback_get(callback, "/callback?state=" + "s" * 32 + "&code=code").startswith(
            b"HTTP/1.0 400"
        )
        callback._attempts = 32
        assert callback_get(callback, "/callback?state=" + "s" * 32 + "&code=code").startswith(
            b"HTTP/1.0 429"
        )
        await callback.close()

    asyncio.run(run())

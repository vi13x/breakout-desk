import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest

from walt_breakout.walt_mcp import (
    MCP_URL,
    OAuthVault,
    WaltConnectionError,
    WaltMcpService,
    restore_oauth_context,
    unpack_result,
)


def test_sdk_snake_case_result_and_json_fallback():
    assert unpack_result(SimpleNamespace(is_error=False, structured_content={"ok": True})) == {
        "ok": True
    }
    result = SimpleNamespace(content=[SimpleNamespace(type="text", text='{"positions": []}')])
    assert unpack_result(result) == {"positions": []}
    with pytest.raises(WaltConnectionError):
        unpack_result(SimpleNamespace(is_error=True, structured_content={"secret": "x"}))


def test_oauth_vault_private_roundtrip_and_public_snapshot(tmp_path):
    pytest.importorskip("mcp")
    from mcp.shared.auth import OAuthToken

    path = tmp_path / "oauth.json"
    token = OAuthToken(access_token="test-access-secret", token_type="Bearer", scope="perps.trade")
    vault = OAuthVault(path)
    asyncio.run(vault.set_tokens(token))
    restored = asyncio.run(OAuthVault(path).get_tokens())
    assert restored.access_token == "test-access-secret"
    if os.name == "nt":
        assert "test-access-secret" not in path.read_text()
    else:
        assert path.stat().st_mode & 0o077 == 0
    service = WaltMcpService(tmp_path)
    assert "test-access-secret" not in json.dumps(service.snapshot())
    assert not service.snapshot()["connected"]


def test_local_readonly_mode_rejects_writes_before_network(tmp_path):
    client = WaltMcpService(tmp_path)
    client._session = object()
    client._tools = {"perps_execute_operation": {"type": "object"}}
    with pytest.raises(WaltConnectionError, match="разрешение"):
        asyncio.run(client._call("perps_execute_operation", {"confirmationToken": "private"}))
    with pytest.raises(WaltConnectionError, match="недоступен"):
        asyncio.run(client._call("invented_endpoint", {}))


def test_corrupt_vault_fails_closed(tmp_path):
    path = tmp_path / "oauth.json"
    path.write_text("[]")
    assert OAuthVault(path)._data == {}


def test_read_path_is_bounded_and_cannot_execute_operations(tmp_path):
    client = WaltMcpService(tmp_path)
    calls = []
    client.call = lambda name, args=None, **kwargs: calls.append((name, args, kwargs)) or {}
    client.read("balance_get")
    assert calls == [("balance_get", None, {"timeout": 20})]
    with pytest.raises(WaltConnectionError):
        client.read("perps_execute_operation", {"confirmationToken": "not-used"})
    assert len(calls) == 1


def test_concurrent_sdk_requests_are_serialized_and_paced(tmp_path):
    pytest.importorskip("jsonschema")
    client = WaltMcpService(tmp_path)
    client._tools = {"balance_get": {"type": "object"}}
    active, maximum, starts = 0, 0, []

    class Session:
        async def call_tool(self, *_):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            starts.append(time.perf_counter())
            await asyncio.sleep(0.01)
            active -= 1
            return SimpleNamespace(is_error=False, structured_content={"ok": True})

    client._session = Session()

    async def run():
        return await asyncio.gather(
            client._call("balance_get", {}), client._call("balance_get", {})
        )

    assert asyncio.run(run()) == [{"ok": True}, {"ok": True}]
    assert maximum == 1 and len(starts) == 2
    assert starts[1] - starts[0] >= 0.2  # Tolerance for Windows timer resolution.


def test_restart_restores_expiry_and_refreshes_without_new_client(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    import httpx2
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

    issuer = "https://walletbot.me/bot-relay/public-api"
    vault = OAuthVault(tmp_path / "oauth.json")
    client = OAuthClientInformationFull(
        client_id="same-funded-account",
        issuer=issuer,
        redirect_uris=["http://127.0.0.1:8766/callback"],
    )
    asyncio.run(vault.set_client_info(client))
    asyncio.run(
        vault.set_tokens(
            OAuthToken(
                access_token="expired-access",
                refresh_token="valid-refresh",
                expires_in=900,
                token_type="Bearer",
                scope="perps.trade",
            )
        )
    )
    vault._data["expires_at"] = time.time() - 100
    real_client = httpx2.AsyncClient
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("protected-resource"):
            data = {"resource": MCP_URL, "authorization_servers": [issuer]}
        elif "well-known" in request.url.path:
            data = {
                "issuer": issuer,
                "authorization_endpoint": issuer + "/oauth/v1/authorize",
                "token_endpoint": issuer + "/oauth/v1/token",
                "response_types_supported": ["code"],
            }
        elif request.url.path.endswith("/token"):
            assert b"grant_type=refresh_token" in request.content
            assert b"client_id=same-funded-account" in request.content
            data = {"access_token": "new-access", "token_type": "Bearer", "expires_in": 900}
        else:
            assert request.headers["Authorization"] == "Bearer new-access"
            data = {"ok": True}
        return httpx2.Response(200, json=data)

    transport = httpx2.MockTransport(handler)
    monkeypatch.setattr(httpx2, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))

    async def run():
        auth = OAuthClientProvider(
            server_url=MCP_URL,
            client_metadata=OAuthClientMetadata(redirect_uris=["http://127.0.0.1:8766/callback"]),
            storage=vault,
        )
        await restore_oauth_context(auth, vault)
        async with real_client(transport=transport, auth=auth) as http:
            assert (await http.post(MCP_URL, json={})).status_code == 200
        assert auth.context.client_info.client_id == "same-funded-account"
        assert (await vault.get_tokens()).refresh_token == "valid-refresh"

    asyncio.run(run())
    assert sum(r.url.path.endswith("/token") for r in requests) == 1
    assert not any(r.url.path.endswith("register") for r in requests)

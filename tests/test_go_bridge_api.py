"""Private Go-to-Python RPC boundary with inert business methods and ASGI only."""

import asyncio
import json

import pytest

from walt_breakout.api_server import ApiApplication

CAP = "inert-internal-capability-0123456789abcdef"
NONCE = "inert-internal-request-0123456789"


class Backend:
    def __init__(self):
        self.calls = []

    def get_state(self, after=0):
        self.calls.append(("state", after))
        return {"ok": True, "after": after}

    def stop_autobot(self):
        self.calls.append(("stop",))
        return {"ok": True}

    def start_autobot(self, preview_id=None, *, _resume=False):
        self.calls.append(("start", preview_id, _resume))
        return {"ok": True}

    def refresh_walt_account(self):
        self.calls.append(("refresh",))
        return {"ok": True}

    def telegram_control(self, *args):
        raise AssertionError("Mini App cannot alter bot credentials")

    def migrate_legacy(self, *args):
        raise AssertionError("Mini App cannot run local migration")


@pytest.fixture
def bridge():
    backend = Backend()
    return ApiApplication(backend, "http://127.0.0.1:18179", internal_token=CAP), backend


def request(
    app, path, *, headers=(), body=b'{"args":[]}', client=("127.0.0.1", 18181), method="POST"
):
    async def run():
        sent, received = [], False

        async def receive():
            nonlocal received
            if received:
                return {"type": "http.disconnect"}
            received = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers],
            "client": client,
            "server": ("127.0.0.1", 18179),
        }
        await app(scope, receive, send)
        response = next(row for row in sent if row["type"] == "http.response.start")
        content = b"".join(row.get("body", b"") for row in sent)
        return response["status"], dict(response["headers"]), content

    return asyncio.run(run())


def headers(*, capability=CAP, nonce=None, extra=()):
    rows = [("Host", "127.0.0.1:18180"), ("Content-Type", "application/json")]
    if capability is not None:
        rows.append(("X-Breakout-Internal", capability))
    if nonce is not None:
        rows.append(("X-Breakout-Request", nonce))
    return [*rows, *extra]


def test_private_read_uses_capability_without_a_browser_origin_session_or_write_nonce(bridge):
    app, backend = bridge
    status, response, body = request(
        app, "/internal/go/rpc/get_state", headers=headers(), body=b'{"args":[7]}'
    )
    assert status == 200 and json.loads(body) == {"ok": True, "after": 7}
    assert backend.calls == [("state", 7)]
    assert response[b"cache-control"] == b"no-store" and CAP.encode() not in body
    assert not app._internal_requests


@pytest.mark.parametrize("client", [None, ("203.0.113.4", 1234), ("::1", 1234)])
def test_private_capability_cannot_be_used_from_a_non_backend_loopback_peer(bridge, client):
    app, backend = bridge
    assert request(app, "/internal/go/rpc/get_state", headers=headers(), client=client)[0] == 403
    assert not backend.calls


@pytest.mark.parametrize("origin", ["", "null", "https://evil.invalid", "http://127.0.0.1:18180"])
def test_internal_rpc_rejects_all_browser_origin_headers_even_with_a_known_capability(
    bridge, origin
):
    app, backend = bridge
    assert (
        request(app, "/internal/go/rpc/get_state", headers=headers(extra=[("Origin", origin)]))[0]
        == 403
    )
    assert not backend.calls


@pytest.mark.parametrize("capability", [None, "", "forged-internal-capability", "x" * 513])
def test_internal_rpc_requires_the_configured_unforgeable_capability(bridge, capability):
    app, backend = bridge
    assert (
        request(app, "/internal/go/rpc/get_state", headers=headers(capability=capability))[0] == 403
    )
    assert not backend.calls


def test_a_browser_session_and_the_internal_capability_are_not_interchangeable(bridge):
    app, backend = bridge
    cookie = app.sessions.redeem(app.sessions.bootstrap_token())
    assert (
        request(
            app,
            "/internal/go/rpc/get_state",
            headers=headers(capability=None, extra=[("Cookie", "breakout_session=" + cookie)]),
        )[0]
        == 403
    )
    assert request(app, "/api/v1/rpc/stop_autobot", headers=headers(nonce=NONCE))[0] == 403
    assert not backend.calls


@pytest.mark.parametrize("nonce", [None, "short", "contains spaces 0123456789", "x" * 81])
def test_writes_require_a_valid_new_internal_request_identifier(bridge, nonce):
    app, backend = bridge
    assert request(app, "/internal/go/rpc/stop_autobot", headers=headers(nonce=nonce))[0] == 403
    assert not backend.calls


def test_a_private_write_nonce_cannot_dispatch_twice_and_is_independent_of_browser_csrf(bridge):
    app, backend = bridge
    path = "/internal/go/rpc/stop_autobot"
    assert request(app, path, headers=headers(nonce=NONCE))[0] == 200
    assert request(app, path, headers=headers(nonce=NONCE))[0] == 403
    assert backend.calls == [("stop",)]


@pytest.mark.parametrize(
    "method",
    [
        "telegram_control",
        "migrate_legacy",
        "save_wallet_settings",
        "live_action",
        "_live.execute",
        "__dict__",
    ],
)
def test_mini_app_cannot_dispatch_credential_local_admin_or_reflection_methods(bridge, method):
    app, backend = bridge
    assert request(app, "/internal/go/rpc/" + method, headers=headers(nonce=NONCE))[0] == 403
    assert not backend.calls


@pytest.mark.parametrize(
    "body",
    [
        b'{"args":[],"args":[]}',
        b'{"args":[],"_resume":true}',
        b'{"args":NaN}',
        b"<!DOCTYPE html>",
        b'{"args":{}}',
    ],
)
def test_malformed_internal_commands_never_reach_business_methods(bridge, body):
    app, backend = bridge
    assert (
        request(app, "/internal/go/rpc/stop_autobot", headers=headers(nonce=NONCE), body=body)[0]
        == 400
    )
    assert not backend.calls


def test_automatic_resume_is_not_a_remote_positional_or_keyword_capability(bridge):
    app, backend = bridge
    path = "/internal/go/rpc/start_autobot"
    assert request(app, path, headers=headers(nonce=NONCE))[0] == 403
    assert (
        request(
            app, path, headers=headers(nonce=NONCE + "next"), body=b'{"args":["preview",true]}'
        )[0]
        == 400
    )
    assert not backend.calls
    assert (
        request(
            app,
            path,
            headers=headers(nonce=NONCE + "third"),
            body=b'{"args":["explicit-current-preview"]}',
        )[0]
        == 200
    )
    assert backend.calls == [("start", "explicit-current-preview", False)]


def test_account_refresh_is_a_dedicated_read_not_unrestricted_live_action(bridge):
    app, backend = bridge
    assert request(app, "/internal/go/rpc/refresh_walt_account", headers=headers())[0] == 200
    assert backend.calls == [("refresh",)] and not app._internal_requests


def test_duplicate_capability_and_nonce_headers_are_not_ambiguous_authorization(bridge):
    app, backend = bridge
    assert (
        request(
            app,
            "/internal/go/rpc/get_state",
            headers=headers(extra=[("X-Breakout-Internal", "forged")]),
        )[0]
        == 403
    )
    assert (
        request(
            app,
            "/internal/go/rpc/stop_autobot",
            headers=headers(nonce=NONCE, extra=[("X-Breakout-Request", NONCE + "other")]),
        )[0]
        == 403
    )
    assert not backend.calls

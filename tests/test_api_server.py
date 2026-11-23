"""Exercise the actual ASGI boundary without sockets or a trading transport."""

import asyncio
import json

import pytest

from walt_breakout.api_security import PairedControllers
from walt_breakout.api_server import ApiApplication


class Backend:
    def __init__(self):
        self.calls = []

    def get_state(self, after=0):
        return {"after": after}

    def stop_autobot(self):
        self.calls.append("stop")
        return {"ok": True}

    def start_autobot(self, preview_id=None, *, _resume=False):
        self.calls.append((preview_id, _resume))
        return {"ok": True}

    def _secret(self):
        raise AssertionError("Private dispatch must be impossible")


def request(app, path, *, method="GET", headers=None, body=b""):
    async def run():
        sent = []
        received = False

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
            "scheme": "https" if not app.local else "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
            "client": ("127.0.0.1", 1111),
            "server": ("127.0.0.1", 9999),
        }
        await app(scope, receive, send)
        start = next(item for item in sent if item["type"] == "http.response.start")
        return (
            start["status"],
            dict(start["headers"]),
            b"".join(item.get("body", b"") for item in sent),
        )

    return asyncio.run(run())


@pytest.fixture
def local():
    backend = Backend()
    app = ApiApplication(backend, "http://127.0.0.1:9999")
    token = app.sessions.redeem(app.sessions.bootstrap_token())
    headers = {
        "Host": "127.0.0.1:9999",
        "Origin": app.origin,
        "Cookie": "breakout_session=" + token,
        "X-Breakout-CSRF": app.sessions.check(token),
        "X-Breakout-Request": "one-use-request-01234567",
        "Content-Type": "application/json",
    }
    return app, backend, headers


def test_bootstrap_link_is_one_use_and_cookie_is_httponly(local):
    app, _, headers = local
    path = "/launch/" + app.sessions.bootstrap_token()
    status, response, _ = request(app, path, headers={"Host": headers["Host"]})
    assert status == 303
    assert b"HttpOnly" in response[b"set-cookie"]
    assert b"SameSite=strict" in response[b"set-cookie"]
    assert request(app, path, headers={"Host": headers["Host"]})[0] == 403


@pytest.mark.parametrize(
    "key,value",
    [
        ("Host", "evil.example"),
        ("Origin", "https://evil.example"),
        ("Sec-Fetch-Site", "cross-site"),
        ("Cookie", ""),
    ],
)
def test_state_rejects_untrusted_renderer(local, key, value):
    app, backend, headers = local
    headers[key] = value
    assert request(app, "/api/v1/state", headers=headers)[0] == 403
    assert not backend.calls


@pytest.mark.parametrize(
    "path", ["_secret", "_controller", "__dict__", "_walt.call", "live.execute"]
)
def test_private_and_nested_methods_cannot_be_called(local, path):
    app, backend, headers = local
    assert (
        request(app, "/api/v1/rpc/" + path, method="POST", headers=headers, body=b'{"args":[]}')[0]
        == 403
    )
    assert not backend.calls


def test_mutation_requires_csrf_nonce_and_rejects_replay(local):
    app, backend, headers = local
    missing = {k: v for k, v in headers.items() if k != "X-Breakout-CSRF"}
    assert (
        request(
            app, "/api/v1/rpc/stop_autobot", method="POST", headers=missing, body=b'{"args":[]}'
        )[0]
        == 403
    )
    assert (
        request(
            app, "/api/v1/rpc/stop_autobot", method="POST", headers=headers, body=b'{"args":[]}'
        )[0]
        == 200
    )
    assert (
        request(
            app, "/api/v1/rpc/stop_autobot", method="POST", headers=headers, body=b'{"args":[]}'
        )[0]
        == 403
    )
    assert backend.calls == ["stop"]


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
def test_malformed_rpc_cannot_reach_backend(local, body):
    app, backend, headers = local
    assert (
        request(app, "/api/v1/rpc/stop_autobot", method="POST", headers=headers, body=body)[0]
        == 400
    )
    assert not backend.calls


def test_start_needs_explicit_preview_and_cannot_pass_private_resume(local):
    app, backend, headers = local
    assert (
        request(
            app, "/api/v1/rpc/start_autobot", method="POST", headers=headers, body=b'{"args":[]}'
        )[0]
        == 403
    )
    headers["X-Breakout-Request"] += "next"
    assert (
        request(
            app,
            "/api/v1/rpc/start_autobot",
            method="POST",
            headers=headers,
            body=b'{"args":["preview",true]}',
        )[0]
        == 400
    )
    assert not backend.calls


def test_remote_mutation_requires_nonce_and_device_cannot_admin_pairing(tmp_path):
    backend, devices = Backend(), PairedControllers(tmp_path / "devices.json")
    token = devices.pair(devices.create_code()["code"], "Owner")["access_token"]
    app = ApiApplication(backend, "https://executor.example", controllers=devices, local=False)
    headers = {
        "Host": "executor.example",
        "Origin": app.origin,
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
    }
    assert (
        request(
            app, "/api/v1/rpc/stop_autobot", method="POST", headers=headers, body=b'{"args":[]}'
        )[0]
        == 403
    )
    headers["X-Breakout-Request"] = "remote-one-use-0123456"
    assert (
        request(
            app, "/api/v1/rpc/stop_autobot", method="POST", headers=headers, body=b'{"args":[]}'
        )[0]
        == 200
    )
    assert request(app, "/api/v1/controllers", headers=headers)[0] == 403
    assert backend.calls == ["stop"]


def test_security_headers_on_json_and_html(local, tmp_path):
    app, _, headers = local
    app.ui_dir = tmp_path.resolve()
    (tmp_path / "index.html").write_text("<!DOCTYPE html><title>Terminal</title>", encoding="utf-8")
    for path in ("/", "/api/v1/state"):
        status, response, _ = request(app, path, headers=headers)
        assert status == 200
        assert response[b"cache-control"] == b"no-store"
        assert b"script-src 'self'" in response[b"content-security-policy"]
        assert b"unsafe-eval" not in response[b"content-security-policy"]
    assert json.loads(request(app, "/api/v1/state", headers=headers)[2]) == {"after": 0}

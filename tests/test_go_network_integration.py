"""Real Go binary and private Python worker, using only inert local commands."""

import asyncio
import hashlib
import hmac
import http.cookiejar
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from walt_breakout import go_transport
from walt_breakout.go_server import GoApiServer

ROOT = Path(__file__).resolve().parents[1]
BINARY = (
    ROOT / "network" / "bin" / ("breakout-gateway.exe" if os.name == "nt" else "breakout-gateway")
)
pytestmark = pytest.mark.skipif(
    not BINARY.is_file(), reason="Build the Go gateway for the integration gate"
)


class Backend:
    def __init__(self):
        self.calls = []

    def get_state(self, after=0):
        return {"live": {"enabled": False}, "sequence": after}

    def stop_autobot(self):
        self.calls.append("stop")
        return {"ok": True}

    def refresh_walt_account(self):
        return {"ok": True, "inert": True}


@pytest.fixture
def server():
    backend = Backend()
    instance = GoApiServer(backend, binary=BINARY)
    instance.start()
    yield instance, backend
    instance.close()
    assert go_transport.current() is None
    assert instance.runtime.process.poll() is not None


def client():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
    )


def call(opener, url, payload=None, headers=None):
    request = urllib.request.Request(
        url,
        None if payload is None else json.dumps(payload).encode(),
        {"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with opener.open(request, timeout=5) as response:
            body = response.read()
            return response.status, json.loads(body) if "application/json" in response.headers.get(
                "Content-Type", ""
            ) else body
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_real_go_desktop_proxy_preserves_csrf_nonce_and_stops_only_inert_backend(server):
    instance, backend = server
    browser = client()
    status, page = call(browser, instance.launch_url())
    assert status == 200 and b"<!doctype html>" in page.lower()
    status, session = call(browser, instance.origin + "/api/v1/session")
    assert status == 200
    headers = {
        "Origin": instance.origin,
        "X-Breakout-CSRF": session["csrf"],
        "X-Breakout-Request": secrets.token_hex(16),
    }
    endpoint = instance.origin + "/api/v1/rpc/stop_autobot"
    assert call(browser, endpoint, {"args": []}, headers)[0] == 200
    assert call(browser, endpoint, {"args": []}, headers)[0] == 403
    assert backend.calls == ["stop"]
    assert call(browser, instance.origin + "/internal/go/rpc/stop_autobot", {"args": []}, headers)[
        0
    ] in (403, 404)


def signed_init(token, owner):
    values = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": owner}, separators=(",", ":")),
        "query_id": "inert-local-regression",
    }
    data = "\n".join(key + "=" + values[key] for key in sorted(values))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(secret, data.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(values)


def test_real_go_telegram_owner_rpc_stream_and_revocation_never_use_external_services(server):
    instance, backend = server
    token, owner = "123456789:INERT_TEST_TOKEN_ONLY_0123456789", 987654321
    assert (
        go_transport.configure_telegram(token, owner) is None
    )  # Local URL is never a Telegram menu URL.
    browser = client()
    headers = {"Origin": instance.origin}
    path = instance.origin + "/mini/v1/session"
    assert call(browser, path, {"init_data": signed_init(token, owner + 1)}, headers)[0] in (
        401,
        403,
    )
    status, session = call(browser, path, {"init_data": signed_init(token, owner)}, headers)
    assert status == 200, session
    bearer = session["result"]["token"]
    headers.update(
        Authorization="Bearer " + bearer, **{"X-Breakout-Request": secrets.token_hex(16)}
    )
    assert call(browser, instance.origin + "/mini/v1/rpc/get_state", {"args": []}, headers) == (
        200,
        backend.get_state(),
    )
    assert (
        call(browser, instance.origin + "/mini/v1/rpc/save_settings", {"args": []}, headers)[0]
        == 403
    )
    assert (
        call(browser, instance.origin + "/mini/v1/rpc/refresh_walt_account", {"args": []}, headers)[
            0
        ]
        == 200
    )

    async def read_stream():
        from websockets.asyncio.client import connect

        async with connect(
            instance.origin.replace("http:", "ws:") + "/mini/v1/events",
            origin=instance.origin,
            proxy=None,
        ) as ws:
            await ws.send(json.dumps({"token": bearer}))
            event = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert event == {"type": "state", "data": backend.get_state()}

    asyncio.run(read_stream())
    headers["X-Breakout-Request"] = secrets.token_hex(16)
    endpoint = instance.origin + "/mini/v1/rpc/stop_autobot"
    assert call(browser, endpoint, {"args": []}, headers)[0] == 200
    assert call(browser, endpoint, {"args": []}, headers)[0] == 409
    assert backend.calls == ["stop"]
    go_transport.configure_telegram("", 0, enabled=False)
    assert call(browser, instance.origin + "/mini/v1/rpc/get_state", {"args": []}, headers)[0] in (
        401,
        403,
    )


def test_actual_go_and_python_servers_start_without_console_streams(monkeypatch):
    instance = GoApiServer(Backend(), binary=BINARY)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    try:
        instance.start()
        status, _ = call(client(), instance.launch_url())
        assert status == 200
    finally:
        instance.close()


def test_default_native_application_uses_real_go_without_starting_a_real_account(tmp_path):
    from test_native_app import View

    from walt_breakout.app_paths import AppPaths
    from walt_breakout.native_app import NativeApplication, parse_arguments

    class LifeBackend(Backend):
        def _start_market(self):
            self.calls.append("inert-start")

        def _shutdown(self):
            self.calls.append("inert-shutdown")

    backend, order = LifeBackend(), []
    directory = tmp_path / "isolated-state"
    options = parse_arguments(["--data-dir", str(directory), "--gateway-bin", str(BINARY)])
    app = NativeApplication(
        options,
        paths=AppPaths.create(data_dir=directory),
        view=View(order),
        backend_factory=lambda _: backend,
        discovery_roots=[],
    )
    assert app.run() == 0
    assert isinstance(app.server, GoApiServer)
    assert backend.calls == ["inert-start", "inert-shutdown"]
    assert app.server.runtime.process.poll() == 0
    assert go_transport.current() is None

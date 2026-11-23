"""Python-to-Go capability transport with inert children and no external sockets."""

import asyncio
import io
import json
import subprocess
import urllib.error
from types import SimpleNamespace

import pytest

import walt_breakout.go_transport as module


@pytest.fixture
def active(monkeypatch):
    monkeypatch.setattr(module, "_runtime", None)
    calls = []
    runtime = SimpleNamespace(
        egress_url="http://127.0.0.1:18181",
        egress_token="inert-egress-capability-0123456789",
        require_running=lambda: calls.append("require"),
        snapshot=lambda: {"engine": "go", "running": True},
    )
    module.activate(runtime)
    yield runtime, calls
    module.deactivate(runtime)


def test_only_the_active_runtime_can_be_replaced_or_deactivated(active):
    runtime, _ = active
    module.activate(runtime)
    with pytest.raises(RuntimeError):
        module.activate(object())
    module.deactivate(object())
    assert module.current() is runtime
    module.deactivate(runtime)
    assert module.current() is None and module.snapshot() == {"engine": "python", "running": False}


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8765",
        "http://localhost:8765",
        "http://remote.example:8765",
        "http://127.0.0.1",
        "http://u:p@127.0.0.1:8765",
        "http://127.0.0.1:8765/path",
        "http://127.0.0.1:8765/?token=x",
        "http://127.0.0.1:8765/#token",
        "http://127.0.0.1:99999",
    ],
)
def test_egress_descriptor_can_only_address_a_bare_local_http_listener(url):
    with pytest.raises(RuntimeError):
        module.loopback_url(url)
    assert module.loopback_url("http://127.0.0.1:8765/") == "http://127.0.0.1:8765"


def test_post_json_forwards_once_with_capability_and_never_retries_a_broken_active_runtime(
    active, monkeypatch
):
    runtime, health = active
    calls = []
    registrations = []
    runtime.control = lambda action, payload: registrations.append((action, payload))

    def local(url, payload, headers, timeout):
        calls.append((url, payload, headers, timeout))
        raise OSError("inert loopback failure")

    monkeypatch.setattr(module, "_local_json", local)
    upstream = "https://api.telegram.org/botFAKE-TOKEN/getUpdates"
    with pytest.raises(OSError):
        module.post_json(upstream, {"offset": 1}, timeout=17)
    assert health == ["require"] and calls == [
        (
            runtime.egress_url + "/v1/http",
            {"offset": 1},
            {"X-Breakout-Egress": runtime.egress_token, "X-Breakout-Upstream": upstream},
            17,
        )
    ]
    assert module.current() is runtime
    assert registrations == [("telegram-egress", {"token": "FAKE-TOKEN"})]


def test_local_json_disables_environment_proxy_and_redirects_and_closes_response(monkeypatch):
    captured = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def read(self, limit):
            captured["read_limit"] = limit
            return b'{"ok":true}'

        def __exit__(self, *args):
            captured["closed"] = True

    def build(*handlers):
        captured["handlers"] = handlers

        def opened(request, timeout):
            captured["request"], captured["timeout"] = request, timeout
            return Response()

        return SimpleNamespace(open=opened)

    monkeypatch.setattr(module.urllib.request, "build_opener", build)
    assert module._local_json("http://127.0.0.1:18181/v1/http", {"x": 1}, {"X-Test": "cap"}, 3)[
        "ok"
    ]
    proxy, redirect = captured["handlers"]
    assert proxy.proxies == {} and isinstance(redirect, module._NoRedirect)
    assert redirect.redirect_request(None, None, 307, None, None, "https://secret.example") is None
    request = captured["request"]
    assert request.full_url == "http://127.0.0.1:18181/v1/http" and request.method == "POST"
    assert json.loads(request.data) == {"x": 1}
    assert captured["read_limit"] == module.MAX_RESPONSE + 1 and captured["closed"]


@pytest.mark.parametrize("failure", ["redirect", "oversized", "invalid_json", "bad_status"])
def test_loopback_failures_do_not_expose_credential_bearing_upstream_urls(monkeypatch, failure):
    monkeypatch.setattr(module, "MAX_RESPONSE", 32)
    private = "https://api.telegram.org/botPRIVATE-TOKEN/getMe"

    class Response:
        status = 500 if failure == "bad_status" else 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            return b"x" * 33 if failure == "oversized" else b"not-json"

    def opened(*args, **kwargs):
        if failure == "redirect":
            raise urllib.error.HTTPError(private, 307, private, {}, None)
        return Response()

    monkeypatch.setattr(
        module.urllib.request, "build_opener", lambda *args: SimpleNamespace(open=opened)
    )
    with pytest.raises(OSError) as caught:
        module._local_json("http://127.0.0.1:18181/v1/http", {}, {}, 3)
    assert private not in str(caught.value) and "PRIVATE-TOKEN" not in str(caught.value)


def test_hyperliquid_websocket_uses_only_local_go_proxy_and_cannot_fall_back(active, monkeypatch):
    import websockets.asyncio.client

    runtime, health = active
    calls = []
    monkeypatch.setattr(
        websockets.asyncio.client, "connect", lambda uri, **kw: calls.append((uri, kw)) or "inert"
    )
    assert (
        module.connect(
            "wss://api.hyperliquid.xyz/ws",
            proxy="http://untrusted",
            additional_headers={"X-Test": "value"},
        )
        == "inert"
    )
    assert calls == [
        (
            "ws://127.0.0.1:18181/v1/ws/hyperliquid",
            {
                "proxy": None,
                "additional_headers": {
                    "X-Test": "value",
                    "X-Breakout-Egress": runtime.egress_token,
                },
            },
        )
    ]
    with pytest.raises(ValueError):
        module.connect("wss://untrusted.example/ws")
    assert len(calls) == 1 and health == ["require", "require"]


def test_lazy_httpx_bridge_preserves_original_sdk_url_headers_and_streaming(active, monkeypatch):
    import httpx2

    runtime, _ = active
    captured, read_chunks = {}, []

    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            for part in (b"event: update\n", b"data: inert\n\n"):
                read_chunks.append(part)
                yield part

        async def aclose(self):
            captured["response_closed"] = True

    class Inner(httpx2.AsyncBaseTransport):
        def __init__(self, **kwargs):
            captured["options"] = kwargs

        async def handle_async_request(self, request):
            captured["forwarded"] = request
            captured["body"] = await request.aread()
            return httpx2.Response(
                200, headers={"Content-Type": "text/event-stream"}, stream=Stream()
            )

        async def aclose(self):
            captured["inner_closed"] = True

    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", Inner)

    async def scenario():
        original = httpx2.Request(
            "POST",
            "https://walletbot.me/bot-relay/public-api/mcp?protocol=one",
            content=b'{"jsonrpc":"2.0"}',
            headers={
                "Authorization": "Bearer INERT-TOKEN",
                "X-Breakout-Egress": "forged",
                "X-Breakout-Upstream": "https://evil.invalid",
            },
        )
        original_headers = list(original.headers.raw)
        async with httpx2.AsyncClient(**module.httpx_transport_options()) as client:
            response = await client.send(original, stream=True)
            assert read_chunks == []
            assert response.request.url == original.url
            assert list(original.headers.raw) == original_headers
            assert original.url.host == "walletbot.me"
            forwarded = captured["forwarded"]
            assert forwarded.url.host == "127.0.0.1" and forwarded.url.path == "/v1/http"
            assert forwarded.headers["host"] == "127.0.0.1:18181"
            assert forwarded.headers["x-breakout-upstream"] == str(original.url)
            assert forwarded.headers["x-breakout-egress"] == runtime.egress_token
            assert forwarded.headers["authorization"] == "Bearer INERT-TOKEN"
            assert forwarded.stream is original.stream
            assert (
                b"".join([part async for part in response.aiter_bytes()])
                == b"event: update\ndata: inert\n\n"
            )
            await response.aclose()
        assert captured["options"] == {"trust_env": False, "retries": 0}
        assert captured["inner_closed"] and captured["response_closed"]

    asyncio.run(scenario())


def test_runtime_receives_secrets_only_over_stdin_and_closes_its_child(tmp_path, monkeypatch):
    executable = tmp_path / "inert-gateway.exe"
    executable.write_bytes(b"not executable; Popen is replaced")
    calls = []

    class Input(io.BytesIO):
        def close(self):
            self.saved = self.getvalue()
            super().close()

    class Child:
        def __init__(self):
            self.stdin = Input()
            self.stdout = io.BytesIO(
                b'{"frontend_url":"http://127.0.0.1:18180","egress_url":"http://127.0.0.1:18181"}\n'
            )
            self.returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            calls.append(("wait", timeout))
            self.returncode = 0

    child = Child()
    monkeypatch.setattr(
        module.subprocess, "Popen", lambda args, **kw: calls.append((args, kw)) or child
    )
    runtime = module.GoRuntime(
        "http://127.0.0.1:18179", backend_token="inert-backend-secret", binary=executable
    )
    assert runtime.start() is runtime
    argv, options = calls[0]
    assert argv == [str(executable)] and options["stdin"] is subprocess.PIPE
    assert options["stdout"] is subprocess.PIPE and options["stderr"] is subprocess.DEVNULL
    config = json.loads(child.stdin.getvalue())
    assert (
        config["backend_token"] == "inert-backend-secret"
        and config["egress_token"] == runtime.egress_token
    )
    serialized = json.dumps(argv) + json.dumps(runtime.snapshot())
    assert "inert-backend-secret" not in serialized
    assert runtime.egress_token not in serialized
    runtime.close()
    assert child.stdin.closed and child.stdout.closed and not runtime.snapshot()["running"]


def test_dead_active_runtime_does_not_reactivate_legacy_transport(active, monkeypatch):
    runtime, _ = active

    def broken():
        raise OSError("Go stopped")

    runtime.require_running = broken
    monkeypatch.setattr(
        module,
        "_local_json",
        lambda *args, **kw: pytest.fail("a dead runtime must not send another request"),
    )
    with pytest.raises(OSError):
        module.post_json("https://api.telegram.org/botINERT/sendMessage", {})
    assert module.current() is runtime


def test_existing_http_entrypoint_cannot_fall_back_after_an_active_go_failure(active, monkeypatch):
    import walt_breakout.http as legacy

    runtime, _ = active

    def stopped():
        raise OSError("Go stopped")

    runtime.require_running = stopped
    monkeypatch.setattr(
        legacy.urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("an external Python fallback must not run"),
    )
    with pytest.raises(OSError):
        legacy.post_json("https://api.telegram.org/botINERT/sendMessage", {})
    assert module.current() is runtime


def test_no_active_go_runtime_keeps_the_legacy_websocket_and_sdk_factory_compatible(monkeypatch):
    import websockets.asyncio.client

    monkeypatch.setattr(module, "_runtime", None)
    calls = []
    monkeypatch.setattr(
        websockets.asyncio.client,
        "connect",
        lambda uri, **kwargs: calls.append((uri, kwargs)) or "inert-legacy-connection",
    )
    assert (
        module.connect("wss://api.hyperliquid.xyz/ws", ping_interval=20)
        == "inert-legacy-connection"
    )
    assert calls == [("wss://api.hyperliquid.xyz/ws", {"ping_interval": 20})]
    assert module.httpx_transport_options() == {}
    assert module.configure_telegram("INERT-TOKEN", 123) is None


def test_failed_telegram_revocation_closes_gateway_but_keeps_failed_transport_active(active):
    runtime, _ = active
    calls = []

    def unavailable(action, payload):
        calls.append((action, payload))
        raise OSError("private-local-control-token-detail")

    runtime.control = unavailable
    runtime.close = lambda: calls.append("closed")
    with pytest.raises(OSError) as caught:
        module.configure_telegram("", 0, enabled=False)
    assert calls == [("telegram", {"token": "", "owner_id": 0, "enabled": False}), "closed"]
    assert module.current() is runtime
    assert "private-local-control-token-detail" not in str(caught.value)


def test_telegram_configuration_uses_private_control_and_only_returns_a_public_https_url(active):
    runtime, _ = active
    calls = []
    runtime.control = lambda action, payload: calls.append((action, payload)) or {
        "ok": True,
        "result": {"miniapp_url": "https://mini.example/miniapp/"},
    }
    assert (
        module.configure_telegram("INERT-TOKEN", "123", enabled=True)
        == "https://mini.example/miniapp/"
    )
    assert calls == [("telegram", {"token": "INERT-TOKEN", "owner_id": 123, "enabled": True})]
    runtime.control = lambda *args: {
        "ok": True,
        "result": {"miniapp_url": "http://127.0.0.1:18180/miniapp/"},
    }
    assert module.configure_telegram("INERT-TOKEN", 123) is None

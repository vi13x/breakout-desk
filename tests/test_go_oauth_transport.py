"""Use real local HTTP I/O for the OAuth bridge; no provider or owner state."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx2
import pytest

from walt_breakout import go_transport
from walt_breakout.walt_mcp import MCP_URL, RESOURCE_METADATA_URL, _check_oauth_request


@pytest.fixture
def local_egress(monkeypatch):
    received = []
    release_stream = threading.Event()

    class Local(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_POST(self):
            self.handle_request()

        def do_GET(self):
            self.handle_request()

        def handle_request(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            received.append((self.command, self.path, dict(self.headers), body))
            if self.headers.get("Accept") == "text/event-stream":
                chunks = [b"event: message\ndata: first\n\n", b"data: second\n\n"]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(sum(map(len, chunks))))
                self.end_headers()
                self.wfile.write(chunks[0])
                self.wfile.flush()
                if release_stream.wait(5):
                    self.wfile.write(chunks[1])
                    self.wfile.flush()
                return
            payload = json.dumps({"resource": MCP_URL, "fake_local_metadata": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Local)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(go_transport, "_runtime", None)
    runtime = SimpleNamespace(
        egress_url=f"http://127.0.0.1:{server.server_port}",
        egress_token="inert-local-egress-capability-0123456789",
        require_running=lambda: None,
    )
    go_transport.activate(runtime)
    try:
        yield SimpleNamespace(runtime=runtime, received=received, release=release_stream)
    finally:
        go_transport.deactivate(runtime)
        release_stream.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_real_http_transport_can_send_oauth_bootstrap_and_mcp_body_with_local_host(
    local_egress,
    method,
):
    observed_urls = []
    upstream = RESOURCE_METADATA_URL if method == "GET" else MCP_URL
    body = b'{"jsonrpc":"2.0","method":"initialize","id":1}' if method == "POST" else None

    async def check(request):
        observed_urls.append(str(request.url))
        await _check_oauth_request(request)

    async def scenario():
        async with httpx2.AsyncClient(
            **go_transport.httpx_transport_options(),
            event_hooks={"request": [check]},
            timeout=3,
        ) as client:
            response = await client.request(
                method,
                upstream,
                content=body,
                headers={"Authorization": "Bearer INERT-SDK-TOKEN"},
            )
            assert response.status_code == 200 and response.json()["fake_local_metadata"]
            assert str(response.request.url) == upstream

    asyncio.run(scenario())
    assert observed_urls == [upstream] and len(local_egress.received) == 1
    actual_method, path, headers, actual_body = local_egress.received[0]
    assert actual_method == method and path == "/v1/http"
    assert headers["Host"] == local_egress.runtime.egress_url.removeprefix("http://")
    assert headers["X-Breakout-Upstream"] == upstream
    assert headers["X-Breakout-Egress"] == local_egress.runtime.egress_token
    assert headers["Authorization"] == "Bearer INERT-SDK-TOKEN"
    assert actual_body == (body or b"")


def test_real_http_stream_keeps_mcp_sse_incremental_through_the_bridge(local_egress):
    async def scenario():
        async with httpx2.AsyncClient(
            **go_transport.httpx_transport_options(), timeout=3
        ) as client:
            async with client.stream(
                "GET", MCP_URL, headers={"Accept": "text/event-stream"}
            ) as response:
                assert response.status_code == 200
                chunks = response.aiter_bytes()
                first = await anext(chunks)
                assert first == b"event: message\ndata: first\n\n"
                assert not local_egress.release.is_set()
                local_egress.release.set()
                remaining = b"".join([chunk async for chunk in chunks])
                assert remaining == b"data: second\n\n"

    asyncio.run(scenario())
    assert len(local_egress.received) == 1

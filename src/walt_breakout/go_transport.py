"""Private Python-to-Go transport. External sockets and pools belong to Go.

Credentials cross a private stdin pipe once; loopback egress requires a random
capability. In an active Go runtime, transport failure never falls back to a
second external request through Python.
"""

from __future__ import annotations

import json
import os
import queue
import secrets
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

_lock = threading.RLock()
_runtime = None
MAX_RESPONSE = 8_000_000


def activate(runtime):
    global _runtime
    with _lock:
        if _runtime is not None and _runtime is not runtime:
            raise RuntimeError("Сетевой модуль уже запущен")
        _runtime = runtime


def deactivate(runtime):
    global _runtime
    with _lock:
        if _runtime is runtime:
            _runtime = None


def current():
    with _lock:
        return _runtime


def snapshot():
    runtime = current()
    return runtime.snapshot() if runtime is not None else {"engine": "python", "running": False}


def loopback_url(value):
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or not parsed.port
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError
        return value.rstrip("/")
    except (ValueError, TypeError):
        raise RuntimeError("Адрес сетевого модуля не прошёл проверку") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _local_json(url, payload, headers, timeout):
    request = urllib.request.Request(
        url,
        json.dumps(payload, allow_nan=False).encode(),
        {**headers, "Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            content = response.read(MAX_RESPONSE + 1)
            if response.status != 200 or len(content) > MAX_RESPONSE:
                raise OSError("Сетевой модуль вернул некорректный ответ")
            return json.loads(content)
    except (urllib.error.URLError, OSError, ValueError):
        # urllib errors can contain a credential-bearing upstream URL.
        raise OSError("Запрос через сетевой модуль Go не завершён") from None


def post_json(url, payload, *, timeout=10):
    runtime = current()
    if runtime is None:
        raise RuntimeError("Сетевой модуль Go не активен")
    runtime.require_running()
    parsed = urlsplit(url)
    if parsed.scheme == "https" and parsed.hostname == "api.telegram.org":
        segment = parsed.path.split("/")[1] if parsed.path.startswith("/") else ""
        if segment.startswith("bot"):
            # Notifications and checking a newly entered bot token must work
            # while remote control is disabled. This grants egress, not login.
            runtime.control("telegram-egress", {"token": segment[3:]})
    return _local_json(
        runtime.egress_url + "/v1/http",
        payload,
        {"X-Breakout-Egress": runtime.egress_token, "X-Breakout-Upstream": url},
        timeout,
    )


def configure_telegram(token, owner, *, enabled=True):
    runtime = current()
    if runtime is None:
        return None
    try:
        result = runtime.control(
            "telegram",
            {
                "token": token if enabled else "",
                "owner_id": int(owner) if enabled else 0,
                "enabled": bool(enabled),
            },
        )
    except (OSError, RuntimeError, ValueError):
        # An unreachable revocation must not leave the remote trading surface
        # alive. Keep the failed runtime active so Python cannot fall back.
        runtime.close()
        raise OSError("Управление Telegram отключено вместе с сетевым модулем") from None
    value = result.get("result", {}).get("miniapp_url") if isinstance(result, dict) else None
    return value if isinstance(value, str) and value.startswith("https://") else None


def connect(uri, **kwargs):
    from websockets.asyncio.client import connect as websocket_connect

    runtime = current()
    if runtime is None:
        return websocket_connect(uri, **kwargs)
    runtime.require_running()
    if uri != "wss://api.hyperliquid.xyz/ws":
        raise ValueError("Этот WebSocket-источник не поддерживается сетевым модулем")
    headers = dict(kwargs.pop("additional_headers", None) or {})
    headers["X-Breakout-Egress"] = runtime.egress_token
    kwargs["additional_headers"] = headers
    kwargs["proxy"] = None
    return websocket_connect(
        runtime.egress_url.replace("http://", "ws://", 1) + "/v1/ws/hyperliquid", **kwargs
    )


def httpx_transport_options():
    runtime = current()
    if runtime is None:
        return {}
    import httpx2

    class GoHTTPTransport(httpx2.AsyncBaseTransport):
        def __init__(self):
            self.inner = httpx2.AsyncHTTPTransport(trust_env=False, retries=0)

        async def handle_async_request(self, request):
            runtime.require_running()
            local_url = loopback_url(runtime.egress_url) + "/v1/http"
            headers = [
                (key, value)
                for key, value in request.headers.raw
                if key.lower() not in {b"host", b"x-breakout-egress", b"x-breakout-upstream"}
            ]
            headers.extend(
                [
                    # Request(stream=...) deliberately skips httpx auto headers.
                    # The local HTTP/1.1 hop needs its own authority, while SDK
                    # request hooks and OAuth continue to see the upstream URL.
                    (b"Host", httpx2.URL(local_url).netloc),
                    (b"X-Breakout-Egress", runtime.egress_token.encode()),
                    (b"X-Breakout-Upstream", str(request.url).encode("ascii")),
                ]
            )
            forwarded = httpx2.Request(
                request.method,
                local_url,
                headers=headers,
                stream=request.stream,
                extensions=request.extensions,
            )
            response = await self.inner.handle_async_request(forwarded)
            return httpx2.Response(
                response.status_code,
                headers=response.headers,
                stream=response.stream,
                extensions=response.extensions,
            )

        async def aclose(self):
            await self.inner.aclose()

    return {"transport": GoHTTPTransport()}


def binary_path(explicit=None):
    requested = explicit or os.environ.get("BREAKOUT_GATEWAY_BIN")
    if requested:
        candidate = Path(requested).expanduser().resolve()
        if not candidate.is_file():
            raise RuntimeError("Не найден указанный сетевой модуль Go")
        return candidate
    filename = "breakout-gateway.exe" if os.name == "nt" else "breakout-gateway"
    candidates = []
    if getattr(sys, "frozen", False):
        candidates.append(
            Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "bin" / filename
        )
    candidates.append(Path(__file__).resolve().parents[2] / "network" / "bin" / filename)
    installed = shutil.which(filename)
    if installed:
        candidates.append(Path(installed))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise RuntimeError("Не найден сетевой модуль Go. Установите полную сборку приложения")


class GoRuntime:
    def __init__(
        self, backend_url, *, backend_token, host="127.0.0.1", port=0, public_origin="", binary=None
    ):
        self.backend_url = loopback_url(backend_url)
        self.backend_token = backend_token
        self.egress_token = secrets.token_urlsafe(32)
        self.binary = binary
        self.host, self.port, self.public_origin = host, port, public_origin
        self.frontend_url = self.egress_url = self.miniapp_url = ""
        self.process = None
        self._closed = False

    def start(self):
        executable = binary_path(self.binary)
        config = {
            "backend_url": self.backend_url,
            "backend_token": self.backend_token,
            "egress_token": self.egress_token,
            "listen": f"{self.host}:{self.port}",
            "public_origin": self.public_origin,
            "telegram_token": "",
            "owner_id": 0,
        }
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.process = subprocess.Popen(
            [str(executable)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        ready = queue.Queue(maxsize=1)

        def read_ready():
            try:
                ready.put(self.process.stdout.readline(8193))
            except OSError:
                ready.put(b"")

        try:
            self.process.stdin.write(json.dumps(config).encode() + b"\n")
            self.process.stdin.flush()
            threading.Thread(target=read_ready, daemon=True, name="go-gateway-ready").start()
            raw = ready.get(timeout=12)
            if len(raw) > 8192:
                raise ValueError
            result = json.loads(raw)
            self.frontend_url = loopback_url(result["frontend_url"])
            self.egress_url = loopback_url(result["egress_url"])
            self.miniapp_url = str(result.get("miniapp_url") or self.frontend_url + "/miniapp/")
            self.require_running()
            return self
        except (OSError, ValueError, TypeError, KeyError, queue.Empty):
            self.close()
            raise RuntimeError("Сетевой модуль Go не смог запуститься") from None

    def require_running(self):
        if self._closed or self.process is None or self.process.poll() is not None:
            raise OSError("Сетевой модуль Go недоступен; повтор операции не выполняется")

    def control(self, action, payload):
        if action not in {"telegram", "telegram-egress"}:
            raise ValueError("Неизвестная команда сетевого модуля")
        self.require_running()
        return _local_json(
            self.egress_url + "/control/" + action,
            payload,
            {"X-Breakout-Egress": self.egress_token},
            8,
        )

    def snapshot(self):
        return {
            "engine": "go",
            "running": bool(self.process and self.process.poll() is None),
            "miniapp_url": self.miniapp_url,
            "public_configured": self.public_origin.startswith("https://"),
        }

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.process is None:
            return
        if self.process.stdin:
            try:
                self.process.stdin.close()
            except OSError:
                pass
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        if self.process.stdout:
            self.process.stdout.close()

"""Explicit HTTP/WS application boundary; no Python object is exposed to the renderer."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import inspect
import json
import mimetypes
import re
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from .api_security import AccessDenied, PairedControllers, SessionGate, safe_origin
from .models import jsonable

MAX_BODY = 4_000_000
COOKIE = "breakout_session"
METHODS = frozenset(
    """
bootstrap get_state get_strategies trading_settings save_trading_settings save_policy
decision_list decision_detail decision_chart league_start league_stop league_state league_detail
strategy_parameters save_strategy_parameters reset_strategy_parameters
research_analytics research_export research_open_export research_note research_notes
research_lab_start research_lab_status research_lab_cancel research_lab_export
research_risk research_stress research_portfolio research_quality research_correlations
workspace_action alert_action manual_idea_preview manual_idea_confirm manual_idea_cancel
exchange_preview exchange_confirm exchange_cancel exchange_orders exchange_connect exchange_funding
exchange_enable start_analysis telegram_control autobot_preview start_autobot stop_autobot
pause_entries connect_walt disconnect_walt live_action profile_config get_history start_bot
stop_bot run_demo save_settings telegram_check telegram_find_chat telegram_send_test
tray_autostart_status set_tray_autostart
tradingview wallet_settings save_wallet_settings validate_wallet_settings open_reference
risk_profiles select_risk_profile save_risk_profile reset_risk_profile recover_risk_defaults
executor_settings save_executor_settings prepare_executor_transfer complete_executor_transfer
recover_walt_operations onboarding_state migration_status migrate_legacy
create_controller_pairing paired_controllers revoke_controller refresh_walt_account
""".split()
)
READ_ONLY = frozenset(
    """
bootstrap get_state get_strategies trading_settings decision_list decision_detail decision_chart
league_state league_detail strategy_parameters research_analytics research_notes research_lab_status
research_risk research_stress research_portfolio research_quality research_correlations
exchange_orders profile_config get_history wallet_settings validate_wallet_settings
risk_profiles executor_settings onboarding_state migration_status autobot_preview
refresh_walt_account tray_autostart_status
""".split()
)
LOCAL_ONLY = frozenset(
    {
        "migrate_legacy",
        "migration_status",
        "create_controller_pairing",
        "paired_controllers",
        "revoke_controller",
        "controller_connect",
        "controller_disconnect",
    }
)

# The Go gateway exposes only this owner Mini App surface. Private Python
# objects, credentials, local migration and desktop administration stay private.
MINI_METHODS = frozenset(
    """
bootstrap get_state get_strategies get_history trading_settings risk_profiles
executor_settings onboarding_state exchange_orders autobot_preview start_autobot
stop_autobot pause_entries start_analysis exchange_preview exchange_confirm
exchange_cancel exchange_enable select_risk_profile save_risk_profile reset_risk_profile
save_policy strategy_parameters save_strategy_parameters reset_strategy_parameters
refresh_walt_account
""".split()
)


def _json_tree(value, depth=0):
    if depth > 20:
        raise ValueError("Слишком глубокая структура запроса")
    if value is None or isinstance(value, str | bool | int):
        return
    if isinstance(value, float):
        import math

        if not math.isfinite(value):
            raise ValueError("Число должно быть конечным")
        return
    if isinstance(value, list) and len(value) <= 20000:
        for item in value:
            _json_tree(item, depth + 1)
        return
    if isinstance(value, dict) and len(value) <= 1000:
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 128 or key.startswith("__"):
                raise ValueError("Некорректное поле запроса")
            _json_tree(item, depth + 1)
        return
    raise ValueError("Некорректная структура запроса")


class CommandRegistry:
    def __init__(self, backend):
        self.backend = backend
        self.commands = {
            name: method for name in METHODS if callable(method := getattr(backend, name, None))
        }

    def invoke(self, method, arguments, *, local=True):
        if not isinstance(method, str) or method not in self.commands:
            raise AccessDenied("Метод приложения недоступен")
        if not local and method in LOCAL_ONLY:
            raise AccessDenied("Действие доступно только на исполнителе")
        if not isinstance(arguments, list) or len(arguments) > 8:
            raise ValueError("Проверьте аргументы запроса")
        _json_tree(arguments)
        function = self.commands[method]
        try:
            inspect.signature(function).bind(*arguments)
        except TypeError:
            raise ValueError("Аргументы не соответствуют действию") from None
        # These capabilities bind an explicit UI decision to the current policy.
        if method == "start_autobot" and (
            not arguments or not isinstance(arguments[0], str) or not arguments[0]
        ):
            raise AccessDenied("Сначала проверьте условия запуска")
        return jsonable(function(*arguments))


class ApiApplication:
    def __init__(
        self, backend, origin, *, ui_dir=None, controllers=None, local=True, internal_token=None
    ):
        self.origin = safe_origin(origin, allow_http_loopback=local)
        self.authority = urlsplit(self.origin).netloc
        self.local = local
        self.registry = CommandRegistry(backend)
        self.sessions = SessionGate()
        self.controllers = controllers
        self._internal_token = internal_token
        self._internal_requests = {}
        self._internal_lock = threading.Lock()
        self.ui_dir = Path(ui_dir or Path(__file__).parent / "ui").resolve()
        self._connections = 0
        self._connections_lock = threading.Lock()
        from starlette.applications import Starlette
        from starlette.routing import Route, WebSocketRoute

        self.app = Starlette(
            routes=[
                Route("/launch/{token}", self.launch),
                Route("/api/v1/session", self.session),
                Route("/api/v1/state", self.state),
                Route("/api/v1/rpc/{method}", self.rpc, methods=["POST"]),
                Route("/api/v1/pair", self.pair, methods=["POST"]),
                Route("/api/v1/controllers", self.devices, methods=["GET", "POST", "DELETE"]),
                Route("/internal/go/rpc/{method}", self.internal_rpc, methods=["POST"]),
                WebSocketRoute("/api/v1/events", self.events),
                Route("/", self.asset),
                Route("/{name}", self.asset),
            ]
        )

    def _host(self, connection):
        hosts = connection.headers.getlist("host")
        if len(hosts) != 1 or hosts[0].lower() != self.authority:
            raise AccessDenied("Недопустимый адрес приложения")

    async def internal_rpc(self, request):
        try:
            method = request.path_params["method"]
            token = request.headers.get("x-breakout-internal", "")
            if (
                not self._internal_token
                or len(request.headers.getlist("x-breakout-internal")) != 1
                or len(token) > 512
                or request.client is None
                or request.client.host != "127.0.0.1"
                or request.headers.get("origin") is not None
                or not hmac.compare_digest(token, self._internal_token)
                or method not in MINI_METHODS
            ):
                raise AccessDenied("Команда доступна только доверенному сетевому модулю")
            if method not in READ_ONLY:
                nonce = request.headers.get("x-breakout-request", "")
                if len(request.headers.getlist("x-breakout-request")) != 1 or not re.fullmatch(
                    r"[A-Za-z0-9_-]{16,80}", nonce
                ):
                    raise AccessDenied("Нужен одноразовый идентификатор команды")
                with self._internal_lock:
                    now = time.monotonic()
                    self._internal_requests = {
                        key: end for key, end in self._internal_requests.items() if end > now
                    }
                    if nonce in self._internal_requests or len(self._internal_requests) >= 8192:
                        raise AccessDenied("Повтор команды отклонён")
                    self._internal_requests[nonce] = now + 6 * 3600
            body = await self._body(request)
            if not isinstance(body, dict) or set(body) != {"args"}:
                raise ValueError("Некорректный формат команды")
            result = await asyncio.to_thread(
                self.registry.invoke, method, body["args"], local=False
            )
            return self.response(result)
        except (ValueError, OSError, RuntimeError, TypeError, KeyError) as exc:
            return self.failure(exc)

    def _origin(self, connection, *, required=True):
        origin = connection.headers.get("origin")
        if origin != self.origin and (required or origin is not None):
            raise AccessDenied("Недопустимый источник запроса")
        if connection.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            raise AccessDenied("Межсайтовые запросы запрещены")

    def _authorize(self, connection, *, mutate=False):
        self._host(connection)
        self._origin(connection, required=mutate or connection.scope["type"] == "websocket")
        authorization = connection.headers.get("authorization", "")
        if authorization.startswith("Bearer "):
            if self.local or self.controllers is None:
                raise AccessDenied("Удалённый доступ не включён")
            request_id = connection.headers.get("x-breakout-request")
            if mutate and not request_id:
                raise AccessDenied("Нужен одноразовый идентификатор команды")
            self.controllers.authorize(
                authorization[7:],
                request_id=request_id if mutate else None,
            )
            return False
        if not self.local:
            raise AccessDenied("Нужен сопряжённый пульт")
        self.sessions.check(
            connection.cookies.get(COOKIE),
            csrf=connection.headers.get("x-breakout-csrf"),
            request_id=connection.headers.get("x-breakout-request"),
            mutate=mutate,
        )
        return True

    @staticmethod
    def _headers():
        return {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Cross-Origin-Opener-Policy": "same-origin",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'none'",
        }

    def response(self, value, status=200):
        from starlette.responses import JSONResponse

        return JSONResponse(jsonable(value), status_code=status, headers=self._headers())

    def failure(self, exception):
        denied = isinstance(exception, AccessDenied)
        message = (
            str(exception) if isinstance(exception, ValueError) else "Не удалось выполнить запрос"
        )
        return self.response({"ok": False, "message": message}, 403 if denied else 400)

    async def _body(self, request):
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise ValueError("Нужен запрос JSON")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY:
                raise ValueError("Слишком большой запрос")
        try:

            def unique(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError("Повторяющееся поле запроса")
                    value[key] = item
                return value

            value = json.loads(body, object_pairs_hook=unique)
        except (ValueError, UnicodeError):
            raise ValueError("Некорректный JSON") from None
        _json_tree(value)
        return value

    async def launch(self, request):
        from starlette.responses import RedirectResponse

        try:
            self._host(request)
            self._origin(request, required=False)
            if not self.local:
                raise AccessDenied("Локальный запуск недоступен")
            session = self.sessions.redeem(request.path_params["token"])
            result = RedirectResponse("/", status_code=303, headers=self._headers())
            result.set_cookie(
                COOKIE,
                session,
                httponly=True,
                samesite="strict",
                path="/",
                secure=self.origin.startswith("https:"),
            )
            return result
        except (ValueError, OSError) as exc:
            return self.failure(exc)

    async def session(self, request):
        try:
            local = self._authorize(request)
            if not local:
                raise AccessDenied("Только локальный интерфейс")
            csrf = self.sessions.check(request.cookies.get(COOKIE))
            return self.response({"ok": True, "csrf": csrf, "version": 1})
        except ValueError as exc:
            return self.failure(exc)

    async def state(self, request):
        try:
            local = self._authorize(request)
            result = await asyncio.to_thread(self.registry.invoke, "get_state", [], local=local)
            return self.response(result)
        except (ValueError, OSError, RuntimeError, TypeError) as exc:
            return self.failure(exc)

    async def rpc(self, request):
        try:
            method = request.path_params["method"]
            if method not in METHODS:
                raise AccessDenied("Метод приложения недоступен")
            local = self._authorize(request, mutate=method not in READ_ONLY)
            # Read-only RPC still has strict Origin and host checks.
            self._origin(request)
            body = await self._body(request)
            if not isinstance(body, dict) or set(body) != {"args"}:
                raise ValueError("Некорректный формат команды")
            result = await asyncio.to_thread(
                self.registry.invoke, method, body["args"], local=local
            )
            return self.response(result)
        except (ValueError, OSError, RuntimeError, TypeError, KeyError) as exc:
            return self.failure(exc)

    async def asset(self, request):
        from starlette.responses import FileResponse

        try:
            self._authorize(request)
            name = request.path_params.get("name", "index.html")
            if (
                Path(name).name != name
                or name.startswith(".")
                or Path(name).suffix not in {".html", ".js", ".css", ".ico", ".png", ".svg", ".txt"}
            ):
                raise AccessDenied("Ресурс недоступен")
            path = self.ui_dir / name
            if not path.is_file() or path.resolve().parent != self.ui_dir:
                return self.response({"ok": False, "message": "Ресурс не найден"}, 404)
            media = mimetypes.guess_type(name)[0] or "application/octet-stream"
            return FileResponse(path, media_type=media, headers=self._headers())
        except (ValueError, OSError) as exc:
            return self.failure(exc)

    async def pair(self, request):
        try:
            self._host(request)
            self._origin(request)
            if self.local or self.controllers is None:
                raise AccessDenied("Сопряжение удалённого пульта не включено")
            body = await self._body(request)
            if not isinstance(body, dict) or set(body) != {"code", "label"}:
                raise ValueError("Проверьте запрос сопряжения")
            result = self.controllers.pair(
                body["code"],
                body["label"],
                remote_address=request.client.host if request.client else "unknown",
            )
            return self.response({"ok": True, "result": result})
        except (ValueError, OSError) as exc:
            return self.failure(exc)

    async def devices(self, request):
        try:
            local = self._authorize(request, mutate=request.method != "GET")
            if not local or self.controllers is None:
                raise AccessDenied("Устройства меняются только на исполнителе")
            if request.method == "GET":
                return self.response({"ok": True, "result": self.controllers.list()})
            body = await self._body(request)
            if request.method == "POST" and body == {"action": "pair"}:
                return self.response({"ok": True, "result": self.controllers.create_code()})
            if request.method == "DELETE" and isinstance(body, dict) and set(body) == {"id"}:
                return self.response({"ok": True, "result": self.controllers.revoke(body["id"])})
            raise ValueError("Неизвестное действие устройства")
        except (ValueError, OSError) as exc:
            return self.failure(exc)

    async def events(self, websocket):
        from starlette.websockets import WebSocketDisconnect

        try:
            self._authorize(websocket)
            with self._connections_lock:
                if self._connections >= 8:
                    raise AccessDenied("Слишком много соединений")
                self._connections += 1
        except ValueError:
            await websocket.close(code=1008)
            return
        try:
            await websocket.accept()
            while True:
                self._authorize(websocket)
                state = await asyncio.to_thread(self.registry.invoke, "get_state", [])
                await websocket.send_json({"type": "state", "data": state})
                await asyncio.sleep(1)
        except (WebSocketDisconnect, RuntimeError, ValueError, OSError):
            await websocket.close(code=1008)
        finally:
            with self._connections_lock:
                self._connections -= 1

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)


class ApiServer:
    def __init__(
        self,
        backend,
        *,
        host="127.0.0.1",
        port=0,
        origin=None,
        ssl_context=None,
        controllers=None,
        internal_token=None,
    ):
        local = host in {"127.0.0.1", "::1", "localhost"}
        if not local and (
            ssl_context is None or origin is None or not origin.startswith("https://")
        ):
            raise ValueError("Удалённый сервер требует TLS и явный HTTPS-адрес")
        self.socket = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
        self.socket.bind((host, port))
        self.socket.listen(128)
        selected_port = self.socket.getsockname()[1]
        address = "[::1]" if host == "::1" else "127.0.0.1"
        self.origin = origin or f"{'https' if ssl_context else 'http'}://{address}:{selected_port}"
        self.application = ApiApplication(
            backend,
            self.origin,
            controllers=controllers,
            local=local,
            internal_token=internal_token,
        )
        self.ssl_context = ssl_context
        self._thread = self._server = None

    def start(self):
        import uvicorn

        config = uvicorn.Config(
            self.application,
            host="127.0.0.1",
            port=self.socket.getsockname()[1],
            log_config=None,
            use_colors=False,
            access_log=False,
            log_level="warning",
            proxy_headers=False,
            server_header=False,
            lifespan="off",
            limit_concurrency=64,
            ws_max_size=65536,
            timeout_graceful_shutdown=3,
        )
        config.load()
        if self.ssl_context is not None:
            config.ssl = self.ssl_context
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=lambda: asyncio.run(self._server.serve(sockets=[self.socket])),
            name="breakout-api",
            daemon=True,
        )
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() >= deadline:
                self.close()
                raise RuntimeError("Не удалось запустить локальный интерфейс")
            time.sleep(0.01)
        return self

    def launch_url(self):
        return self.origin + "/launch/" + self.application.sessions.bootstrap_token()

    def close(self):
        self.application.sessions.close()
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=4)
        self.socket.close()


def main(argv=None):
    from .desktop_core import DesktopController
    from .store import ProcessLock
    from .terminal import TerminalApi

    parser = argparse.ArgumentParser(description="Breakout Desk: личный сервер Walt")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir")
    parser.add_argument("--allow-remote", action="store_true")
    parser.add_argument("--public-origin")
    parser.add_argument("--tls", action="store_true")
    parser.add_argument("--pair", action="store_true")
    args = parser.parse_args(argv)
    if args.host not in {"127.0.0.1", "localhost", "::1"} and not args.allow_remote:
        parser.error("Удалённое управление включается явно: --allow-remote --tls --public-origin")
    controller = DesktopController(data_dir=args.data_dir)
    owner = ProcessLock(controller.data_dir / ".runtime-owner.lock")
    api = server = None
    try:
        api = TerminalApi(controller=controller)
        devices = PairedControllers(controller.data_dir / "paired-controllers.json")
        tls = None
        if args.tls:
            from .peer_transport import tls_server_context

            tls, fingerprint = tls_server_context(controller.data_dir, args.public_origin)
            if args.pair:
                print(
                    json.dumps(
                        {
                            "origin": args.public_origin,
                            "fingerprint": fingerprint,
                            **devices.create_code(),
                        }
                    )
                )
        elif args.pair:
            parser.error("Сопряжение требует TLS")
        server = ApiServer(
            api,
            host=args.host,
            port=args.port,
            origin=args.public_origin,
            ssl_context=tls,
            controllers=devices,
        ).start()
        server.fingerprint = fingerprint if tls else None
        api._public_server = server
        api._start_market()
        print("Breakout Desk: сервер запущен. Статус торговли определяется сохранённой политикой.")
        stopped = threading.Event()
        import signal

        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda *_: stopped.set())
        while not stopped.wait(1):
            pass
    finally:
        if server is not None:
            server.close()
        if api is not None:
            api._shutdown()
        owner.close()


if __name__ == "__main__":
    main()

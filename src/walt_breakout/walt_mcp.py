"""Official Walt MCP transport with OAuth. No trading starts during connection.

Endpoint supplied by Walt's in-app Other agent screen. OAuth endpoints and
scopes are discovered by the official MCP SDK, not reconstructed from app traffic.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import secrets
import threading
import time
import webbrowser
from concurrent.futures import TimeoutError as FutureTimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from .secret_store import SecretStore, atomic_private_write

MCP_URL = "https://walletbot.me/bot-relay/public-api/mcp"
# Advertised by Walt's WWW-Authenticate challenge; never inferred from app traffic.
RESOURCE_METADATA_URL = "https://walletbot.me/bot-relay/public-api/oauth/v1/protected-resource"
CALLBACK_PORT = 8766
CALLBACK_URL = f"http://127.0.0.1:{CALLBACK_PORT}/callback"
READ_TOOLS = {
    "perps_guide",
    "get_server_time",
    "balance_get",
    "perps_list_contracts",
    "perps_latest_rate",
    "perps_list_positions",
    "perps_get_order",
    "perps_list_orders",
}
PREPARE_TOOLS = {
    "perps_prepare_order_place",
    "perps_prepare_position_close",
    "perps_prepare_auto_close_set",
}
WRITE_TOOLS = PREPARE_TOOLS | {"perps_execute_operation"}
SETUP_TOOLS = {"perps_readiness"}


class WaltConnectionError(RuntimeError):
    pass


class OAuthAuthorizationRequired(WaltConnectionError):
    pass


def trusted_walt_url(value):
    value = str(value)
    try:
        parsed = urlsplit(value)
        decoded = unquote(parsed.path)
        return (
            len(value) <= 8192
            and not any(ord(c) < 33 or c == "\\" for c in value)
            and parsed.scheme == "https"
            and parsed.hostname == "walletbot.me"
            and parsed.port in (None, 443)
            and not parsed.username
            and not parsed.password
            and not parsed.fragment
            and ".." not in decoded.split("/")
            and "\\" not in decoded
            and "//" not in decoded
        )
    except ValueError:
        return False


async def _check_oauth_request(request):
    if not trusted_walt_url(request.url) or request.method not in {"GET", "POST", "DELETE"}:
        raise WaltConnectionError("Адрес или метод запроса Walt не прошёл проверку")


def _authorization_required(error):
    pending, seen = [error], set()
    while pending and len(seen) < 32:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, OAuthAuthorizationRequired):
            return True
        pending.extend(getattr(current, "exceptions", ()))
        cause = getattr(current, "__cause__", None)
        if cause is not None:
            pending.append(cause)
    return False


class OAuthVault:
    """SDK TokenStorage protocol. Private objects never leave this module."""

    def __init__(self, path: Path, *, secret_store=None):
        self.path = Path(path)
        self.store = secret_store or SecretStore(self.path)
        self._data = {}
        self._blocked = False
        self._lock = threading.RLock()
        try:
            self._data = self.store.load() or {}
            if not isinstance(self._data, dict):
                raise ValueError
            if not self._data and self.identity_path.exists():
                self._blocked = True
            if self._data.get("client") and self._data.get("tokens"):
                self._ensure_binding()
        except (OSError, ValueError, KeyError, RuntimeError, TypeError):
            self._data = {}
            self._blocked = True

    @property
    def identity_path(self):
        return self.path.with_name(self.path.name + ".identity.json")

    def status(self):
        result = self.store.status()
        result["restore_required"] = self._blocked
        result["client_identity_preserved"] = bool(self._data.get("client"))
        if self._blocked:
            result.update(
                state="restore_required",
                auto_resume_available=False,
                message="Нужна прежняя авторизация; регистрация нового агента запрещена",
            )
        return result

    def _ensure_binding(self):
        client = self._data.get("client", {})
        tokens = self._data.get("tokens", {})
        if not client.get("client_id") or not tokens.get("access_token"):
            return
        generation = self._data.get("auth_generation")
        if not isinstance(generation, str) or len(generation) != 32:
            self._data["auth_generation"] = uuid4().hex
            self.store.save(self._data)

    def authorization_binding(self):
        client, generation = self._data.get("client", {}), self._data.get("auth_generation")
        if self._blocked or not client.get("client_id") or not isinstance(generation, str):
            return None
        value = str(client["client_id"]) + "\x00" + generation
        return hashlib.sha256(value.encode()).hexdigest()

    def rotate_authorization_generation(self):
        with self._lock:
            if self._blocked:
                raise OAuthAuthorizationRequired("Нужно восстановить прежнюю авторизацию")
            self._data["auth_generation"] = uuid4().hex
            self.store.save(self._data)

    def _put(self, key, value):
        with self._lock:
            if self._blocked:
                raise OAuthAuthorizationRequired("Нужно явно перенести прежнюю авторизацию Walt")
            normalized = value.model_dump(mode="json")
            if key == "client" and self._data.get("client", {}).get("client_id") not in (
                None,
                normalized.get("client_id"),
            ):
                raise OAuthAuthorizationRequired("Смена исходного OAuth client запрещена")
            self._data[key] = normalized
            if key == "tokens" and value.expires_in is not None:
                self._data["expires_at"] = time.time() + value.expires_in
            self.store.save(self._data)
            self._ensure_binding()
            client = self._data.get("client", {})
            if client.get("client_id"):
                marker = {
                    "version": 1,
                    "client_fingerprint": hashlib.sha256(
                        str(client["client_id"]).encode()
                    ).hexdigest(),
                }
                atomic_private_write(self.identity_path, json.dumps(marker).encode())

    async def get_tokens(self):
        from mcp.shared.auth import OAuthToken

        with self._lock:
            if self._blocked:
                raise OAuthAuthorizationRequired("Нужно восстановить прежнюю авторизацию Walt")
            raw = self._data.get("tokens")
            return OAuthToken.model_validate(raw) if raw else None

    async def set_tokens(self, tokens):
        self._put("tokens", tokens)

    async def get_client_info(self):
        from mcp.shared.auth import OAuthClientInformationFull

        with self._lock:
            if self._blocked:
                raise OAuthAuthorizationRequired("Нужно восстановить прежний OAuth client")
            raw = self._data.get("client")
            return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def set_client_info(self, client_info):
        self._put("client", client_info)


async def restore_oauth_context(auth, vault):
    """Restore expiry and AS discovery missing from MCP SDK 2.3's token storage.

    The pinned SDK otherwise treats a restored access token as indefinitely valid
    and requests browser login after its first 401. Refresh uses only metadata
    published by the protected resource, and retains the original OAuth client.
    """
    import httpx2
    from mcp.client.auth.utils import (
        build_oauth_authorization_server_metadata_discovery_urls,
        validate_metadata_issuer,
    )
    from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata

    from .go_transport import httpx_transport_options

    await auth._initialize()  # Pinned SDK hook; covered by restart/refresh tests.
    if not auth.context.current_tokens:
        return
    async with httpx2.AsyncClient(
        **httpx_transport_options(),
        timeout=20,
        follow_redirects=False,
        trust_env=False,
        event_hooks={"request": [_check_oauth_request]},
        headers={"User-Agent": "BreakoutDesk/0.8.0"},
    ) as http:
        response = await http.get(RESOURCE_METADATA_URL)
        response.raise_for_status()
        prm = ProtectedResourceMetadata.model_validate(response.json())
        if str(prm.resource).rstrip("/") != MCP_URL or not prm.authorization_servers:
            raise WaltConnectionError("Изменился ресурс авторизации Walt")
        issuer = str(prm.authorization_servers[0]).rstrip("/")
        if issuer != "https://walletbot.me/bot-relay/public-api":
            raise WaltConnectionError("Изменился сервер авторизации Walt")
        client = auth.context.client_info
        if not client or str(client.issuer).rstrip("/") != issuer:
            raise WaltConnectionError("Сохранённое подключение относится к другому серверу")
        for url in build_oauth_authorization_server_metadata_discovery_urls(issuer, MCP_URL):
            if not trusted_walt_url(url):
                raise WaltConnectionError("Неизвестный сервер метаданных OAuth")
            response = await http.get(url)
            if response.status_code == 404:
                continue
            response.raise_for_status()
            metadata = OAuthMetadata.model_validate(response.json())
            validate_metadata_issuer(metadata, issuer)
            for endpoint in (
                metadata.token_endpoint,
                metadata.authorization_endpoint,
                getattr(metadata, "registration_endpoint", None),
                getattr(metadata, "revocation_endpoint", None),
            ):
                if endpoint is not None and not trusted_walt_url(endpoint):
                    raise WaltConnectionError("Изменился адрес авторизации Walt")
            auth.context.oauth_metadata = metadata
            auth.context.protected_resource_metadata = prm
            auth.context.auth_server_url = issuer
            break
        else:
            raise WaltConnectionError("Метаданные авторизации Walt недоступны")
    expires = vault._data.get("expires_at")
    auth.context.token_expiry_time = float(expires or 0) - 30


class OAuthCallback:
    def __init__(self, loop):
        self.loop, self.expected_state = loop, ""
        self.deadline = time.monotonic() + 240
        self._attempts = 0
        self._claim_lock = threading.Lock()
        self.future = loop.create_future()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(3)

            def log_message(self, *args):
                pass  # Callback query contains an authorization code.

            def do_GET(self):  # noqa: N802
                parsed = urlsplit(self.path)
                try:
                    fields = (
                        parse_qs(parsed.query, max_num_fields=12) if len(self.path) <= 4096 else {}
                    )
                except ValueError:
                    fields = {}
                with parent._claim_lock:
                    parent._attempts += 1
                    rate_limited = parent._attempts > 32
                    valid = (
                        not rate_limited
                        and time.monotonic() < parent.deadline
                        and not parsed.scheme
                        and not parsed.netloc
                        and not parsed.fragment
                        and parsed.path == "/callback"
                        and self.client_address[0] == "127.0.0.1"
                        and self.headers.get_all("Host") == [f"127.0.0.1:{CALLBACK_PORT}"]
                        and parent.expected_state
                        and len(fields.get("state", [])) == 1
                        and secrets.compare_digest(
                            fields["state"][0].encode(), parent.expected_state.encode()
                        )
                        and (
                            (len(fields.get("code", [])) == 1 and "error" not in fields)
                            or (len(fields.get("error", [])) == 1 and "code" not in fields)
                        )
                        and (
                            "iss" not in fields
                            or fields["iss"] == ["https://walletbot.me/bot-relay/public-api"]
                        )
                    )
                    if valid:
                        parent.expected_state = ""
                self.send_response(200 if valid else 429 if rate_limited else 400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                self.send_header(
                    "Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'"
                )
                self.end_headers()
                message = (
                    "Можно вернуться в Breakout Desk."
                    if valid
                    else "Некорректный ответ авторизации."
                )
                self.wfile.write(
                    (
                        "<!doctype html><meta charset=utf-8><title>Breakout Desk</title>"
                        "<body style='font:16px system-ui;padding:48px;"
                        "background:#17191d;color:#ddd'>"
                        "<h2>Breakout Desk</h2><p>" + message + "</p></body>"
                    ).encode()
                )
                if valid:

                    def deliver():
                        if not parent.future.done():
                            parent.future.set_result(fields)

                    parent.loop.call_soon_threadsafe(deliver)

        class BoundedCallbackServer(ThreadingHTTPServer):
            def __init__(self, *args, **kwargs):
                self._slots = threading.BoundedSemaphore(8)
                super().__init__(*args, **kwargs)

            def process_request(self, request, address):
                if not self._slots.acquire(blocking=False):
                    self.shutdown_request(request)
                    return
                try:
                    super().process_request(request, address)
                except BaseException:
                    self._slots.release()
                    raise

            def process_request_thread(self, request, address):
                try:
                    super().process_request_thread(request, address)
                finally:
                    self._slots.release()

        self.server = BoundedCallbackServer(("127.0.0.1", CALLBACK_PORT), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    async def redirect(self, url):
        parsed = urlsplit(url)
        if not trusted_walt_url(url) or not parsed.path.startswith("/bot-relay/public-api/"):
            raise WaltConnectionError("Неизвестный сервер авторизации")
        values = parse_qs(parsed.query)
        self.expected_state = values.get("state", [""])[0]
        if (
            len(values.get("state", [])) != 1
            or not 16 <= len(self.expected_state) <= 512
            or values.get("code_challenge_method") != ["S256"]
            or len(values.get("code_challenge", [])) != 1
            or not 43 <= len(values["code_challenge"][0]) <= 128
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
        ):
            raise WaltConnectionError("Запрос авторизации должен содержать state и PKCE S256")
        webbrowser.open(url)

    async def result(self):
        from mcp.client.auth import AuthorizationCodeResult

        values = await asyncio.wait_for(self.future, max(0, self.deadline - time.monotonic()))
        if "error" in values:
            raise WaltConnectionError("Авторизация отменена")
        return AuthorizationCodeResult(
            code=values["code"][0], state=values["state"][0], iss=values.get("iss", [None])[0]
        )

    async def close(self):
        await asyncio.to_thread(self.server.shutdown)
        self.server.server_close()


def unpack_result(result):
    if getattr(result, "is_error", getattr(result, "isError", False)):
        raise WaltConnectionError("Walt отклонил запрос")
    structured = getattr(result, "structured_content", getattr(result, "structuredContent", None))
    if structured is not None:
        return structured
    for block in getattr(result, "content", []):
        if getattr(block, "type", "") == "text":
            try:
                return json.loads(block.text)
            except (TypeError, ValueError):
                continue
    raise WaltConnectionError("Неожиданный формат ответа Walt")


class WaltMcpService:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self._lock = threading.RLock()
        self._thread = self._loop = self._session = self._stop = self._task = None
        self._state = {
            "status": "disconnected",
            "connected": False,
            "trading_scope": False,
            "endpoint": MCP_URL,
            "message": "Walt не подключён",
            "updated_ms": None,
        }
        self._tools = {}
        self._rpc_gate = None
        self._next_rpc_at = 0.0
        self._vault = OAuthVault(self.data_dir / "walt-oauth.json")
        if not self._vault.path.exists() and any(
            (self.data_dir / name).exists()
            for name in ("walt-oauth-readonly.json", "walt-oauth-trade.json")
        ):
            self._vault._blocked = True
        self._last_trading = False
        self._connection_generation = 0
        self._recovery_thread = None
        self._last_recovery_at = -float("inf")
        self._rpc_health = {
            "last_attempt_ms": None,
            "last_success_ms": None,
            "last_error_class": "",
            "last_error_code": "",
            "last_duration_ms": None,
            "consecutive_failures": 0,
            "recovery": {"status": "idle", "attempts": 0, "last_attempt_ms": None, "message": ""},
        }

    def snapshot(self):
        with self._lock:
            result = copy.deepcopy(self._state)
            result["rpc_health"] = copy.deepcopy(self._rpc_health)
            result["account_identity_verified"] = False
            result["authorization_binding"] = (
                self._vault.authorization_binding() if self._vault else None
            )
            if self._vault is not None:
                result["secret_storage"] = self._vault.status()
            return result

    def health_snapshot(self):
        with self._lock:
            return copy.deepcopy(self._rpc_health)

    def _rpc_result(self, started, *, error=None, code=""):
        with self._lock:
            self._rpc_health["last_duration_ms"] = round((time.monotonic() - started) * 1000, 2)
            if error is None:
                self._rpc_health.update(
                    last_success_ms=time.time_ns() // 1_000_000,
                    last_error_class="",
                    last_error_code="",
                    consecutive_failures=0,
                )
                if self._state["status"] == "degraded":
                    self._state.update(status="connected", message="Ответ Walt получен")
            else:
                # Never include str(error): remote errors may contain URLs or credential data.
                self._rpc_health["last_error_class"] = type(error).__name__[:80]
                self._rpc_health["last_error_code"] = code or "rpc_failed"
                self._rpc_health["consecutive_failures"] += 1
                if self._rpc_health["consecutive_failures"] >= 3 and self._state["connected"]:
                    self._state.update(
                        status="degraded",
                        message="Ответы Walt задерживаются; требуется сверка соединения",
                    )

    def recover_connection(self, read_only=True):
        if read_only is not True:
            raise ValueError("Восстановление допускает только повторное подключение транспорта")
        with self._lock:
            health = self._rpc_health["recovery"]
            if self._recovery_thread and self._recovery_thread.is_alive():
                return {
                    "started": False,
                    "status": "in_progress",
                    "message": "Восстановление уже выполняется",
                }
            if health["status"] in {"auth_required", "blocked"}:
                return {"started": False, "status": health["status"], "message": health["message"]}
            elapsed = time.monotonic() - self._last_recovery_at
            if elapsed < 30:
                return {
                    "started": False,
                    "status": "cooldown",
                    "retry_after_seconds": round(30 - elapsed),
                }
            if (
                self._vault is None
                or self._vault.status()["restore_required"]
                or not self._vault._data.get("client")
                or not self._vault._data.get("tokens")
            ):
                health.update(
                    status="auth_required",
                    message="Нужно восстановить прежнюю авторизацию Walt вручную",
                )
                self._state.update(
                    status="auth_required", connected=False, message=health["message"]
                )
                return {"started": False, "status": "auth_required", "message": health["message"]}
            self._last_recovery_at = time.monotonic()
            health.update(
                status="starting",
                attempts=health["attempts"] + 1,
                last_attempt_ms=time.time_ns() // 1_000_000,
                message="Восстанавливаем транспорт с прежней авторизацией",
            )
            generation = self._connection_generation
            self._state.update(status="reconnecting", connected=False, message=health["message"])
            self._recovery_thread = threading.Thread(
                target=self._recover_worker,
                args=(generation,),
                daemon=True,
                name="walt-read-recovery",
            )
            self._recovery_thread.start()
            return {"started": True, "status": "starting", "message": health["message"]}

    def _stop_transport(self):
        loop, task = self._loop, self._task
        if loop and task and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass

    def _recover_worker(self, generation):
        self._stop_transport()
        previous = self._thread
        if previous and previous is not threading.current_thread():
            previous.join(timeout=10)
        with self._lock:
            if generation != self._connection_generation:
                return
            if previous and previous.is_alive():
                self._rpc_health["recovery"].update(
                    status="blocked", message="Прежний транспорт ещё завершается; повтор запрещён"
                )
                return
            self._thread = threading.Thread(
                target=self._worker,
                args=(self._last_trading, False),
                daemon=True,
                name="walt-mcp-recovered",
            )
            self._thread.start()

    def _update(self, **values):
        with self._lock:
            self._state.update(values)

    def connect(self, trading=False):
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise WaltConnectionError("Сначала отключите текущее соединение Walt")
            self._connection_generation += 1
            self._last_trading = bool(trading)
            self._rpc_health["recovery"]["status"] = "idle"
            self._state.update(
                status="connecting",
                connected=False,
                trading_scope=bool(trading),
                message="Подключаемся к Walt. Завершите авторизацию в браузере.",
            )
            self._thread = threading.Thread(
                target=self._worker, args=(bool(trading),), daemon=True, name="walt-mcp"
            )
            self._thread.start()
        return True

    def connect_saved(self, trading=False):
        """Restore only the existing grant. Never open a browser or register a client."""
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False
            if (
                self._vault is None
                or self._vault.status()["restore_required"]
                or not self._vault._data.get("client")
                or not self._vault._data.get("tokens")
            ):
                self._state.update(
                    status="auth_required",
                    connected=False,
                    message="Для Walt нужна прежняя авторизация владельца",
                )
                return False
            self._connection_generation += 1
            self._last_trading = bool(trading)
            self._state.update(
                status="connecting",
                connected=False,
                message="Восстанавливаем прежнее подключение Walt",
            )
            self._thread = threading.Thread(
                target=self._worker, args=(bool(trading), False), daemon=True, name="walt-mcp-saved"
            )
            self._thread.start()
            return True

    def _worker(self, trading, interactive=True):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            self._task = loop.create_task(self._run(trading, interactive=interactive))
            loop.run_until_complete(self._task)
        except asyncio.CancelledError:
            pass
        except OAuthAuthorizationRequired:
            self._update(
                status="auth_required",
                connected=False,
                message="Walt требует участия владельца. Авторизация автоматически не открывается.",
            )
            with self._lock:
                self._rpc_health["recovery"].update(
                    status="auth_required", message=self._state["message"]
                )
        except Exception as exc:
            kind = type(exc).__name__
            auth_required = _authorization_required(exc)
            self._update(
                status="auth_required" if auth_required else "error",
                connected=False,
                message="Walt требует участия владельца; авторизация автоматически не открывается"
                if auth_required
                else f"Подключение Walt не завершено ({kind}). Проверьте сеть.",
            )
            with self._lock:
                self._rpc_health["recovery"].update(
                    status="auth_required" if auth_required else "failed",
                    message=self._state["message"],
                )
        finally:
            self._session = None
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()
            self._loop = None
            self._task = None

    async def _run(self, trading, *, interactive=True):
        self._rpc_gate = asyncio.Lock()
        self._next_rpc_at = 0.0
        import httpx2
        from mcp import ClientSession
        from mcp.client.auth import OAuthClientProvider
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared.auth import OAuthClientMetadata
        from pydantic import AnyUrl

        from .go_transport import httpx_transport_options

        self._stop = asyncio.Event()
        callback = None
        scope = "perps.trade" if trading else "perps.readonly"
        if self._vault is None:
            path = self.data_dir / "walt-oauth.json"
            if not path.exists() and any(
                (self.data_dir / name).exists()
                for name in ("walt-oauth-readonly.json", "walt-oauth-trade.json")
            ):
                raise OAuthAuthorizationRequired("Нужен явный перенос прежнего OAuth client")
            self._vault = OAuthVault(path)
        vault = self._vault
        if vault.status()["restore_required"]:
            raise OAuthAuthorizationRequired("Нужен явный перенос прежней авторизации")
        if not interactive:
            if not vault._data.get("tokens") or not vault._data.get("client"):
                raise OAuthAuthorizationRequired("Нужна прежняя авторизация владельца")
            scope = str(vault._data["tokens"].get("scope") or scope)

        async def interaction_required(*_args, **_kwargs):
            raise OAuthAuthorizationRequired("Требуется подтверждение авторизации владельцем")

        async def authorization_redirect(url):
            nonlocal callback
            if callback is not None:
                await callback.close()
            callback = OAuthCallback(asyncio.get_running_loop())
            await callback.redirect(url)
            vault.rotate_authorization_generation()

        async def authorization_result():
            if callback is None:
                raise OAuthAuthorizationRequired("Авторизация владельца ещё не начата")
            return await callback.result()

        # Keep one OAuth client identity: a second client can mean a different Walt agent account.
        auth = OAuthClientProvider(
            server_url=MCP_URL,
            client_metadata=OAuthClientMetadata(
                client_name="Breakout Desk",
                redirect_uris=[AnyUrl(CALLBACK_URL)],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                token_endpoint_auth_method="none",
                scope=scope,
            ),
            storage=vault,
            redirect_handler=authorization_redirect if interactive else interaction_required,
            callback_handler=authorization_result if interactive else interaction_required,
        )
        try:
            await restore_oauth_context(auth, vault)

            async def check_request(request):
                await _check_oauth_request(request)
                if not interactive and request.method == "POST":
                    token_endpoint = str(getattr(auth.context.oauth_metadata, "token_endpoint", ""))
                    if str(request.url).split("?")[0] not in {MCP_URL, token_endpoint}:
                        raise OAuthAuthorizationRequired(
                            "Регистрация нового агента при восстановлении запрещена"
                        )

            async with httpx2.AsyncClient(
                **httpx_transport_options(),
                auth=auth,
                timeout=httpx2.Timeout(20, read=300),
                follow_redirects=False,
                trust_env=False,
                event_hooks={"request": [check_request]},
                headers={"User-Agent": "BreakoutDesk/0.8.0"},
            ) as http:
                async with streamable_http_client(MCP_URL, http_client=http) as (read, write):
                    async with ClientSession(read, write, read_timeout_seconds=240) as session:
                        await session.initialize()
                        listed = await session.list_tools()
                        self._tools = {t.name: t.input_schema for t in listed.tools}
                        if (
                            not {"balance_get", "perps_list_positions", "perps_list_contracts"}
                            <= self._tools.keys()
                        ):
                            raise WaltConnectionError("Нужные методы Walt недоступны")
                        self._session = session
                        tokens = await vault.get_tokens()
                        granted = set(str(tokens.scope if tokens else "").split())
                        self._update(
                            status="connected",
                            connected=True,
                            trading_scope=trading and "perps.trade" in granted,
                            granted_scopes=sorted(granted),
                            message="Walt подключён"
                            + (" · торговое разрешение" if trading else " · только чтение"),
                            updated_ms=time.time_ns() // 1_000_000,
                        )
                        with self._lock:
                            self._rpc_health["recovery"].update(
                                status="connected", message="Соединение Walt подтверждено"
                            )
                        await self._stop.wait()
        finally:
            if callback:
                await callback.close()
            self._update(connected=False)

    async def _call(self, name, arguments):
        if (
            name not in READ_TOOLS | WRITE_TOOLS | SETUP_TOOLS
            or name not in self._tools
            or self._session is None
        ):
            raise WaltConnectionError("Метод недоступен в текущем подключении")
        if name in WRITE_TOOLS | SETUP_TOOLS and not self.snapshot()["trading_scope"]:
            raise WaltConnectionError("Нужно торговое разрешение Walt")
        from jsonschema import validate

        validate(arguments, self._tools[name])
        if self._rpc_gate is None:
            self._rpc_gate = asyncio.Lock()
        started = time.monotonic()
        with self._lock:
            self._rpc_health["last_attempt_ms"] = time.time_ns() // 1_000_000
        try:
            async with asyncio.timeout(18 if name in READ_TOOLS else 28):
                async with self._rpc_gate:
                    # Client-side pacing, not a claim about Walt's undocumented limit.
                    await asyncio.sleep(max(0, self._next_rpc_at - time.monotonic()))
                    self._next_rpc_at = time.monotonic() + 0.25
                    result = unpack_result(await self._session.call_tool(name, arguments))
            self._rpc_result(started)
            return result
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._rpc_result(
                started,
                error=error,
                code="timeout" if isinstance(error, TimeoutError) else "rpc_failed",
            )
            raise

    def read(self, name, arguments=None):
        if name not in READ_TOOLS:
            raise WaltConnectionError("Для записи требуется отдельный путь исполнения")
        return self.call(name, arguments, timeout=20)

    def call(self, name, arguments=None, timeout=30):
        if not self.snapshot()["connected"] or self._loop is None:
            raise WaltConnectionError("Walt не подключён")
        future = asyncio.run_coroutine_threadsafe(self._call(name, arguments or {}), self._loop)
        started = time.monotonic()
        try:
            return future.result(timeout)
        except FutureTimeoutError as error:
            unfinished = not future.done()
            future.cancel()
            if unfinished:
                self._rpc_result(started, error=error, code="timeout")
            raise WaltConnectionError(
                "Ответ Walt не получен за отведённое время; состояние операции требует сверки"
            ) from None
        except Exception as error:
            future.cancel()
            self._rpc_result(started, error=error, code="rpc_failed")
            raise WaltConnectionError(
                f"Запрос Walt не завершён ({type(error).__name__}: {str(error)[:200]}). "
                "Для операции записи требуется проверка состояния."
            ) from None

    def disconnect(self):
        with self._lock:
            self._connection_generation += 1
            self._rpc_health["recovery"]["status"] = "stopped"
        if self._loop and self._stop:
            if self.snapshot()["connected"]:
                self._loop.call_soon_threadsafe(self._stop.set)
            elif self._task:
                self._loop.call_soon_threadsafe(self._task.cancel)
        self._update(status="disconnected", connected=False, message="Walt отключён")

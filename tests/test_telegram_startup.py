"""Real local HTTP boundaries with an inert Telegram service, never Telegram's API."""

import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from test_telegram_control import Api

import walt_breakout.go_transport as transport
from walt_breakout.store import ProcessLock
from walt_breakout.telegram_control import TelegramControl

TOKEN = "100000000:inert_startup_credential_abcdefghijklmnopqrstuvwxyz"
PRIVATE_DETAIL = "https://api.telegram.org/bot" + TOKEN + "/private-error"


@contextmanager
def local_egress(monkeypatch, *, failed_method=None, denied=False, malformed=False, webhook=False):
    calls, replies = [], []
    release_poll, menu_replied = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.headers["X-Breakout-Egress"] == "inert-egress-capability"
            if self.path.startswith("/control/"):
                response, status = {"ok": True, "result": {"miniapp_url": ""}}, 200
            else:
                assert self.path == "/v1/http"
                upstream = urlsplit(self.headers["X-Breakout-Upstream"])
                assert upstream.hostname == "api.telegram.org"
                method = upstream.path.rsplit("/", 1)[1]
                calls.append(method)
                response, status = {"ok": True, "result": True}, 200
                if method == failed_method:
                    if denied:
                        response, status = {"ok": False, "description": PRIVATE_DETAIL}, 403
                    elif malformed:
                        response = {"ok": True, "result": None}
                    else:
                        response = {
                            "ok": False,
                            "error_code": 403,
                            "description": PRIVATE_DETAIL,
                        }
                elif method == "getMe":
                    response["result"] = {"id": 100000000, "username": "inert_startup_bot"}
                elif method == "getWebhookInfo":
                    response["result"] = {"url": PRIVATE_DETAIL if webhook else ""}
                elif method == "sendMessage":
                    replies.append(payload)
                    if len(replies) >= 2:
                        menu_replied.set()
                    response["result"] = {"message_id": len(replies)}
                elif method == "getUpdates":
                    if calls.count("getUpdates") == 1:
                        response["result"] = [
                            {
                                "update_id": 1,
                                "message": {
                                    "date": int(time.time()),
                                    "chat": {"id": 123, "type": "private"},
                                    "from": {"id": 123, "is_bot": False},
                                    "text": "/menu",
                                },
                            }
                        ]
                    else:
                        release_poll.wait(3)
                        response["result"] = []
            body = json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    origin = "http://127.0.0.1:" + str(server.server_port)
    runtime = SimpleNamespace(
        egress_url=origin,
        egress_token="inert-egress-capability",
        require_running=lambda: None,
        close=lambda: None,
    )
    runtime.control = lambda action, payload: transport._local_json(
        origin + "/control/" + action,
        payload,
        {"X-Breakout-Egress": runtime.egress_token},
        2,
    )
    monkeypatch.setattr(transport, "_runtime", runtime)
    try:
        yield SimpleNamespace(
            calls=calls, replies=replies, replied=menu_replied, release_poll=release_poll
        )
    finally:
        release_poll.set()
        server.shutdown()
        server.server_close()
        server_thread.join(2)


def finish(control):
    if control._thread is not None:
        control._thread.join(2)
        assert not control._thread.is_alive()
    return control.snapshot()


def assert_private_details_absent(control):
    public = json.dumps(control.snapshot(), ensure_ascii=False)
    assert TOKEN not in public and PRIVATE_DETAIL not in public
    assert "description" not in public


def test_startup_polls_and_replies_to_owner_menu_through_local_http(tmp_path, monkeypatch):
    with local_egress(monkeypatch) as boundary:
        control = TelegramControl(Api(), tmp_path)
        try:
            control.enable(TOKEN, 123)
            assert boundary.replied.wait(2)
            state = control.snapshot()
            assert state["running"] and state["status"] == "running"
            assert state["error_code"] is None and state["username"] == "inert_startup_bot"
            assert boundary.calls[:4] == [
                "getMe",
                "getWebhookInfo",
                "setMyCommands",
                "sendMessage",
            ]
            assert "getUpdates" in boundary.calls
            assert boundary.replies[-1]["chat_id"] == 123
            assert boundary.replies[-1]["reply_markup"]["inline_keyboard"]
            assert control.api.calls == []
            assert_private_details_absent(control)
        finally:
            control.shutdown()
            boundary.release_poll.set()
            assert finish(control)["status"] == "stopped"


@pytest.mark.parametrize(
    "method,denied,code,expected_class",
    [
        ("getMe", False, "bot_verification_failed", "RuntimeError"),
        ("getWebhookInfo", True, "webhook_check_failed", "OSError"),
        ("setMyCommands", False, "command_registration_failed", "RuntimeError"),
        ("sendMessage", False, "owner_delivery_failed", "RuntimeError"),
    ],
)
def test_required_startup_failure_identifies_stage_without_remote_secrets(
    tmp_path, monkeypatch, method, denied, code, expected_class
):
    with local_egress(monkeypatch, failed_method=method, denied=denied) as boundary:
        control = TelegramControl(Api(), tmp_path)
        control.enable(TOKEN, 123)
        state = finish(control)
        assert state["status"] == "error" and not state["running"]
        assert state["stage"] == method and state["error_code"] == code
        assert state["error_class"] == expected_class
        assert state["telegram_error_code"] == (None if denied else 403)
        assert "getUpdates" not in boundary.calls
        assert_private_details_absent(control)


@pytest.mark.parametrize("method", ["getMe", "getWebhookInfo"])
def test_malformed_required_response_is_an_observable_startup_failure(
    tmp_path, monkeypatch, method
):
    with local_egress(monkeypatch, failed_method=method, malformed=True):
        control = TelegramControl(Api(), tmp_path)
        control.enable(TOKEN, 123)
        state = finish(control)
        assert state["stage"] == method and state["status"] == "error"
        assert state["error_class"] == "ValueError"
        assert_private_details_absent(control)


def test_existing_webhook_is_never_deleted_or_replaced(tmp_path, monkeypatch):
    with local_egress(monkeypatch, webhook=True) as boundary:
        control = TelegramControl(Api(), tmp_path)
        control.enable(TOKEN, 123)
        state = finish(control)
        assert state["error_code"] == "webhook_present" and state["status"] == "error"
        assert boundary.calls == ["getMe", "getWebhookInfo"]
        assert "отдельного бота" in state["message"]
        assert_private_details_absent(control)


def test_os_control_lock_conflict_has_its_own_safe_failure(tmp_path, monkeypatch):
    with local_egress(monkeypatch) as boundary:
        control = TelegramControl(Api(), tmp_path)
        lock = ProcessLock(control.path.with_suffix(".lock"))
        try:
            control.enable(TOKEN, 123)
            state = finish(control)
            assert state["error_code"] == "control_lock_unavailable"
            assert state["stage"] == "lock" and state["status"] == "error"
            assert boundary.calls == []
            assert_private_details_absent(control)
        finally:
            lock.close()


def test_configure_failure_is_reported_before_a_poller_or_settings_file_exists(
    tmp_path, monkeypatch
):
    runtime = SimpleNamespace(close=lambda: None)

    def unavailable(*_args):
        raise OSError(PRIVATE_DETAIL)

    runtime.control = unavailable
    monkeypatch.setattr(transport, "_runtime", runtime)
    control = TelegramControl(Api(), tmp_path)
    with pytest.raises(OSError):
        control.enable(TOKEN, 123)
    state = control.snapshot()
    assert state["error_code"] == "network_configuration_failed"
    assert state["stage"] == "configure" and state["status"] == "error"
    assert control._thread is None and not control.path.exists()
    assert_private_details_absent(control)


@pytest.mark.parametrize(
    "token,owner,stage,code",
    [
        (TOKEN, "@not_a_numeric_owner", "owner", "owner_id_invalid"),
        (TOKEN, -123, "owner", "owner_id_invalid"),
        ("", 123, "token", "token_missing"),
    ],
)
def test_invalid_enable_settings_replace_an_old_failure_without_network(
    tmp_path, token, owner, stage, code
):
    control = TelegramControl(Api(), tmp_path)
    control._failure("getWebhookInfo", OSError(PRIVATE_DETAIL))
    with pytest.raises(ValueError):
        control.enable(token, owner)
    state = control.snapshot()
    assert state["status"] == "error" and state["stage"] == stage
    assert state["error_code"] == code and "webhook" not in state["message"]
    assert control._thread is None and not control.path.exists()
    assert_private_details_absent(control)


def test_duplicate_enable_leaves_the_working_poller_and_status_intact(tmp_path):
    control = TelegramControl(Api(), tmp_path)
    control._thread = SimpleNamespace(is_alive=lambda: True)
    control._state.update(running=True, status="running", stage="getUpdates")
    with pytest.raises(ValueError, match="уже работает"):
        control.enable(TOKEN, 123)
    state = control.snapshot()
    assert state["running"] and state["status"] == "running"
    assert state["stage"] == "getUpdates" and state["error_code"] == "already_running"
    assert control._token == "" and not control.path.exists()
    assert_private_details_absent(control)

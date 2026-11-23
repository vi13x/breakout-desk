"""GUI action contracts without windows, network, real tokens or a Tcl event loop."""

import pytest

gui = pytest.importorskip("walt_breakout.desktop_gui")


class Value:
    def __init__(self, value=""):
        self.value = value
        self.options = {}

    def get(self):
        return self.value

    def set(self, value):
        self.value = value

    def configure(self, **kwargs):
        self.options.update(kwargs)


class FakeController:
    def __init__(self):
        self.calls = []
        self.running = False

    def save_settings(self, settings):
        self.calls.append(("save", settings))

    def start(self, **kwargs):
        self.calls.append(("start", kwargs))
        self.running = True
        return True

    def stop(self):
        self.calls.append(("stop",))
        return True

    def get_snapshot(self):
        return {"running": self.running}

    def test_telegram(self, token, chat_id, send_test=False):
        if not token:
            raise ValueError("sensitive-server-detail")
        self.calls.append(("telegram", token, chat_id, send_test))

    def detect_telegram_chat(self, token):
        if not token:
            raise ValueError("sensitive-server-detail")
        self.calls.append(("find_chat", token))


@pytest.fixture
def app(monkeypatch):
    # Allocation avoids Tk() and deliberately cannot open a native window.
    app = gui.DesktopApp.__new__(gui.DesktopApp)
    app.controller = FakeController()
    app.profile = Value("Виртуальная торговля · 5 USDT")
    app.telegram_enabled = Value(False)
    app.remember_token = Value(False)
    app.token = Value("  fixture-token  ")
    app.chat_id = Value("  42  ")
    app.telegram_status = Value()
    app.run_status = Value()
    app.closing = False
    app.scheduled = []
    app.after = lambda delay, callback: app.scheduled.append((delay, callback))
    app.destroyed = False

    def destroy():
        app.destroyed = True

    app.destroy = destroy
    app.dialogs = []
    monkeypatch.setattr(
        gui.messagebox, "showerror", lambda *args, **kwargs: app.dialogs.append((args, kwargs))
    )
    return app


def test_connect_only_reads_bot_identity_without_sending_message(app):
    app._check_telegram()
    assert app.controller.calls == [("telegram", "fixture-token", "42", False)]


def test_message_send_requires_distinct_test_button_handler(app):
    app._send_test()
    assert app.controller.calls == [("telegram", "fixture-token", "42", True)]


def test_chat_lookup_is_a_separate_read_only_action(app):
    app._find_chat()
    assert app.controller.calls == [("find_chat", "fixture-token")]


@pytest.mark.parametrize("action", ["_check_telegram", "_find_chat", "_send_test"])
def test_invalid_telegram_input_stays_in_gui_without_secret_error_details(app, action):
    app.token.set("")
    getattr(app, action)()
    visible = str(app.dialogs) + str(app.telegram_status.options)
    assert "sensitive-server-detail" not in visible
    assert not app.controller.calls


def test_start_uses_selected_paper_profile_and_explicit_notification_choice(app):
    app._start()
    start = next(row[1] for row in app.controller.calls if row[0] == "start")
    assert start == {
        "profile": "isolated",
        "telegram_enabled": False,
        "token": "fixture-token",
        "chat_id": "42",
    }
    assert app.controller.running is True


def test_close_requests_worker_stop_and_waits_without_blocking_gui(app):
    app.controller.running = True
    app._close()
    assert app.closing is True
    assert app.controller.calls == [("stop",)]
    assert not app.destroyed
    assert app.scheduled and app.scheduled[0][0] == 150
    app.controller.running = False
    app.scheduled[0][1]()
    assert app.destroyed


def test_format_missing_market_price_clearly():
    assert gui.money(None) == "—"
    assert gui.money("not-a-price") == "—"
    assert gui.money("1234.5") == "1 234.50"

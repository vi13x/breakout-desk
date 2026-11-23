"""The decision/league bridge cannot start the trading runtime or submit orders."""

from types import SimpleNamespace

import pytest

from walt_breakout.research_services import ResearchServices
from walt_breakout.terminal import TerminalApi


class InertService:
    def __init__(self):
        self.calls = []
        self.error = None
        self.closed = False

    def invoke(self, method, *arguments):
        self.calls.append((method, arguments))
        if self.error is not None:
            raise self.error
        return {"method": method, "arguments": arguments}

    def list(self, *args):
        return self.invoke("list", *args)

    def detail(self, *args):
        return self.invoke("detail", *args)

    def chart(self, *args):
        return self.invoke("chart", *args)

    def start(self, *args):
        return self.invoke("start", *args)

    def stop(self):
        return self.invoke("stop")

    def snapshot(self):
        return {"status": "stopped", "rows": [], "issues": []}

    def shutdown(self):
        self.closed = True
        self.invoke("shutdown")


def forbidden(*args, **kwargs):
    raise AssertionError("Local research must not control live trading")


@pytest.fixture
def api():
    terminal = TerminalApi.__new__(TerminalApi)
    terminal._closed = False
    services = ResearchServices.__new__(ResearchServices)
    services.errors, services._closed = {}, False
    services.cards, services.league = InertService(), InertService()
    terminal._research_services = services
    terminal._live = SimpleNamespace(execute=forbidden, enable=forbidden, disable=forbidden)
    terminal._controller = SimpleNamespace(start=forbidden, stop=forbidden)
    return terminal


@pytest.mark.parametrize(
    "endpoint,arguments,service,method,forwarded",
    [
        (
            "decision_list",
            ({"symbol": "BTC"}, 20, 10),
            "cards",
            "list",
            ({"symbol": "BTC"}, 20, 10),
        ),
        ("decision_detail", ("dc-paper-test",), "cards", "detail", ("dc-paper-test",)),
        ("decision_chart", ("dc-paper-test",), "cards", "chart", ("dc-paper-test",)),
        ("league_start", ({"modes": ["breakout"]},), "league", "start", ({"modes": ["breakout"]},)),
        ("league_stop", (), "league", "stop", ()),
        ("league_detail", ("run-1",), "league", "detail", ("run-1",)),
        ("league_detail", (), "league", "detail", (None,)),
    ],
)
def test_routes_are_isolated_from_trading(api, endpoint, arguments, service, method, forwarded):
    result = getattr(api, endpoint)(*arguments)
    backend = getattr(api._research_services, service)
    assert result == {"ok": True, "result": {"method": method, "arguments": forwarded}}
    assert backend.calls == [(method, forwarded)]


def test_polling_and_review_do_not_start_a_league(api):
    assert api.league_state()["result"]["status"] == "stopped"
    assert api._research_services.snapshot()["status"] == "stopped"
    assert api._research_services.league.calls == []
    api.decision_list()
    api.decision_detail("dc-paper-test")
    assert api._research_services.league.calls == []


@pytest.mark.parametrize(
    "endpoint,args", [("league_start", ({},)), ("league_stop", ()), ("decision_list", ())]
)
def test_closed_application_rejects_before_any_service_action(api, endpoint, args):
    api._closed = True
    assert getattr(api, endpoint)(*args)["ok"] is False
    assert api._research_services.cards.calls == api._research_services.league.calls == []


def test_validation_and_internal_errors_are_distinguished(api):
    api._research_services.league.error = ValueError("Выберите от 1 до 6 стратегий")
    assert api.league_start({})["message"] == "Выберите от 1 до 6 стратегий"
    api._research_services.league.error = OSError("private access_token value")
    result = api.league_start({})
    assert result["ok"] is False and "access_token" not in str(result)
    api._research_services.cards.error = RuntimeError("private database path")
    assert "private" not in str(api.decision_detail("invalid"))


def test_optional_service_failures_do_not_hide_the_other_feature(api):
    services = api._research_services
    services.cards = None
    services.errors["cards"] = "Карточки недоступны"
    assert api.decision_list()["ok"] is False
    assert api.league_state()["ok"] is True
    assert services.snapshot()["status"] == "stopped"
    assert services.snapshot()["issues"] == ["Карточки недоступны"]


def test_unavailable_or_failing_league_has_a_compact_safe_status(api):
    services = api._research_services
    services.league = None
    services.errors["league"] = "Хранилище недоступно"
    assert services.snapshot() == {
        "status": "unavailable",
        "rows": [],
        "issues": ["Хранилище недоступно"],
    }
    assert api.league_start({})["ok"] is False


def test_research_shutdown_prevents_later_start_and_preserves_other_shutdown_steps(api):
    services = api._research_services
    league = services.league
    league.error = OSError("cannot save")
    services.shutdown()
    assert league.closed
    assert services.snapshot()["status"] == "closed"
    assert api.league_start({})["ok"] is False
    assert league.calls == [("shutdown", ())]

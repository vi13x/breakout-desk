"""Isolated optional decision review and forward Paper comparison services."""

from __future__ import annotations

import sqlite3


class ResearchServices:
    def __init__(self, controller, market, live):
        self.errors = {}
        self.cards = self.league = None
        self._closed = False
        try:
            from .decision_cards import DecisionCards

            self.cards = DecisionCards(controller, market, live)
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            self.errors["cards"] = "Разбор решений временно недоступен"
        try:
            from .paper_league import LeagueService

            parameters = getattr(controller, "strategy_preferences", None)
            self.league = LeagueService(
                lambda: controller._config("pro", apply_strategy_parameters=False),
                market,
                controller.data_dir / "paper-league",
                strategy_parameters=parameters.apply if parameters is not None else None,
            )
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            self.errors["league"] = (
                "Хранилище Paper-лиги недоступно. Существующие данные сохранены."
            )

    def require(self, name):
        if self._closed:
            raise ValueError("Приложение закрывается")
        if name not in {"cards", "league"}:
            raise ValueError("Неизвестный раздел исследований")
        service = getattr(self, name)
        if service is None:
            raise ValueError(self.errors.get(name, "Раздел исследований недоступен"))
        return service

    def snapshot(self):
        if self._closed:
            return {"status": "closed", "rows": [], "issues": ["Приложение закрывается"]}
        if self.league is None:
            return {"status": "unavailable", "rows": [], "issues": list(self.errors.values())}
        try:
            result = self.league.snapshot()
            if self.errors:
                result["issues"] = [*result.get("issues", []), *self.errors.values()]
            return result
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            return {
                "status": "unavailable",
                "rows": [],
                "issues": ["Не удалось прочитать состояние Paper-лиги"],
            }

    def shutdown(self):
        self._closed = True
        if self.league is not None:
            try:
                self.league.shutdown()
            except (ValueError, OSError, RuntimeError, sqlite3.Error):
                self.errors["league"] = "Не удалось завершить сохранение Paper-лиги"

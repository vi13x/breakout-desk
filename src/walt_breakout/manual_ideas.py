"""Bounded, expiring manual suggestions. This module cannot execute a trade."""

from __future__ import annotations

import re
import secrets
import threading
import time
from dataclasses import dataclass, replace

from .models import Signal, dec


def _millis():
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class _Idea:
    ident: str
    signal: Signal
    expires_ms: int
    hard_expires_ms: int
    sequence: int
    dismissed: bool = False


class ManualIdeaBook:
    def __init__(self, clock_ms=None, max_items=32, ttl_ms=60_000):
        if clock_ms is not None and not callable(clock_ms):
            raise ValueError("Нужна функция времени")
        if type(max_items) is not int or max_items < 1:
            raise ValueError("Максимум идей должен быть положительным целым числом")
        if type(ttl_ms) is not int or ttl_ms < 1:
            raise ValueError("Срок идеи должен быть положительным целым числом")
        self._clock = clock_ms or _millis
        self.max_items, self.ttl_ms = max_items, ttl_ms
        self._lock = threading.RLock()
        self._ideas: dict[str, _Idea] = {}
        self._keys: dict[str, str] = {}
        self._sequence = 0

    def _now(self):
        value = self._clock()
        if type(value) is not int or value < 0:
            raise ValueError("Некорректное время проверки идеи")
        return value

    @staticmethod
    def _validate(signal, now):
        if not isinstance(signal, Signal) or signal.manual_only is not True:
            raise ValueError("Допускаются только идеи с обязательным ручным выбором")
        if signal.side not in {"long", "short"} or signal.interval not in {"1m", "5m"}:
            raise ValueError("Некорректные сторона или интервал идеи")
        if type(signal.end_ms) is not int or not 0 <= now - signal.end_ms <= 90_000:
            raise ValueError("Идея устарела или содержит будущее время")
        if type(signal.quality) is not int or not 0 <= signal.quality <= 100:
            raise ValueError("Оценка условий должна быть целым числом от 0 до 100")
        if not isinstance(signal.symbol, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}", signal.symbol
        ):
            raise ValueError("Некорректный инструмент идеи")
        if not isinstance(signal.strategy, str) or not re.fullmatch(
            r"[a-z][a-z0-9_]{0,63}", signal.strategy
        ):
            raise ValueError("Некорректная стратегия идеи")
        if (
            not isinstance(signal.explanation, tuple | list)
            or not all(isinstance(line, str) and len(line) <= 500 for line in signal.explanation)
            or len(signal.explanation) > 12
        ):
            raise ValueError("Некорректное пояснение идеи")
        try:
            values = {
                name: dec(getattr(signal, name))
                for name in ("reference", "stop", "target", "level", "atr")
            }
        except (ValueError, TypeError):
            raise ValueError("Некорректные цены идеи") from None
        if min(values.values()) <= 0:
            raise ValueError("Цены и ATR идеи должны быть положительными")
        reference, stop, target = values["reference"], values["stop"], values["target"]
        if not (stop < reference < target if signal.side == "long" else target < reference < stop):
            raise ValueError("Защитные уровни идеи находятся с неверной стороны цены")
        return replace(signal, **values, explanation=tuple(signal.explanation))

    def _cleanup(self, now):
        # Keep a bounded tombstone until this bar's hard expiry, so an expired or
        # dismissed duplicate cannot resurrect itself or extend its original TTL.
        expired = [
            ident
            for ident, idea in self._ideas.items()
            if idea.hard_expires_ms <= now or idea.signal.end_ms > now
        ]
        for ident in expired:
            idea = self._ideas.pop(ident)
            self._keys.pop(idea.signal.key, None)

    @staticmethod
    def _public(idea):
        signal = idea.signal
        return {
            "id": idea.ident,
            "symbol": signal.symbol,
            "side": signal.side,
            "strategy": signal.strategy,
            "quality": signal.quality,
            "reference": str(signal.reference),
            "stop": str(signal.stop),
            "target": str(signal.target),
            "expires_ms": idea.expires_ms,
            "explanation": list(signal.explanation),
            "manual_only": True,
        }

    def offer(self, signal):
        with self._lock:
            now = self._now()
            self._cleanup(now)
            signal = self._validate(signal, now)
            hard_expiry = signal.end_ms + (60_000 if signal.interval == "1m" else 90_000)
            expiry = min(now + self.ttl_ms, hard_expiry)
            if expiry <= now:
                raise ValueError("Срок ручной идеи истёк")
            existing = self._ideas.get(self._keys.get(signal.key))
            if existing is not None:
                if existing.dismissed or existing.expires_ms <= now:
                    raise ValueError("Эта идея уже отклонена или истекла")
                idea = replace(existing, signal=signal, expires_ms=min(existing.expires_ms, expiry))
            else:
                if len(self._ideas) >= self.max_items:
                    oldest = min(self._ideas.values(), key=lambda item: item.sequence)
                    self._ideas.pop(oldest.ident)
                    self._keys.pop(oldest.signal.key, None)
                self._sequence += 1
                ident = secrets.token_urlsafe(18)
                while ident in self._ideas:
                    ident = secrets.token_urlsafe(18)
                idea = _Idea(ident, signal, expiry, hard_expiry, self._sequence)
            self._ideas[idea.ident] = idea
            self._keys[signal.key] = idea.ident
            return self._public(idea)

    def list(self, limit=3):
        if type(limit) is not int or limit < 0:
            raise ValueError("Число отображаемых идей должно быть неотрицательным целым")
        with self._lock:
            now = self._now()
            self._cleanup(now)
            ideas = [
                idea
                for idea in self._ideas.values()
                if not idea.dismissed and idea.expires_ms > now
            ]
            ideas.sort(
                key=lambda idea: (idea.signal.quality, idea.signal.end_ms, idea.sequence),
                reverse=True,
            )
            return [self._public(idea) for idea in ideas[: min(limit, self.max_items)]]

    def get(self, ident):
        with self._lock:
            now = self._now()
            self._cleanup(now)
            idea = self._ideas.get(ident) if isinstance(ident, str) else None
            if idea is None or idea.dismissed or idea.expires_ms <= now:
                raise ValueError("Ручная идея недоступна или устарела; нужен новый анализ")
            return replace(idea.signal, explanation=tuple(idea.signal.explanation))

    def discard(self, ident):
        with self._lock:
            self._cleanup(self._now())
            idea = self._ideas.get(ident) if isinstance(ident, str) else None
            if idea is not None:
                self._ideas[ident] = replace(idea, dismissed=True)

    def clear(self):
        with self._lock:
            self._ideas.clear()
            self._keys.clear()

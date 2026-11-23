"""Immutable policy evidence for an opening; no credentials or execution calls."""

from __future__ import annotations

import copy
import hashlib
import json
import re

from .models import dec, jsonable


def policy_context(value):
    if not isinstance(value, dict) or set(value) - {"revision", "profile_id", "fingerprint"}:
        raise ValueError("Некорректная версия политики риска")
    revision, profile, fingerprint = (
        value.get("revision"),
        value.get("profile_id"),
        value.get("fingerprint"),
    )
    if type(revision) is not int or revision < 0:
        raise ValueError("Некорректная версия политики риска")
    if not isinstance(profile, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", profile):
        raise ValueError("Некорректный профиль риска")
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise ValueError("Некорректный отпечаток политики риска")
    return {"revision": revision, "profile_id": profile, "fingerprint": fingerprint}


def capture_position_policy(config, context=None):
    risk = jsonable(config.risk)
    fingerprint = hashlib.sha256(json.dumps(risk, sort_keys=True).encode()).hexdigest()
    return {
        "version": 1,
        "risk": risk,
        "risk_fingerprint": fingerprint,
        "strategy_mode": config.strategy.mode,
        "context": policy_context(context) if context is not None else None,
    }


def recorded_position_policy(summary):
    """Return None for legacy/malformed evidence; never guess a historical policy."""
    value = summary.get("position_policy") if isinstance(summary, dict) else None
    if not isinstance(value, dict) or value.get("version") != 1:
        return None
    risk = value.get("risk")
    if not isinstance(risk, dict):
        return None
    try:
        hold = risk["max_hold_minutes"]
        if type(hold) is not int or not 1 <= hold <= 1440:
            return None
        for key in ("capital_limit", "per_trade_pct", "total_risk_pct", "max_drawdown_pct"):
            if dec(risk[key]) <= 0:
                return None
        fingerprint = hashlib.sha256(json.dumps(risk, sort_keys=True).encode()).hexdigest()
        if fingerprint != value.get("risk_fingerprint"):
            return None
        if value.get("context") is not None:
            policy_context(value["context"])
    except (ValueError, TypeError, KeyError):
        return None
    return copy.deepcopy(value)

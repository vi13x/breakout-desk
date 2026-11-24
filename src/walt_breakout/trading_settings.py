"""Versioned risk profiles with explicit recovery and optimistic revision checks."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from .risk_profiles import (
    DECIMAL_LIMITS,
    INTEGER_LIMITS,
    PROFILE_IDS,
    PROFILE_NAMES,
    RISK_FIELDS,
    RISK_LABELS,
    _decimal_setting,
    default_policy,
    legacy_default_policy,
    position_limit,
    profile_defaults,
    profile_id,
    validate_policy,
)
from .store import ProcessLock
from .strategy_catalog import STRATEGY_MODES

__all__ = [
    "DECIMAL_LIMITS",
    "INTEGER_LIMITS",
    "RISK_LABELS",
    "STRATEGY_MODES",
    "PolicyError",
    "PolicyConflict",
    "TradingSettingsStore",
    "default_policy",
    "position_limit",
    "validate_policy",
]
MAX_BYTES = 131_072


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate policy field")
        result[key] = value
    return result


class PolicyError(ValueError):
    def __init__(
        self,
        message="Настройки риска повреждены. Восстановите их явно перед торговлей",
        *,
        fingerprint=None,
    ):
        super().__init__(message)
        self.fingerprint = fingerprint


class PolicyConflict(ValueError):
    pass


def _revision(value):
    if type(value) is not int or not 0 <= value < 2**53 - 1:
        raise ValueError("Некорректная версия настроек риска")
    return value


def _defaults(capital_limit="5"):
    return {
        "version": 3,
        "revision": 0,
        "profile_id": "low",
        "strategy_mode": "auto_adaptive",
        "capital_limit": capital_limit,
        "profiles": {
            identifier: profile_defaults(identifier, capital_limit) for identifier in PROFILE_IDS
        },
        "reserve_customized": {identifier: False for identifier in PROFILE_IDS},
        "legacy_migrated": False,
    }


def _flat(document, identifier=None):
    risk = document["profiles"][identifier or document["profile_id"]]
    return {
        "risk": dict(risk),
        "max_positions": risk["max_positions"],
        "strategy_mode": document["strategy_mode"],
        "analysis_interval_seconds": 1,
    }


def _same_risk(left, right):
    return all(Decimal(str(left[name])) == Decimal(str(right[name])) for name in RISK_FIELDS)


def _snapshot(document, *, migration_required=False):
    selected = document["profile_id"]
    return {
        **_flat(document),
        "revision": document["revision"],
        "profile_id": selected,
        "capital_limit": document["capital_limit"],
        "profile_customized": document["reserve_customized"][selected]
        or not _same_risk(
            document["profiles"][selected], profile_defaults(selected, document["capital_limit"])
        ),
        "migration_required": migration_required,
        "legacy_migrated": document["legacy_migrated"],
        "profiles": [
            {
                "id": identifier,
                "name": PROFILE_NAMES[identifier],
                "risk": dict(document["profiles"][identifier]),
                "defaults": profile_defaults(identifier, document["capital_limit"]),
                "reserve_customized": document["reserve_customized"][identifier],
                "customized": document["reserve_customized"][identifier]
                or not _same_risk(
                    document["profiles"][identifier],
                    profile_defaults(identifier, document["capital_limit"]),
                ),
            }
            for identifier in PROFILE_IDS
        ],
    }


class TradingSettingsStore:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.RLock()

    def _bytes(self):
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return None
        except OSError:
            raise PolicyError(
                "Настройки риска недоступны. Торговля запрещена до проверки хранилища"
            ) from None
        fingerprint = hashlib.sha256(raw).hexdigest()
        if len(raw) > MAX_BYTES:
            raise PolicyError(
                "Файл настроек риска превышает допустимый размер", fingerprint=fingerprint
            )
        return raw

    def _read(self):
        raw_bytes = self._bytes()
        if raw_bytes is None:
            return _defaults(), False
        fingerprint = hashlib.sha256(raw_bytes).hexdigest()
        try:
            raw = json.loads(
                raw_bytes,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
                object_pairs_hook=_unique_object,
            )
            if not isinstance(raw, dict):
                raise ValueError()
            version = raw.get("version", 1)
            if type(version) is not int:
                raise ValueError()
            if version in (1, 2):
                value = {key: item for key, item in raw.items() if key != "version"}
                if version == 1 and value.keys() - {"max_positions", "analysis_interval_seconds"}:
                    raise ValueError()
                if version == 2 and (
                    not {"max_positions", "strategy_mode", "risk"} <= value.keys()
                    or not isinstance(value["risk"], dict)
                    or value["risk"].keys() != RISK_FIELDS
                ):
                    raise ValueError()
                policy = validate_policy(value, legacy_default_policy())
                document = _defaults(policy["risk"]["capital_limit"])
                document.update(strategy_mode=policy["strategy_mode"], legacy_migrated=True)
                document["profiles"]["low"] = policy["risk"]
                document["reserve_customized"]["low"] = True
                return document, True
            if version != 3 or raw.keys() != {
                "version",
                "revision",
                "profile_id",
                "strategy_mode",
                "profiles",
                "legacy_migrated",
                "capital_limit",
                "reserve_customized",
            }:
                raise ValueError()
            _revision(raw["revision"])
            profile_id(raw["profile_id"])
            if (
                not isinstance(raw["strategy_mode"], str)
                or raw["strategy_mode"] not in STRATEGY_MODES
                or type(raw["legacy_migrated"]) is not bool
            ):
                raise ValueError()
            profiles = raw["profiles"]
            capital = _decimal_setting("capital_limit", raw["capital_limit"])
            raw["capital_limit"] = capital
            reserves = raw["reserve_customized"]
            if (
                not isinstance(reserves, dict)
                or reserves.keys() != set(PROFILE_IDS)
                or any(type(value) is not bool for value in reserves.values())
            ):
                raise ValueError()
            if not isinstance(profiles, dict) or profiles.keys() != set(PROFILE_IDS):
                raise ValueError()
            for identifier in PROFILE_IDS:
                profile = profiles[identifier]
                if not isinstance(profile, dict):
                    raise ValueError()
                # v3 files predate min_position_quote; fill the neutral default.
                if profile.keys() - {"min_position_quote"} != RISK_FIELDS - {"min_position_quote"}:
                    raise ValueError()
                profile.setdefault("min_position_quote", "0")
                if profile.keys() != RISK_FIELDS:
                    raise ValueError()
                profiles[identifier] = validate_policy(
                    {"risk": profiles[identifier]}, default_policy()
                )["risk"]
                if profiles[identifier]["capital_limit"] != capital:
                    raise ValueError()
                if not reserves[identifier] and Decimal(
                    profiles[identifier]["reserve_quote"]
                ) != Decimal(profile_defaults(identifier, capital)["reserve_quote"]):
                    raise ValueError()
            return raw, False
        except (ValueError, TypeError, UnicodeError, KeyError, RecursionError):
            raise PolicyError(fingerprint=fingerprint) from None

    def get(self):
        with self._lock:
            document, migration_required = self._read()
            return _snapshot(document, migration_required=migration_required)

    snapshot = get

    @contextmanager
    def _writing(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 3
        while True:
            try:
                lock = ProcessLock(self.path.with_name(self.path.name + ".lock"))
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise PolicyConflict(
                        "Настройки риска заняты другим процессом. Повторите действие"
                    ) from None
                time.sleep(0.01)
        try:
            yield
        finally:
            lock.close()

    def _write(self, document):
        temporary = self.path.with_name(self.path.name + "." + uuid4().hex + ".tmp")
        try:
            payload = json.dumps(
                document, ensure_ascii=False, allow_nan=False, sort_keys=True
            ).encode("utf-8")
            if len(payload) > MAX_BYTES:
                raise ValueError("Превышен размер настроек риска")
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _check(document, expected_revision):
        if expected_revision is not None and _revision(expected_revision) != document["revision"]:
            raise PolicyConflict("Настройки риска уже изменились. Обновите их перед сохранением")

    def _update(self, mutate, expected_revision=None, *, require_revision=False):
        if require_revision:
            _revision(expected_revision)
        with self._lock, self._writing():
            document, _ = self._read()
            self._check(document, expected_revision)
            mutate(document)
            document["revision"] += 1
            self._write(document)
            return _snapshot(document)

    def save(self, maximum):
        return self.save_policy({"max_positions": position_limit(maximum)})

    def save_policy(self, values, expected_revision=None):
        def update(document):
            if not isinstance(values, dict):
                raise ValueError("Настройки должны быть объектом")
            self._apply_risk_patch(document, document["profile_id"], values.get("risk", {}))
            policy = validate_policy(values, _flat(document))
            document["strategy_mode"] = policy["strategy_mode"]
            document["profiles"][document["profile_id"]] = policy["risk"]

        return self._update(update, expected_revision)

    @staticmethod
    def _apply_risk_patch(document, identifier, patch):
        if not isinstance(patch, dict) or patch.keys() - RISK_FIELDS:
            raise ValueError("Неизвестное поле риска")
        if "capital_limit" in patch:
            capital = _decimal_setting("capital_limit", patch["capital_limit"])
            document["capital_limit"] = capital
            for name in PROFILE_IDS:
                document["profiles"][name]["capital_limit"] = capital
                if not document["reserve_customized"][name]:
                    document["profiles"][name]["reserve_quote"] = profile_defaults(name, capital)[
                        "reserve_quote"
                    ]
        if "reserve_quote" in patch:
            document["reserve_customized"][identifier] = True
        document["profiles"][identifier] = validate_policy(
            {"risk": patch}, _flat(document, identifier)
        )["risk"]
        for name in PROFILE_IDS:
            validate_policy({"risk": document["profiles"][name]}, default_policy())

    def select_profile(self, identifier, expected_revision):
        identifier = profile_id(identifier)
        return self._update(
            lambda document: document.update(profile_id=identifier),
            expected_revision,
            require_revision=True,
        )

    def save_profile(self, identifier, patch, expected_revision):
        identifier = profile_id(identifier)
        if not isinstance(patch, dict) or patch.keys() != {"risk"}:
            raise ValueError("Изменение профиля должно содержать только объект risk")

        def update(document):
            self._apply_risk_patch(document, identifier, patch["risk"])

        return self._update(update, expected_revision, require_revision=True)

    def reset_profile(self, identifier, expected_revision):
        identifier = profile_id(identifier)

        def update(document):
            document["profiles"][identifier] = profile_defaults(
                identifier, document["capital_limit"]
            )
            document["reserve_customized"][identifier] = False

        return self._update(update, expected_revision, require_revision=True)

    def reset_all(self, expected_revision):
        def update(document):
            revision = document["revision"]
            capital = document["capital_limit"]
            document.clear()
            document.update(_defaults(capital), revision=revision)

        return self._update(update, expected_revision, require_revision=True)

    def recover_defaults(self, expected_fingerprint):
        if (
            not isinstance(expected_fingerprint, str)
            or not len(expected_fingerprint) == 64
            or any(c not in "0123456789abcdef" for c in expected_fingerprint)
        ):
            raise ValueError("Сначала проверьте повреждённое хранилище риска")
        with self._lock, self._writing():
            try:
                self._read()
            except PolicyError as error:
                if error.fingerprint != expected_fingerprint:
                    raise PolicyConflict(
                        "Хранилище изменилось после проверки. Восстановление отменено"
                    ) from None
            else:
                raise PolicyConflict("Хранилище уже корректно. Восстановление не требуется")
            raw = self.path.read_bytes()
            if len(raw) > MAX_BYTES:
                raise PolicyError("Для слишком большого файла требуется отдельное восстановление")
            backup = self.path.with_name(self.path.name + ".rejected-" + uuid4().hex + ".bak")
            descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(raw)
            document = _defaults()
            # Recovery must not reuse an ordinary revision from a rejected file
            # (a stale editor with revision 1 must remain stale after recovery).
            document["revision"] = time.time_ns() // 1_000_000
            self._write(document)
            return _snapshot(document)

    def apply(self, config):
        policy = self.get()
        risk_values = {
            name: Decimal(value) if name in DECIMAL_LIMITS else value
            for name, value in policy["risk"].items()
        }
        return replace(
            config,
            ledger_identity=config.ledger_identity or config.state_identity,
            risk=replace(config.risk, leverage=1, **risk_values),
            strategy=replace(config.strategy, mode=policy["strategy_mode"]),
        )

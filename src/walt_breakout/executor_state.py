"""Durable, grant-bound permission for a single managed trading executor."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path
from uuid import uuid4

from .store import ProcessLock


def policy_fingerprint(policy):
    value = {
        name: policy[name]
        for name in (
            "profile_id",
            "revision",
            "risk",
            "strategy_mode",
            "strategy_parameters",
            "advanced_parameters",
            "algorithm_version",
        )
        if name in policy
    }
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class ExecutorState:
    def __init__(self, path, *, secret_store=None):
        self.path = Path(path)
        self._lock = threading.RLock()
        if secret_store is None:
            from .secret_store import SecretStore

            secret_store = SecretStore(self.path.with_suffix(".approval-secret.json"))
        self.secrets = secret_store

    def _key(self, *, create=False):
        value = self.secrets.load() or {}
        if value and (
            not isinstance(value, dict)
            or set(value) != {"key", "generation"}
            or not isinstance(value["key"], str)
            or len(value["key"]) != 64
            or not isinstance(value["generation"], str)
            or len(value["generation"]) != 32
        ):
            raise ValueError("Ключ разрешения повреждён")
        if value:
            try:
                if (
                    len(bytes.fromhex(value["key"])) != 32
                    or len(bytes.fromhex(value["generation"])) != 16
                ):
                    raise ValueError("Некорректная длина ключа")
            except ValueError:
                raise ValueError("Ключ разрешения повреждён") from None
        if not value and create:
            value = {"key": secrets.token_hex(32), "generation": secrets.token_hex(16)}
            self.secrets.save(value)
        return value

    def _receipt_valid(self, receipt):
        try:
            key = self._key()
            unsigned = {k: v for k, v in receipt.items() if k != "signature"}
            signature = hmac.new(
                bytes.fromhex(key["key"]),
                json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode(),
                hashlib.sha256,
            ).hexdigest()
            return receipt["generation"] == key["generation"] and hmac.compare_digest(
                receipt["signature"], signature
            )
        except (ValueError, KeyError, TypeError, OSError, RuntimeError):
            return False

    def _read(self):
        if not self.path.exists():
            return {
                "version": 1,
                "revision": 0,
                "role": "executor",
                "auto_resume": True,
                "authorization": None,
                "message": "Первый запуск требует подтверждения",
            }
        if self.path.stat().st_size > 16384:
            raise ValueError("Настройки исполнителя повреждены")

        def unique(pairs):
            result = {}
            for key, item in pairs:
                if key in result:
                    raise ValueError("Повторяющиеся поля настроек исполнителя")
                result[key] = item
            return result

        value = json.loads(self.path.read_text(encoding="utf-8"), object_pairs_hook=unique)
        if (
            not isinstance(value, dict)
            or set(value)
            != {"version", "revision", "role", "auto_resume", "authorization", "message"}
            or value.get("version") != 1
            or type(value.get("revision")) is not int
            or value["revision"] < 0
            or value.get("role") not in {"executor", "controller", "retired"}
            or type(value.get("auto_resume")) is not bool
            or not isinstance(value.get("authorization"), dict | type(None))
        ):
            raise ValueError("Настройки исполнителя повреждены")
        receipt = value.get("authorization")
        if receipt is not None and (
            set(receipt) != {"policy", "grant", "approved_ms", "generation", "signature"}
            or not isinstance(receipt["policy"], str)
            or len(receipt["policy"]) != 64
            or not isinstance(receipt["grant"], str)
            or not 16 <= len(receipt["grant"]) <= 256
            or type(receipt["approved_ms"]) is not int
            or not isinstance(receipt["signature"], str)
            or len(receipt["signature"]) != 64
            or not isinstance(receipt["generation"], str)
            or len(receipt["generation"]) != 32
        ):
            raise ValueError("Разрешение автопродолжения повреждено")
        return value

    def _write(self, value):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + "." + uuid4().hex + ".tmp")
        try:
            with temporary.open("x", encoding="utf-8") as handle:
                if os.name != "nt":
                    temporary.chmod(0o600)
                json.dump(value, handle, ensure_ascii=False, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def _change(self, update, revision=None):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock = ProcessLock(self.path.with_suffix(".policy-lock"))
            try:
                state = self._read()
                if revision is not None and (
                    type(revision) is not int or revision != state["revision"]
                ):
                    raise ValueError("Настройки исполнителя изменились; обновите состояние")
                state.update(update)
                if "authorization" in update and update["authorization"] is None:
                    key = self._key()
                    if key:
                        key["generation"] = secrets.token_hex(16)
                        self.secrets.save(key)
                state["revision"] += 1
                self._write(state)
                return copy.deepcopy(state)
            finally:
                lock.close()

    def raw(self):
        with self._lock:
            return copy.deepcopy(self._read())

    def snapshot(self, *, secure_available=False):
        try:
            state = self.raw()
            receipt = state.pop("authorization")
            verified = bool(receipt and self._receipt_valid(receipt))
            secure_available = secure_available and self.secrets.status()["auto_resume_available"]
            return {
                **state,
                "authorized": verified,
                "resume_available": secure_available,
                "status": "ready" if state["role"] == "executor" else state["role"],
            }
        except (ValueError, OSError, RuntimeError, TypeError, KeyError):
            return {
                "role": "blocked",
                "status": "corrupt",
                "revision": None,
                "auto_resume": False,
                "authorized": False,
                "resume_available": False,
                "message": "Настройки исполнителя повреждены. Новые входы запрещены.",
            }

    def configure(self, values, revision):
        if (
            not isinstance(values, dict)
            or set(values) != {"auto_resume"}
            or type(values["auto_resume"]) is not bool
        ):
            raise ValueError("Некорректные настройки автопродолжения")
        return self._change(
            {
                "auto_resume": values["auto_resume"],
                "authorization": None,
                "message": "Изменения вступят в силу после явного запуска",
            },
            revision,
        )

    def authorize(self, policy, grant):
        if not isinstance(grant, str) or not 16 <= len(grant) <= 256:
            return self.invalidate("Нет подтверждённой привязки авторизации для автопродолжения")
        if self.raw()["role"] != "executor":
            raise ValueError("Это устройство не является исполнителем")
        key = self._key(create=True)
        receipt = {
            "policy": policy_fingerprint(policy),
            "grant": grant,
            "approved_ms": time.time_ns() // 1_000_000,
            "generation": key["generation"],
        }
        receipt["signature"] = hmac.new(
            bytes.fromhex(key["key"]),
            json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode(),
            hashlib.sha256,
        ).hexdigest()
        return self._change(
            {
                "authorization": receipt,
                "message": "Запуск подтверждён для текущего риска и авторизации",
            }
        )

    def invalidate(self, message="Нужен новый явный запуск"):
        return self._change({"authorization": None, "message": message})

    def resume_allowed(self, policy, grant, *, secure_available):
        try:
            state = self.raw()
            receipt = state.get("authorization")
            return bool(
                secure_available
                and self.secrets.status()["auto_resume_available"]
                and state["role"] == "executor"
                and state["auto_resume"]
                and receipt
                and receipt["policy"] == policy_fingerprint(policy)
                and isinstance(grant, str)
                and receipt["grant"] == grant
                and self._receipt_valid(receipt)
            )
        except (ValueError, OSError, RuntimeError, TypeError, KeyError):
            return False

    def retire(self):
        return self._change(
            {
                "role": "retired",
                "authorization": None,
                "auto_resume": False,
                "message": "Исполнитель остановлен для передачи управления",
            }
        )

    def set_controller(self):
        return self._change(
            {
                "role": "controller",
                "authorization": None,
                "auto_resume": False,
                "message": "Устройство работает как пульт",
            }
        )

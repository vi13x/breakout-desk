"""Pinned TLS control clients; wallet credentials never leave the executor."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import ssl
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from .api_security import safe_origin


def _fingerprint(value):
    if not isinstance(value, str):
        raise ValueError("Нужен SHA-256 отпечаток сертификата исполнителя")
    result = value.replace(":", "").lower()
    if not re.fullmatch(r"[a-f0-9]{64}", result):
        raise ValueError("Проверьте SHA-256 отпечаток сертификата")
    return result


def tls_server_context(directory, origin):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    from .secret_store import SecretStore

    origin = safe_origin(origin)
    hostname = urlsplit(origin).hostname
    root = Path(directory) / "transport"
    root.mkdir(parents=True, exist_ok=True)
    store = SecretStore(root / "server-identity.json")
    saved = store.load() or {}
    if saved:
        if set(saved) != {"private_key_pem", "certificate_pem", "hostname"}:
            raise ValueError("Идентичность сервера повреждена; автоматическая замена запрещена")
        cert = x509.load_pem_x509_certificate(saved["certificate_pem"].encode("ascii"))
        if saved["hostname"] != hostname or cert.not_valid_after_utc <= datetime.now(UTC):
            raise ValueError("Адрес или срок сертификата изменился. Требуется новое сопряжение")
    else:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Breakout Desk executor")])
        import ipaddress

        try:
            alternative = x509.IPAddress(ipaddress.ip_address(hostname))
        except ValueError:
            alternative = x509.DNSName(hostname)
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=2))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName([alternative]), critical=False)
            .sign(key, hashes.SHA256())
        )
        saved = {
            "hostname": hostname,
            "private_key_pem": key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode("ascii"),
            "certificate_pem": cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        }
        store.save(saved)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    _load_server_identity(context, root, saved)
    fingerprint = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()
    return context, fingerprint


def _load_server_identity(context, root, saved):
    if os.name != "nt":
        if not hasattr(os, "memfd_create") or not Path("/proc/self/fd").is_dir():
            raise ValueError("Для TLS нужен Linux с поддержкой защищённых дескрипторов памяти")
        descriptors = []
        try:
            for field in ("certificate_pem", "private_key_pem"):
                descriptor = os.memfd_create("breakout-tls", getattr(os, "MFD_CLOEXEC", 0))
                descriptors.append(descriptor)
                data = saved[field].encode("ascii")
                if os.write(descriptor, data) != len(data):
                    raise OSError("Не удалось загрузить идентичность TLS в память")
                os.lseek(descriptor, 0, os.SEEK_SET)
            context.load_cert_chain(*(f"/proc/self/fd/{descriptor}" for descriptor in descriptors))
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
        return
    temporary = root / ("tls-" + uuid4().hex)
    temporary.mkdir(mode=0o700 if os.name != "nt" else 0o777)
    certificate, private = temporary / "cert.pem", temporary / "key.pem"
    try:
        for path, value in (
            (certificate, saved["certificate_pem"]),
            (private, saved["private_key_pem"]),
        ):
            with path.open("x", encoding="ascii") as handle:
                if os.name != "nt":
                    path.chmod(0o600)
                handle.write(value)
        context.load_cert_chain(certificate, private)
    finally:
        certificate.unlink(missing_ok=True)
        private.unlink(missing_ok=True)
        temporary.rmdir()


class PinnedClient:
    def __init__(self, origin, fingerprint, *, token=None, connection_factory=None):
        self.origin, self.fingerprint = safe_origin(origin), _fingerprint(fingerprint)
        self.token = token
        parsed = urlsplit(self.origin)
        self.host, self.port = parsed.hostname, parsed.port or 443
        self.connection_factory = connection_factory or http.client.HTTPSConnection

    def _connect(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        # The complete DER certificate is verified against an out-of-band fingerprint
        # BEFORE any code, credential or application request is sent.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = self.connection_factory(self.host, self.port, context=context, timeout=30)
        try:
            connection.connect()
            der = connection.sock.getpeercert(binary_form=True)
            if not hmac.compare_digest(hashlib.sha256(der).hexdigest(), self.fingerprint):
                raise ValueError("Отпечаток исполнителя не совпал. Запрос не отправлен")
            from cryptography import x509

            cert = x509.load_der_x509_certificate(der)
            now = datetime.now(UTC)
            if not cert.not_valid_before_utc <= now < cert.not_valid_after_utc:
                raise ValueError("Сертификат исполнителя ещё не действует или истёк")
            return connection
        except BaseException:
            connection.close()
            raise

    def request(self, path, payload, *, authenticated=True):
        if not path.startswith("/api/v1/") or "?" in path or ".." in path:
            raise ValueError("Недопустимый путь команды")
        connection = self._connect()
        try:
            headers = {
                "Content-Type": "application/json",
                "Origin": self.origin,
                "X-Breakout-Request": secrets.token_urlsafe(24),
            }
            if authenticated:
                if not isinstance(self.token, str) or not self.token:
                    raise ValueError("Нужно сопряжение с исполнителем")
                headers["Authorization"] = "Bearer " + self.token
            connection.request("POST", path, json.dumps(payload).encode("utf-8"), headers)
            response = connection.getresponse()
            body = response.read(8_000_001)
            if len(body) > 8_000_000:
                raise ValueError("Ответ исполнителя слишком большой")
            result = json.loads(body)
            if not isinstance(result, dict):
                raise ValueError("Некорректный ответ исполнителя")
            if response.status >= 400:
                raise ValueError(result.get("message", "Исполнитель отклонил запрос"))
            return result
        except (OSError, ssl.SSLError, ValueError) as exc:
            if isinstance(exc, ValueError):
                raise
            raise RuntimeError(
                "Связь с исполнителем прервана. Операцию не повторяем автоматически"
            ) from None
        finally:
            connection.close()

    def pair(self, code, label):
        result = self.request("/api/v1/pair", {"code": code, "label": label}, authenticated=False)
        value = result.get("result")
        if (
            result.get("ok") is not True
            or not isinstance(value, dict)
            or not isinstance(value.get("access_token"), str)
        ):
            raise ValueError("Не получено разрешение пульта")
        self.token = value["access_token"]
        return value

    def invoke(self, method, arguments):
        from .api_server import METHODS

        if method not in METHODS:
            raise ValueError("Команда пульта недоступна")
        return self.request("/api/v1/rpc/" + method, {"args": list(arguments)})


class ControllerProxy:
    """Only the explicit command registry is forwarded, without remote reflection."""

    def __init__(self, client):
        self.client = client

    def __getattr__(self, name):
        from .api_server import LOCAL_ONLY, METHODS

        if name.startswith("_") or name not in METHODS or name in LOCAL_ONLY:
            raise AttributeError(name)
        return lambda *arguments: self.client.invoke(name, arguments)


class RemoteConnection:
    def __init__(self, path):
        from .secret_store import SecretStore

        self.store = SecretStore(path)
        self._lock = threading.RLock()
        self._client = None

    def connect(self, origin, fingerprint, code, label="Windows пульт"):
        client = PinnedClient(origin, fingerprint)
        result = client.pair(code, label)
        saved = {
            "origin": client.origin,
            "fingerprint": client.fingerprint,
            "access_token": client.token,
            "device_id": result["device_id"],
            "expires_ms": result["expires_ms"],
        }
        with self._lock:
            self.store.save(saved)
            self._client = client
        return ControllerProxy(client)

    def restore(self):
        with self._lock:
            saved = self.store.load() or {}
            if not saved:
                return None
            if set(saved) != {"origin", "fingerprint", "access_token", "device_id", "expires_ms"}:
                raise ValueError("Настройки пульта повреждены")
            if saved["expires_ms"] <= datetime.now(UTC).timestamp() * 1000:
                raise ValueError("Разрешение пульта истекло; подключите устройство заново")
            self._client = PinnedClient(
                saved["origin"], saved["fingerprint"], token=saved["access_token"]
            )
            return ControllerProxy(self._client)

    def clear(self):
        with self._lock:
            self._client = None
            self.store.delete()

"""Go owns public ingress and external egress; Python is a private command worker."""

from __future__ import annotations

import argparse
import secrets
import signal
import threading
from urllib.parse import urlsplit

from .api_server import ApiServer
from .go_transport import GoRuntime, activate, deactivate


class GoApiServer:
    def __init__(
        self,
        backend,
        *,
        host="127.0.0.1",
        port=0,
        public_origin="",
        binary=None,
        runtime_factory=None,
        **kwargs,
    ):
        if host not in {"127.0.0.1", "localhost"} or kwargs.get("ssl_context") is not None:
            raise ValueError("Go-шлюз запускается локально; внешний HTTPS завершается перед ним")
        self._token = secrets.token_urlsafe(32)
        self.private = ApiServer(backend, internal_token=self._token)
        self.application = self.private.application
        self.ssl_context = None
        self.fingerprint = None
        self.runtime = (runtime_factory or GoRuntime)(
            self.private.origin,
            backend_token=self._token,
            host="127.0.0.1",
            port=port,
            public_origin=public_origin,
            binary=binary,
        )
        self.origin = self.private.origin
        self._closed = False

    def start(self):
        try:
            self.runtime.start()
            self.origin = self.runtime.frontend_url
            self.private.origin = self.origin
            self.application.origin = self.origin
            self.application.authority = urlsplit(self.origin).netloc
            self.private.start()
            activate(self.runtime)
            return self
        except Exception:
            self.close()
            raise

    def launch_url(self):
        return self.private.launch_url()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.private.close()
        finally:
            self.runtime.close()
            deactivate(self.runtime)


def main(argv=None):
    from .desktop_core import DesktopController
    from .store import ProcessLock
    from .terminal import TerminalApi

    parser = argparse.ArgumentParser(
        description="Breakout Desk: локальный Go-сервер и Telegram Mini App"
    )
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--data-dir")
    parser.add_argument("--gateway-bin")
    parser.add_argument(
        "--public-origin", default="", help="HTTPS-адрес после внешнего reverse proxy"
    )
    args = parser.parse_args(argv)
    if args.host not in {"127.0.0.1", "localhost"}:
        parser.error(
            "Сетевой модуль принимает локальные соединения; внешний доступ требует HTTPS proxy"
        )
    if not 0 <= args.port <= 65535:
        parser.error("Некорректный порт")
    controller = DesktopController(data_dir=args.data_dir)
    owner = ProcessLock(controller.data_dir / ".runtime-owner.lock")
    api = server = None
    try:
        api = TerminalApi(controller=controller)
        server = GoApiServer(
            api, port=args.port, public_origin=args.public_origin, binary=args.gateway_bin
        ).start()
        api._public_server = server
        api._start_market()
        print("Breakout Desk: Go-сервер " + server.origin)
        print("Mini App: " + server.runtime.miniapp_url)
        stopped = threading.Event()
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda *_: stopped.set())
        while not stopped.wait(1):
            pass
    finally:
        try:
            if api is not None:
                api._shutdown()
        finally:
            try:
                if server is not None:
                    server.close()
            finally:
                owner.close()


if __name__ == "__main__":
    main()

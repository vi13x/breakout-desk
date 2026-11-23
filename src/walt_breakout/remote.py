"""Run a single owner-only Telegram executor with the same approved resume policy."""

from __future__ import annotations

import argparse
import os
import signal
import threading

from .desktop_core import DesktopController
from .go_server import GoApiServer
from .store import ProcessLock
from .terminal import TerminalApi


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", help="Project containing config/, data/ and logs/")
    parser.add_argument("--data-dir", help="Private state directory")
    parser.add_argument(
        "--miniapp-origin", default="", help="Public HTTPS origin after a reverse proxy"
    )
    parser.add_argument("--gateway-bin", help="Go gateway executable")
    args = parser.parse_args(argv)
    controller = DesktopController(args.project_root, data_dir=args.data_dir)
    saved = controller.load_settings()
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or saved.get("token", "")
    owner = os.environ.get("TELEGRAM_CHAT_ID") or saved.get("chat_id", "")
    if not token or not owner:
        parser.error("Set TELEGRAM_BOT_TOKEN and your numeric private TELEGRAM_CHAT_ID")
    lease = ProcessLock(controller.data_dir / ".runtime-owner.lock")
    api = server = None
    stopped = threading.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: stopped.set())
    try:
        api = TerminalApi(controller=controller)
        api._session_token = token
        server = GoApiServer(
            api, public_origin=args.miniapp_origin, binary=args.gateway_bin
        ).start()
        api._public_server = server
        api._start_market()
        result = api.telegram_control(True, owner)
        if not result["ok"]:
            parser.error(result["message"])
        print("Telegram panel started. Trading requires the current owner-approved policy.")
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
                lease.close()


if __name__ == "__main__":
    main()

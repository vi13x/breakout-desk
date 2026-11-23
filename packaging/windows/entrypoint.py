def verify_native_windowed():
    """Exercise real loopback startup with an inert backend and no actual UI."""
    import hashlib
    import http.client
    import json
    import shutil
    import sys
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace
    from urllib.parse import urlsplit
    from uuid import uuid4

    from walt_breakout.app_paths import AppPaths
    from walt_breakout.go_server import GoApiServer
    from walt_breakout.native_app import NativeApplication, parse_arguments

    if getattr(sys, "frozen", False):
        helper = Path(sys._MEIPASS) / "bin" / "breakout-gateway.exe"
    else:
        helper = Path(__file__).resolve().parents[2] / "network/bin/breakout-gateway.exe"
    build = json.loads(
        helper.with_name(helper.name + ".build.json").read_text(encoding="utf-8-sig")
    )
    assert build["go_version"] == "go1.27.4" and build["cgo_enabled"] is False
    assert hashlib.sha256(helper.read_bytes()).hexdigest() == build["sha256"]

    class Backend:
        starts = stops = 0

        def _start_market(self):
            self.starts += 1

        def _shutdown(self):
            self.stops += 1

        def get_state(self):
            return {"ok": True, "result": {"frozen_inert_verification": True}}

    class Event:
        def __iadd__(self, handler):
            return self

    class View:
        requests = 0
        httpx_go_probe = False

        def request(self, path, headers=None):
            connection = http.client.HTTPConnection(
                self.address.hostname, self.address.port, timeout=5
            )
            try:
                connection.request("GET", path, headers=headers or {})
                response = connection.getresponse()
                content = response.read()
                self.requests += 1
                return response.status, response.headers, content
            finally:
                connection.close()

        def create_window(self, title, url, **options):
            self.address = urlsplit(url)
            status, headers, _ = self.request(self.address.path)
            assert status == 303
            self.cookie = headers["Set-Cookie"].split(";", 1)[0]
            status, _, content = self.request("/", {"Cookie": self.cookie})
            assert status == 200 and b"<!doctype html>" in content.lower()
            return SimpleNamespace(events=SimpleNamespace(closed=Event()))

        def start(self, callback, **options):
            callback()
            status, _, content = self.request("/api/v1/state", {"Cookie": self.cookie})
            assert status == 200 and b'"frozen_inert_verification":true' in content

            async def probe_go_httpx():
                import httpx2

                from walt_breakout.go_transport import httpx_transport_options

                async with httpx2.AsyncClient(**httpx_transport_options(), timeout=5) as client:
                    # The Go allowlist rejects this hostname before DNS or TLS.
                    # A real local HTTP hop is still required to receive its 403.
                    response = await client.get("https://example.invalid/")
                    assert response.status_code == 403 and response.json()["ok"] is False

            import asyncio

            asyncio.run(probe_go_httpx())
            self.httpx_go_probe = True

    backend, view = Backend(), View()
    original_streams = sys.stdout, sys.stderr
    temporary_root = Path(tempfile.gettempdir()).resolve()
    temporary = temporary_root / ("bdv-" + uuid4().hex[:12])
    temporary.mkdir()
    try:
        paths = AppPaths.create(data_dir=temporary)
        application = NativeApplication(
            parse_arguments(["--gateway-bin", str(helper)]),
            paths=paths,
            view=view,
            backend_factory=lambda _: backend,
            discovery_roots=[],
        )
        try:
            sys.stdout = sys.stderr = None
            assert application.run() == 0
            assert backend.starts == backend.stops == 1
            assert isinstance(application.server, GoApiServer)
            assert application.server.private._thread is not None
            assert not application.server.private._thread.is_alive()
            assert application.server.runtime.process.poll() == 0
        finally:
            sys.stdout, sys.stderr = original_streams
    finally:
        assert temporary.resolve().parent == temporary_root
        shutil.rmtree(temporary)
    return {
        "ok": True,
        "loopback_http_requests": view.requests + 1,
        "desktop_http_requests": view.requests,
        "httpx_go_loopback_probe": view.httpx_go_probe,
        "external_network_calls": 0,
        "actual_ui_opened": False,
        "backend": "inert_fake",
        "streams": "stdout_stderr_none",
        "network_engine": "go",
        "go_version": build["go_version"],
        "go_helper_sha256": build["sha256"],
        "go_child_closed": True,
    }


if __name__ == "__main__":
    import sys

    if "--verify-resources" in sys.argv:
        import argparse
        import importlib
        import json
        from pathlib import Path

        parser = argparse.ArgumentParser()
        parser.add_argument("--verify-resources", action="store_true")
        parser.add_argument("--verify-output", required=True)
        arguments = parser.parse_args()
        report = {"ok": False, "external_network_calls": 0, "user_data_opened": False}
        try:
            from walt_breakout import __version__
            from walt_breakout.app_paths import resource_path, ui_path
            from walt_breakout.config import load_config

            for name in (
                "paper.toml",
                "paper-pro.toml",
                "paper-isolated.toml",
                "paper-catalog.toml",
            ):
                load_config(resource_path("config/" + name))
            for name in ("index.html", "app.js", "decision_league.js", "product_ui.js"):
                assert (ui_path() / name).is_file(), name
            for name in (
                "walt_mcp",
                "api_server",
                "go_server",
                "go_transport",
                "secret_store",
                "native_app",
            ):
                importlib.import_module("walt_breakout." + name)
            for name in (
                "mcp",
                "mcp.client.auth",
                "mcp.client.streamable_http",
                "httpx2",
                "cryptography.hazmat.primitives.ciphers.aead",
                "webview",
                "webview.platforms.edgechromium",
            ):
                importlib.import_module(name)
            report["native_windowed_smoke"] = verify_native_windowed()
            report["sdk_and_server_imports"] = True
            report.update(ok=True, version=__version__, frozen=bool(getattr(sys, "frozen", False)))
        except Exception as error:
            report["error_class"] = type(error).__name__
        Path(arguments.verify_output).write_text(json.dumps(report, indent=2), encoding="utf-8")
        raise SystemExit(0 if report["ok"] else 1)
    else:
        from walt_breakout.terminal import main

        main()

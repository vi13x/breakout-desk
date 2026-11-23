# Offline build: run only after installing the pinned build tools separately.
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

project = Path(SPECPATH).resolve().parents[1]
assets = collect_data_files("walt_breakout", includes=["ui/*", "resources/config/*", "resources/assets/*"])
go_helper = project / "network/bin/breakout-gateway.exe"
go_manifest = go_helper.with_name(go_helper.name + ".build.json")
if not go_helper.is_file() or not go_manifest.is_file():
    raise RuntimeError("Build the pinned Go network helper before freezing the application")
assets += [(str(go_manifest), "bin")]
assets += [(str(item), "licenses") for item in (project / "network/licenses").glob("*.txt")]
analysis = Analysis(
    [str(project / "packaging" / "windows" / "entrypoint.py")],
    pathex=[str(project / "src")],
    binaries=[(str(go_helper), "bin")], datas=assets,
    hookspath=[str(project / "packaging/windows/hooks")],
    hiddenimports=collect_submodules("webview.platforms") + ["uvicorn.logging", "uvicorn.loops.asyncio", "uvicorn.protocols.http.h11_impl", "pystray", "pystray._win32", "PIL", "PIL.Image"],
    excludes=["pytest", "_pytest", "setuptools", "wheel", "pkg_resources", "distutils", "_distutils_hack", "pip", "pip_audit", "matplotlib"], noarchive=False,
)
archive = PYZ(analysis.pure)
executable = EXE(
    archive, analysis.scripts, [], exclude_binaries=True, name="BreakoutDesk",
    debug=False, bootloader_ignore_signals=False, strip=False, upx=False, console=False,
    icon=str(project / "src/walt_breakout/resources/assets/breakout.ico"),
)
application = COLLECT(executable, analysis.binaries, analysis.datas, strip=False, upx=False, name="BreakoutDesk")

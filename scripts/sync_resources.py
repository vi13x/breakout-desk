"""Keep packaged config resources identical to the canonical ``config/`` tree.

``config/`` is the single source of truth used by the CLI, Docker, packaging and
tests. Setuptools can only ship files that live inside the package, so the same
files are mirrored to ``src/walt_breakout/resources/config``. Run this script
after editing ``config/``; ``--check`` is used by tests and CI to reject drift.
"""

from __future__ import annotations

import argparse
import filecmp
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "config"
TARGET = ROOT / "src" / "walt_breakout" / "resources" / "config"
PATTERNS = ("*.toml", "*.json")


def _files(directory: Path) -> dict[str, Path]:
    return {
        path.name: path
        for pattern in PATTERNS
        for path in sorted(directory.glob(pattern))
        if path.is_file()
    }


def differences() -> list[str]:
    source, target = _files(SOURCE), _files(TARGET)
    problems = []
    for name in sorted(source):
        if name not in target:
            problems.append(f"missing in package: {name}")
        elif not filecmp.cmp(source[name], target[name], shallow=False):
            problems.append(f"content differs: {name}")
    for name in sorted(set(target) - set(source)):
        problems.append(f"not present in config/: {name}")
    return problems


def sync() -> list[str]:
    source, target = _files(SOURCE), _files(TARGET)
    changed = []
    for name, path in source.items():
        destination = target.get(name, TARGET / name)
        if name in target and filecmp.cmp(path, destination, shallow=False):
            continue
        shutil.copyfile(path, destination)
        changed.append(f"copied: {name}")
    for name in sorted(set(target) - set(source)):
        target[name].unlink()
        changed.append(f"removed: {name}")
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="report drift without writing files (exit code 1 on any difference)",
    )
    arguments = parser.parse_args(argv)
    if arguments.check:
        problems = differences()
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1 if problems else 0
    for change in sync():
        print(change)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

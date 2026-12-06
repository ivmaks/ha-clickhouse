#!/usr/bin/env python3
"""Install / remove the ClickHouse shim inside the Home Assistant package.

The shim is a small, marked block appended to
``homeassistant/components/recorder/__init__.py``. It runs before any recorder
code and swaps ``Recorder`` and the query modules for the ClickHouse
implementations (see ``custom_components/recorder_clickhouse/install.py``).

Usage (inside the HA venv or container):

    python scripts/install.py                 # dry-run, shows the diff
    python scripts/install.py --apply         # write the shim (creates a backup)
    python scripts/install.py --uninstall --apply

Re-run after every Home Assistant upgrade: pip replaces the recorder package.
"""

from __future__ import annotations

import argparse
import difflib
import shutil
import sys
from datetime import datetime, UTC
from pathlib import Path

MARK_BEGIN = "# >>> recorder_clickhouse shim >>>"
MARK_END = "# <<< recorder_clickhouse shim <<<"

BLOCK = f"""{MARK_BEGIN}
# Managed by scripts/install.py from https://github.com/ivmaks/ha-clickhouse
import sys as _sys
_config_dir = "/config"
for _i, _arg in enumerate(_sys.argv):
    if _arg == "--config" and _i + 1 < len(_sys.argv):
        _config_dir = _sys.argv[_i + 1]
    elif _arg.startswith("--config="):
        _config_dir = _arg.split("=", 1)[1]
if _config_dir not in _sys.path:
    _sys.path.insert(0, _config_dir)
try:
    from custom_components.recorder_clickhouse.install import install as _install_clickhouse
except Exception:  # noqa: BLE001
    import logging as _logging

    _logging.getLogger(__name__).critical(
        "recorder_clickhouse shim import failed", exc_info=True
    )
else:
    _install_clickhouse()
{MARK_END}
"""


def find_target(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    try:
        from homeassistant.components import recorder  # noqa: PLC0415
    except ImportError:
        sys.exit(
            "homeassistant is not importable. Run this inside the Home Assistant "
            "environment or pass --ha-path <.../components/recorder/__init__.py>"
        )
    return Path(recorder.__file__).resolve()


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def preview(path: Path, before: str, after: str) -> None:
    diff = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=str(path),
        tofile=f"{path} (patched)",
    )
    sys.stdout.writelines(diff)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ha-path", help="path to components/recorder/__init__.py")
    parser.add_argument("--apply", action="store_true", help="write the change")
    parser.add_argument("--uninstall", action="store_true", help="remove the shim")
    args = parser.parse_args()

    target = find_target(args.ha_path)
    if not target.is_file():
        sys.exit(f"not a file: {target}")

    original = read(target)
    installed = MARK_BEGIN in original

    if args.uninstall:
        if not installed:
            print("shim is not installed")
            return 0
        start = original.index(MARK_BEGIN)
        end = original.index(MARK_END) + len(MARK_END)
        patched = (original[:start] + original[end:]).rstrip() + "\n"
        preview(target, original, patched)
        if args.apply:
            backup = target.with_suffix(
                f".py.clickhouse-backup-{datetime.now(UTC):%Y%m%dT%H%M%S}"
            )
            shutil.copy2(target, backup)
            target.write_text(patched, encoding="utf-8")
            print(f"removed shim, backup: {backup}")
        else:
            print("\ndry-run: pass --apply to write")
        return 0

    if installed:
        print("shim already installed")
        return 0

    patched = original.rstrip() + "\n\n" + BLOCK
    preview(target, original, patched)
    if args.apply:
        backup = target.with_suffix(
            f".py.clickhouse-backup-{datetime.now(UTC):%Y%m%dT%H%M%S}"
        )
        shutil.copy2(target, backup)
        target.write_text(patched, encoding="utf-8")
        print(f"installed shim, backup: {backup}")
        print("restart Home Assistant to activate the ClickHouse backend")
    else:
        print("\ndry-run: pass --apply to write")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

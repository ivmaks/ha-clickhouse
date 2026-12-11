#!/usr/bin/env python3
"""Validate that every version reference in the repository agrees.

The release scheme is HA-style CalVer with a backend counter:

    <HA_YEAR>.<HA_MONTH>.<HA_PATCH>.<BACKEND_RELEASE>

Usage:

    python scripts/check_version.py
    python scripts/check_version.py --tag 2026.12.0.1
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_RE = re.compile(r"^(20\d{2})\.(\d{1,2})\.(\d{1,2})\.(\d+)$")
MANIFESTS = (
    ROOT / "custom_components/recorder_clickhouse/manifest.json",
    ROOT / "custom_components/recorder/manifest.json",
)
PYPROJECT = ROOT / "pyproject.toml"
CHANGELOG = ROOT / "CHANGELOG.md"


def collect() -> dict[str, str]:
    """Return the version declared by every file that must carry it."""
    versions = {
        str(path.relative_to(ROOT)): json.loads(path.read_text(encoding="utf-8"))[
            "version"
        ]
        for path in MANIFESTS
    }
    versions[str(PYPROJECT.relative_to(ROOT))] = tomllib.loads(
        PYPROJECT.read_text(encoding="utf-8")
    )["project"]["version"]
    return versions


def main() -> int:
    """Check version consistency, format, changelog and optional tag."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tag",
        help="git tag to compare against; a leading 'v' is ignored",
    )
    args = parser.parse_args()

    versions = collect()
    errors: list[str] = []

    if len(set(versions.values())) != 1:
        errors.append(
            "version mismatch: "
            + ", ".join(f"{name}={value}" for name, value in versions.items())
        )
    version = versions[str(PYPROJECT.relative_to(ROOT))]

    if not VERSION_RE.match(version):
        errors.append(f"{version!r} does not match <year>.<month>.<patch>.<release>")

    if f"## [{version}]" not in CHANGELOG.read_text(encoding="utf-8"):
        errors.append(f"CHANGELOG.md has no '## [{version}]' section")

    if args.tag is not None:
        tag = args.tag.removeprefix("v")
        if tag != version:
            errors.append(f"tag {args.tag!r} does not match version {version!r}")

    for error in errors:
        print(f"error: {error}", file=sys.stderr)
    if errors:
        return 1

    print(f"version OK: {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Cut a release: bump versions, commit, tag. Never pushes.

Usage:

    python scripts/release.py 2026.12.0.1
    python scripts/release.py 2026.12.0.1 --dry-run
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_RE = re.compile(r"^(20\d{2})\.(\d{1,2})\.(\d{1,2})\.(\d+)$")
MANIFESTS = (
    ROOT / "custom_components/recorder_clickhouse/manifest.json",
    ROOT / "custom_components/recorder/manifest.json",
)
PYPROJECT = ROOT / "pyproject.toml"
CHANGELOG = ROOT / "CHANGELOG.md"
CHANGELOG_MARKER = "## [Unreleased]\n"


def run(*command: str) -> str:
    """Run a command from the repository root and return its stdout."""
    print("+", " ".join(command))
    return subprocess.run(
        command, cwd=ROOT, check=True, text=True, capture_output=True
    ).stdout


def git(*args: str) -> str:
    """Run a git command."""
    return run("git", *args)


def set_version(path: Path, version: str) -> None:
    """Write the version into a manifest or pyproject file, keeping formatting."""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        pattern = r'(?m)^(\s*)"version": "[^"]*"(,?)$'
        replacement = rf'\1"version": "{version}"\2'
    else:
        pattern = r'(?m)^version = "[^"]*"$'
        replacement = f'version = "{version}"'
    updated, count = re.subn(pattern, replacement, text, count=1)
    if count != 1:
        raise SystemExit(f"cannot find a version line in {path}")
    path.write_text(updated, encoding="utf-8")


def add_changelog_entry(version: str) -> None:
    """Add an empty release section under [Unreleased] when missing."""
    text = CHANGELOG.read_text(encoding="utf-8")
    if f"## [{version}]" in text:
        print(f"CHANGELOG.md already has {version}")
        return
    if CHANGELOG_MARKER not in text:
        raise SystemExit("CHANGELOG.md has no '## [Unreleased]' section")
    entry = f"{CHANGELOG_MARKER}\n## [{version}] - {date.today().isoformat()}\n"
    CHANGELOG.write_text(text.replace(CHANGELOG_MARKER, entry, 1), encoding="utf-8")


def main() -> int:
    """Validate the tree, bump versions, commit and tag."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="release version, e.g. 2026.12.0.1")
    parser.add_argument("--dry-run", action="store_true", help="print actions only")
    args = parser.parse_args()

    if not VERSION_RE.match(args.version):
        raise SystemExit(
            f"{args.version!r} does not match <year>.<month>.<patch>.<release>"
        )

    if not args.dry_run:
        branch = git("rev-parse", "--abbrev-ref", "HEAD").strip()
        if branch != "main":
            raise SystemExit(f"release from 'main', current branch is {branch!r}")

        status = git("status", "--porcelain").strip()
        if status:
            raise SystemExit("working tree is not clean:\n" + status)

        if git("tag", "--list", args.version).strip():
            raise SystemExit(f"tag {args.version} already exists")

    for path in (*MANIFESTS, PYPROJECT):
        if args.dry_run:
            print(f"would set version {args.version} in {path.relative_to(ROOT)}")
        else:
            set_version(path, args.version)
    if args.dry_run:
        print(f"would add a '## [{args.version}]' section to CHANGELOG.md")
    else:
        add_changelog_entry(args.version)

    if args.dry_run:
        print("dry run: nothing written, committed or tagged")
        return 0

    run(sys.executable, "scripts/check_version.py", "--tag", args.version)
    run(sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", ".")

    git(
        "add",
        *(str(path.relative_to(ROOT)) for path in (*MANIFESTS, PYPROJECT, CHANGELOG)),
    )
    git("commit", "-m", f"chore(release): {args.version}")
    git("tag", "-a", args.version, "-m", args.version)

    print(f"\ntagged {args.version}; publish with:")
    print(f"  git push origin main && git push origin {args.version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

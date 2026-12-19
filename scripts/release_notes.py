#!/usr/bin/env python3
"""Extract one version's section from CHANGELOG.md, for GitHub Release notes.

Usage:
    python3 scripts/release_notes.py v0.4.0 [CHANGELOG.md]

Writes the body of the matching ``## [<version>] - <date>`` section to stdout.
Exits 0 with an empty body (and a GitHub Actions warning on stderr) when the
version has no section, so a missing changelog entry never blocks a release
that has already been published to PyPI.
"""

from __future__ import annotations

import pathlib
import re
import sys


def extract(changelog: str, version: str) -> str:
    """Return the body of the section for ``version``, without its heading."""
    pattern = re.compile(
        r"^##\s*\[%s\].*?$(?P<body>.*?)(?=^##\s|\Z)" % re.escape(version),
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(changelog)
    return match.group("body").strip() if match else ""


def main(argv: list[str]) -> int:
    if not 2 <= len(argv) <= 3:
        print(__doc__, file=sys.stderr)
        return 2

    version = argv[1].removeprefix("v")
    path = pathlib.Path(argv[2] if len(argv) == 3 else "CHANGELOG.md")

    body = extract(path.read_text(encoding="utf-8"), version)
    if not body:
        print(
            f"::warning::{path} has no '## [{version}]' section; publishing the release with a generic note instead.",
            file=sys.stderr,
        )
        body = f"See [{path.name}]({path.name}) for the changes in {version}."

    print(body)
    print()
    print(f"Install with `pip install verdance=={version}` — <https://pypi.org/project/verdance/{version}/>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

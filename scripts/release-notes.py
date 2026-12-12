#!/usr/bin/env python
"""Extract one release's section from the changelog for the GitHub release body.

    python scripts/release-notes.py 0.1.0 CHANGELOG.md --out notes.md

Exits 1 when no heading names the version.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path


def extract(text: str, version: str) -> str | None:
    """Return the body of the `## ` section whose heading names the version, or None."""
    lines = text.splitlines()
    token = re.compile(rf"(?<![\w.]){re.escape(version)}(?![\w.])")
    start = None
    for i, line in enumerate(lines):
        if line.startswith("## ") and token.search(line):
            start = i + 1
            break
    if start is None:
        return None
    end = len(lines)
    for j in range(start, len(lines)):
        if lines[j].startswith("## "):
            end = j
            break
    return "\n".join(lines[start:end]).strip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Print the changelog section of one released version."
    )
    parser.add_argument("version", help="released version, e.g. 0.1.0")
    parser.add_argument("changelog", help="path to the changelog file")
    parser.add_argument("--out", help="write the section here instead of stdout")
    args = parser.parse_args()

    text = Path(args.changelog).read_text(encoding="utf-8")
    section = extract(text, args.version)
    if section is None:
        print(f"no `## ` heading names {args.version} in {args.changelog}", file=sys.stderr)
        return 1
    if args.out:
        Path(args.out).write_text(section, encoding="utf-8", newline="")
    else:
        sys.stdout.write(section)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

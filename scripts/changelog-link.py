#!/usr/bin/env python
"""Write a pull request link into the newest changelog entries and rebuild the mirrors.

    python scripts/changelog-link.py 12

Exits 1 when the pages could not be rebuilt.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EDITIONS = ("CHANGELOG.md", "CHANGELOG.ru.md")
REBUILD = ROOT / "scripts" / "rebuild-docs.py"
DEFAULT_REPO = "keyfire/devflowctl"
WIDTH = 100
INDENT = "  "


def link(number: int, repo: str = DEFAULT_REPO) -> str:
    return f"([#{number}](https://github.com/{repo}/pull/{number}))"


def top_section(lines: list[str]) -> tuple[int, int] | None:
    start = next((i for i, line in enumerate(lines) if line.startswith("## ")), None)
    if start is None:
        return None
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines)
    )
    return start + 1, end


def entry_blocks(lines: list[str], start: int, end: int) -> list[tuple[int, int]]:
    blocks: list[tuple[int, int]] = []
    opened: int | None = None

    def close(at: int) -> None:
        nonlocal opened
        last = at - 1
        while last > opened and not lines[last].strip():
            last -= 1
        blocks.append((opened, last))
        opened = None

    for i in range(start, end):
        line = lines[i]
        if line.startswith("- "):
            if opened is not None:
                close(i)
            opened = i
        elif opened is not None and (not line.strip() or line.startswith("#")):
            close(i)
    if opened is not None:
        close(end)
    return blocks


def add_link(text: str, number: int, repo: str = DEFAULT_REPO, *, width: int = WIDTH):
    lines = text.split("\n")
    span = top_section(lines)
    if span is None:
        return text, 0
    start, end = span
    mark = link(number, repo)
    added = 0
    for first, last in reversed(entry_blocks(lines, start, end)):
        if "/pull/" in "\n".join(lines[first : last + 1]):
            continue
        if len(lines[last]) + 1 + len(mark) <= width:
            lines[last] = f"{lines[last]} {mark}"
        else:
            lines.insert(last + 1, f"{INDENT}{mark}")
        added += 1
    return "\n".join(lines), added


def write_links(root: Path, number: int, repo: str = DEFAULT_REPO) -> dict[str, int]:
    taken: dict[str, int] = {}
    for name in EDITIONS:
        path = root / name
        text = path.read_text(encoding="utf-8")
        linked, added = add_link(text, number, repo)
        if added:
            path.write_text(linked, encoding="utf-8", newline="")
        taken[name] = added
    return taken


def rebuild_step():
    spec = importlib.util.spec_from_file_location("rebuild_docs", REBUILD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rebuild_pages(root: Path, run=None) -> tuple[bool, str]:
    return rebuild_step().rebuild(root, run)


def main(argv=None, run=None) -> int:
    parser = argparse.ArgumentParser(
        description="Append a pull request link to the newest changelog entries and rebuild "
        "the mirrored pages."
    )
    parser.add_argument("number", type=int, help="the pull request number")
    parser.add_argument(
        "--repo",
        default=DEFAULT_REPO,
        help=f"owner/repository of the pull request (default: {DEFAULT_REPO})",
    )
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="do not rebuild the generated pages",
    )
    args = parser.parse_args(argv)

    taken = write_links(ROOT, args.number, args.repo)
    for name, added in taken.items():
        print(f"{name}: {added} entry(ies) linked to #{args.number}")
    if not any(taken.values()):
        print("no entry was waiting for a link - every one of them carries it already")
    if args.no_sync:
        return 0

    ok, output = rebuild_pages(ROOT, run)
    if output:
        print(output)
    if not ok:
        print(
            "the generated pages were NOT rebuilt - run `python scripts/rebuild-docs.py` "
            "yourself before committing",
            file=sys.stderr,
        )
        return 1
    print("stage the changelog editions together with the pages they were rebuilt into")
    return 0


if __name__ == "__main__":
    sys.exit(main())

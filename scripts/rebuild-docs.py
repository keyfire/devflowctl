#!/usr/bin/env python
"""Rebuild every generated documentation page and README injection.

    python scripts/rebuild-docs.py

Exits 1 when any generator step fails.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

STEPS = (
    ("the mirrored pages", ("node", "scripts/sync-docs.mjs")),
)

ENV = {"PYTHONIOENCODING": "utf-8"}


def rebuild(root: Path = ROOT, run=None) -> tuple[bool, str]:
    """Run every documentation generator in order and return (all_ok, combined_output)."""
    ok = True
    said: list[str] = []
    for what, command in STEPS:
        spelled = " ".join(command)
        try:
            done = (run or subprocess.run)(
                list(command),
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, **ENV},
            )
        except OSError as error:
            ok = False
            said.append(f"{what}: {spelled}: {error}")
            continue
        output = ((done.stdout or "") + (done.stderr or "")).strip()
        if output:
            said.append(output)
        if done.returncode != 0:
            ok = False
            said.append(f"{what}: `{spelled}` ended with {done.returncode}")
    return ok, "\n".join(said)


def main(argv=None, run=None) -> int:
    parser = argparse.ArgumentParser(
        description="Rebuild the generated documentation pages and README sections."
    )
    parser.parse_args(argv)

    ok, said = rebuild(ROOT, run)
    if said:
        print(said)
    if not ok:
        print(
            "the generated pages were NOT rebuilt - fix what failed above before committing",
            file=sys.stderr,
        )
        return 1
    print("stage the generated pages together with the sources they were rebuilt from")
    return 0


if __name__ == "__main__":
    sys.exit(main())

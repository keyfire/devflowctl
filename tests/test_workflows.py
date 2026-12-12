"""Verify that CI and release workflows pin docsguard to the exact same release tag."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

_DOCSGUARD = re.compile(r"git\+https://github\.com/[\w.-]+/docsguard@([^\"'\s]+)")
_TAG = re.compile(r"^v\d+\.\d+\.\d+$")


def installs() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        found += [(path.name, reference) for reference in _DOCSGUARD.findall(text)]
    return found


def test_workflows_install_shared_guard():
    found = installs()
    assert len(found) >= 2
    assert {"ci.yml", "pypi-publish.yml"} <= {name for name, _ in found}


def test_every_install_names_a_release_tag():
    loose = [(name, reference) for name, reference in installs() if not _TAG.match(reference)]
    assert loose == []


def test_every_workflow_pins_the_same_tag():
    pinned = {reference for _, reference in installs()}
    assert len(pinned) == 1, f"workflows drifted apart: {sorted(pinned)}"

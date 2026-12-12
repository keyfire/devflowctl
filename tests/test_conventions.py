"""Source conventions enforced via docsguard: encoding, newline, child stdin, test names."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

docsguard = pytest.importorskip("docsguard")
from docsguard import (  # noqa: E402
    Layout,
    process_encoding_problems,
    process_starts,
    python_sources,
    read_text,
    shadowed_test_problems,
    text_write_newline_problems,
)

ROOT = Path(__file__).resolve().parents[1]
LAYOUT = Layout(root=ROOT)

FOLDERS = ("src", "scripts", "tests")
WRITING_FOLDERS = ("src", "scripts")
SERVER_FOLDERS = ("src",)
TEST_FOLDERS = ("tests",)


def stdin_problems_in(source: str, where: str) -> list[str]:
    problems = []
    for call in process_starts(ast.parse(source)):
        if any(keyword.arg in ("stdin", "input") for keyword in call.keywords):
            continue
        problems.append(
            f"{where}:{call.lineno}: child process started without stdin=subprocess.DEVNULL or input="
        )
    return problems


def test_every_process_read_as_text_names_its_encoding():
    assert process_encoding_problems(LAYOUT, FOLDERS) == []


def test_every_text_file_written_in_shipped_code_names_its_newline():
    assert text_write_newline_problems(LAYOUT, WRITING_FOLDERS) == []


def test_no_process_of_the_tool_inherits_parent_stdin():
    problems = []
    for path in python_sources(LAYOUT, SERVER_FOLDERS):
        problems += stdin_problems_in(read_text(path), path.relative_to(ROOT).as_posix())
    assert problems == []


def test_no_test_is_shadowed_by_a_namesake():
    assert shadowed_test_problems(LAYOUT, TEST_FOLDERS) == []

"""Documentation covers what devflowctl offers, and the guard that says so still bites."""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def guard():
    spec = importlib.util.spec_from_file_location(
        "devflowctl_check_docs", ROOT / "scripts" / "check_docs.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        del sys.modules[spec.name]
        raise
    return mod


COPIED = (
    "README.md",
    "README.ru.md",
    "CHANGELOG.md",
    "CHANGELOG.ru.md",
    "ORIGIN.md",
    "pyproject.toml",
)

PYTHON_FOLDERS = ("scripts", "tools", "tests")


def _python_only(folder, names):
    return [
        name
        for name in names
        if not name.endswith(".py") and not (Path(folder) / name).is_dir()
    ]


@pytest.fixture()
def sabotage(guard, tmp_path, monkeypatch):
    """Run docsguard over an isolated copy of docs, root documents and Python sources."""

    def run(
        edit=lambda name, text: text,
        *,
        documents: dict[str, str] | None = None,
        extra: dict[str, str] | None = None,
    ):
        docs = tmp_path / "docs"
        shutil.copytree(ROOT / "docs", docs)
        shutil.copytree(ROOT / "src", tmp_path / "src")
        for folder in PYTHON_FOLDERS:
            shutil.copytree(ROOT / folder, tmp_path / folder, ignore=_python_only)
        for name in COPIED:
            shutil.copy(ROOT / name, tmp_path / name)
        for name, text in (documents or {}).items():
            (tmp_path / name).write_text(text, encoding="utf-8")
        for name, text in (extra or {}).items():
            (docs / name).write_text(text, encoding="utf-8")
        for path in sorted(docs.glob("*.md")):
            path.write_text(edit(path.name, path.read_text(encoding="utf-8")), encoding="utf-8")
        monkeypatch.setattr(
            guard,
            "LAYOUT",
            guard.Layout(
                root=tmp_path,
                docs=docs,
                site_config=guard.LAYOUT.site_config,
                pyproject=guard.LAYOUT.pyproject,
                raw_prefix=guard.LAYOUT.raw_prefix,
            ),
        )
        return guard.problems()

    return run


def test_documentation_covers_everything(guard):
    assert guard.problems() == []


def test_every_tool_and_command_is_found_in_sources(guard):
    tools = guard.registered_tools()
    cmds = guard.cli_commands()
    assert len(tools) == 53
    assert len(cmds) == 57
    assert "task_close" in tools and "doc_cp" in tools
    assert "profile" in cmds and "plugins" in cmds and "self-update" in cmds and "mcp" in cmds


def test_variables_are_the_ones_the_code_reads(guard):
    variables = guard.env_variables()
    assert "DEVFLOWCTL_PROFILE" in variables
    assert "DEVFLOWCTL_NO_PLUGINS" in variables
    assert "GITLAB_TOKEN" in variables


def test_guard_notices_a_tool_without_a_row(sabotage):
    found = sabotage(lambda name, text: text.replace("| `doc_cp` |", "|  |"))
    assert "mcp.md: the tool doc_cp is named nowhere here" in found
    assert "mcp.ru.md: the tool doc_cp is named nowhere here" in found


def test_guard_notices_a_row_without_a_tool(sabotage):
    found = sabotage(
        lambda name, text: text + "\n| `invented_tool` | phantom tool |\n"
        if name in ("mcp.md", "mcp.ru.md")
        else text
    )
    assert any("invented_tool is named here as a tool" in p for p in found)


def test_guard_notices_an_undocumented_variable(guard, monkeypatch):
    monkeypatch.setattr(guard, "env_variables", lambda: {"DEVFLOWCTL_INVENTED"})
    assert any("DEVFLOWCTL_INVENTED" in p for p in guard.problems())


def test_guard_notices_stale_injection(sabotage):
    readme = (ROOT / "README.md").read_text(encoding="utf-8").replace(
        "<!-- mcp:start -->\n\n`devflowctl mcp`",
        "<!-- mcp:start -->\n\n`devflowctl drifted-subcommand`",
        1,
    )
    found = sabotage(documents={"README.md": readme})
    assert any('README.md: the injected block "mcp"' in p for p in found)


def test_guard_notices_missing_russian_translation(sabotage):
    found = sabotage(extra={"extra-page.md": "---\ntitle: Extra\n---\n\nHello.\n"})
    assert "extra-page.md: has no extra-page.ru.md" in found


def test_guard_notices_jargon_and_attribution(sabotage):
    found = sabotage(
        lambda name, text: text + "\nКрасный " + "прогон упал.\n" if name == "ci.ru.md" else text,
        documents={
            "ORIGIN.md": (ROOT / "ORIGIN.md").read_text(encoding="utf-8")
            + "\nThe column was dropped at the owner's " + "request.\n"
        },
    )
    assert any('"прогон" is jargon' in p for p in found)
    assert any("credits a person for the change" in p for p in found)

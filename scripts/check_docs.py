#!/usr/bin/env python
"""Documentation coverage and hygiene guard for devflowctl.

Verifies that bilingual pages under `docs/`, `README*.md`, `CHANGELOG*.md`, `site/blume.config.ts`
and `pyproject.toml` stay synchronized with the codebase:
- every registered MCP tool appears in the tool table of `docs/mcp.md` and `docs/mcp.ru.md`;
- every CLI subcommand appears in both English and Russian documentation pages;
- every environment variable read by `src/devflowctl` is documented in `docs/profile*.md`;
- mirrored pages and README section injections match `scripts/sync-docs.mjs`;
- every published English page has a `.ru.md` counterpart and valid SVG/PNG images;
- short annotations (`pyproject.toml`, `blume.config.ts`, `index*.md`) cover key feature pitches;
- Russian prose and UI catalogs contain zero banned transliterated jargon;
- docs and Python comments/docstrings contain zero personal attribution phrases.

Run: `python scripts/check_docs.py`.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from docsguard import (
    Layout,
    PitchItem,
    attribution_problems,
    attribution_self_check,
    box_headlines,
    coverage_problems,
    front_description,
    image_problems,
    injection_problems,
    jargon_problems,
    jargon_self_check,
    mirror_problems,
    pitch_problems,
    pyproject_description,
    run,
    site_description,
    site_pages,
    source_attribution_problems,
    source_jargon_problems,
    translation_problems,
)

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "devflowctl"
SYNC = ROOT / "scripts" / "sync-docs.mjs"

if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

LAYOUT = Layout(
    root=ROOT,
    docs=ROOT / "docs",
    site_config=ROOT / "site" / "blume.config.ts",
    pyproject=ROOT / "pyproject.toml",
    raw_prefix="https://raw.githubusercontent.com/keyfire/devflowctl/main/",
)

_TOOL_ROW = re.compile(r"^\|\s*`([a-z][a-z0-9_]*)`\s*\|", re.M)
_ENV_READ = re.compile(r'(?:os\.environ|env)(?:\.get\(|\[)\s*"([A-Z][A-Z0-9_]+)"')
_ENV_CONST = re.compile(
    r'(?:ENV|NO_PROXY_ENV|LEGACY_[A-Z_]*ENV)[A-Z0-9_]*\s*=\s*"([A-Z][A-Z0-9_]+)"'
)
_ENV_TUPLE = re.compile(r"_env:\s*tuple\s*=\s*\(([^)]*)\)")
_INLINE_UPPER = re.compile(r"`([A-Z][A-Z0-9_]+)`")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_INJECTION = re.compile(
    r"\{\s*from:\s*'([^']+)',\s*section:\s*'([^']+)',\s*into:\s*'([^']+)',\s*marker:\s*'([^']+)'"
)
_MIRROR = re.compile(r"\bfrom:\s*'([^']+)',\s*\n\s*to:\s*'([^']+)'")

PITCH_ITEMS = (
    PitchItem("Declarative TOML profiles", "Профили контура в TOML", "profile", "профил"),
    PitchItem("Dry-run and verified writes", "План без записи и сверка результата", "verif", "сверк"),
    PitchItem("Jira issues and workflows", "Задачи и переходы Jira", "Jira", "Jira"),
    PitchItem(
        "GitLab merge requests and task closure",
        "Запросы на слияние GitLab и закрытие задачи",
        "GitLab",
        "GitLab",
    ),
    PitchItem(
        "CI and repository inspection",
        "Разбор конвейеров CI и чтение репозитория",
        "CI",
        "CI",
    ),
    PitchItem(
        "Confluence pages and project documents",
        "Страницы и проектные документы Confluence",
        "Confluence",
        "Confluence",
    ),
    PitchItem("MCP server", "MCP-сервер", "MCP", "MCP"),
    # Plugin extension points are covered in the Features block and MCP page rather than 1-liners.
    PitchItem("Plugins", "Плагины", None, None),
)

RUSSIAN_DOCUMENTS = ("README.ru.md", "CHANGELOG.ru.md")
RUSSIAN_SOURCES = ("src/devflowctl/i18n.py", "src/devflowctl/mcp_server.py")
ATTRIBUTION_DOCUMENTS = ("README.md", "README.ru.md", "CHANGELOG.md", "CHANGELOG.ru.md", "ORIGIN.md")
ATTRIBUTION_SOURCES = ("src", "scripts", "tests", "tools")


def registered_tools() -> set[str]:
    os.environ["DEVFLOWCTL_NO_PLUGINS"] = "1"
    from devflowctl import commands

    return {spec.name.replace("-", "_") for spec in commands.specs(mcp_only=True, include_plugins=False)}


def cli_commands() -> set[str]:
    os.environ["DEVFLOWCTL_NO_PLUGINS"] = "1"
    from devflowctl import commands

    return {spec.name for spec in commands.specs(include_plugins=False)}


def env_variables() -> set[str]:
    names: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "cirules.py":
            continue
        text = path.read_text(encoding="utf-8")
        names |= set(_ENV_READ.findall(text))
        names |= set(_ENV_CONST.findall(text))
        for block in _ENV_TUPLE.findall(text):
            names |= set(re.findall(r'"([A-Z][A-Z0-9_]+)"', block))
    return names


def check_tools() -> list[str]:
    tools = registered_tools()
    problems: list[str] = []
    for name in ("mcp.md", "mcp.ru.md"):
        problems += coverage_problems(
            tools,
            set(_TOOL_ROW.findall(LAYOUT.page(name))),
            what="tool",
            where=name,
        )
    return problems


def _mentioned_commands(page_names: list[str]) -> set[str]:
    found: set[str] = set()
    for name in page_names:
        text = LAYOUT.page(name)
        for span in _CODE_SPAN.findall(text):
            for token in span.split():
                found.add(token.strip("(),"))
    return found


def check_cli() -> list[str]:
    cmds = cli_commands()
    published = [p.name for p in site_pages(LAYOUT)]
    en_pages = [n for n in published if not n.endswith(".ru.md")]
    ru_pages = [n for n in published if n.endswith(".ru.md")]
    problems = coverage_problems(
        cmds, _mentioned_commands(en_pages), what="CLI command", where="docs/*.md", phantoms=False
    )
    problems += coverage_problems(
        cmds,
        _mentioned_commands(ru_pages),
        what="CLI command",
        where="docs/*.ru.md",
        phantoms=False,
    )
    return problems


def check_environment() -> list[str]:
    variables = env_variables()
    problems: list[str] = []
    for name in ("profile.md", "profile.ru.md"):
        problems += coverage_problems(
            variables,
            set(_INLINE_UPPER.findall(LAYOUT.page(name))),
            what="variable",
            where=name,
            phantoms=False,
        )
    return problems


def check_mirrors() -> list[str]:
    sync = SYNC.read_text(encoding="utf-8")
    injections = _INJECTION.findall(sync)
    if not injections:
        return ["sync-docs.mjs: no injection found - has the layout changed?"]
    problems = injection_problems(
        LAYOUT,
        [(document, marker, Path(source).name, section) for source, section, document, marker in injections],
    )
    problems += mirror_problems(
        LAYOUT,
        [(Path(mirrored).name, source) for source, mirrored in _MIRROR.findall(sync)],
    )
    if problems:
        problems.append("rebuild the generated pages with `python scripts/rebuild-docs.py`")
    return problems


def check_translations() -> list[str]:
    published = site_pages(LAYOUT)
    if not published:
        return ["blume.config.ts: no page is published - has the exclude list changed?"]
    return translation_problems(LAYOUT, published)


def check_images() -> list[str]:
    return image_problems(
        LAYOUT,
        [path.name for path in site_pages(LAYOUT)],
        documents=["README.md", "README.ru.md"],
        prefer_svg=True,
    )


def surfaces() -> dict[str, dict[str, str]]:
    return {
        "en": {
            "site/blume.config.ts": site_description(LAYOUT),
            "docs/index.md": front_description(LAYOUT, "index.md"),
            "pyproject.toml": pyproject_description(LAYOUT),
        },
        "ru": {"docs/index.ru.md": front_description(LAYOUT, "index.ru.md")},
    }


def check_pitches() -> list[str]:
    return pitch_problems(
        PITCH_ITEMS,
        {
            "en": box_headlines(LAYOUT, "index.md", "Features"),
            "ru": box_headlines(LAYOUT, "index.ru.md", "Возможности"),
        },
        surfaces(),
        pages={"en": "index.md", "ru": "index.ru.md"},
    )


def check_jargon() -> list[str]:
    return (
        jargon_self_check()
        + jargon_problems(LAYOUT, documents=RUSSIAN_DOCUMENTS)
        + source_jargon_problems(LAYOUT, RUSSIAN_SOURCES)
    )


def check_attribution() -> list[str]:
    return (
        attribution_self_check()
        + attribution_problems(LAYOUT, documents=ATTRIBUTION_DOCUMENTS)
        + source_attribution_problems(LAYOUT, ATTRIBUTION_SOURCES)
    )


CHECKS = (
    check_tools,
    check_cli,
    check_environment,
    check_mirrors,
    check_translations,
    check_images,
    check_pitches,
    check_jargon,
    check_attribution,
)


def problems() -> list[str]:
    found: list[str] = []
    for check in CHECKS:
        found.extend(check())
    return found


if __name__ == "__main__":
    sys.exit(run(CHECKS, title="docsguard"))

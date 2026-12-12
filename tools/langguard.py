"""Language guard for devflowctl Python sources: no Cyrillic in comments, docstrings or identifiers.

Russian belongs only in bilingual i18n catalogs, argparse help, user-facing runtime string literals,
and quoted/backticked citations inside comments or docstrings (e.g. `"Готово"` when explaining a
literal status matched by the code or tests).

    python tools/langguard.py                 # uncommitted work + untracked files
    python tools/langguard.py --base HEAD~1   # lines added since a git ref
    python tools/langguard.py --all           # check the entire repository tree
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import subprocess
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_PARTS = frozenset({"node_modules", "dist", "build", "out", ".venv", "__pycache__", ".pytest_cache"})

_CYRILLIC = re.compile(r"[\u0400-\u04ff\u0500-\u052f]+")
_CITATION = re.compile('`[^`]*`|"[^"]*"|\u00ab[^\u00bb]*\u00bb|\'[^\']{2,}\'')


def _words(text: str) -> list[str]:
    rest = _CITATION.sub(" ", text)
    return sorted({word for word in _CYRILLIC.findall(rest) if len(word) > 1})


def _docstring_lines(tree: ast.AST, source_lines: list[str]) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.body and isinstance(node.body[0], ast.Expr):
                val = node.body[0].value
                if isinstance(val, ast.Constant) and isinstance(val.value, str) and val.lineno:
                    for offset, line in enumerate(val.value.splitlines()):
                        found.append((val.lineno + offset, line))
    return found


def check_file(path: Path) -> list[tuple[int, str, str]]:
    """Return (lineno, kind, words_csv) findings for a Python source file."""
    text = path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    findings: list[tuple[int, str, str]] = []

    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return [(exc.lineno or 1, "syntax", str(exc))]

    for lineno, doc_line in _docstring_lines(tree, lines):
        words = _words(doc_line)
        if words:
            findings.append((lineno, "docstring", ", ".join(words[:6])))

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except tokenize.TokenError:
        tokens = []

    for tok in tokens:
        if tok.type == tokenize.COMMENT:
            words = _words(tok.string)
            if words:
                findings.append((tok.start[0], "comment", ", ".join(words[:6])))
        elif tok.type == tokenize.NAME and _CYRILLIC.search(tok.string):
            findings.append((tok.start[0], "identifier", tok.string))

    return sorted(findings, key=lambda x: (x[0], x[1]))


def iter_python_files(root: Path) -> list[Path]:
    out: list[Path] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if any(part in SKIP_PARTS or part.endswith(".egg-info") for part in rel.parts):
            continue
        out.append(path)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check Python sources for Russian comments/docstrings.")
    parser.add_argument("--all", action="store_true", help="Scan all Python files in the repository.")
    parser.add_argument("--base", default="", help="Git base ref for diff mode (unused with --all).")
    args = parser.parse_args(argv)

    files = iter_python_files(ROOT)
    allowed_lines: dict[Path, set[int] | None] = {}
    if args.all:
        for f in files:
            allowed_lines[f] = None
    else:
        cmd = ["git", "-C", str(ROOT), "status", "--porcelain"]
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8")
        for line in proc.stdout.splitlines():
            if line.startswith("?? "):
                p = ROOT / line[3:].strip()
                if p.is_file() and p.suffix == ".py":
                    allowed_lines[p] = None
                elif p.is_dir():
                    for child in iter_python_files(p):
                        allowed_lines[child] = None
        diff_cmd = ["git", "-C", str(ROOT), "diff", "-U0"]
        if args.base:
            diff_cmd.append(args.base)
        dproc = subprocess.run(diff_cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8")
        cur_file: Path | None = None
        for line in dproc.stdout.splitlines():
            if line.startswith("+++ b/"):
                p = ROOT / line[6:].strip()
                cur_file = p if p.suffix == ".py" and p.is_file() else None
            elif cur_file is not None and line.startswith("@@ "):
                m = re.search(r"\+(\d+)(?:,(\d+))?", line)
                if m and allowed_lines.get(cur_file, set()) is not None:
                    start = int(m.group(1))
                    count = int(m.group(2) or "1")
                    allowed_lines.setdefault(cur_file, set()).update(range(start, start + count))

    total = 0
    for path in files:
        if path not in allowed_lines:
            continue
        scope = allowed_lines[path]
        for lineno, kind, detail in check_file(path):
            if scope is not None and lineno not in scope:
                continue
            rel = path.relative_to(ROOT).as_posix()
            print(f"{rel}:{lineno}: {kind}: {detail}")
            total += 1

    if total:
        print(f"TOTAL: {total} finding(s)")
        return 1
    print(f"OK: no Cyrillic in comments, docstrings or identifiers ({len(allowed_lines)} file(s) checked)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

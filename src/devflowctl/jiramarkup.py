"""Markdown to Jira Wiki Markup normalization and rendered HTML validation.

Jira Server 8 (atlassian-wiki-renderer) differs from Markdown in several ways: backticks do not
produce monospace, bare `{id}` braces break paragraph and list closing, `--flag` inside
`{{...}}` is parsed as `<del>` strikethrough, and unknown `{code:lang}` languages or `[0]`
brackets produce `class="error"` blocks.

This module converts Markdown and mixed Markdown/Jira text into safe Jira Wiki Markup while
preserving existing Jira syntax (`h3.`, `*`, `**`, `[text|url]`, `!image!`, `{code}...{code}`,
`{noformat}...{noformat}`), and validates the rendered HTML (`renderedFields` / `renderedBody` /
`render`).
"""

from __future__ import annotations

import html
import re

#: Syntax-highlighting languages built into Jira Server for `{code:lang}` (verified against a
#: live renderer).
SUPPORTED_CODE_LANGUAGES = frozenset({
    "actionscript", "ada", "applescript", "bash", "c", "c#", "c++", "cpp", "css",
    "erlang", "go", "groovy", "haskell", "html", "java", "javascript", "js", "json",
    "lua", "none", "nyan", "objc", "perl", "php", "python", "r", "rainbow", "ruby",
    "scala", "sh", "sql", "swift", "visualbasic", "xml", "yaml",
})

#: Common Markdown code-fence language aliases mapped to Jira formatter names.
CODE_LANGUAGE_ALIASES = {
    "shell": "bash",
    "zsh": "bash",
    "console": "bash",
    "yml": "yaml",
    "py": "python",
    "python3": "python",
    "csharp": "c#",
    "cs": "c#",
    "vb": "visualbasic",
    "vba": "visualbasic",
    "objective-c": "objc",
    "objectivec": "objc",
}

#: Known Jira Wiki macros in plain text whose `{...}` braces should not be escaped.
JIRA_KNOWN_MACROS = frozenset({
    "anchor", "code", "color", "column", "excerpt", "excerpt-include", "html",
    "include", "info", "jira", "jiraissues", "loremipsum", "noformat", "note",
    "panel", "quote", "section", "status", "tip", "toc", "toc-zone", "warning",
})

_FENCE_OPEN_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<fence>`{3,}|~{3,})[ \t]*(?P<info>.*)$")
_JIRA_BLOCK_OPEN_RE = re.compile(
    r"^(?P<indent>[ \t]*)\{(?P<tag>code|noformat)(?::(?P<params>[^}]*))?\}\s*$",
    re.IGNORECASE,
)
_JIRA_SINGLE_BLOCK_RE = re.compile(
    r"\{(?P<tag>code|noformat)(?::(?P<params>[^}]*))?\}(?P<body>.*?)\{(?P=tag)\}",
    re.IGNORECASE,
)
_HEADING_MD_RE = re.compile(r"^(?P<hashes>#{1,6})[ \t]+(?P<body>.*?)(?:[ \t]+#+)?\s*$")
_HASH_LINE_RE = re.compile(r"^#{1,6}\**[ \t]+\S")
_HASH_AFTER_BLOCK_RE = re.compile(r"^#\**[ \t]+\S")
_JIRA_NESTED_BULLET_RE = re.compile(r"^\*{2,}\#*[ \t]+\S")
_MD_INDENTED_SUBITEM_RE = re.compile(r"^(?:[ \t]{2,}|\t+)(?:[-*+]|\d+\.)[ \t]+\S")
_JIRA_MIXED_HASH_RE = re.compile(r"^(?P<prefix>\#+[\#\*]*\*[\#\*]*)[ \t]+(?P<body>.*)$")
_JIRA_BULLET_RE = re.compile(r"^(?P<stars>\*+)(?P<extra>\#*)[ \t]+(?P<body>.*)$")
_MD_BULLET_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<marker>[-*+])[ \t]+(?P<body>.*)$")
_MD_ORDERED_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<num>\d+)\.[ \t]+(?P<body>.+)$")
_MD_QUOTE_RE = re.compile(r"^[ \t]*>[ \t]?(?P<body>.*)$")
_MD_HR_RE = re.compile(r"^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$")
_JIRA_IMAGE_RE = re.compile(r"!([^!\s|]+(?:\|[^!\n]*)?)!")
_JIRA_LINK_RE = re.compile(
    r"\[("
    r"[^\[\]\n]*\|[^\[\]\n]+"
    r"|(?:https?://|mailto:)[^\[\]\s\n]+"
    r"|\^[^\[\]\n]+"
    r"|[#~!][^\[\]\n]+"
    r")\]",
    re.IGNORECASE,
)

_EMOTICONS = (
    "(i)", "(x)", "(/)", "(!)", "(?)", "(*r)", "(*g)", "(*b)", "(*y)", "(*)",
    "(+)", "(-)", "(on)", "(off)", "(:)", ":-)", ":-()", ":-(", ":)", ":(",
    ":P", ":D", ";-)", ";)",
)
_EMOTICON_RE = re.compile("|".join(re.escape(item) for item in _EMOTICONS))

_PRE_OR_TT_RE = re.compile(r"<(?P<tag>pre|tt|code)\b[^>]*>.*?</(?P=tag)>", re.IGNORECASE | re.DOTALL)
_TT_BLOCK_RE = re.compile(r"<tt\b[^>]*>(?P<body>.*?)</tt>", re.IGNORECASE | re.DOTALL)
_ISSUE_LINK_DEL_RE = re.compile(
    r"<a\b[^>]*\bclass\s*=\s*[\"'][^\"']*\bissue-link\b[^\"']*[\"'][^>]*>\s*<del>.*?</del>\s*</a>",
    re.IGNORECASE | re.DOTALL,
)
_ERROR_CLASS_RE = re.compile(r"<[^>]*\bclass\s*=\s*[\"'][^\"']*\berror\b[^\"']*[\"'][^>]*>", re.IGNORECASE)
_ERROR_TEXT_RE = re.compile(
    r"(?:Unknown macro:|Неизвестный макрос|Unable to find source-code formatter|Unable to render embedded object)",
    re.IGNORECASE,
)
_DEL_TAG_RE = re.compile(r"</?del\b[^>]*>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _normalize_code_params(params: str) -> str:
    """Normalize `{code:...}` language parameters to those supported by Jira."""
    if not params:
        return ""
    parts = params.split("|")
    first = parts[0].strip()
    if not first or "=" in first:
        return params
    lowered = first.lower()
    mapped = lowered if lowered in SUPPORTED_CODE_LANGUAGES else CODE_LANGUAGE_ALIASES.get(lowered, "none")
    parts[0] = mapped
    return "|".join(parts)


def _fence_open_tag(info: str) -> str:
    """Build the opening `{code...}` tag for a Markdown fenced code block."""
    clean = (info or "").strip()
    if not clean:
        return "{code}"
    lang = clean.split()[0]
    mapped = _normalize_code_params(lang)
    return f"{{code:{mapped}}}" if mapped else "{code}"


def _escape_jira_tt(inner: str, *, from_jira: bool) -> str:
    """Escape characters inside `{{...}}` that Jira Wiki would parse as markup.

    Uses numeric HTML entities instead of backslashes because `\\}` before `}}` breaks
    `</tt>` closing in Jira Server and `\\\\` becomes a forced line break.
    """
    text = inner
    if from_jira:
        # Convert already backslash-escaped braces, brackets, pipes, and hyphens inside manual
        # `{{...}}` into HTML entities while preserving paired `\\`.
        def _replace_jira_escape(match: re.Match) -> str:
            ch = match.group(1)
            return "&#92;&#92;" if ch == "\\" else f"&#{ord(ch)};"

        text = re.sub(r"\\(\\|[{}\[\]|-])", _replace_jira_escape, text)

    # Convert raw backticks inside `{{...}}` to HTML entities for cleaner output.
    text = text.replace("`", "&#96;")
    # Escape single and double backslashes that could form `\\` (forced newline) or affect
    # closing delimiters.
    text = re.sub(r"\\{2,}|\\$", lambda m: "&#92;" * len(m.group(0)), text)
    # Escape curly braces, square brackets, pipe, exclamation mark, caret, and tilde.
    for char, code in (
        ("{", "&#123;"),
        ("}", "&#125;"),
        ("[", "&#91;"),
        ("]", "&#93;"),
        ("|", "&#124;"),
        ("!", "&#33;"),
        ("^", "&#94;"),
        ("~", "&#126;"),
    ):
        text = text.replace(char, code)

    # Escape double and boundary hyphens so `--flag` and `-x-` are not rendered as `<del>`.
    text = re.sub(r"-{2,}", lambda m: "&#45;" * len(m.group(0)), text)
    text = re.sub(r"(?<!\w)-(?=\S)|(?<=\S)-(?!\w)", "&#45;", text)

    # Escape formatting markers `*`, `_`, `+`, `?` at word boundaries or in runs.
    text = re.sub(r"\*{2,}", lambda m: "&#42;" * len(m.group(0)), text)
    text = re.sub(r"(?<!\w)\*(?=\S)|(?<=\S)\*(?!\w)", "&#42;", text)
    text = re.sub(r"_{2,}", lambda m: "&#95;" * len(m.group(0)), text)
    text = re.sub(r"(?<!\w)_(?=\S)|(?<=\S)_(?!\w)", "&#95;", text)
    text = re.sub(r"\+{2,}", lambda m: "&#43;" * len(m.group(0)), text)
    text = re.sub(r"(?<!\w)\+(?=\S)|(?<=\S)\+(?!\w)", "&#43;", text)
    text = re.sub(r"\?{2,}", lambda m: "&#63;" * len(m.group(0)), text)
    text = re.sub(r"(?<!\w)\?(?=\S)|(?<=\S)\?(?!\w)", "&#63;", text)

    # Escape Jira emoticons inside code spans: `(i)`, `:)`, `:-)`, etc.
    def _escape_emoticon(match: re.Match) -> str:
        return re.sub(r"[():;]", lambda m: f"&#{ord(m.group(0))};", match.group(0))

    text = _EMOTICON_RE.sub(_escape_emoticon, text)

    # Leading or trailing spaces right next to `{{` or `}}` prevent Jira from recognizing the
    # monospace block.
    if text.startswith(" "):
        text = "&#32;" + text[1:]
    if text.endswith(" "):
        text = text[:-1] + "&#32;"
    return text


def _find_jira_tt_end(line: str, start: int) -> int:
    """Find the index of the closing `}}` for `{{` at `start` (-1 if not found).

    Tracks nested `{...}` (e.g., `{{PUT /a/adm/hs/dt/upload/{id}}}`) so scanning does not
    stop on the first `}}` of `{id}}}`.
    """
    n = len(line)
    depth = 0
    pos = start + 2
    while pos < n:
        ch = line[pos]
        if ch == "\\" and pos + 1 < n and line[pos + 1] in "{}\\":
            pos += 2
            continue
        if line[pos : pos + 2] == "{{":
            # New `{{` encountered before closing: previous `{` was unbalanced.
            break
        if ch == "{":
            depth += 1
            pos += 1
            continue
        if ch == "}":
            if depth > 0:
                depth -= 1
                pos += 1
                continue
            if pos + 1 < n and line[pos + 1] == "}":
                return pos
        pos += 1

    # Fallback pass in case of an unbalanced `{` inside `{{...}}`.
    return line.find("}}", start + 2)


def _find_backtick_end(line: str, start: int, ticks: int) -> int:
    """Find the closing run of exactly `ticks` backticks."""
    n = len(line)
    pos = start + ticks
    while pos < n:
        if line[pos] == "`":
            end = pos
            while end < n and line[end] == "`":
                end += 1
            if end - pos == ticks:
                return pos
            pos = end
        else:
            pos += 1
    return -1


def _find_md_link(line: str, start: int) -> tuple[str, str, int] | None:
    """Parse `[text](url)` at `start`, accounting for `` `...` `` and balanced `(...)` in the URL.
    """
    n = len(line)
    pos = start + 1
    bracket_depth = 1
    while pos < n and bracket_depth > 0:
        ch = line[pos]
        if ch == "\\" and pos + 1 < n:
            pos += 2
            continue
        if ch == "`":
            end_bt = pos
            while end_bt < n and line[end_bt] == "`":
                end_bt += 1
            close_bt = _find_backtick_end(line, pos, end_bt - pos)
            if close_bt != -1:
                pos = close_bt + (end_bt - pos)
                continue
        if ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth -= 1
            if bracket_depth == 0:
                break
        pos += 1
    if bracket_depth != 0 or pos + 1 >= n or line[pos + 1] != "(":
        return None

    label = line[start + 1 : pos]
    url_start = pos + 2
    u = url_start
    paren_depth = 1
    while u < n and paren_depth > 0:
        ch = line[u]
        if ch in (" ", "\t"):
            return None
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth == 0:
                break
        u += 1
    if paren_depth != 0:
        return None
    url = line[url_start:u].strip()
    if not url:
        return None
    return label, url, u + 1


def _is_escaped(line: str, pos: int) -> bool:
    """Return True when `line[pos]` is preceded by an odd number of backslashes."""
    backslashes = 0
    idx = pos - 1
    while idx >= 0 and line[idx] == "\\":
        backslashes += 1
        idx -= 1
    return (backslashes % 2) == 1


def _find_bracket_end(line: str, start: int) -> int:
    """Find the matching unescaped `]` for `[` at `start`, skipping code spans."""
    n = len(line)
    pos = start + 1
    depth = 1
    while pos < n and depth > 0:
        ch = line[pos]
        if ch == "\\" and pos + 1 < n:
            pos += 2
            continue
        if ch == "`":
            end_bt = pos
            while end_bt < n and line[end_bt] == "`":
                end_bt += 1
            close_bt = _find_backtick_end(line, pos, end_bt - pos)
            if close_bt != -1:
                pos = close_bt + (end_bt - pos)
                continue
        if line[pos : pos + 2] == "{{":
            close_tt = _find_jira_tt_end(line, pos)
            if close_tt != -1:
                pos = close_tt + 2
                continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return pos
        pos += 1
    return -1


def _find_bold_end(line: str, start: int) -> int:
    """Find the closing `**` for `**text**` without crossing into code spans or links."""
    n = len(line)
    pos = start + 2
    if pos >= n or line[pos].isspace():
        return -1
    while pos < n - 1:
        ch = line[pos]
        if ch == "\\" and pos + 1 < n:
            pos += 2
            continue
        if ch == "`":
            end_bt = pos
            while end_bt < n and line[end_bt] == "`":
                end_bt += 1
            close_bt = _find_backtick_end(line, pos, end_bt - pos)
            if close_bt != -1:
                pos = close_bt + (end_bt - pos)
                continue
        if line[pos : pos + 2] == "{{":
            close_tt = _find_jira_tt_end(line, pos)
            if close_tt != -1:
                pos = close_tt + 2
                continue
        if ch == "[" and _find_md_link(line, pos) is not None:
            _, _, link_end = _find_md_link(line, pos)  # type: ignore[misc]
            pos = link_end
            continue
        if line[pos : pos + 2] == "**" and not line[pos - 1].isspace():
            # Do not stop early on `***` inside the span.
            if pos + 2 < n and line[pos + 2] == "*":
                pos += 1
                continue
            return pos
        pos += 1
    return -1


def _escape_link_pipes(label: str) -> str:
    """Escape `|` in a link label outside already-formed `{{...}}` spans."""
    out: list[str] = []
    pos = 0
    n = len(label)
    while pos < n:
        if label[pos : pos + 2] == "{{":
            end_tt = _find_jira_tt_end(label, pos)
            if end_tt != -1:
                out.append(label[pos : end_tt + 2])
                pos = end_tt + 2
                continue
        if label[pos] == "|":
            out.append("&#124;")
        else:
            out.append(label[pos])
        pos += 1
    return "".join(out)


def _normalize_inline(line: str, stats: set[str]) -> str:
    """Normalize inline markup on a single line outside multi-line code blocks."""
    if not line:
        return ""
    out: list[str] = []
    pos = 0
    n = len(line)
    while pos < n:
        # 1. Single-line `{code...}...{code}` / `{noformat}...{noformat}`.
        if line[pos] == "{":
            single = _JIRA_SINGLE_BLOCK_RE.match(line, pos)
            if single:
                tag = single.group("tag").lower()
                params = single.group("params") or ""
                body = single.group("body")
                if tag == "code" and params:
                    new_params = _normalize_code_params(params)
                    if new_params != params:
                        stats.add("code-lang")
                    params = new_params
                head = f"{{{tag}:{params}}}" if params else f"{{{tag}}}"
                out.append(f"{head}{body}{{{tag}}}")
                pos = single.end()
                continue

        # 2. Existing Jira inline code `{{...}}`.
        if line[pos : pos + 2] == "{{":
            end_tt = _find_jira_tt_end(line, pos)
            if end_tt != -1:
                inner = line[pos + 2 : end_tt]
                escaped = _escape_jira_tt(inner, from_jira=True)
                if escaped != inner:
                    stats.add("inline-code-escape")
                out.append(f"{{{{{escaped}}}}}")
                pos = end_tt + 2
                continue

        # 3. Markdown inline code `` `...` `` / `` ``...`` ``.
        if line[pos] == "`" and (pos == 0 or line[pos - 1] != "\\"):
            end_bt = pos
            while end_bt < n and line[end_bt] == "`":
                end_bt += 1
            ticks = end_bt - pos
            close_bt = _find_backtick_end(line, pos, ticks)
            if close_bt != -1:
                inner = line[end_bt:close_bt]
                if ticks >= 2 and len(inner) >= 2 and inner.startswith(" ") and inner.endswith(" ") and inner.strip():
                    inner = inner[1:-1]
                escaped = _escape_jira_tt(inner, from_jira=False)
                stats.add("inline-code")
                if escaped != inner:
                    stats.add("inline-code-escape")
                out.append(f"{{{{{escaped}}}}}")
                pos = close_bt + ticks
                continue
            out.append(line[pos:end_bt])
            pos = end_bt
            continue

        # 4. Markdown image `![alt](url)` or Jira image `!file.png|width=720!`.
        if line[pos] == "!":
            if pos + 1 < n and line[pos + 1] == "[":
                md_img = _find_md_link(line, pos + 1)
                if md_img is not None:
                    _, url, end_idx = md_img
                    stats.add("images")
                    out.append(f"!{url}!")
                    pos = end_idx
                    continue
            jira_img = _JIRA_IMAGE_RE.match(line, pos)
            if jira_img:
                out.append(jira_img.group(0))
                pos = jira_img.end()
                continue

        # 5. Markdown link `[text](url)`, valid Jira wiki link `[...]`, or bare `[...]`.
        if line[pos] == "[" and not _is_escaped(line, pos):
            md_link = _find_md_link(line, pos)
            if md_link is not None:
                label, url, end_idx = md_link
                norm_label = _escape_link_pipes(_normalize_inline(label, stats))
                stats.add("links")
                out.append(f"[{norm_label}|{url}]")
                pos = end_idx
                continue
            jira_link = _JIRA_LINK_RE.match(line, pos)
            if jira_link:
                out.append(jira_link.group(0))
                pos = jira_link.end()
                continue
            close_bracket = _find_bracket_end(line, pos)
            if close_bracket != -1:
                inside = line[pos + 1 : close_bracket]
                stats.add("bare-bracket-escape")
                out.append(f"\\[{_normalize_inline(inside, stats)}\\]")
                pos = close_bracket + 1
                continue

        # 6. Markdown bold `**text**` -> `*text*`.
        if line[pos : pos + 2] == "**" and (pos + 2 >= n or line[pos + 2] != "*"):
            if not _is_escaped(line, pos):
                end_bold = _find_bold_end(line, pos)
                if end_bold != -1:
                    inner = line[pos + 2 : end_bold]
                    norm_inner = _normalize_inline(inner, stats)
                    stats.add("bold")
                    out.append(f"*{norm_inner}*")
                    pos = end_bold + 2
                    continue

        # 7. Bare `{...}` in plain text that is not a known Jira macro.
        if line[pos] == "{" and not _is_escaped(line, pos):
            close_brace = line.find("}", pos + 1)
            if close_brace != -1 and "{" not in line[pos + 1 : close_brace]:
                inside = line[pos + 1 : close_brace]
                macro = inside.split(":", 1)[0].split("|", 1)[0].strip().lower()
                if macro not in JIRA_KNOWN_MACROS:
                    stats.add("prose-braces")
                    out.append(f"\\{{{_normalize_inline(inside, stats)}\\}}")
                    pos = close_brace + 1
                    continue

        out.append(line[pos])
        pos += 1
    return "".join(out)


def _skip_code_block(lines: list[str], idx: int) -> int:
    """If `lines[idx]` opens a fenced or Jira code block, return the index after its close."""
    total = len(lines)
    line = lines[idx]
    fence_match = _FENCE_OPEN_RE.match(line)
    if fence_match and not (fence_match.group("fence").startswith("`") and "`" in fence_match.group("info")):
        closing = fence_match.group("fence")
        j = idx + 1
        while j < total:
            close_match = re.match(r"^[ \t]*(`+|~+)[ \t]*$", lines[j])
            if close_match and close_match.group(1)[0] == closing[0] and len(close_match.group(1)) >= len(closing):
                return j + 1
            j += 1
        return total

    jira_block = _JIRA_BLOCK_OPEN_RE.match(line)
    if jira_block:
        closing_tag = f"{{{jira_block.group('tag').lower()}}}"
        j = idx + 1
        while j < total:
            if lines[j].strip().lower() == closing_tag:
                return j + 1
            j += 1
        return total

    return idx


def _starts_hash_list(lines: list[str], idx: int) -> bool:
    """Decide whether `# ...` at `idx` starts a Jira numbered list rather than an H1 heading."""
    total = len(lines)
    if idx + 1 >= total:
        return False
    nxt = lines[idx + 1]
    if _HASH_LINE_RE.match(nxt) or _JIRA_NESTED_BULLET_RE.match(nxt) or _MD_INDENTED_SUBITEM_RE.match(nxt):
        return True

    j = idx + 1
    saw_block = False
    while j < total and lines[j].strip():
        after_block = _skip_code_block(lines, j)
        if after_block > j:
            saw_block = True
            j = after_block
            continue
        if saw_block and (
            _HASH_AFTER_BLOCK_RE.match(lines[j])
            or _JIRA_NESTED_BULLET_RE.match(lines[j])
            or _MD_INDENTED_SUBITEM_RE.match(lines[j])
        ):
            return True
        break
    return False


def _is_ordered_md_start(lines: list[str], idx: int) -> bool:
    """Distinguish a Markdown numbered list `1. ...` from a plain number followed by a period."""
    match = _MD_ORDERED_RE.match(lines[idx])
    if not match:
        return False
    if match.group("num") == "1" and not match.group("indent"):
        return True
    prev_ordered = idx > 0 and bool(_MD_ORDERED_RE.match(lines[idx - 1]))
    next_ordered = idx + 1 < len(lines) and bool(_MD_ORDERED_RE.match(lines[idx + 1]))
    return prev_ordered or next_ordered


def _normalize_list_body(body: str, stats: set[str]) -> str:
    """Guard `- [ ]` / `- [x]` checkboxes against Jira link errors and normalize the line."""
    checkbox = re.match(r"^\[([ xX])\]([ \t]+.*)?$", body)
    if checkbox:
        mark = checkbox.group(1)
        rest = checkbox.group(2) or ""
        stats.add("checkboxes")
        return f"&#91;{mark}&#93;{_normalize_inline(rest, stats)}"
    return _normalize_inline(body, stats)


def normalize_report(text: str) -> dict:
    """Convert Markdown or mixed text into safe Jira Wiki Markup and return a report."""
    raw = text or ""
    raw_lf = raw.replace("\r\n", "\n").replace("\r", "\n")
    if not raw_lf:
        return {
            "text": "",
            "changed": False,
            "changes": [],
            "raw-length": 0,
            "length": 0,
        }

    had_trailing_nl = raw_lf.endswith("\n")
    lines = raw_lf[:-1].split("\n") if had_trailing_nl else raw_lf.split("\n")
    out_lines: list[str] = []
    stats: set[str] = set()

    in_fence: tuple[str, str] | None = None  # (kind: "md"|"jira", closing_token)
    list_stack: list[tuple[int, str]] = []
    in_hash_list = False
    quote_buf: list[str] = []

    def flush_quote() -> None:
        nonlocal quote_buf
        if not quote_buf:
            return
        stats.add("quotes")
        if len(quote_buf) == 1:
            out_lines.append("bq. " + _normalize_inline(quote_buf[0], stats))
        else:
            out_lines.append("{quote}")
            for qline in quote_buf:
                out_lines.append(_normalize_inline(qline, stats))
            out_lines.append("{quote}")
        quote_buf = []

    def update_stack(indent_width: int, marker: str) -> str:
        nonlocal list_stack
        if not list_stack:
            list_stack = [(indent_width, marker)]
        elif indent_width > list_stack[-1][0]:
            list_stack.append((indent_width, marker))
        else:
            while len(list_stack) > 1 and indent_width < list_stack[-1][0]:
                list_stack.pop()
            if indent_width > list_stack[-1][0]:
                list_stack.append((indent_width, marker))
            else:
                list_stack[-1] = (list_stack[-1][0], marker)
        return "".join(kind for _, kind in list_stack)

    total = len(lines)
    idx = 0
    while idx < total:
        line = lines[idx]

        # Leave lines inside an open code block untouched until the closing marker.
        if in_fence is not None:
            kind, closing = in_fence
            if kind == "md":
                close_match = re.match(r"^[ \t]*(`+|~+)[ \t]*$", line)
                if close_match and close_match.group(1)[0] == closing[0] and len(close_match.group(1)) >= len(closing):
                    out_lines.append("{code}")
                    in_fence = None
                    idx += 1
                    continue
            else:
                if line.strip().lower() == f"{{{closing}}}":
                    out_lines.append(line)
                    in_fence = None
                    idx += 1
                    continue
            out_lines.append(line)
            idx += 1
            continue

        # Opening of a Markdown fenced code block.
        fence_match = _FENCE_OPEN_RE.match(line)
        if fence_match and not (fence_match.group("fence").startswith("`") and "`" in fence_match.group("info")):
            flush_quote()
            if in_hash_list:
                list_stack = [(0, "#")]
            else:
                list_stack.clear()
            stats.add("code-blocks")
            out_lines.append(_fence_open_tag(fence_match.group("info")))
            in_fence = ("md", fence_match.group("fence"))
            idx += 1
            continue

        # Opening of a multi-line Jira `{code}` / `{noformat}` block.
        jira_block = _JIRA_BLOCK_OPEN_RE.match(line)
        if jira_block:
            flush_quote()
            if in_hash_list:
                list_stack = [(0, "#")]
            else:
                list_stack.clear()
            tag = jira_block.group("tag").lower()
            params = jira_block.group("params") or ""
            if tag == "code" and params:
                new_params = _normalize_code_params(params)
                if new_params != params:
                    stats.add("code-lang")
                params = new_params
            head = f"{{{tag}:{params}}}" if params else f"{{{tag}}}"
            out_lines.append(f"{jira_block.group('indent')}{head}")
            in_fence = ("jira", tag)
            idx += 1
            continue

        # Markdown blockquote `> ...`.
        quote_match = _MD_QUOTE_RE.match(line)
        if quote_match:
            list_stack.clear()
            in_hash_list = False
            quote_buf.append(quote_match.group("body"))
            idx += 1
            continue
        flush_quote()

        if not line.strip():
            list_stack.clear()
            in_hash_list = False
            out_lines.append(line)
            idx += 1
            continue

        # Markdown horizontal rule `---` / `***` -> `----`.
        if _MD_HR_RE.match(line) and line.strip() != "----":
            list_stack.clear()
            in_hash_list = False
            stats.add("hr")
            out_lines.append("----")
            idx += 1
            continue

        # Markdown headings `# `..`###### ` vs. Jira numbered lists `# ` / `## `.
        heading_match = _HEADING_MD_RE.match(line)
        if heading_match:
            hashes = heading_match.group("hashes")
            level = len(hashes)
            if level == 1 and (in_hash_list or _starts_hash_list(lines, idx)):
                in_hash_list = True
                list_stack = [(0, "#")]
                out_lines.append("# " + _normalize_inline(heading_match.group("body"), stats))
                idx += 1
                continue
            if level >= 2 and in_hash_list:
                marker = "#" * level
                list_stack = [(i * 2, "#") for i in range(level)]
                out_lines.append(f"{marker} " + _normalize_inline(heading_match.group("body"), stats))
                idx += 1
                continue
            list_stack.clear()
            in_hash_list = False
            stats.add("headings")
            out_lines.append(f"h{level}. " + _normalize_inline(heading_match.group("body"), stats))
            idx += 1
            continue

        # Existing Jira bulleted lists (`*`, `**`, `*#`) without leading indentation.
        jira_bullet = _JIRA_BULLET_RE.match(line)
        if jira_bullet:
            stars = jira_bullet.group("stars")
            extra = jira_bullet.group("extra")
            if in_hash_list and len(stars) >= 2:
                hash_depth = 0
                for _, kind in list_stack:
                    if kind == "#":
                        hash_depth += 1
                    else:
                        break
                if hash_depth >= 1:
                    keep_hashes = min(hash_depth, len(stars) - 1)
                    prefix = ("#" * keep_hashes) + ("*" * (len(stars) - keep_hashes)) + extra
                    stats.add("lists")
                else:
                    prefix = stars + extra
            else:
                prefix = stars + extra
            list_stack = [(i * 2, ch) for i, ch in enumerate(prefix)]
            in_hash_list = prefix.startswith("#")
            out_lines.append(f"{prefix} " + _normalize_list_body(jira_bullet.group("body"), stats))
            idx += 1
            continue

        # Mixed Jira numbered + bulleted lists (`#*`, `##*`, `#*#`).
        mixed_hash = _JIRA_MIXED_HASH_RE.match(line)
        if mixed_hash:
            prefix = mixed_hash.group("prefix")
            list_stack = [(i * 2, ch) for i, ch in enumerate(prefix)]
            in_hash_list = True
            out_lines.append(f"{prefix} " + _normalize_list_body(mixed_hash.group("body"), stats))
            idx += 1
            continue

        # Markdown bulleted lists (`- item`, `  - item`, `  * item`, `+ item`).
        md_bullet = _MD_BULLET_RE.match(line)
        if md_bullet:
            width = len(md_bullet.group("indent").expandtabs(4))
            prefix = update_stack(width, "*")
            in_hash_list = prefix.startswith("#")
            stats.add("lists")
            out_lines.append(f"{prefix} " + _normalize_list_body(md_bullet.group("body"), stats))
            idx += 1
            continue

        # Markdown numbered lists (`1. item`, `  2. item`).
        if _is_ordered_md_start(lines, idx) or (list_stack and _MD_ORDERED_RE.match(line)):
            md_ordered = _MD_ORDERED_RE.match(line)
            if md_ordered:
                width = len(md_ordered.group("indent").expandtabs(4))
                prefix = update_stack(width, "#")
                in_hash_list = prefix.startswith("#")
                stats.add("ordered-lists")
                out_lines.append(f"{prefix} " + _normalize_inline(md_ordered.group("body"), stats))
                idx += 1
                continue

        # Plain text line.
        list_stack.clear()
        in_hash_list = False
        out_lines.append(_normalize_inline(line, stats))
        idx += 1

    flush_quote()
    if in_fence is not None and in_fence[0] == "md":
        out_lines.append("{code}")

    result = "\n".join(out_lines) + ("\n" if had_trailing_nl else "")
    return {
        "text": result,
        "changed": result != raw_lf,
        "changes": sorted(stats),
        "raw-length": len(raw_lf),
        "length": len(result),
    }


def normalize(text: str) -> str:
    """Normalize text to Jira Wiki Markup."""
    return normalize_report(text)["text"]


def check_rendered_html(rendered_html: str) -> dict:
    """Validate rendered HTML from a Jira response (`renderedFields` / `renderedBody` / `render`).

    Checks for three classes of rendering issues:
    1. Jira macro or renderer errors (`class="error"`, `Unknown macro:`, `Неизвестный макрос`).
    2. Accidental `<del>` strikethrough inside `<tt>` (excluding standard closed-issue links
    `<a class="issue-link"><del>...</del></a>`).
    3. Leftover raw backticks `` ` `` outside `<pre>` / `<tt>` / `<code>` (and unclosed
    `{{` / `}}` outside code blocks).
    """
    raw = rendered_html or ""
    problems: list[str] = []

    # 1. Accidental `<del>` strikethrough inside `<tt>`.
    for match in _TT_BLOCK_RE.finditer(raw):
        cleaned_tt = _ISSUE_LINK_DEL_RE.sub("", match.group("body"))
        if _DEL_TAG_RE.search(cleaned_tt):
            snippet = html.unescape(_HTML_TAG_RE.sub("", match.group(0))).strip()[:80]
            problems.append(f"ложное зачеркивание <del> внутри <tt>: {snippet}")
            break

    # 2. Outside `<pre>` / `<tt>` / `<code>`: macro/formatter errors and raw backticks.
    outside_code = _PRE_OR_TT_RE.sub(" ", raw)
    if _ERROR_CLASS_RE.search(outside_code):
        problems.append("ошибка рендера Jira (class=\"error\")")
    text_error = _ERROR_TEXT_RE.search(html.unescape(_HTML_TAG_RE.sub(" ", outside_code)))
    if text_error:
        problems.append(f"сообщение об ошибке макроса Jira: {text_error.group(0)}")

    visible_outside = html.unescape(_HTML_TAG_RE.sub(" ", outside_code))
    if "`" in visible_outside:
        problems.append("в тексте вне <pre>/<tt> остались неконвертированные обратные кавычки (`)")
    if "{{" in visible_outside or "}}" in visible_outside:
        problems.append("в тексте вне <pre>/<tt> остались нераскрытые скобки {{ / }}")

    return {"ok": not problems, "problems": problems}


def markup_summary(norm: dict, *, include_preview: bool = False) -> dict:
    """Short normalization summary for reporting (includes a preview in dry-run mode)."""
    summary = {
        "normalized": bool(norm["changed"]),
        "changes": list(norm["changes"]),
        "raw-length": norm["raw-length"],
        "length": norm["length"],
    }
    if include_preview and norm["changed"]:
        text = norm["text"]
        summary["preview"] = text[:1000]
        summary["preview-truncated"] = len(text) > 1000
    return summary


def check_rendered_field(rendered_html, *, source: str) -> dict:
    """Validate HTML from `renderedFields` / `renderedBody` if returned by the server."""
    if not isinstance(rendered_html, str):
        return {"checked": False, "source": None, "ok": True, "problems": []}
    return {"checked": True, "source": source, **check_rendered_html(rendered_html)}


__all__ = [
    "CODE_LANGUAGE_ALIASES",
    "JIRA_KNOWN_MACROS",
    "SUPPORTED_CODE_LANGUAGES",
    "check_rendered_field",
    "check_rendered_html",
    "markup_summary",
    "normalize",
    "normalize_report",
]

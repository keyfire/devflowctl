"""Confluence project documents from Markdown and targeted section updates.

Supports bidirectional conversion between template-flavored Markdown (`status`, `jira`,
`plantuml`, `expand`, `@login`, attachments `![caption](file.png)`, task lists, and status
emoticons) and Confluence storage XHTML (`doc-pull`), single-section replacement by heading
while preserving `ac:task-id` and `ac:inline-comment-marker`, appending to the
project work-log table (`doc-journal`), updating header checkpoints (`doc-cp`), and checking word
budgets, typography, XML, and attachments (`doc-check`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import difflib
import hashlib
import html
import html.entities
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from . import confluence
from .errors import ConfigError
from .httpjson import read_text, save_json, save_text

NS_AC = "http://atlassian.com/content"
NS_RI = "http://atlassian.com/resource/identifier"
NS_AT = "http://atlassian.com/template"
AC = f"{{{NS_AC}}}"
RI = f"{{{NS_RI}}}"
AT = f"{{{NS_AT}}}"

MANIFEST_NAME = "manifest.json"
BASE_XML_NAME = ".base.xml"

DEFAULT_BUDGETS = {
    "Тема": 100,
    "Требования": 200,
    "Текущее положение": 400,
    "Анализ": 700,
}
DEFAULT_EXPAND_BUDGETS = {
    "Анализ": 1900,
}

EMOTICON_TO_SIGN = {"plus": "✚", "minus": "⛔", "warning": "⚠"}
SIGN_TO_EMOTICON = {
    "✚": "plus",
    "➕": "plus",
    "⛔": "minus",
    "⚠\ufe0f": "warning",
    "⚠": "warning",
}

CALLOUT_MACROS = ("expand", "info", "note", "warning", "tip", "panel")
XML_ENTITIES = frozenset({"amp", "lt", "gt", "quot", "apos"})
WORD_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё_/]+")

PDOC_FORBIDDEN_TYPOGRAPHY = (
    ("&mdash;", "длинное тире сущностью &mdash; – замените на среднее тире"),
    ("\u2014", "длинное тире U+2014 – замените на среднее тире U+2013 (–)"),
    ("&hellip;", "многоточие сущностью &hellip; – замените на три точки (...)"),
    ("\u2026", "многоточие одним знаком U+2026 – замените на три точки (...)"),
    ("&laquo;", "кавычка-елочка &laquo; – используйте прямые кавычки (\")"),
    ("&raquo;", "кавычка-елочка &raquo; – используйте прямые кавычки (\")"),
    ("\u00ab", "кавычка-елочка U+00AB – используйте прямые кавычки (\")"),
    ("\u00bb", "кавычка-елочка U+00BB – используйте прямые кавычки (\")"),
    ("&ldquo;", "кудрявая кавычка &ldquo; – используйте прямые кавычки (\")"),
    ("&rdquo;", "кудрявая кавычка &rdquo; – используйте прямые кавычки (\")"),
    ("&lsquo;", "кудрявая кавычка &lsquo; – используйте прямые кавычки (')"),
    ("&rsquo;", "кудрявая кавычка &rsquo; – используйте прямые кавычки (')"),
    ("\u201c", "кудрявая кавычка U+201C – используйте прямые кавычки (\")"),
    ("\u201d", "кудрявая кавычка U+201D – используйте прямые кавычки (\")"),
    ("\u2018", "кудрявая кавычка U+2018 – используйте прямые кавычки (')"),
    ("\u2019", "кудрявая кавычка U+2019 – используйте прямые кавычки (')"),
)

_STRUCTURE_TOKEN = re.compile(
    r"<(?P<close>/?)(?P<name>ac:structured-macro|table|h[1-6])(?P<attrs>(?:\s[^>]*?)?)(?P<empty>/?)>",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SectionSpan:
    """Character-offset span of a section in the raw storage XHTML."""

    level: int
    title: str
    start: int
    body_start: int
    end: int
    heading_xml: str


def clean_heading_text(inner_xml: str) -> str:
    """Plain section heading stripped of HTML tags and non-breaking spaces."""
    plain = re.sub(r"<[^>]+>", "", inner_xml or "")
    plain = html.unescape(plain).replace("\xa0", " ")
    return re.sub(r"\s+", " ", plain).strip()


def scan_sections(storage: str) -> list[SectionSpan]:
    """All top-level section headings outside tables, macros, CDATA, and comments."""
    text = storage or ""
    masked = confluence._masked(text)
    macro_depth = 0
    table_depth = 0
    open_heading: tuple[int, int, int] | None = None
    raw: list[tuple[int, str, int, int, str]] = []

    for match in _STRUCTURE_TOKEN.finditer(masked):
        name = match.group("name").lower()
        closing = bool(match.group("close"))
        empty = bool(match.group("empty")) and not closing
        if name == "ac:structured-macro":
            if closing and macro_depth > 0:
                macro_depth -= 1
            elif not closing and not empty:
                macro_depth += 1
        elif name == "table":
            if closing and table_depth > 0:
                table_depth -= 1
            elif not closing and not empty:
                table_depth += 1
        elif macro_depth == 0 and table_depth == 0 and name[0] == "h":
            level = int(name[1:])
            if not closing and not empty:
                open_heading = (level, match.start(), match.end())
            elif closing and open_heading is not None and open_heading[0] == level:
                _, h_start, inner_start = open_heading
                body_start = match.end()
                inner_xml = text[inner_start : match.start()]
                raw.append((
                    level,
                    clean_heading_text(inner_xml),
                    h_start,
                    body_start,
                    text[h_start:body_start],
                ))
                open_heading = None

    spans: list[SectionSpan] = []
    for idx, (level, title, h_start, body_start, heading_xml) in enumerate(raw):
        end = len(text)
        for next_level, _, next_start, _, _ in raw[idx + 1 :]:
            if next_level <= level:
                end = next_start
                break
        spans.append(SectionSpan(
            level=level,
            title=title,
            start=h_start,
            body_start=body_start,
            end=end,
            heading_xml=heading_xml,
        ))
    return spans


def find_section(storage: str, title: str) -> SectionSpan:
    """Find a section by heading; raise a clear ConfigError if missing or duplicated."""
    wanted = re.sub(r"\s+", " ", (title or "").replace("\xa0", " ")).strip()
    if not wanted:
        raise ConfigError("не указан заголовок раздела (--section)")
    spans = scan_sections(storage)
    exact = [s for s in spans if s.title == wanted]
    matches = exact or [s for s in spans if s.title.casefold() == wanted.casefold()]
    if not matches:
        available = ", ".join(f'"{s.title}"' for s in spans) or "заголовков нет"
        raise ConfigError(f'раздел "{wanted}" на странице не найден; доступные разделы: {available}')
    if len(matches) > 1:
        raise ConfigError(
            f'заголовок "{wanted}" встречается на странице {len(matches)} раза – точечная замена неоднозначна'
        )
    return matches[0]


def _is_toc_only(body_xml: str) -> bool:
    """Check whether the table-of-contents section contains only the toc macro with no user text.
    """
    without_toc = re.sub(
        r'<ac:structured-macro\b[^>]*\bac:name\s*=\s*["\']toc["\'][^>]*?(?:/>|>.*?</ac:structured-macro>)',
        "",
        body_xml or "",
        flags=re.DOTALL | re.IGNORECASE,
    )
    leftover = re.sub(r"</?(?:p|div|span|br)\b[^>]*>|&nbsp;|\s+", "", without_toc, flags=re.IGNORECASE)
    return leftover == ""


def section_slug(index: int, title: str) -> str:
    """Section filename used by doc-pull (e.g. `01-topic.md`, `04-analysis.md`)."""
    cleaned = re.sub(r"[^0-9A-Za-zА-Яа-яЁё]+", "-", (title or "").strip().lower()).strip("-")
    slug = cleaned[:48].strip("-") or f"section-{index}"
    return f"{index:02d}-{slug}.md"


def parse_xml_fragment(storage: str) -> ET.Element:
    """Parse a storage XHTML fragment into an XML tree while preserving CDATA intact."""
    kept: list[str] = []

    def hide(match: re.Match) -> str:
        kept.append(match.group(0))
        return f"\x00{len(kept) - 1}\x00"

    def numeric(match: re.Match) -> str:
        name = match.group(1)
        if name in XML_ENTITIES:
            return match.group(0)
        code = html.entities.name2codepoint.get(name)
        return f"&#{code};" if code else match.group(0)

    masked = confluence.CDATA.sub(hide, storage or "")
    converted = confluence.NAMED_ENTITY.sub(numeric, masked)
    restored = confluence.KEEP.sub(lambda m: kept[int(m.group(1))], converted)
    wrapped = f'<root {confluence.STORAGE_NAMESPACES}>{restored}</root>'
    try:
        return ET.fromstring(wrapped)
    except ET.ParseError as exc:
        problem = confluence.markup_problem(storage)
        raise ConfigError(f"разметка storage не разбирается как XML: {problem or exc}") from exc

@dataclass
class RenderContext:
    """Markdown-to-storage render options: Jira server, `@login` -> `userKey` map, and task
    counter.
    """

    jira_server: str = ""
    jira_server_id: str = ""
    user_map: dict[str, str] = field(default_factory=dict)
    user_resolver: object = None
    allow_unresolved_users: bool = False
    next_task_id: int = 1
    attachments: list[str] = field(default_factory=list)

    def resolve_user(self, login: str) -> tuple[str, str]:
        """Return ('userkey', val) or ('username', login)."""
        clean = (login or "").strip()
        if self.user_map and clean in self.user_map:
            return "userkey", self.user_map[clean]
        if self.user_map:
            for key, ukey in self.user_map.items():
                if key.casefold() == clean.casefold():
                    return "userkey", ukey
        if callable(self.user_resolver):
            ukey = self.user_resolver(clean)
            if ukey:
                if self.user_map is not None:
                    self.user_map[clean] = ukey
                return "userkey", ukey
        if self.allow_unresolved_users:
            return "username", clean
        raise ConfigError(
            f'пользователь @{clean} не найден в Confluence (передайте существующий логин или @userkey:<ключ>)'
        )

    def allocate_task_id(self, explicit: str | None = None) -> str:
        if explicit:
            try:
                num = int(explicit)
                if num >= self.next_task_id:
                    self.next_task_id = num + 1
            except ValueError:
                pass
            return explicit
        allocated = str(self.next_task_id)
        self.next_task_id += 1
        return allocated


def escape_storage_text(text: str) -> str:
    """Escape plain text for storage XHTML, converting en-dashes and arrows to HTML 4 entities."""
    escaped = html.escape(text or "", quote=False)
    return escaped.replace("–", "&ndash;").replace("→", "&rarr;")


def status_macro(title: str, colour: str = "") -> str:
    """Render a status lozenge macro in canonical Confluence storage format."""
    parts = []
    if colour:
        parts.append(f'<ac:parameter ac:name="colour">{escape_storage_text(colour.strip())}</ac:parameter>')
    parts.append(f'<ac:parameter ac:name="title">{escape_storage_text(title.strip())}</ac:parameter>')
    return f'<ac:structured-macro ac:name="status" ac:schema-version="1">{"".join(parts)}</ac:structured-macro>'


def image_markup(caption: str, target: str, width: str = "", ctx: RenderContext | None = None) -> str:
    """Render an attached or external image with quotes escaped in `ac:alt`."""
    attrs = []
    if width:
        attrs.append(f'ac:width="{html.escape(str(width), quote=True)}"')
    if caption:
        attrs.append(f'ac:alt="{html.escape(caption, quote=True)}"')
    attr_str = (" " + " ".join(attrs)) if attrs else ""
    raw_target = (target or "").strip()
    if raw_target.lower().startswith(("http://", "https://")):
        inner = f'<ri:url ri:value="{html.escape(raw_target, quote=True)}" />'
    else:
        filename = Path(raw_target).name.strip()
        if not filename:
            raise ConfigError(f"пустое имя файла в изображении ![{caption}]({target})")
        if ctx is not None and ctx.attachments is not None and filename not in ctx.attachments:
            ctx.attachments.append(filename)
        inner = f'<ri:attachment ri:filename="{html.escape(filename, quote=True)}" />'
    return f"<ac:image{attr_str}>{inner}</ac:image>"


def _page_link_markup(spec: str) -> str:
    label = ""
    target = spec
    if "|" in spec:
        target, label = spec.split("|", 1)
    if "]]>" in label:
        raise ConfigError('подпись ссылки [page:...] содержит "]]>" – недопустимо внутри CDATA')
    space = ""
    if ":" in target:
        maybe_space, rest = target.split(":", 1)
        if re.fullmatch(r"[A-Za-z0-9_~]+", maybe_space.strip()):
            space, target = maybe_space.strip(), rest
    attrs = []
    if space:
        attrs.append(f'ri:space-key="{html.escape(space, quote=True)}"')
    attrs.append(f'ri:content-title="{html.escape(target.strip(), quote=True)}"')
    body = f"<ac:plain-text-link-body><![CDATA[{label}]]></ac:plain-text-link-body>" if label else ""
    return f'<ac:link><ri:page {" ".join(attrs)} />{body}</ac:link>'

_INLINE_TOKEN = re.compile(
    r"(?P<code>`[^`]+`)"
    r"|\[comment:(?P<cref>[^\]]+)\](?P<cbody>.*?)\[/comment\]"
    r"|!\[(?P<icaption>[^\]]*)\]\((?P<itarget>[^)]+)\)(?:\{width=(?P<iwidth>\d+)\})?"
    r"|\[status:(?P<stitle>[^\]|]+)(?:\|(?P<scolour>[^\]]+))?\](?P<sspace> ?)"
    r"|\{\{(?P<legacy_status>ВЫБРАН|ПРЕДЛОЖЕН)\}\}(?P<lspace> ?)"
    r"|\[jira:(?P<jira>[A-Z][A-Z0-9_]*-\d+)\]"
    r"|\[page:(?P<page>[^\]]+)\]"
    r"|\[time:(?P<time>\d{4}-\d{2}-\d{2})\]"
    r"|\[placeholder:(?P<placeholder>[^\]]+)\]"
    r"|\[emoticon:(?P<ename>[A-Za-z0-9_-]+)\](?P<espace> ?)"
    r"|(?P<esign>✚|➕|⛔|⚠\ufe0f|⚠)(?P<esign_space> ?)"
    r"|\[(?P<llabel>(?:`[^`]*`|[^\]])+)\]\((?P<lurl>[^)]+)\)"
    r"|(?<![A-Za-z0-9._/@:-])@(?:userkey:(?P<ukey>[A-Za-z0-9_-]+)|(?P<ulogin>[A-Za-z](?:[A-Za-z0-9._-]*[A-Za-z0-9_])?))"
    r"|\*\*(?P<bold>.+?)\*\*"
    r"|(?<!\*)\*(?P<italic>[^*\n]+?)\*(?!\*)"
    r"|(?P<br><br\s*/?>)",
    re.DOTALL,
)

_TASK_COMMENT_RE = re.compile(r"\s*<!--\s*task-id:([A-Za-z0-9_-]+)\s*-->\s*$")


def md_inline_to_storage(text: str, ctx: RenderContext | None = None) -> str:
    """Convert inline Markdown markup with template macros into storage XHTML."""
    if not text:
        return ""
    if ctx is None:
        ctx = RenderContext(allow_unresolved_users=True)
    out: list[str] = []
    pos = 0
    for match in _INLINE_TOKEN.finditer(text):
        out.append(escape_storage_text(text[pos : match.start()]))
        if match.group("code") is not None:
            inner = match.group("code")[1:-1]
            out.append(f"<code>{html.escape(inner, quote=False)}</code>")
        elif match.group("cref") is not None:
            ref = html.escape(match.group("cref").strip(), quote=True)
            body = md_inline_to_storage(match.group("cbody"), ctx)
            out.append(f'<ac:inline-comment-marker ac:ref="{ref}">{body}</ac:inline-comment-marker>')
        elif match.group("itarget") is not None:
            out.append(image_markup(
                match.group("icaption") or "",
                match.group("itarget"),
                width=match.group("iwidth") or "",
                ctx=ctx,
            ))
        elif match.group("stitle") is not None:
            out.append(status_macro(match.group("stitle"), match.group("scolour") or ""))
            if match.group("sspace"):
                out.append("&nbsp;")
        elif match.group("legacy_status") is not None:
            word = match.group("legacy_status")
            colour = "Green" if word == "ВЫБРАН" else "Yellow"
            out.append(status_macro(word, colour))
            if match.group("lspace"):
                out.append("&nbsp;")
        elif match.group("jira") is not None:
            out.append(confluence.jira_macro(
                match.group("jira"),
                server=ctx.jira_server,
                server_id=ctx.jira_server_id,
            ))
        elif match.group("page") is not None:
            out.append(_page_link_markup(match.group("page")))
        elif match.group("time") is not None:
            out.append(f'<time datetime="{match.group("time")}" />')
        elif match.group("placeholder") is not None:
            out.append(f'<ac:placeholder>{escape_storage_text(match.group("placeholder"))}</ac:placeholder>')
        elif match.group("ename") is not None:
            name = html.escape(match.group("ename"), quote=True)
            out.append(f'<ac:emoticon ac:name="{name}" />')
            if match.group("espace"):
                out.append("&nbsp;")
        elif match.group("esign") is not None:
            ename = SIGN_TO_EMOTICON[match.group("esign")]
            out.append(f'<ac:emoticon ac:name="{ename}" />')
            if match.group("esign_space"):
                out.append("&nbsp;")
        elif match.group("lurl") is not None:
            url = html.escape(match.group("lurl").strip(), quote=True)
            label = md_inline_to_storage(match.group("llabel"), ctx)
            out.append(f'<a href="{url}">{label}</a>')
        elif match.group("ukey") is not None:
            out.append(confluence.user_link(match.group("ukey")))
        elif match.group("ulogin") is not None:
            attr, val = ctx.resolve_user(match.group("ulogin"))
            if attr == "userkey":
                out.append(confluence.user_link(val))
            else:
                out.append(f'<ac:link><ri:user ri:username="{html.escape(val, quote=True)}" /></ac:link>')
        elif match.group("bold") is not None:
            out.append(f'<strong>{md_inline_to_storage(match.group("bold"), ctx)}</strong>')
        elif match.group("italic") is not None:
            out.append(f'<em>{md_inline_to_storage(match.group("italic"), ctx)}</em>')
        elif match.group("br") is not None:
            out.append("<br />")
        pos = match.end()
    out.append(escape_storage_text(text[pos:]))
    return "".join(out)

_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})\s*([A-Za-z0-9_+-]*)\s*$")
_CALLOUT_OPEN_RE = re.compile(
    rf"^(:{{3,}})({'|'.join(CALLOUT_MACROS)})(?:\s+(.*?))?\s*$",
    re.IGNORECASE,
)
_DETAILS_OPEN_RE = re.compile(r"^<details>\s*<summary>(.*?)</summary>\s*$", re.IGNORECASE)
_DETAILS_CLOSE_RE = re.compile(r"^</details>\s*$", re.IGNORECASE)
_HEADING_MD_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_TASK_ITEM_RE = re.compile(r"^( *)[-*]\s+\[([ xX])\]\s*(.*)$")
_LIST_ITEM_RE = re.compile(r"^( *)(?:([-*])|(\d+)\.)\s+(.*)$")
_HR_RE = re.compile(r"^\s*(?:---+|\*\*\*+)\s*$")


def _split_table_row(line: str) -> list[str]:
    """Split a Markdown table row on '|' without splitting inside [...] or `...`."""
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith(r"\|"):
        stripped = stripped[:-1]
    cells: list[str] = []
    buf: list[str] = []
    in_code = False
    brackets = 0
    idx = 0
    while idx < len(stripped):
        ch = stripped[idx]
        if ch == "\\" and idx + 1 < len(stripped) and stripped[idx + 1] == "|":
            buf.append("|")
            idx += 2
            continue
        if ch == "`":
            in_code = not in_code
        elif not in_code:
            if ch == "[":
                brackets += 1
            elif ch == "]" and brackets > 0:
                brackets -= 1
            elif ch == "|" and brackets == 0:
                cells.append("".join(buf).strip())
                buf = []
                idx += 1
                continue
        buf.append(ch)
        idx += 1
    cells.append("".join(buf).strip())
    return cells


def _is_table_divider(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped:
        return False
    cells = _split_table_row(stripped)
    return bool(cells) and all(bool(re.fullmatch(r":?-{2,}:?", c)) for c in cells)


def _strip_block_comments(md_text: str) -> str:
    """Strip multi-line template HTML comments while keeping <!-- task-id:... --> markers."""
    def keep_task(match: re.Match) -> str:
        raw = match.group(0)
        if re.fullmatch(r"<!--\s*task-id:[A-Za-z0-9_-]+\s*-->", raw.strip()):
            return raw
        return ""

    return re.sub(r"<!--.*?-->", keep_task, md_text or "", flags=re.DOTALL)


def _callout_macro(kind: str, title: str, body_xml: str) -> str:
    kind = kind.lower()
    param = f'<ac:parameter ac:name="title">{escape_storage_text(title)}</ac:parameter>' if title else ""
    return (
        f'<ac:structured-macro ac:name="{kind}" ac:schema-version="1">'
        f"{param}<ac:rich-text-body>{body_xml}</ac:rich-text-body></ac:structured-macro>"
    )


def _code_or_plantuml_macro(lang: str, body: str) -> str:
    if "]]>" in body:
        raise ConfigError(f'блок кода {lang or ""} содержит "]]>" – недопустимо внутри CDATA')
    if lang.lower() == "plantuml":
        return (
            '<ac:structured-macro ac:name="plantuml" ac:schema-version="1">'
            '<ac:parameter ac:name="dropshadow">false</ac:parameter>'
            '<ac:parameter ac:name="separation">false</ac:parameter>'
            '<ac:parameter ac:name="format">SVG</ac:parameter>'
            '<ac:parameter ac:name="atlassian-macro-output-type">BLOCK</ac:parameter>'
            f"<ac:plain-text-body><![CDATA[{body}]]></ac:plain-text-body></ac:structured-macro>"
        )
    param = f'<ac:parameter ac:name="language">{escape_storage_text(lang)}</ac:parameter>' if lang else ""
    return (
        f'<ac:structured-macro ac:name="code" ac:schema-version="1">{param}'
        f"<ac:plain-text-body><![CDATA[{body}]]></ac:plain-text-body></ac:structured-macro>"
    )

def _parse_task_list(lines: list[str], idx: int, base_indent: int, ctx: RenderContext) -> tuple[str, int]:
    items: list[str] = []
    n = len(lines)
    while idx < n:
        match = _TASK_ITEM_RE.match(lines[idx])
        if not match:
            break
        indent = len(match.group(1))
        if indent < base_indent:
            break
        if indent > base_indent:
            sub_xml, idx = _parse_task_list(lines, idx, indent, ctx)
            if items:
                items[-1] = items[-1][:-10] + sub_xml + "</ac:task>"
            continue
        status = "complete" if match.group(2).lower() == "x" else "incomplete"
        raw_body = match.group(3)
        explicit_id = None
        id_match = _TASK_COMMENT_RE.search(raw_body)
        if id_match:
            explicit_id = id_match.group(1)
            raw_body = raw_body[: id_match.start()].rstrip()
        task_id = ctx.allocate_task_id(explicit_id)
        body_xml = md_inline_to_storage(raw_body, ctx) if raw_body.strip() else "&nbsp;"
        items.append(
            f"<ac:task><ac:task-id>{html.escape(task_id)}</ac:task-id>"
            f"<ac:task-status>{status}</ac:task-status>"
            f"<ac:task-body>{body_xml}</ac:task-body></ac:task>"
        )
        idx += 1
    return f"<ac:task-list>{''.join(items)}</ac:task-list>", idx


def _parse_list(lines: list[str], idx: int, base_indent: int, ctx: RenderContext) -> tuple[str, int]:
    first = _LIST_ITEM_RE.match(lines[idx])
    assert first is not None
    ordered = first.group(3) is not None
    tag = "ol" if ordered else "ul"
    items: list[str] = []
    n = len(lines)
    while idx < n:
        if _TASK_ITEM_RE.match(lines[idx]):
            break
        match = _LIST_ITEM_RE.match(lines[idx])
        if not match:
            break
        indent = len(match.group(1))
        if indent < base_indent:
            break
        if indent > base_indent:
            sub_xml, idx = _parse_list(lines, idx, indent, ctx)
            if items:
                items[-1] = items[-1][:-5] + sub_xml + "</li>"
            continue
        item_ordered = match.group(3) is not None
        if item_ordered != ordered:
            break
        body_lines = [match.group(4)]
        idx += 1
        while idx < n:
            nxt = lines[idx]
            if not nxt.strip():
                break
            if (
                _TASK_ITEM_RE.match(nxt)
                or _LIST_ITEM_RE.match(nxt)
                or _HEADING_MD_RE.match(nxt)
                or _FENCE_OPEN_RE.match(nxt)
                or _CALLOUT_OPEN_RE.match(nxt)
                or _DETAILS_OPEN_RE.match(nxt)
            ):
                break
            if nxt.startswith(" " * (base_indent + 2)):
                body_lines.append(nxt.strip())
                idx += 1
            else:
                break
        item_xml = "<br />".join(md_inline_to_storage(part, ctx) for part in body_lines)
        items.append(f"<li>{item_xml}</li>")
    return f"<{tag}>{''.join(items)}</{tag}>", idx


def _is_block_boundary(lines: list[str], idx: int) -> bool:
    line = lines[idx]
    if not line.strip():
        return True
    if line.lstrip().startswith("<!--") and not _TASK_COMMENT_RE.search(line):
        return True
    if (
        _HEADING_MD_RE.match(line)
        or _FENCE_OPEN_RE.match(line)
        or _CALLOUT_OPEN_RE.match(line)
        or _DETAILS_OPEN_RE.match(line)
        or _DETAILS_CLOSE_RE.match(line)
        or _TASK_ITEM_RE.match(line)
        or _LIST_ITEM_RE.match(line)
        or _HR_RE.match(line)
        or line.lstrip().startswith(">")
    ):
        return True
    return "|" in line and idx + 1 < len(lines) and _is_table_divider(lines[idx + 1])

_STANDALONE_IMAGE_RE = re.compile(
    r"^!\[(?P<icaption>[^\]]*)\]\((?P<itarget>[^)]+)\)(?:\{width=(?P<iwidth>\d+)\})?\s*$"
)


def _render_md_lines(
    lines: list[str],
    *,
    heading_shift: int,
    ctx: RenderContext,
) -> str:
    out: list[str] = []
    idx = 0
    n = len(lines)
    while idx < n:
        line = lines[idx]
        stripped = line.strip()
        if not stripped:
            idx += 1
            continue
        if stripped.startswith("<!--") and not _TASK_COMMENT_RE.search(line):
            while idx < n and "-->" not in lines[idx]:
                idx += 1
            idx += 1
            continue
        fence = _FENCE_OPEN_RE.match(line)
        if fence:
            marker, lang = fence.group(1), fence.group(2)
            close_re = re.compile(rf"^{re.escape(marker[0])}{{{len(marker)},}}\s*$")
            idx += 1
            body_lines: list[str] = []
            while idx < n and not close_re.match(lines[idx]):
                body_lines.append(lines[idx])
                idx += 1
            if idx >= n:
                raise ConfigError(f"не закрыт блок кода {marker}{lang}")
            idx += 1
            out.append(_code_or_plantuml_macro(lang, "\n".join(body_lines)))
            continue
        callout = _CALLOUT_OPEN_RE.match(line)
        if callout:
            kind = callout.group(2).lower()
            title = (callout.group(3) or "").strip()
            idx += 1
            depth = 1
            inner_lines: list[str] = []
            while idx < n and depth > 0:
                if _CALLOUT_OPEN_RE.match(lines[idx]):
                    depth += 1
                    inner_lines.append(lines[idx])
                elif re.match(r"^:{3,}\s*$", lines[idx]):
                    depth -= 1
                    if depth > 0:
                        inner_lines.append(lines[idx])
                else:
                    inner_lines.append(lines[idx])
                idx += 1
            if depth != 0:
                raise ConfigError(f'не закрыт блок :::"{kind}" ({title})')
            body_xml = _render_md_lines(inner_lines, heading_shift=heading_shift, ctx=ctx)
            out.append(_callout_macro(kind, title, body_xml))
            continue
        details = _DETAILS_OPEN_RE.match(line)
        if details:
            title = details.group(1).strip()
            idx += 1
            depth = 1
            inner_lines = []
            while idx < n and depth > 0:
                if _DETAILS_OPEN_RE.match(lines[idx]):
                    depth += 1
                    inner_lines.append(lines[idx])
                elif _DETAILS_CLOSE_RE.match(lines[idx]):
                    depth -= 1
                    if depth > 0:
                        inner_lines.append(lines[idx])
                else:
                    inner_lines.append(lines[idx])
                idx += 1
            if depth != 0:
                raise ConfigError(f'не закрыт блок <details> ("{title}")')
            body_xml = _render_md_lines(inner_lines, heading_shift=heading_shift, ctx=ctx)
            out.append(_callout_macro("expand", title, body_xml))
            continue
        heading = _HEADING_MD_RE.match(line)
        if heading:
            level = min(6, max(1, len(heading.group(1)) + heading_shift))
            out.append(f"<h{level}>{md_inline_to_storage(heading.group(2), ctx)}</h{level}>")
            idx += 1
            continue
        if _HR_RE.match(line):
            out.append("<hr />")
            idx += 1
            continue
        if "|" in line and idx + 1 < n and _is_table_divider(lines[idx + 1]):
            headers = _split_table_row(line)
            idx += 2
            rows: list[list[str]] = []
            while idx < n and lines[idx].strip() and "|" in lines[idx]:
                row = _split_table_row(lines[idx])
                if len(row) < len(headers):
                    row.extend([""] * (len(headers) - len(row)))
                rows.append(row)
                idx += 1
            th_xml = "".join(f"<th>{md_inline_to_storage(h, ctx)}</th>" for h in headers)
            tr_xml = [f"<tr>{th_xml}</tr>"]
            for row in rows:
                td_xml = "".join(
                    f"<td>{md_inline_to_storage(c, ctx) if c else '<br />'}</td>" for c in row
                )
                tr_xml.append(f"<tr>{td_xml}</tr>")
            out.append(f'<table class="wrapped"><tbody>{"".join(tr_xml)}</tbody></table>')
            continue
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while idx < n and lines[idx].strip().startswith(">"):
                q_lines.append(re.sub(r"^\s*>\s?", "", lines[idx]))
                idx += 1
            q_body = "<br />".join(md_inline_to_storage(q, ctx) for q in q_lines if q.strip())
            out.append(f"<blockquote><p>{q_body}</p></blockquote>")
            continue
        task_m = _TASK_ITEM_RE.match(line)
        if task_m:
            t_xml, idx = _parse_task_list(lines, idx, len(task_m.group(1)), ctx)
            out.append(t_xml)
            continue
        list_m = _LIST_ITEM_RE.match(line)
        if list_m:
            l_xml, idx = _parse_list(lines, idx, len(list_m.group(1)), ctx)
            out.append(l_xml)
            continue
        p_lines = [line.strip()]
        idx += 1
        while idx < n and not _is_block_boundary(lines, idx):
            p_lines.append(lines[idx].strip())
            idx += 1
        if len(p_lines) == 1:
            img_m = _STANDALONE_IMAGE_RE.match(p_lines[0])
            if img_m:
                out.append(image_markup(
                    img_m.group("icaption") or "",
                    img_m.group("itarget"),
                    width=img_m.group("iwidth") or "",
                    ctx=ctx,
                ))
                continue
        out.append(f"<p>{'<br />'.join(md_inline_to_storage(p, ctx) for p in p_lines)}</p>")
    return "".join(out)


def md_to_storage(
    md_text: str,
    *,
    heading_shift: int = -1,
    ctx: RenderContext | None = None,
) -> str:
    """Convert Markdown text into Confluence storage XHTML."""
    if ctx is None:
        ctx = RenderContext(allow_unresolved_users=True)
    normalized = (md_text or "").replace("\r\n", "\n").replace("\r", "\n")
    return _render_md_lines(normalized.split("\n"), heading_shift=heading_shift, ctx=ctx)

def _xml_local(tag: str) -> str:
    if tag.startswith(AC):
        return "ac:" + tag[len(AC) :]
    if tag.startswith(RI):
        return "ri:" + tag[len(RI) :]
    if tag.startswith(AT):
        return "at:" + tag[len(AT) :]
    return tag.lower()


def _macro_params(node: ET.Element) -> dict[str, str]:
    params: dict[str, str] = {}
    for param in node.findall(AC + "parameter"):
        key = (param.get(AC + "name") or param.get("name") or "").strip()
        if key:
            params[key] = "".join(param.itertext())
    return params


def _status_macro_parts(node: ET.Element) -> tuple[str, str]:
    """Extract (title, colour) from a status macro without dropping text when ac:name="" is empty.
    """
    params = _macro_params(node)
    title = params.get("title", "").strip()
    colour = params.get("colour", "").strip()
    if not title:
        for param in node.findall(AC + "parameter"):
            key = (param.get(AC + "name") or param.get("name") or "").strip()
            if not key:
                text = "".join(param.itertext()).strip()
                if text:
                    title = text
                    break
    return title, colour


def _wrap_emphasis(marker: str, inner: str) -> str:
    if not inner:
        return ""
    lead = inner[: len(inner) - len(inner.lstrip(" "))]
    trail = inner[len(inner.rstrip(" ")) :]
    core = inner.strip(" ")
    return f"{lead}{marker}{core}{marker}{trail}" if core else inner


def _escape_table_pipes(cell: str) -> str:
    """Escape '|' outside [...] and `...` inside a Markdown table cell."""
    out: list[str] = []
    in_code = False
    brackets = 0
    for ch in cell:
        if ch == "`":
            in_code = not in_code
        elif not in_code:
            if ch == "[":
                brackets += 1
            elif ch == "]" and brackets > 0:
                brackets -= 1
            elif ch == "|" and brackets == 0:
                out.append(r"\|")
                continue
        out.append(ch)
    return "".join(out)


def _inline_children_to_md(
    node: ET.Element,
    *,
    in_table: bool = False,
    users_by_key: dict[str, str] | None = None,
) -> str:
    parts = [(node.text or "").replace("\xa0", " ")]
    for child in node:
        parts.append(_inline_node_to_md(child, in_table=in_table, users_by_key=users_by_key))
        parts.append((child.tail or "").replace("\xa0", " "))
    return "".join(parts)


_INLINE_BLOCK_TAGS = frozenset(
    {
        "p", "div", "li", "ul", "ol",
        "h1", "h2", "h3", "h4", "h5", "h6",
        "blockquote", "pre",
        "table", "thead", "tbody", "tfoot", "tr", "td", "th",
    }
)


def _rich_body_to_inline(container: ET.Element, render_node) -> str:
    """Collapse <ac:rich-text-body> content into a single inline line without merging blocks."""
    chunks: list[str] = []

    def walk(node: ET.Element) -> None:
        buf: list[str] = []
        lead = (node.text or "").replace("\xa0", " ")
        if lead:
            buf.append(lead)

        def flush() -> None:
            if not buf:
                return
            piece = _clean_md_line("".join(buf))
            buf.clear()
            if piece:
                chunks.append(piece)

        for child in node:
            ctag = _xml_local(child.tag)
            if ctag in _INLINE_BLOCK_TAGS:
                flush()
                walk(child)
            else:
                buf.append(render_node(child))
            tail = (child.tail or "").replace("\xa0", " ")
            if tail:
                buf.append(tail)
        flush()

    walk(container)
    return " ".join(chunks)


def _inline_node_to_md(
    node: ET.Element,
    *,
    in_table: bool = False,
    users_by_key: dict[str, str] | None = None,
) -> str:
    tag = _xml_local(node.tag)
    if tag == "code":
        return f"`{''.join(node.itertext()).replace(chr(160), ' ')}`"
    if tag in ("strong", "b"):
        return _wrap_emphasis("**", _inline_children_to_md(node, in_table=in_table, users_by_key=users_by_key))
    if tag in ("em", "i"):
        return _wrap_emphasis("*", _inline_children_to_md(node, in_table=in_table, users_by_key=users_by_key))
    if tag == "br":
        return "<br />" if in_table else "\n"
    if tag == "a":
        href = node.get("href") or ""
        label = _inline_children_to_md(node, in_table=in_table, users_by_key=users_by_key)
        return f"[{label}]({href})" if href else label
    if tag == "time":
        dt = node.get("datetime") or ""
        return f"[time:{dt}]" if dt else ""
    if tag == "ac:placeholder":
        return f"[placeholder:{''.join(node.itertext()).replace(chr(160), ' ').strip()}]"
    if tag == "ac:inline-comment-marker":
        ref = node.get(AC + "ref") or node.get("ref") or ""
        inner = _inline_children_to_md(node, in_table=in_table, users_by_key=users_by_key)
        return f"[comment:{ref}]{inner}[/comment]" if ref else inner
    if tag == "ac:emoticon":
        ename = node.get(AC + "name") or node.get("name") or ""
        return EMOTICON_TO_SIGN.get(ename, f"[emoticon:{ename}]")
    if tag == "ac:image":
        alt = (node.get(AC + "alt") or node.get(AC + "title") or "").replace("\xa0", " ")
        width = node.get(AC + "width") or ""
        w_suffix = f"{{width={width}}}" if width else ""
        att = node.find(RI + "attachment")
        if att is not None:
            fname = att.get(RI + "filename") or ""
            return f"![{alt}]({fname}){w_suffix}"
        url_el = node.find(RI + "url")
        if url_el is not None:
            return f"![{alt}]({url_el.get(RI + 'value') or ''}){w_suffix}"
        return ""
    if tag == "ac:link":
        user = node.find(RI + "user")
        if user is not None:
            ukey = user.get(RI + "userkey") or ""
            uname = user.get(RI + "username") or ""
            if ukey and users_by_key and ukey in users_by_key:
                return f"@{users_by_key[ukey]}"
            if uname:
                return f"@{uname}"
            return f"@userkey:{ukey}" if ukey else ""
        page = node.find(RI + "page")
        if page is not None:
            space = page.get(RI + "space-key") or ""
            ptitle = page.get(RI + "content-title") or ""
            body_el = node.find(AC + "plain-text-link-body")
            if body_el is None:
                body_el = node.find(AC + "link-body")
            label = "".join(body_el.itertext()).strip() if body_el is not None else ""
            prefix = f"{space}:{ptitle}" if space else ptitle
            return f"[page:{prefix}|{label}]" if label else f"[page:{prefix}]"
    if tag == "ac:structured-macro":
        mname = (node.get(AC + "name") or "").lower()
        params = _macro_params(node)
        if mname == "status":
            stitle, scolour = _status_macro_parts(node)
            if not stitle and not scolour:
                return ""
            return f"[status:{stitle}|{scolour}]" if scolour else f"[status:{stitle}]"
        if mname == "jira":
            key = params.get("key", "").strip()
            if key:
                return f"[jira:{key}]"
            jql = params.get("jqlQuery", "").strip()
            return f"[jira:{jql}]" if jql else ""
        if mname == "toc":
            return ""
        rich = node.find(AC + "rich-text-body")
        if rich is not None:
            inner = _rich_body_to_inline(
                rich,
                lambda ch: _inline_node_to_md(ch, in_table=in_table, users_by_key=users_by_key),
            )
            title = params.get("title", "").strip()
            if title and inner:
                return f"{title}: {inner}"
            return inner or title
        plain = node.find(AC + "plain-text-body")
        if plain is not None:
            return (plain.text or "").replace("\xa0", " ")
        return ""
    if tag == "ac:rich-text-body":
        return _rich_body_to_inline(
            node,
            lambda ch: _inline_node_to_md(ch, in_table=in_table, users_by_key=users_by_key),
        )
    return _inline_children_to_md(node, in_table=in_table, users_by_key=users_by_key)

def _clean_md_line(text: str) -> str:
    return re.sub(r" {2,}", " ", (text or "").replace("\xa0", " ")).strip()


def _cell_to_md(cell: ET.Element, users_by_key: dict[str, str] | None) -> str:
    """Format a table cell as a single Markdown line while preserving lists and line breaks."""
    parts: list[str] = []

    def collect(container: ET.Element) -> None:
        lead = _clean_md_line((container.text or ""))
        if lead:
            parts.append(lead)
        for ch in container:
            ctag = _xml_local(ch.tag)
            if ctag == "div":
                collect(ch)
            elif ctag == "p":
                txt = _clean_md_line(_inline_children_to_md(ch, in_table=True, users_by_key=users_by_key))
                if txt:
                    parts.append(txt)
            elif ctag in ("ul", "ol"):
                for idx, li in enumerate(ch.findall("li"), 1):
                    prefix = f"{idx}. " if ctag == "ol" else "- "
                    txt = _clean_md_line(_inline_children_to_md(li, in_table=True, users_by_key=users_by_key))
                    if txt:
                        parts.append(prefix + txt)
            elif ctag == "ac:task-list":
                for task in ch.findall(AC + "task"):
                    st = (task.findtext(AC + "task-status") or "").strip().lower()
                    tid = (task.findtext(AC + "task-id") or "").strip()
                    tbody = task.find(AC + "task-body")
                    btxt = _clean_md_line(
                        _inline_children_to_md(tbody, in_table=True, users_by_key=users_by_key)
                    ) if tbody is not None else ""
                    box = "[x]" if st == "complete" else "[ ]"
                    id_comment = f" <!-- task-id:{tid} -->" if tid else ""
                    parts.append(f"{box} {btxt}{id_comment}".strip())
            elif ctag == "br":
                pass
            else:
                txt = _clean_md_line(_inline_node_to_md(ch, in_table=True, users_by_key=users_by_key))
                if txt:
                    parts.append(txt)
            tail = _clean_md_line(ch.tail or "")
            if tail:
                parts.append(tail)

    has_structured = any(
        _xml_local(c.tag) in ("div", "p", "ul", "ol", "ac:task-list") for c in cell
    )
    if has_structured:
        collect(cell)
        joined = "<br />".join(p for p in parts if p)
    else:
        raw = _inline_children_to_md(cell, in_table=True, users_by_key=users_by_key)
        joined = _clean_md_line(raw.replace("\n", " "))
    return _escape_table_pipes(joined)


def _task_list_to_md(
    node: ET.Element,
    *,
    indent: str,
    users_by_key: dict[str, str] | None,
) -> list[str]:
    lines: list[str] = []
    for task in node.findall(AC + "task"):
        status = (task.findtext(AC + "task-status") or "").strip().lower()
        task_id = (task.findtext(AC + "task-id") or "").strip()
        body_el = task.find(AC + "task-body")
        nested_lists: list[ET.Element] = []
        body_text = ""
        if body_el is not None:
            inline_parts = [(body_el.text or "").replace("\xa0", " ")]
            for ch in body_el:
                if _xml_local(ch.tag) == "ac:task-list":
                    nested_lists.append(ch)
                else:
                    inline_parts.append(_inline_node_to_md(ch, users_by_key=users_by_key))
                inline_parts.append((ch.tail or "").replace("\xa0", " "))
            body_text = _clean_md_line(" ".join("".join(inline_parts).splitlines()))
        box = "x" if status == "complete" else " "
        suffix = f" <!-- task-id:{task_id} -->" if task_id else ""
        mid = f" {body_text}" if body_text else ""
        lines.append(f"{indent}- [{box}]{mid}{suffix}")
        for sub in nested_lists:
            lines.extend(_task_list_to_md(sub, indent=indent + "  ", users_by_key=users_by_key))
    return lines


def _list_to_md(
    node: ET.Element,
    *,
    ordered: bool,
    indent: str,
    users_by_key: dict[str, str] | None,
) -> list[str]:
    lines: list[str] = []
    for idx, li in enumerate(node.findall("li"), 1):
        inline_parts = [(li.text or "").replace("\xa0", " ")]
        sublists: list[tuple[str, ET.Element]] = []
        for ch in li:
            ctag = _xml_local(ch.tag)
            if ctag in ("ul", "ol"):
                sublists.append((ctag, ch))
            else:
                inline_parts.append(_inline_node_to_md(ch, users_by_key=users_by_key))
            inline_parts.append((ch.tail or "").replace("\xa0", " "))
        raw_lines = [_clean_md_line(part) for part in "".join(inline_parts).split("\n")]
        raw_lines = [part for part in raw_lines if part]
        marker = f"{idx}. " if ordered else "- "
        if raw_lines:
            lines.append(f"{indent}{marker}{raw_lines[0]}")
            for cont in raw_lines[1:]:
                lines.append(f"{indent}  {cont}")
        else:
            lines.append(f"{indent}{marker}".rstrip())
        for ctag, sub in sublists:
            lines.extend(_list_to_md(sub, ordered=(ctag == "ol"), indent=indent + "  ", users_by_key=users_by_key))
    return lines

def _blocks_to_md(
    container: ET.Element,
    *,
    heading_shift: int,
    users_by_key: dict[str, str] | None,
) -> list[str]:
    blocks: list[str] = []
    lead = _clean_md_line(container.text or "")
    if lead:
        blocks.append(lead)
    for child in container:
        tag = _xml_local(child.tag)
        if tag in ("at:declarations", "colgroup"):
            pass
        elif len(tag) == 2 and tag[0] == "h" and tag[1].isdigit():
            level = min(6, max(1, int(tag[1]) + heading_shift))
            title = _clean_md_line(_inline_children_to_md(child, users_by_key=users_by_key))
            if title:
                blocks.append(f"{'#' * level} {title}")
        elif tag == "p":
            raw = _inline_children_to_md(child, users_by_key=users_by_key)
            p_lines = [_clean_md_line(part) for part in raw.split("\n")]
            p_lines = [part for part in p_lines if part]
            if p_lines:
                blocks.append("\n".join(p_lines))
        elif tag in ("ul", "ol"):
            items = _list_to_md(child, ordered=(tag == "ol"), indent="", users_by_key=users_by_key)
            if items:
                blocks.append("\n".join(items))
        elif tag == "ac:task-list":
            t_items = _task_list_to_md(child, indent="", users_by_key=users_by_key)
            if t_items:
                blocks.append("\n".join(t_items))
        elif tag == "table":
            tr_nodes: list[ET.Element] = []
            for part in child:
                ptag = _xml_local(part.tag)
                if ptag in ("thead", "tbody"):
                    tr_nodes.extend(r for r in part if _xml_local(r.tag) == "tr")
                elif ptag == "tr":
                    tr_nodes.append(part)
            rows = [
                [_cell_to_md(c, users_by_key) for c in tr if _xml_local(c.tag) in ("th", "td")]
                for tr in tr_nodes
            ]
            rows = [r for r in rows if r]
            if rows:
                cols = max(len(r) for r in rows)
                padded = [r + [""] * (cols - len(r)) for r in rows]
                t_lines = [
                    "| " + " | ".join(padded[0]) + " |",
                    "|" + "---|" * cols,
                ]
                for row in padded[1:]:
                    t_lines.append("| " + " | ".join(row) + " |")
                blocks.append("\n".join(t_lines))
        elif tag == "blockquote":
            inner_blocks = _blocks_to_md(child, heading_shift=heading_shift, users_by_key=users_by_key)
            if inner_blocks:
                q_lines = [f"> {ln}" if ln else ">" for ln in "\n\n".join(inner_blocks).split("\n")]
                blocks.append("\n".join(q_lines))
        elif tag == "hr":
            blocks.append("---")
        elif tag == "ac:structured-macro":
            mname = (child.get(AC + "name") or "").lower()
            params = _macro_params(child)
            if mname == "plantuml":
                plain = child.find(AC + "plain-text-body")
                body = (plain.text or "").rstrip("\r\n") if plain is not None else ""
                blocks.append(f"```plantuml\n{body}\n```")
            elif mname == "code":
                plain = child.find(AC + "plain-text-body")
                body = (plain.text or "").rstrip("\r\n") if plain is not None else ""
                lang = params.get("language", "").strip()
                blocks.append(f"```{lang}\n{body}\n```")
            elif mname in CALLOUT_MACROS:
                rich = child.find(AC + "rich-text-body")
                inner = (
                    "\n\n".join(_blocks_to_md(rich, heading_shift=heading_shift, users_by_key=users_by_key))
                    if rich is not None
                    else ""
                )
                fence = "::::" if ":::" in inner else ":::"
                title = params.get("title", "").strip()
                head = f"{fence}{mname} {title}".rstrip()
                blocks.append(f"{head}\n\n{inner}\n\n{fence}" if inner else f"{head}\n{fence}")
            elif mname == "toc":
                pass
            else:
                rich = child.find(AC + "rich-text-body")
                plain = child.find(AC + "plain-text-body")
                if rich is not None:
                    inner_blocks = _blocks_to_md(
                        rich, heading_shift=heading_shift, users_by_key=users_by_key
                    )
                    title = params.get("title", "").strip()
                    if title:
                        blocks.append(f"**{title}**")
                    blocks.extend(inner_blocks)
                elif plain is not None:
                    body = (plain.text or "").rstrip("\r\n")
                    if body:
                        blocks.append(f"```\n{body}\n```")
                else:
                    inline_repr = _clean_md_line(_inline_node_to_md(child, users_by_key=users_by_key))
                    if inline_repr:
                        blocks.append(inline_repr)
        elif tag in ("div", "ac:layout", "ac:layout-section", "ac:layout-cell", "ac:rich-text-body"):
            blocks.extend(_blocks_to_md(child, heading_shift=heading_shift, users_by_key=users_by_key))
        else:
            inline_repr = _clean_md_line(_inline_node_to_md(child, users_by_key=users_by_key))
            if inline_repr:
                blocks.append(inline_repr)
        tail = _clean_md_line(child.tail or "")
        if tail:
            blocks.append(tail)
    return blocks


def storage_to_md(
    storage: str,
    *,
    heading_shift: int = 1,
    users_by_key: dict[str, str] | None = None,
) -> str:
    """Convert a storage XHTML fragment or page into the Markdown dialect."""
    root = parse_xml_fragment(storage or "")
    blocks = _blocks_to_md(root, heading_shift=heading_shift, users_by_key=users_by_key)
    return ("\n\n".join(blocks).rstrip() + "\n") if blocks else ""


def _inline_children_to_text(
    node: ET.Element,
    *,
    in_table: bool = False,
    users_by_key: dict[str, str] | None = None,
) -> str:
    parts = [(node.text or "").replace("\xa0", " ")]
    for child in node:
        parts.append(_inline_node_to_text(child, in_table=in_table, users_by_key=users_by_key))
        parts.append((child.tail or "").replace("\xa0", " "))
    return "".join(parts)


def _inline_node_to_text(
    node: ET.Element,
    *,
    in_table: bool = False,
    users_by_key: dict[str, str] | None = None,
) -> str:
    tag = _xml_local(node.tag)
    if tag == "code":
        return "".join(node.itertext()).replace("\xa0", " ")
    if tag in ("strong", "b", "em", "i", "span", "u", "s", "del", "ins", "sub", "sup"):
        return _inline_children_to_text(node, in_table=in_table, users_by_key=users_by_key)
    if tag == "br":
        return " / " if in_table else "\n"
    if tag == "a":
        href = (node.get("href") or "").strip()
        label = _inline_children_to_text(node, in_table=in_table, users_by_key=users_by_key).strip()
        if href and label and label != href:
            return f"{label} ({href})"
        return label or href
    if tag == "time":
        return (node.get("datetime") or "").strip()
    if tag == "ac:placeholder":
        return "".join(node.itertext()).replace("\xa0", " ").strip()
    if tag == "ac:inline-comment-marker":
        return _inline_children_to_text(node, in_table=in_table, users_by_key=users_by_key)
    if tag == "ac:emoticon":
        ename = node.get(AC + "name") or node.get("name") or ""
        return EMOTICON_TO_SIGN.get(ename, f"[{ename}]" if ename else "")
    if tag == "ac:image":
        alt = (node.get(AC + "alt") or node.get(AC + "title") or "").replace("\xa0", " ").strip()
        att = node.find(RI + "attachment")
        if att is not None:
            fname = (att.get(RI + "filename") or "").strip()
            if alt and fname and alt != fname:
                return f"[image: {alt} ({fname})]"
            return f"[image: {alt or fname}]" if (alt or fname) else ""
        url_el = node.find(RI + "url")
        if url_el is not None:
            href = (url_el.get(RI + "value") or "").strip()
            return f"[image: {alt or href}]" if (alt or href) else ""
        return ""
    if tag == "ac:link":
        user = node.find(RI + "user")
        if user is not None:
            ukey = user.get(RI + "userkey") or ""
            uname = user.get(RI + "username") or ""
            if ukey and users_by_key and ukey in users_by_key:
                return f"@{users_by_key[ukey]}"
            if uname:
                return f"@{uname}"
            return f"@userkey:{ukey}" if ukey else ""
        page = node.find(RI + "page")
        if page is not None:
            ptitle = (page.get(RI + "content-title") or "").strip()
            body_el = node.find(AC + "plain-text-link-body")
            if body_el is None:
                body_el = node.find(AC + "link-body")
            label = "".join(body_el.itertext()).strip() if body_el is not None else ""
            return label or ptitle
    if tag == "ac:structured-macro":
        mname = (node.get(AC + "name") or "").lower()
        params = _macro_params(node)
        if mname == "status":
            stitle, _ = _status_macro_parts(node)
            return f"[{stitle}]" if stitle else ""
        if mname == "jira":
            key = params.get("key", "").strip()
            if key:
                return key
            jql = params.get("jqlQuery", "").strip()
            return f"[jira: {jql}]" if jql else ""
        if mname == "toc":
            return ""
        rich = node.find(AC + "rich-text-body")
        if rich is not None:
            inner = _rich_body_to_inline(
                rich,
                lambda ch: _inline_node_to_text(ch, in_table=in_table, users_by_key=users_by_key),
            )
            title = params.get("title", "").strip()
            if title and inner:
                return f"{title}: {inner}"
            return inner or title
        plain = node.find(AC + "plain-text-body")
        if plain is not None:
            return (plain.text or "").replace("\xa0", " ").strip()
        return ""
    if tag == "ac:rich-text-body":
        return _rich_body_to_inline(
            node,
            lambda ch: _inline_node_to_text(ch, in_table=in_table, users_by_key=users_by_key),
        )
    return _inline_children_to_text(node, in_table=in_table, users_by_key=users_by_key)


def _cell_to_text(cell: ET.Element, users_by_key: dict[str, str] | None) -> str:
    parts: list[str] = []

    def collect(container: ET.Element) -> None:
        lead = _clean_md_line(container.text or "")
        if lead:
            parts.append(lead)
        for ch in container:
            ctag = _xml_local(ch.tag)
            if ctag == "div":
                collect(ch)
            elif ctag == "p":
                txt = _clean_md_line(_inline_children_to_text(ch, in_table=True, users_by_key=users_by_key))
                if txt:
                    parts.append(txt)
            elif ctag in ("ul", "ol"):
                for idx, li in enumerate(ch.findall("li"), 1):
                    prefix = f"{idx}. " if ctag == "ol" else "- "
                    txt = _clean_md_line(_inline_children_to_text(li, in_table=True, users_by_key=users_by_key))
                    if txt:
                        parts.append(prefix + txt)
            elif ctag == "ac:task-list":
                for task in ch.findall(AC + "task"):
                    st = (task.findtext(AC + "task-status") or "").strip().lower()
                    tbody = task.find(AC + "task-body")
                    btxt = _clean_md_line(
                        _inline_children_to_text(tbody, in_table=True, users_by_key=users_by_key)
                    ) if tbody is not None else ""
                    box = "[x]" if st == "complete" else "[ ]"
                    parts.append(f"{box} {btxt}".strip())
            elif ctag == "br":
                pass
            else:
                txt = _clean_md_line(_inline_node_to_text(ch, in_table=True, users_by_key=users_by_key))
                if txt:
                    parts.append(txt)
            tail = _clean_md_line(ch.tail or "")
            if tail:
                parts.append(tail)

    has_structured = any(
        _xml_local(c.tag) in ("div", "p", "ul", "ol", "ac:task-list") for c in cell
    )
    if has_structured:
        collect(cell)
        return "; ".join(p for p in parts if p)
    raw = _inline_children_to_text(cell, in_table=True, users_by_key=users_by_key)
    return _clean_md_line(raw.replace("\n", " "))


def _task_list_to_text(
    node: ET.Element,
    *,
    indent: str,
    users_by_key: dict[str, str] | None,
) -> list[str]:
    lines: list[str] = []
    for task in node.findall(AC + "task"):
        status = (task.findtext(AC + "task-status") or "").strip().lower()
        body_el = task.find(AC + "task-body")
        nested_lists: list[ET.Element] = []
        body_text = ""
        if body_el is not None:
            inline_parts = [(body_el.text or "").replace("\xa0", " ")]
            for ch in body_el:
                if _xml_local(ch.tag) == "ac:task-list":
                    nested_lists.append(ch)
                else:
                    inline_parts.append(_inline_node_to_text(ch, users_by_key=users_by_key))
                inline_parts.append((ch.tail or "").replace("\xa0", " "))
            body_text = _clean_md_line(" ".join("".join(inline_parts).splitlines()))
        box = "x" if status == "complete" else " "
        mid = f" {body_text}" if body_text else ""
        lines.append(f"{indent}- [{box}]{mid}")
        for sub in nested_lists:
            lines.extend(_task_list_to_text(sub, indent=indent + "  ", users_by_key=users_by_key))
    return lines


def _list_to_text(
    node: ET.Element,
    *,
    ordered: bool,
    indent: str,
    users_by_key: dict[str, str] | None,
) -> list[str]:
    lines: list[str] = []
    for idx, li in enumerate(node.findall("li"), 1):
        inline_parts = [(li.text or "").replace("\xa0", " ")]
        sublists: list[tuple[str, ET.Element]] = []
        for ch in li:
            ctag = _xml_local(ch.tag)
            if ctag in ("ul", "ol"):
                sublists.append((ctag, ch))
            else:
                inline_parts.append(_inline_node_to_text(ch, users_by_key=users_by_key))
            inline_parts.append((ch.tail or "").replace("\xa0", " "))
        raw_lines = [_clean_md_line(part) for part in "".join(inline_parts).split("\n")]
        raw_lines = [part for part in raw_lines if part]
        marker = f"{idx}. " if ordered else "- "
        if raw_lines:
            lines.append(f"{indent}{marker}{raw_lines[0]}")
            for cont in raw_lines[1:]:
                lines.append(f"{indent}  {cont}")
        else:
            lines.append(f"{indent}{marker}".rstrip())
        for ctag, sub in sublists:
            lines.extend(_list_to_text(sub, ordered=(ctag == "ol"), indent=indent + "  ", users_by_key=users_by_key))
    return lines


def _blocks_to_text(
    container: ET.Element,
    *,
    users_by_key: dict[str, str] | None,
) -> list[str]:
    blocks: list[str] = []
    lead = _clean_md_line(container.text or "")
    if lead:
        blocks.append(lead)
    for child in container:
        tag = _xml_local(child.tag)
        if tag in ("at:declarations", "colgroup"):
            pass
        elif len(tag) == 2 and tag[0] == "h" and tag[1].isdigit():
            title = _clean_md_line(_inline_children_to_text(child, users_by_key=users_by_key))
            if title:
                blocks.append(title)
        elif tag == "p":
            raw = _inline_children_to_text(child, users_by_key=users_by_key)
            p_lines = [_clean_md_line(part) for part in raw.split("\n")]
            p_lines = [part for part in p_lines if part]
            if p_lines:
                blocks.append("\n".join(p_lines))
        elif tag in ("ul", "ol"):
            items = _list_to_text(child, ordered=(tag == "ol"), indent="", users_by_key=users_by_key)
            if items:
                blocks.append("\n".join(items))
        elif tag == "ac:task-list":
            t_items = _task_list_to_text(child, indent="", users_by_key=users_by_key)
            if t_items:
                blocks.append("\n".join(t_items))
        elif tag == "table":
            tr_nodes: list[ET.Element] = []
            for part in child:
                ptag = _xml_local(part.tag)
                if ptag in ("thead", "tbody"):
                    tr_nodes.extend(r for r in part if _xml_local(r.tag) == "tr")
                elif ptag == "tr":
                    tr_nodes.append(part)
            rows = [
                [_cell_to_text(c, users_by_key) for c in tr if _xml_local(c.tag) in ("th", "td")]
                for tr in tr_nodes
            ]
            rows = [r for r in rows if r]
            if rows:
                blocks.append("\n".join(" | ".join(row) for row in rows))
        elif tag == "blockquote":
            inner_blocks = _blocks_to_text(child, users_by_key=users_by_key)
            if inner_blocks:
                q_lines = [f"> {ln}" if ln else ">" for ln in "\n\n".join(inner_blocks).split("\n")]
                blocks.append("\n".join(q_lines))
        elif tag == "hr":
            blocks.append("---")
        elif tag == "ac:structured-macro":
            mname = (child.get(AC + "name") or "").lower()
            params = _macro_params(child)
            if mname == "toc":
                pass
            elif mname in ("code", "plantuml"):
                plain = child.find(AC + "plain-text-body")
                body = (plain.text or "").rstrip("\r\n") if plain is not None else ""
                lang = params.get("language", "").strip() if mname == "code" else "plantuml"
                head = f"[{mname}: {lang}]" if lang else f"[{mname}]"
                blocks.append(f"{head}\n{body}" if body else head)
            elif mname in CALLOUT_MACROS:
                rich = child.find(AC + "rich-text-body")
                inner = "\n\n".join(_blocks_to_text(rich, users_by_key=users_by_key)) if rich is not None else ""
                title = params.get("title", "").strip()
                head = f"[{mname}: {title}]" if title else f"[{mname}]"
                blocks.append(f"{head}\n{inner}" if inner else head)
            else:
                rich = child.find(AC + "rich-text-body")
                plain = child.find(AC + "plain-text-body")
                if rich is not None:
                    inner_blocks = _blocks_to_text(rich, users_by_key=users_by_key)
                    title = params.get("title", "").strip()
                    if title:
                        blocks.append(title)
                    blocks.extend(inner_blocks)
                elif plain is not None:
                    body = (plain.text or "").rstrip("\r\n")
                    if body:
                        blocks.append(body)
                else:
                    inline_repr = _clean_md_line(_inline_node_to_text(child, users_by_key=users_by_key))
                    if inline_repr:
                        blocks.append(inline_repr)
        elif tag in ("div", "ac:layout", "ac:layout-section", "ac:layout-cell", "ac:rich-text-body"):
            blocks.extend(_blocks_to_text(child, users_by_key=users_by_key))
        else:
            inline_repr = _clean_md_line(_inline_node_to_text(child, users_by_key=users_by_key))
            if inline_repr:
                blocks.append(inline_repr)
        tail = _clean_md_line(child.tail or "")
        if tail:
            blocks.append(tail)
    return blocks


def storage_to_text(
    storage: str,
    *,
    users_by_key: dict[str, str] | None = None,
) -> str:
    """Convert a Confluence storage XHTML page or fragment into readable plain text while
    preserving structure.
    """
    root = parse_xml_fragment(storage or "")
    blocks = _blocks_to_text(root, users_by_key=users_by_key)
    return ("\n\n".join(blocks).rstrip() + "\n") if blocks else ""

_COMMENT_MARKER_RE = re.compile(
    r'<ac:inline-comment-marker\b[^>]*\bac:ref\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</ac:inline-comment-marker>',
    re.DOTALL | re.IGNORECASE,
)
_STRIP_COMMENT_TAG_RE = re.compile(r"</?ac:inline-comment-marker\b[^>]*>", re.IGNORECASE)
_LEAF_BLOCK_RE = re.compile(
    r"<(?P<tag>p|li|td|th|h[1-6])\b[^>]*>.*?</(?P=tag)>",
    re.DOTALL | re.IGNORECASE,
)
_TASK_ID_RE = re.compile(r"<ac:task-id>\s*(\d+)\s*</ac:task-id>", re.IGNORECASE)


def max_task_id(storage: str) -> int:
    """Highest numeric `ac:task-id` in the page markup (0 if there are no tasks)."""
    nums = [int(m.group(1)) for m in _TASK_ID_RE.finditer(confluence._masked(storage or ""))]
    return max(nums, default=0)


def _norm_without_comments(xml_chunk: str) -> str:
    return confluence.normalize_storage(_STRIP_COMMENT_TAG_RE.sub("", xml_chunk or ""))


def _replace_outside_tags(haystack: str, needle: str, replacement: str) -> tuple[str, int]:
    """Replace `needle` outside open tag angle brackets if it occurs exactly once."""
    if not needle:
        return haystack, 0
    positions: list[int] = []
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx == -1:
            break
        before = haystack[:idx]
        if before.rfind("<") <= before.rfind(">"):
            positions.append(idx)
        start = idx + 1
    if len(positions) != 1:
        return haystack, 0
    pos = positions[0]
    return haystack[:pos] + replacement + haystack[pos + len(needle) :], 1


def preserve_inline_comments(old_xml: str, new_xml: str) -> str:
    """Preserve `ac:inline-comment-marker` across unchanged paragraphs and unique phrases in a
    section.
    """
    if "<ac:inline-comment-marker" not in (old_xml or ""):
        return new_xml
    result = new_xml
    old_blocks: dict[str, list[str]] = {}
    for match in _LEAF_BLOCK_RE.finditer(old_xml):
        block = match.group(0)
        if "<ac:inline-comment-marker" in block:
            key = _norm_without_comments(block)
            old_blocks.setdefault(key, []).append(block)

    def restore_block(match: re.Match) -> str:
        block = match.group(0)
        if "<ac:inline-comment-marker" in block:
            return block
        key = _norm_without_comments(block)
        candidates = old_blocks.get(key) or []
        if len(candidates) == 1:
            cleaned_old = confluence.SERVER_ATTRS.sub("", candidates[0])
            for cm in _COMMENT_MARKER_RE.finditer(cleaned_old):
                ref = cm.group(1)
                if f'ac:ref="{ref}"' in result or f"ac:ref='{ref}'" in result:
                    return block
            return cleaned_old
        return block

    result = _LEAF_BLOCK_RE.sub(restore_block, result)

    for cm in _COMMENT_MARKER_RE.finditer(old_xml):
        ref, inner = cm.group(1), confluence.SERVER_ATTRS.sub("", cm.group(2))
        if f'ac:ref="{ref}"' in result or f"ac:ref='{ref}'" in result:
            continue
        plain_inner = _STRIP_COMMENT_TAG_RE.sub("", inner)
        if not plain_inner.strip():
            continue
        wrapped = f'<ac:inline-comment-marker ac:ref="{html.escape(ref, quote=True)}">{plain_inner}</ac:inline-comment-marker>'
        updated, count = _replace_outside_tags(result, plain_inner, wrapped)
        if count == 1:
            result = updated
    return result


def preserve_task_ids(old_xml: str, new_xml: str, *, forbidden_ids: set[str] | None = None) -> str:
    """Preserve ac:task-id of existing checklist items matched by item text."""
    if "<ac:task>" not in (old_xml or "") or "<ac:task>" not in (new_xml or ""):
        return new_xml
    forbidden = set(forbidden_ids or ())
    old_marks = confluence.task_marks(old_xml)
    new_marks = confluence.task_marks(new_xml)
    used_ids = {m.get("id") for m in new_marks if m.get("id")} | forbidden
    by_text: dict[str, list[str]] = {}
    for mark in old_marks:
        tid = mark.get("id")
        span = mark.get("body-span")
        if not tid or not span or tid in forbidden:
            continue
        txt = confluence.plain_text(old_xml[span[0] : span[1]])
        if txt:
            by_text.setdefault(txt, []).append(tid)

    replacements: list[tuple[tuple[int, int], str]] = []
    # Find <ac:task-id>...</ac:task-id> positions in new_xml
    id_spans = [(m.start(1), m.end(1), m.group(1)) for m in _TASK_ID_RE.finditer(new_xml)]
    if len(id_spans) != len(new_marks):
        return new_xml
    for (id_start, id_end, cur_id), mark in zip(id_spans, new_marks):
        if any(om.get("id") == cur_id for om in old_marks):
            continue
        span = mark.get("body-span")
        if not span:
            continue
        txt = confluence.plain_text(new_xml[span[0] : span[1]])
        candidates = [cid for cid in by_text.get(txt, []) if cid not in used_ids]
        if candidates:
            chosen = candidates[0]
            used_ids.add(chosen)
            replacements.append(((id_start, id_end), chosen))

    out = new_xml
    for (start, end), chosen in sorted(replacements, reverse=True):
        out = out[:start] + chosen + out[end:]
    return out

def _first_md_heading(lines: list[str]) -> tuple[int, str] | None:
    idx = 0
    n = len(lines)
    while idx < n:
        stripped = lines[idx].strip()
        if not stripped:
            idx += 1
            continue
        if stripped.startswith("<!--") and not _TASK_COMMENT_RE.search(lines[idx]):
            while idx < n and "-->" not in lines[idx]:
                idx += 1
            idx += 1
            continue
        match = _HEADING_MD_RE.match(lines[idx])
        if match:
            raw = re.sub(r"\[comment:[^\]]+\]|\[/comment\]|`", "", match.group(2)).strip()
            return len(match.group(1)), re.sub(r"\s+", " ", raw)
        return None
    return None


def _min_md_heading_level(lines: list[str]) -> int | None:
    levels: list[int] = []
    in_fence = False
    fence_close: re.Pattern | None = None
    for line in lines:
        if not in_fence:
            fm = _FENCE_OPEN_RE.match(line)
            if fm:
                in_fence = True
                marker = fm.group(1)
                fence_close = re.compile(rf"^{re.escape(marker[0])}{{{len(marker)},}}\s*$")
                continue
            hm = _HEADING_MD_RE.match(line)
            if hm:
                levels.append(len(hm.group(1)))
        elif fence_close is not None and fence_close.match(line):
            in_fence = False
            fence_close = None
    return min(levels) if levels else None


def compile_section_md(
    md_text: str,
    span: SectionSpan,
    *,
    ctx: RenderContext | None = None,
    page_storage: str = "",
) -> str:
    """Build storage XHTML for a single section from Markdown, preserving ac:task-id and comments.
    """
    if ctx is None:
        ctx = RenderContext(allow_unresolved_users=True)
    old_xml = (page_storage or "")[span.start : span.end]
    outside_xml = (page_storage or "")[: span.start] + (page_storage or "")[span.end :]
    outside_ids = {m.group(1) for m in _TASK_ID_RE.finditer(confluence._masked(outside_xml))}
    ctx.next_task_id = max(ctx.next_task_id, max_task_id(page_storage) + 1)

    lines = (md_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    first = _first_md_heading(lines)
    if first is not None and first[1].casefold() == span.title.casefold():
        shift = span.level - first[0]
        rendered = _render_md_lines(lines, heading_shift=shift, ctx=ctx)
    else:
        min_lvl = _min_md_heading_level(lines)
        shift = (span.level + 1 - min_lvl) if min_lvl is not None else -1
        body_xml = _render_md_lines(lines, heading_shift=shift, ctx=ctx)
        rendered = span.heading_xml + body_xml

    if old_xml:
        rendered = preserve_task_ids(old_xml, rendered, forbidden_ids=outside_ids)
        rendered = preserve_inline_comments(old_xml, rendered)
    return rendered


def section_diff(
    old_xml: str,
    new_xml: str,
    *,
    section_level: int = 1,
    users_by_key: dict[str, str] | None = None,
) -> dict:
    """Compact line-by-line Markdown diff of a single section for dry-run output."""
    shift = 2 - section_level if section_level <= 2 else 0
    old_lines = storage_to_md(old_xml, heading_shift=shift, users_by_key=users_by_key).splitlines()
    new_lines = storage_to_md(new_xml, heading_shift=shift, users_by_key=users_by_key).splitlines()
    diff = list(difflib.unified_diff(old_lines, new_lines, fromfile="server", tofile="local", lineterm="", n=1))
    added = sum(1 for ln in diff if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff if ln.startswith("-") and not ln.startswith("---"))
    return {
        "changed": bool(diff),
        "added": added,
        "removed": removed,
        "lines": diff,
    }

_ATTACHMENT_REF_RE = re.compile(
    r'<ri:attachment\b[^>]*\bri:filename\s*=\s*(?:"([^"]+)"|\'([^\']+)\')',
    re.IGNORECASE,
)


def referenced_attachments(storage: str) -> list[str]:
    """Attachment ri:filename values referenced in markup (outside CDATA and comments)."""
    found: list[str] = []
    for match in _ATTACHMENT_REF_RE.finditer(confluence._masked(storage or "")):
        raw = match.group(1) if match.group(1) is not None else match.group(2)
        name = html.unescape(raw or "").strip()
        if name and name not in found:
            found.append(name)
    return found


def parse_budgets(specs=(), *, profile=None) -> tuple[dict[str, int], dict[str, int]]:
    """Parse budget overrides like 'Анализ=1900' and 'Анализ:expand=2500' over profile/default budgets."""
    docs_cfg = getattr(profile, "docs", None)
    base_b = getattr(docs_cfg, "budgets", None) or DEFAULT_BUDGETS
    base_eb = getattr(docs_cfg, "expand_budgets", None) or DEFAULT_EXPAND_BUDGETS
    budgets = dict(base_b)
    expand_budgets = dict(base_eb)
    items = [specs] if isinstance(specs, str) else list(specs or ())
    for raw in items:
        for part in str(raw or "").split(","):
            entry = part.strip()
            if not entry:
                continue
            if "=" not in entry:
                raise ConfigError(
                    f'неверный формат бюджета "{entry}" – ожидается "Раздел=ЧИСЛО" (например, "Анализ=1900")'
                )
            left, right = entry.split("=", 1)
            key = left.strip()
            try:
                limit = int(right.strip())
            except ValueError as exc:
                raise ConfigError(
                    f'бюджет раздела "{key}" должен быть целым числом, получено "{right.strip()}" '
                    '(формат: "Раздел=ЧИСЛО" или "Раздел:expand=ЧИСЛО")'
                ) from exc
            if limit < 0:
                raise ConfigError(f'бюджет раздела "{key}" не может быть отрицательным ({limit})')
            if key.lower().endswith(":expand"):
                sec_name = key[: -len(":expand")].strip()
                expand_budgets[sec_name] = limit
            else:
                budgets[key] = limit
                if key in expand_budgets and expand_budgets[key] < limit:
                    expand_budgets[key] = limit
    return budgets, expand_budgets


def _count_words_node(node: ET.Element, *, include_expand: bool, skip_info: bool) -> int:
    tag = _xml_local(node.tag)
    if tag in ("ac:placeholder", "at:declarations", "colgroup", "th"):
        return 0
    if tag == "ac:structured-macro":
        mname = (node.get(AC + "name") or "").lower()
        params = _macro_params(node)
        if mname in ("plantuml", "code", "toc", "status"):
            return 0
        if mname == "jira":
            return len(WORD_RE.findall(params.get("key", "")))
        if mname == "info" and skip_info:
            return 0
        if mname == "expand":
            if not include_expand:
                return 0
            rich = node.find(AC + "rich-text-body")
            title_words = len(WORD_RE.findall(params.get("title", "")))
            body_words = (
                _count_words_children(rich, include_expand=True, skip_info=skip_info)
                if rich is not None
                else 0
            )
            return title_words + body_words
        rich = node.find(AC + "rich-text-body")
        return (
            _count_words_children(rich, include_expand=include_expand, skip_info=skip_info)
            if rich is not None
            else 0
        )
    if tag == "ac:link":
        body_el = node.find(AC + "plain-text-link-body")
        if body_el is None:
            body_el = node.find(AC + "link-body")
        if body_el is not None:
            return len(WORD_RE.findall("".join(body_el.itertext())))
        page_el = node.find(RI + "page")
        if page_el is not None:
            return len(WORD_RE.findall(page_el.get(RI + "content-title") or ""))
        return 0
    if tag in ("ac:image", "ac:emoticon", "time"):
        return 0
    return _count_words_children(node, include_expand=include_expand, skip_info=skip_info)


def _count_words_children(node: ET.Element, *, include_expand: bool, skip_info: bool) -> int:
    total = len(WORD_RE.findall(node.text or ""))
    for child in node:
        total += _count_words_node(child, include_expand=include_expand, skip_info=skip_info)
        total += len(WORD_RE.findall(child.tail or ""))
    return total


_XML_TAG_RE = re.compile(
    r"""<(?P<close>/)?(?P<name>[A-Za-z_][\w:.-]*)(?:\s+(?:"[^"]*"|'[^']*'|[^"'<>/])*)?\s*(?P<empty>/)?>"""
)


def _balance_xml_fragment(storage: str) -> str:
    """Close boundary-clipped wrapper tags in a section slice from a valid storage document.

    Leaves genuinely mismatched inner tags untouched so ``parse_xml_fragment`` still raises.
    """
    text = storage or ""
    masked = confluence._masked(text)
    stack: list[str] = []
    prepend: list[str] = []
    for match in _XML_TAG_RE.finditer(masked):
        name = match.group("name")
        closing = bool(match.group("close"))
        empty = bool(match.group("empty")) and not closing
        if empty:
            continue
        if not closing:
            stack.append(name)
        elif stack and stack[-1] == name:
            stack.pop()
        elif not stack:
            prepend.append(name)
        else:
            return text
    if not prepend and not stack:
        return text
    prefix = "".join(f"<{tag}>" for tag in reversed(prepend))
    suffix = "".join(f"</{tag}>" for tag in reversed(stack))
    return prefix + text + suffix


def section_word_counts(body_xml: str) -> tuple[int, int]:
    """Return (words_without_expand, words_with_expand) for the section body."""
    raw = body_xml or ""
    try:
        root = parse_xml_fragment(raw)
    except ConfigError:
        balanced = _balance_xml_fragment(raw)
        if balanced == raw:
            raise
        root = parse_xml_fragment(balanced)
    has_placeholder = any(_xml_local(el.tag) == "ac:placeholder" for el in root.iter())
    without_exp = _count_words_children(root, include_expand=False, skip_info=has_placeholder)
    with_exp = _count_words_children(root, include_expand=True, skip_info=has_placeholder)
    return without_exp, with_exp


_PLACEHOLDER_BLOCK_RE = re.compile(
    r"<ac:placeholder\b[^>]*>.*?</ac:placeholder>",
    re.DOTALL | re.IGNORECASE,
)


def pdoc_typography(storage: str) -> dict:
    """Strict validation of project document typography and HTML5 entities."""
    outside_cdata = confluence.CDATA.sub("", storage or "")
    visible_markup = _PLACEHOLDER_BLOCK_RE.sub("", outside_cdata)
    problems: list[str] = []
    for token, note in PDOC_FORBIDDEN_TYPOGRAPHY:
        if token in visible_markup and note not in problems:
            problems.append(note)
    base = confluence.typography(storage or "")
    for ent_problem in base["problems"]:
        if ent_problem not in problems and "длинное тире" not in ent_problem:
            problems.append(ent_problem)
    return {
        "ok": not problems,
        "problems": problems,
        "warnings": [],
        "unknown-entities": base["unknown-entities"],
    }

def split_md_sections(md_text: str) -> tuple[str, list[tuple[str, str]]]:
    """Split a Markdown document with '## Name' headings into (doc_title, [(section_name,
    section_md)]).
    """
    lines = (md_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    doc_title = ""
    h_positions: list[tuple[int, int, str]] = []
    in_fence = False
    fence_close: re.Pattern | None = None
    for idx, line in enumerate(lines):
        if not in_fence:
            fm = _FENCE_OPEN_RE.match(line)
            if fm:
                in_fence = True
                marker = fm.group(1)
                fence_close = re.compile(rf"^{re.escape(marker[0])}{{{len(marker)},}}\s*$")
                continue
            hm = _HEADING_MD_RE.match(line)
            if hm:
                h_positions.append((idx, len(hm.group(1)), hm.group(2).strip()))
        elif fence_close is not None and fence_close.match(line):
            in_fence = False
            fence_close = None

    if not h_positions:
        return "", []
    if h_positions[0][1] == 1 and any(lvl == 2 for _, lvl, _ in h_positions[1:]):
        doc_title = h_positions[0][2]
        sec_level = 2
        candidates = [(pos, title) for pos, lvl, title in h_positions[1:] if lvl <= sec_level]
    else:
        sec_level = min(lvl for _, lvl, _ in h_positions)
        candidates = [(pos, title) for pos, lvl, title in h_positions if lvl == sec_level]

    sections: list[tuple[str, str]] = []
    for i, (start_idx, sec_title) in enumerate(candidates):
        end_idx = candidates[i + 1][0] if i + 1 < len(candidates) else len(lines)
        chunk = "\n".join(lines[start_idx:end_idx]).rstrip() + "\n"
        sections.append((sec_title, chunk))
    return doc_title, sections


def check_storage(
    storage: str,
    *,
    budgets: dict[str, int] | None = None,
    expand_budgets: dict[str, int] | None = None,
    strict_typography: bool = True,
    section_hint: str = "",
) -> dict:
    """Validate storage XML, typography, per-section word budgets, and attachment list."""
    b_map = DEFAULT_BUDGETS if budgets is None else budgets
    eb_map = DEFAULT_EXPAND_BUDGETS if expand_budgets is None else expand_budgets
    xml_error = confluence.markup_problem(storage or "")
    typo = pdoc_typography(storage or "") if strict_typography else confluence.typography(storage or "")
    attachments = referenced_attachments(storage or "")
    problems: list[str] = []
    if xml_error:
        problems.append(f"невалидный XML: {xml_error}")
    problems.extend(typo["problems"])

    section_cards: list[dict] = []
    budget_problems: list[str] = []
    if not xml_error and (storage or "").strip():
        spans = scan_sections(storage or "")
        if section_hint and not any(s.title.casefold() == section_hint.casefold() for s in spans):
            top_spans = [SectionSpan(1, section_hint, 0, 0, len(storage or ""), "")]
        elif spans:
            top_lvl = min(s.level for s in spans)
            top_spans = [
                s for s in spans
                if s.level == top_lvl and not (s.title == "Оглавление" and _is_toc_only((storage or "")[s.body_start : s.end]))
            ]
        else:
            top_spans = []

        b_lookup = {k.casefold(): (k, v) for k, v in b_map.items()}
        eb_lookup = {k.casefold(): (k, v) for k, v in eb_map.items()}
        for span in top_spans:
            body_xml = (storage or "")[span.body_start : span.end]
            without_exp, with_exp = section_word_counts(body_xml)
            card: dict = {
                "section": span.title,
                "words": without_exp,
                "words-with-expand": with_exp,
            }
            over = False
            key_cf = span.title.casefold()
            if key_cf in b_lookup:
                limit = b_lookup[key_cf][1]
                card["budget"] = limit
                if without_exp > limit:
                    over = True
                    budget_problems.append(
                        f'раздел "{span.title}": {without_exp} слов без expand при бюджете {limit}'
                    )
            if key_cf in eb_lookup:
                elimit = eb_lookup[key_cf][1]
                card["budget-with-expand"] = elimit
                if with_exp > elimit:
                    over = True
                    budget_problems.append(
                        f'раздел "{span.title}": {with_exp} слов с блоками expand при бюджете {elimit}'
                    )
            if "budget" in card or "budget-with-expand" in card:
                card["over-budget"] = over
            section_cards.append(card)

    problems.extend(budget_problems)
    return {
        "ok": not problems,
        "xml-valid": not xml_error,
        **({"markup": xml_error} if xml_error else {}),
        "typography": typo,
        "sections": section_cards,
        "budget-ok": not budget_problems,
        "budget-problems": budget_problems,
        "referenced-attachments": attachments,
        "problems": problems,
    }

def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _safe_child_path(base_dir: Path, rel_name: str) -> Path:
    """Verify that the path from manifest.json resolves strictly inside the doc-pull directory."""
    raw = str(rel_name or "").strip()
    if not raw or Path(raw).is_absolute():
        raise ConfigError(f'недопустимый путь "{raw}" в {MANIFEST_NAME}: ожидается относительное имя внутри каталога')
    root = base_dir.resolve()
    resolved = (root / raw).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ConfigError(f'путь "{raw}" в {MANIFEST_NAME} выходит за пределы каталога {base_dir}') from exc
    return resolved


def _parse_iso_date(raw: str) -> str:
    """Validate a YYYY-MM-DD date string (or return today's date)."""
    text = (raw or "").strip()
    if not text:
        return date.today().isoformat()
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ConfigError(f'неверный формат даты "{text}" – ожидается ГГГГ-ММ-ДД') from exc


def _parse_attempts(raw: str) -> tuple[bool, int] | None:
    """Parse --attempts: '+N' (increment) or 'N' (non-negative integer)."""
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("+"):
        rest = text[1:]
        if rest and not rest.isdigit():
            raise ConfigError(f'неверное значение --attempts "{text}" – ожидается число или +N')
        return True, int(rest or "1")
    if not text.isdigit():
        raise ConfigError(f'неверное значение --attempts "{text}" – ожидается неотрицательное число или +N')
    return False, int(text)


def load_adjacent_manifest(path_str: str) -> dict:
    """Read manifest.json next to the section file or in the doc-pull directory itself."""
    if not path_str:
        return {}
    p = Path(path_str)
    mfile = (p / MANIFEST_NAME) if p.is_dir() else (p.parent / MANIFEST_NAME)
    if not mfile.is_file():
        return {}
    try:
        data = json.loads(mfile.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def make_render_context(
    *,
    profile=None,
    client=None,
    manifest: dict | None = None,
    allow_unresolved_users: bool = False,
) -> RenderContext:
    """Render context with jira-server from profile/manifest and @username resolution via API."""
    mf = manifest or {}
    j_server = str(mf.get("jira-server") or (profile.confluence.jira_server if profile else "") or "")
    j_server_id = str(mf.get("jira-server-id") or (profile.confluence.jira_server_id if profile else "") or "")
    user_map: dict[str, str] = dict(mf.get("users") or {})

    def resolver(login: str) -> str:
        if client is None:
            return ""
        found, _ = confluence.user(client, login)
        return str((found or {}).get("userKey") or "")

    return RenderContext(
        jira_server=j_server,
        jira_server_id=j_server_id,
        user_map=user_map,
        user_resolver=resolver if client is not None else None,
        allow_unresolved_users=allow_unresolved_users,
        attachments=[],
    )


def apply_md_onto_storage(
    base_storage: str,
    md_source: str,
    *,
    section: str = "",
    ctx: RenderContext,
) -> dict:
    """Apply a Markdown file or directory over base_storage; return {storage, ...}."""
    src_path = Path(md_source)
    if not src_path.exists():
        raise ConfigError(f"нет файла или каталога Markdown: {md_source}")

    if section:
        if src_path.is_dir():
            raise ConfigError("ключ --section требует путь к файлу Markdown раздела, а не каталог")
        md_text = read_text(str(src_path))
        if not md_text.strip():
            raise ConfigError(f"файл Markdown {md_source} пуст")
        span = find_section(base_storage, section)
        old_xml = base_storage[span.start : span.end]
        new_xml = compile_section_md(md_text, span, ctx=ctx, page_storage=base_storage)
        updated = base_storage[: span.start] + new_xml + base_storage[span.end :]
        users_rev = {v: k for k, v in (ctx.user_map or {}).items()}
        return {
            "storage": updated,
            "section": span.title,
            "section-level": span.level,
            "old-section-xml": old_xml,
            "new-section-xml": new_xml,
            "section-diff": section_diff(old_xml, new_xml, section_level=span.level, users_by_key=users_rev),
        }

    if src_path.is_dir():
        manifest = load_adjacent_manifest(str(src_path))
        if not manifest or not isinstance(manifest.get("sections"), list):
            raise ConfigError(f"в каталоге {md_source} нет корректного {MANIFEST_NAME} от doc-pull")
        working = base_storage
        if not working:
            base_file = _safe_child_path(src_path, str(manifest.get("base-file") or BASE_XML_NAME))
            if base_file.is_file():
                working = read_text(str(base_file))
        if not working:
            preamble = str(manifest.get("preamble") or "")
            sec_lvl = int(manifest.get("section-level") or 1)
            shift = sec_lvl - 2
            parts = [preamble]
            for item in manifest["sections"]:
                sfile = _safe_child_path(src_path, str(item["file"]))
                parts.append(md_to_storage(read_text(str(sfile)), heading_shift=shift, ctx=ctx))
            return {"storage": "".join(parts), "updated-sections": [s["title"] for s in manifest["sections"]]}

        changed_titles: list[str] = []
        for item in manifest["sections"]:
            sfile = _safe_child_path(src_path, str(item["file"]))
            if not sfile.is_file():
                raise ConfigError(f"не найден файл раздела {sfile}")
            md_text = read_text(str(sfile))
            if item.get("md-sha256") and _sha256_text(md_text) == item.get("md-sha256"):
                continue
            span = find_section(working, str(item["title"]))
            new_xml = compile_section_md(md_text, span, ctx=ctx, page_storage=working)
            working = working[: span.start] + new_xml + working[span.end :]
            changed_titles.append(span.title)
        return {"storage": working, "updated-sections": changed_titles}

    md_text = read_text(str(src_path))
    if not md_text.strip():
        raise ConfigError(f"файл Markdown {md_source} пуст")
    if not base_storage:
        return {"storage": md_to_storage(md_text, heading_shift=-1, ctx=ctx), "updated-sections": []}

    _, md_secs = split_md_sections(md_text)
    existing_titles = {s.title.casefold() for s in scan_sections(base_storage)}
    if md_secs and any(title.casefold() in existing_titles for title, _ in md_secs):
        working = base_storage
        updated_names: list[str] = []
        for sec_title, sec_md in md_secs:
            span = find_section(working, sec_title)
            new_xml = compile_section_md(sec_md, span, ctx=ctx, page_storage=working)
            working = working[: span.start] + new_xml + working[span.end :]
            updated_names.append(span.title)
        return {"storage": working, "updated-sections": updated_names}

    return {"storage": md_to_storage(md_text, heading_shift=-1, ctx=ctx), "updated-sections": []}

_USERKEY_IN_STORAGE_RE = re.compile(
    r'<ri:user\b[^>]*\bri:userkey\s*=\s*(?:"([^"]+)"|\'([^\']+)\')',
    re.IGNORECASE,
)
_JIRA_MACRO_RE = re.compile(
    r'<ac:structured-macro\b[^>]*\bac:name\s*=\s*["\']jira["\'][^>]*>(.*?)</ac:structured-macro>',
    re.DOTALL | re.IGNORECASE,
)


def extract_jira_link_info(storage: str, profile=None) -> tuple[str, str]:
    j_server = profile.confluence.jira_server if profile else ""
    j_server_id = profile.confluence.jira_server_id if profile else ""
    match = _JIRA_MACRO_RE.search(storage or "")
    if match:
        node = parse_xml_fragment(f'<ac:structured-macro ac:name="jira">{match.group(1)}</ac:structured-macro>')
        macro = node.find(AC + "structured-macro")
        if macro is not None:
            params = _macro_params(macro)
            j_server = params.get("server") or j_server
            j_server_id = params.get("serverId") or j_server_id
    return j_server, j_server_id


def _looks_like_markdown(path_str: str, text: str) -> bool:
    ext = Path(path_str).suffix.lower()
    if ext in (".md", ".markdown"):
        return True
    if ext in (".xml", ".xhtml", ".html"):
        return False
    stripped = (text or "").lstrip()
    return not stripped.startswith("<")


def compile_local_for_check(
    *,
    file: str = "",
    directory: str = "",
    section: str = "",
    profile=None,
) -> str:
    """Build storage locally (offline) for doc-check validation."""
    if directory:
        manifest = load_adjacent_manifest(directory)
        ctx = make_render_context(profile=profile, manifest=manifest, allow_unresolved_users=True)
        return apply_md_onto_storage("", directory, ctx=ctx)["storage"]
    raw = read_text(file)
    if not raw.strip():
        raise ConfigError(f"файл {file} пуст")
    if not _looks_like_markdown(file, raw):
        return raw
    manifest = load_adjacent_manifest(file)
    ctx = make_render_context(profile=profile, manifest=manifest, allow_unresolved_users=True)
    if section:
        return md_to_storage(raw, heading_shift=-1, ctx=ctx)
    _, md_secs = split_md_sections(raw)
    if md_secs:
        return "".join(md_to_storage(sec_md, heading_shift=-1, ctx=ctx) for _, sec_md in md_secs)
    return md_to_storage(raw, heading_shift=-1, ctx=ctx)


def verify_page_attachments(client, page_id: str, referenced: list[str]) -> tuple[list[str], str]:
    """Verify referenced attachments against the page's attachment list on the server."""
    if not referenced or not page_id:
        return [], ""
    found, reply = confluence.attachments(client, page_id, limit=200)
    if not reply.ok:
        return [], confluence.explain(reply, f"вложения страницы {page_id}")
    present = {str(confluence.attachment_card(item).get("title") or "") for item in found}
    missing = [name for name in referenced if name not in present]
    return missing, ""


def doc_check(
    *,
    file: str = "",
    directory: str = "",
    page_id: str = "",
    section: str = "",
    budgets=(),
    profile=None,
    out: str = "",
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Check per-section word budgets, typography, XML validity, and attachments."""
    report = _doc_check(
        file=file,
        directory=directory,
        page_id=page_id,
        section=section,
        budgets=budgets,
        profile=profile,
        base=base,
        user=user,
        password_env=password_env,
        fallback_host=fallback_host,
        verify_tls=verify_tls,
        timeout=timeout,
        client=client,
    )
    if out:
        report["out"] = save_json(out, report)
    return report


def _ensure_client(
    client,
    *,
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
):
    """Return the provided Confluence client or build one from the profile and credentials."""
    if client is not None:
        return client
    from .taskclose import need_profile

    return confluence.api(
        need_profile(profile),
        base,
        user=user,
        password_env=password_env,
        fallback_host=fallback_host,
        verify_tls=verify_tls,
        timeout=timeout,
    )


def _apply_attachment_check(checked: dict, client, page_id: str) -> None:
    """Augment the check_storage result with attachment checks on page_id."""
    missing, att_err = verify_page_attachments(client, page_id, checked["referenced-attachments"])
    if att_err:
        checked["ok"] = False
        checked["problems"].append(att_err)
        checked["error"] = att_err
    elif missing:
        checked["ok"] = False
        checked["missing-attachments"] = missing
        checked["problems"].append("на странице отсутствуют вложения: " + ", ".join(missing))
    else:
        checked["missing-attachments"] = []


def _doc_check(
    *,
    file: str = "",
    directory: str = "",
    page_id: str = "",
    section: str = "",
    budgets=(),
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    file = (file or "").strip()
    directory = (directory or "").strip()
    page_id = str(page_id or "").strip()
    section = (section or "").strip()
    if file and directory:
        raise ConfigError("укажите либо --file, либо --dir, но не оба сразу")
    if not file and not directory and not page_id:
        raise ConfigError("укажите --file, --dir или --page для проверки документа")

    b_map, eb_map = parse_budgets(budgets, profile=profile)
    if file or directory:
        storage = compile_local_for_check(file=file, directory=directory, section=section, profile=profile)
        checked = check_storage(
            storage,
            budgets=b_map,
            expand_budgets=eb_map,
            strict_typography=True,
            section_hint=section,
        )
        source_info = {"file": file} if file else {"dir": directory}
        if not checked["ok"]:
            checked["error"] = "; ".join(checked["problems"])
        if not checked["ok"] or not page_id or not checked["referenced-attachments"]:
            return {**source_info, **({"page": page_id} if page_id else {}), **checked}
        client = _ensure_client(
            client, profile=profile, base=base, user=user, password_env=password_env,
            fallback_host=fallback_host, verify_tls=verify_tls, timeout=timeout,
        )
        _apply_attachment_check(checked, client, page_id)
        if not checked["ok"] and not checked.get("error"):
            checked["error"] = "; ".join(checked["problems"])
        return {**source_info, "page": page_id, **checked}

    client = _ensure_client(
        client, profile=profile, base=base, user=user, password_env=password_env,
        fallback_host=fallback_host, verify_tls=verify_tls, timeout=timeout,
    )
    data, reply = confluence.page(client, page_id)
    if not data:
        return {
            "ok": False,
            "page": page_id,
            **reply.brief(),
            "error": confluence.explain(reply, f"страница {page_id}"),
        }
    storage = confluence.storage_of(data)
    if section:
        span = find_section(storage, section)
        storage = storage[span.start : span.end]
    checked = check_storage(
        storage,
        budgets=b_map,
        expand_budgets=eb_map,
        strict_typography=True,
        section_hint=section,
    )
    if checked["referenced-attachments"]:
        _apply_attachment_check(checked, client, page_id)
    if not checked["ok"] and not checked.get("error"):
        checked["error"] = "; ".join(checked["problems"])
    return {"page": page_id, "title": data.get("title"), **checked}

def doc_pull(
    page_id: str,
    *,
    directory: str,
    profile=None,
    out: str = "",
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Download a Confluence page and split its sections into Markdown files with a manifest."""
    report = _doc_pull(
        page_id,
        directory=directory,
        profile=profile,
        base=base,
        user=user,
        password_env=password_env,
        fallback_host=fallback_host,
        verify_tls=verify_tls,
        timeout=timeout,
        client=client,
    )
    if out:
        report["out"] = save_json(out, report)
    return report


def _doc_pull(
    page_id: str,
    *,
    directory: str,
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    from .taskclose import need_profile

    page_id = str(page_id or "").strip()
    directory = (directory or "").strip()
    if not page_id:
        raise ConfigError("не указан идентификатор страницы Confluence")
    if not directory:
        raise ConfigError("не указан целевой каталог (--dir)")

    contour = need_profile(profile)
    client = _ensure_client(
        client, profile=contour, base=base, user=user, password_env=password_env,
        fallback_host=fallback_host, verify_tls=verify_tls, timeout=timeout,
    )
    data, reply = confluence.page(client, page_id)
    if not data:
        return {
            "ok": False,
            "page": page_id,
            **reply.brief(),
            "error": confluence.explain(reply, f"страница {page_id}"),
        }

    storage = confluence.storage_of(data)
    card = confluence.page_card(data)
    users_by_key: dict[str, str] = {}
    users_by_login: dict[str, str] = {}
    seen_ukeys: list[str] = []
    for m in _USERKEY_IN_STORAGE_RE.finditer(confluence._masked(storage)):
        ukey = (m.group(1) if m.group(1) is not None else m.group(2) or "").strip()
        if ukey and ukey not in seen_ukeys:
            seen_ukeys.append(ukey)
    for ukey in seen_ukeys:
        uinfo, _ = confluence.user_by_key(client, ukey)
        uname = str((uinfo or {}).get("username") or "").strip()
        if uname:
            users_by_key[ukey] = uname
            users_by_login[uname] = ukey

    j_server, j_server_id = extract_jira_link_info(storage, contour)
    target_dir = Path(directory)
    target_dir.mkdir(parents=True, exist_ok=True)
    save_text(str(target_dir / BASE_XML_NAME), storage)

    spans = scan_sections(storage)
    if spans:
        top_lvl = min(s.level for s in spans)
        top_spans = [s for s in spans if s.level == top_lvl]
        if top_spans and top_spans[0].title == "Оглавление" and _is_toc_only(
            storage[top_spans[0].body_start : top_spans[0].end]
        ):
            top_spans = top_spans[1:]
    else:
        top_lvl = 2
        top_spans = []

    shift = 2 - top_lvl if top_lvl <= 2 else 0
    section_entries: list[dict] = []
    if top_spans:
        preamble = storage[: top_spans[0].start]
        for idx, span in enumerate(top_spans, 1):
            sec_xml = storage[span.start : span.end]
            md_text = storage_to_md(sec_xml, heading_shift=shift, users_by_key=users_by_key)
            fname = section_slug(idx, span.title)
            save_text(str(target_dir / fname), md_text)
            words, words_exp = section_word_counts(storage[span.body_start : span.end])
            entry: dict = {
                "index": idx,
                "title": span.title,
                "file": fname,
                "level": span.level,
                "words": words,
                "words-with-expand": words_exp,
                "md-sha256": _sha256_text(md_text),
            }
            b_cfg, eb_cfg = parse_budgets(profile=contour)
            if span.title in b_cfg:
                entry["budget"] = b_cfg[span.title]
            if span.title in eb_cfg:
                entry["budget-with-expand"] = eb_cfg[span.title]
            section_entries.append(entry)
    else:
        preamble = ""
        md_text = storage_to_md(storage, heading_shift=0, users_by_key=users_by_key)
        fname = "01-body.md"
        save_text(str(target_dir / fname), md_text)
        words, words_exp = section_word_counts(storage)
        section_entries.append({
            "index": 1,
            "title": card.get("title") or "body",
            "file": fname,
            "level": top_lvl,
            "words": words,
            "words-with-expand": words_exp,
            "md-sha256": _sha256_text(md_text),
        })

    manifest = {
        "page": str(card.get("id") or page_id),
        "title": card.get("title"),
        "space": card.get("space"),
        "url": card.get("url"),
        "base-version": card.get("version"),
        "section-level": top_lvl,
        "jira-server": j_server or None,
        "jira-server-id": j_server_id or None,
        "users": users_by_login,
        "preamble": preamble,
        "base-file": BASE_XML_NAME,
        "sections": section_entries,
    }
    manifest_path = save_json(str(target_dir / MANIFEST_NAME), manifest)
    return {
        "ok": True,
        **card,
        "page": card,
        "base-version": card.get("version"),
        "dir": str(target_dir.resolve()),
        "manifest": manifest_path,
        "count": len(section_entries),
        "sections": section_entries,
        "via": reply.via or "",
    }

_TABLE_RE = re.compile(r"<table\b[^>]*>.*?</table>", re.DOTALL | re.IGNORECASE)
_TH_CELL_RE = re.compile(r"<th\b[^>]*>(.*?)</th>", re.DOTALL | re.IGNORECASE)


def _renumber_rows(rows_xml: list[str]) -> list[str]:
    out: list[str] = []
    for idx, row_xml in enumerate(rows_xml, 1):
        cells = list(confluence.TABLE_CELL.finditer(row_xml))
        if not cells:
            out.append(row_xml)
            continue
        first = cells[0]
        updated = row_xml[: first.start(2)] + str(idx) + row_xml[first.end(2) :]
        out.append(updated)
    return out


def update_journal_table(
    storage: str,
    *,
    entry_html: str,
    today_iso: str,
    author_html: str = "",
    append_today: bool = False,
    section_title: str = "Работа над проектом",
) -> dict:
    """Append or update today's entry in the project work-log table."""
    today_iso = _parse_iso_date(today_iso)
    span = find_section(storage, section_title)
    sec_body = storage[span.body_start : span.end]
    t_match = _TABLE_RE.search(sec_body)
    if not t_match:
        raise ConfigError(f'в разделе "{section_title}" нет таблицы журнала')

    table_xml = t_match.group(0)
    row_matches = list(confluence.TABLE_ROW.finditer(table_xml))
    if not row_matches:
        raise ConfigError(f'таблица "{section_title}" не содержит строк')

    header_row = row_matches[0].group(0)
    headers = [confluence.plain_text(m.group(1)).lower() for m in _TH_CELL_RE.finditer(header_row)]
    has_num = bool(headers and ("№" in headers[0] or "numberingcolumn" in header_row.lower()))
    has_author = any("участник" in h or "автор" in h for h in headers) or len(headers) >= 4
    num_idx = 0 if has_num else None
    date_idx = 1 if has_num else 0
    author_idx = (date_idx + 1) if has_author else None
    result_idx = (author_idx + 1) if author_idx is not None else (date_idx + 1)
    uses_num_class = 'class="numberingColumn"' in table_xml

    data_rows = [m.group(0) for m in row_matches[1:]]

    if append_today:
        for r_idx in range(len(data_rows) - 1, -1, -1):
            row_xml = data_rows[r_idx]
            cells = list(confluence.TABLE_CELL.finditer(row_xml))
            if len(cells) <= result_idx:
                continue
            date_cell_xml = cells[date_idx].group(2)
            if f'datetime="{today_iso}"' in date_cell_xml or confluence.plain_text(date_cell_xml) == today_iso:
                res_cell = cells[result_idx]
                cur_res = res_cell.group(2).strip()
                if not confluence.EMPTY_CELL.sub("", cur_res):
                    new_res = entry_html
                elif cur_res.endswith("</p>"):
                    new_res = f"{cur_res}<p>{entry_html}</p>"
                else:
                    new_res = f"{cur_res}<br />{entry_html}"
                new_row = row_xml[: res_cell.start(2)] + new_res + row_xml[res_cell.end(2) :]
                data_rows[r_idx] = new_row
                rebuilt_rows = [header_row] + (
                    _renumber_rows(data_rows) if num_idx is not None else data_rows
                )
                new_table = _replace_table_rows(table_xml, row_matches, rebuilt_rows)
                new_sec_body = sec_body[: t_match.start()] + new_table + sec_body[t_match.end() :]
                return {
                    "storage": storage[: span.body_start] + new_sec_body + storage[span.end :],
                    "how": "appended",
                    "row": r_idx + 1,
                    "date": today_iso,
                }

    insert_at = len(data_rows)
    for r_idx, row_xml in enumerate(data_rows):
        cells = list(confluence.TABLE_CELL.finditer(row_xml))
        if len(cells) <= result_idx:
            continue
        date_empty = not confluence.EMPTY_CELL.sub("", cells[date_idx].group(2))
        res_plain = confluence.plain_text(cells[result_idx].group(2)).lower()
        if date_empty and "согласование" in res_plain:
            insert_at = r_idx
            break

    row_cells: list[str] = []
    if num_idx is not None:
        num_attr = ' class="numberingColumn"' if uses_num_class else ""
        row_cells.append(f"<td{num_attr}>{insert_at + 1}</td>")
    row_cells.append(f'<td><div class="content-wrapper"><p><time datetime="{today_iso}" /></p></div></td>')
    if author_idx is not None:
        a_inner = f'<div class="content-wrapper"><p>{author_html}</p></div>' if author_html else "<br />"
        row_cells.append(f"<td>{a_inner}</td>")
    row_cells.append(f"<td>{entry_html}</td>")
    new_row_xml = f"<tr>{''.join(row_cells)}</tr>"

    data_rows.insert(insert_at, new_row_xml)
    if num_idx is not None:
        data_rows = _renumber_rows(data_rows)
    rebuilt_rows = [header_row] + data_rows
    new_table = _replace_table_rows(table_xml, row_matches, rebuilt_rows)
    new_sec_body = sec_body[: t_match.start()] + new_table + sec_body[t_match.end() :]
    return {
        "storage": storage[: span.body_start] + new_sec_body + storage[span.end :],
        "how": "inserted",
        "row": insert_at + 1,
        "date": today_iso,
    }


def _replace_table_rows(table_xml: str, old_matches: list[re.Match], new_rows: list[str]) -> str:
    first_start = old_matches[0].start()
    last_end = old_matches[-1].end()
    return table_xml[:first_start] + "".join(new_rows) + table_xml[last_end:]

def _page_write_guard(
    client,
    *,
    page_id: str,
    issue: str,
    base_version: str,
    apply: bool,
    force: bool,
    report: dict,
) -> tuple[dict | None, dict | None]:
    """Shared preflight check for page read, base version, and write permission for doc-journal /
    doc-cp.
    """
    from .taskclose import _base_version, _foreign_page_refusal, _own_page

    wanted, wrong_version = _base_version(base_version)
    report["base-version"] = wanted
    if wrong_version:
        return None, {**report, "ok": False, "error": wrong_version}

    current, reply = confluence.page(client, page_id)
    if not current:
        return None, {**report, "ok": False, **reply.brief(), "error": confluence.explain(reply, f"страница {page_id}")}
    card = confluence.page_card(current)
    report["current"] = card
    report["page"] = dict(card)
    report["title"] = card.get("title") or ""
    version = int(card.get("version") or 0)
    own, own_reason = _own_page(issue, card, getattr(client, "login", ""))
    report["own-page"] = own
    report["own-page-reason"] = own_reason or None

    if wanted is not None and wanted != version:
        return None, {
            **report,
            "ok": False,
            "base-version-mismatch": {"expected": wanted, "actual": version},
            "error": (
                f"страница {page_id} на сервере версии {version}, а команда вызвана с "
                f"--base-version {wanted}: перечитайте страницу и повторите с --base-version {version}"
            ),
        }
    if apply and not (force or own):
        return None, {**report, "ok": False, "error": _foreign_page_refusal(issue, report["title"])}
    return current, None


def _apply_page_update(client, *, page_id: str, new_storage: str, version: int, report: dict) -> dict:
    """Write updated storage, re-read the page, and verify the content."""
    updated, u_reply = confluence.update(
        client, page_id=page_id, title=report["title"], storage=new_storage, version=version,
    )
    if not updated:
        return {**report, "ok": False, "error": confluence.explain(u_reply, f"страница {page_id}")}
    saved, s_reply = confluence.page(client, page_id)
    if not saved:
        return {**report, "ok": False, "error": confluence.explain(s_reply, f"страница {page_id}")}
    report["result"] = confluence.page_card(saved)
    report["page"] = dict(report["result"])
    report["status"] = "ok"
    check = confluence.compare(new_storage, confluence.storage_of(saved))
    report["compare"] = check
    if not check["same"]:
        report["ok"] = False
        report["error"] = "перечитанная страница разошлась с отправленной: " + check["reason"]
    return report


def doc_journal(
    page_id: str,
    *,
    text: str = "",
    text_file: str = "",
    append_today: bool = False,
    today: str = "",
    author: str = "",
    issue: str = "",
    apply: bool = False,
    force: bool = False,
    base_version: str = "",
    out: str = "",
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Append an entry to the "Работа над проектом" table without rebuilding the page."""
    report = _doc_journal(
        page_id,
        text=text,
        text_file=text_file,
        append_today=append_today,
        today=today,
        author=author,
        issue=issue,
        apply=apply,
        force=force,
        base_version=base_version,
        profile=profile,
        base=base,
        user=user,
        password_env=password_env,
        fallback_host=fallback_host,
        verify_tls=verify_tls,
        timeout=timeout,
        client=client,
    )
    if out:
        report["out"] = save_json(out, report)
    return report


def _doc_journal(
    page_id: str,
    *,
    text: str = "",
    text_file: str = "",
    append_today: bool = False,
    today: str = "",
    author: str = "",
    issue: str = "",
    apply: bool = False,
    force: bool = False,
    base_version: str = "",
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    from .taskclose import need_profile

    page_id = str(page_id or "").strip()
    if not page_id:
        raise ConfigError("не указан идентификатор страницы Confluence")
    if (text or "").strip() and (text_file or "").strip():
        raise ConfigError("укажите либо --text, либо --text-file, но не оба сразу")
    raw_entry = read_text(text_file).strip() if (text_file or "").strip() else (text or "").strip()
    if not raw_entry:
        raise ConfigError("не указан текст записи журнала (--text или --text-file)")

    contour = need_profile(profile)
    ctx_local = make_render_context(profile=contour, allow_unresolved_users=True)
    preview_html = "<br />".join(md_inline_to_storage(ln.strip(), ctx_local) for ln in raw_entry.splitlines() if ln.strip())
    typo = pdoc_typography(preview_html)
    today_iso = _parse_iso_date(today)
    report: dict = {
        "ok": True,
        "mode": "apply" if apply else "dry-run",
        "page": {"id": page_id},
        "date": today_iso,
        "append-today": bool(append_today),
        "typography": typo,
    }
    if not typo["ok"]:
        return {**report, "ok": False, "error": "типографика нарушена: " + "; ".join(typo["problems"])}

    client = _ensure_client(
        client, profile=contour, base=base, user=user, password_env=password_env,
        fallback_host=fallback_host, verify_tls=verify_tls, timeout=timeout,
    )
    current, err_report = _page_write_guard(
        client, page_id=page_id, issue=issue, base_version=base_version,
        apply=apply, force=force, report=report,
    )
    if err_report is not None:
        return err_report

    storage = confluence.storage_of(current)
    j_srv, j_srv_id = extract_jira_link_info(storage, contour)
    ctx = make_render_context(
        profile=contour,
        client=client,
        manifest={"jira-server": j_srv, "jira-server-id": j_srv_id},
    )
    entry_html = "<br />".join(md_inline_to_storage(ln.strip(), ctx) for ln in raw_entry.splitlines() if ln.strip())

    who = (author or "").strip()
    found_user, _ = confluence.user(client, who)
    if found_user and found_user.get("userKey"):
        author_html = confluence.user_link(found_user["userKey"])
        report["author"] = found_user.get("username") or who or getattr(client, "login", "")
    else:
        fallback_login = who or getattr(client, "login", "")
        author_html = escape_storage_text(fallback_login) if fallback_login else ""
        if fallback_login:
            report["author"] = fallback_login

    j_section = getattr(getattr(contour, "docs", None), "journal_section", "") or "Работа над проектом"
    patched = update_journal_table(
        storage,
        entry_html=entry_html,
        today_iso=today_iso,
        author_html=author_html,
        append_today=bool(append_today),
        section_title=j_section,
    )
    report["how"] = patched["how"]
    report["row"] = patched["row"]
    version = int(report["current"].get("version") or 0)
    if not apply:
        action = "дописать в строку" if patched["how"] == "appended" else "добавить строку"
        return {
            **report,
            "status": "planned",
            "base-version": report["base-version"] or version,
            "message": f'{action} {patched["row"]} таблицы "{j_section}" за {today_iso}',
            "needs": "--apply" if report["own-page"] else "--apply --force",
        }

    return _apply_page_update(client, page_id=page_id, new_storage=patched["storage"], version=version, report=report)

STAGE_ORDER = ("Сбор требований", "Анализ", "Проектирование", "Разработка", "Аудит")
_STATUS_MACRO_RE = re.compile(
    r'<ac:structured-macro\b[^>]*\bac:name\s*=\s*["\']status["\'][^>]*>.*?</ac:structured-macro>',
    re.DOTALL | re.IGNORECASE,
)
_TITLE_PARAM_RE = re.compile(
    r'(<ac:parameter\s+ac:name\s*=\s*["\']title["\']\s*>)(.*?)(</ac:parameter>)',
    re.DOTALL | re.IGNORECASE,
)
_COLOUR_PARAM_RE = re.compile(
    r'<ac:parameter\s+ac:name\s*=\s*["\']colour["\']\s*>.*?</ac:parameter>',
    re.DOTALL | re.IGNORECASE,
)


def _rewrite_status_macro(macro_xml: str, *, title: str | None = None, colour: str | None = None) -> str:
    updated = macro_xml
    if title is not None:
        esc_title = escape_storage_text(title)
        if _TITLE_PARAM_RE.search(updated):
            updated = _TITLE_PARAM_RE.sub(lambda m: m.group(1) + esc_title + m.group(3), updated, count=1)
        else:
            pos = updated.index(">") + 1
            updated = f'{updated[:pos]}<ac:parameter ac:name="title">{esc_title}</ac:parameter>{updated[pos:]}'
    if colour is not None:
        if colour:
            c_tag = f'<ac:parameter ac:name="colour">{escape_storage_text(colour)}</ac:parameter>'
            if _COLOUR_PARAM_RE.search(updated):
                updated = _COLOUR_PARAM_RE.sub(c_tag, updated, count=1)
            else:
                pos = updated.index(">") + 1
                updated = updated[:pos] + c_tag + updated[pos:]
        else:
            updated = _COLOUR_PARAM_RE.sub("", updated)
    return updated


def _parse_cp_numbers(values) -> list[int]:
    items = [values] if isinstance(values, (str, int)) else list(values or ())
    nums: list[int] = []
    for raw in items:
        for token in re.split(r"[,\s]+", str(raw or "").strip()):
            if not token:
                continue
            cleaned = re.sub(r"^(?:cp|кт|kt)", "", token.strip(), flags=re.IGNORECASE)
            if not cleaned.isdigit() or int(cleaned) not in (1, 2, 3, 4):
                raise ConfigError(f'недопустимый номер контрольной точки "{token}" – ожидается 1, 2, 3 или 4')
            val = int(cleaned)
            if val not in nums:
                nums.append(val)
    return nums


def _interpret_cp_status(status: str) -> tuple[bool, str, str]:
    raw = (status or "ПРОЙДЕНА").strip()
    if "|" in raw:
        stitle, scolour = (p.strip() for p in raw.split("|", 1))
        passed = scolour.lower() == "green" or stitle.casefold() in ("пройдена", "пройден", "complete", "ok", "да")
        return passed, stitle, scolour
    low = raw.casefold()
    if low in ("пройдена", "пройден", "да", "ok", "complete", "passed", "green"):
        return True, raw, "Green"
    if low in ("не пройдена", "не пройден", "нет", "incomplete", "open", "grey", "gray"):
        return False, raw, "Grey"
    return False, raw, "Yellow"


def update_cp_header(
    storage: str,
    *,
    cp_numbers: list[int],
    status: str = "ПРОЙДЕНА",
    today_iso: str = "",
    attempts: str = "",
    stages: str = "",
    auto_stages: bool = True,
) -> dict:
    """Update checkpoints and stage badges in the header without touching sections."""
    spans = scan_sections(storage or "")
    cut = spans[0].start if spans else len(storage or "")
    preamble = (storage or "")[:cut]
    rest = (storage or "")[cut:]
    passed, loz_title, loz_colour = _interpret_cp_status(status)
    changes: list[str] = []
    today_val = _parse_iso_date(today_iso)
    parsed_attempts = _parse_attempts(attempts)

    for num in cp_numbers:
        matched_cp = False
        matched_label = f"КТ{num}"

        def patch_row(match: re.Match) -> str:
            nonlocal matched_cp, matched_label
            row_xml = match.group(0)
            cells = list(confluence.TABLE_CELL.finditer(row_xml))
            first_txt = confluence.plain_text(cells[0].group(2)).upper() if cells else ""
            has_tid = bool(re.search(rf"<ac:task-id>\s*{num}\s*</ac:task-id>", row_xml, re.IGNORECASE))
            if first_txt not in (f"КТ{num}", f"CP{num}") and not has_tid:
                return row_xml
            matched_cp = True
            if first_txt == f"CP{num}":
                matched_label = f"CP{num}"
            updated_row = row_xml
            if "<ac:task-status" in updated_row:
                target_st = "complete" if passed else "incomplete"
                updated_row = re.sub(
                    r"(<ac:task-status\s*>)\s*(?:complete|incomplete)\s*(</ac:task-status>)",
                    rf"\g<1>{target_st}\g<2>",
                    updated_row,
                    count=1,
                    flags=re.IGNORECASE,
                )
            elif _STATUS_MACRO_RE.search(updated_row):
                updated_row = _STATUS_MACRO_RE.sub(
                    lambda m: _rewrite_status_macro(m.group(0), title=loz_title, colour=loz_colour),
                    updated_row,
                    count=1,
                )
            re_cells = list(confluence.TABLE_CELL.finditer(updated_row))
            if len(re_cells) >= 5:
                date_cell = re_cells[4]
                new_date = f'<time datetime="{today_val}" />' if passed else "<br />"
                updated_row = updated_row[: date_cell.start(2)] + new_date + updated_row[date_cell.end(2) :]
            if parsed_attempts is not None and len(re_cells) >= 3:
                re_cells2 = list(confluence.TABLE_CELL.finditer(updated_row))
                att_cell = re_cells2[2]
                cur_att = confluence.plain_text(att_cell.group(2)).strip()
                is_inc, att_val = parsed_attempts
                if is_inc:
                    next_att = str((int(cur_att) if cur_att.isdigit() else 0) + att_val)
                else:
                    next_att = str(att_val)
                updated_row = updated_row[: att_cell.start(2)] + next_att + updated_row[att_cell.end(2) :]
            return updated_row

        preamble = confluence.TABLE_ROW.sub(patch_row, preamble)
        stage_cell = confluence._header_cell("Стадия разработки").search(preamble)
        if stage_cell:
            cell_body = stage_cell.group(2)

            def patch_cp_lozenge(m: re.Match) -> str:
                nonlocal matched_cp, matched_label
                tm = _TITLE_PARAM_RE.search(m.group(0))
                cur_t = html.unescape(tm.group(2)).strip() if tm else ""
                upper_t = cur_t.upper()
                for prefix in (f"CP{num}", f"КТ{num}"):
                    if upper_t == prefix or upper_t.startswith(f"{prefix}:"):
                        matched_cp = True
                        matched_label = prefix
                        new_t = f"{prefix}: {loz_title}" if ":" in cur_t else loz_title
                        return _rewrite_status_macro(m.group(0), title=new_t, colour=loz_colour)
                return m.group(0)

            new_cell_body = _STATUS_MACRO_RE.sub(patch_cp_lozenge, cell_body)
            preamble = preamble[: stage_cell.start(2)] + new_cell_body + preamble[stage_cell.end(2) :]

        if not matched_cp:
            raise ConfigError(f"в шапке страницы не найдена контрольная точка CP{num}/КТ{num}")
        changes.append(f"{matched_label} -> {loz_title}")

    stage_targets: dict[str, str] = {}
    if auto_stages and cp_numbers:
        passed_cps = [
            k for k in (1, 2, 3, 4)
            if re.search(
                rf"<ac:task-id>\s*{k}\s*</ac:task-id>\s*<ac:task-status>\s*complete\s*</ac:task-status>",
                preamble,
                re.IGNORECASE | re.DOTALL,
            )
        ]
        if passed and cp_numbers:
            for k in cp_numbers:
                if k not in passed_cps:
                    passed_cps.append(k)
        max_cp = max(passed_cps, default=0)
        for idx, sname in enumerate(STAGE_ORDER):
            if idx < max_cp:
                stage_targets[sname.casefold()] = "Green"
            elif idx == max_cp:
                stage_targets[sname.casefold()] = "Yellow"
            else:
                stage_targets[sname.casefold()] = ""

    if stages:
        for pair in str(stages).split(","):
            if not pair.strip():
                continue
            if "=" not in pair:
                raise ConfigError(f'неверный формат стадии "{pair}" – ожидается "Стадия=Цвет"')
            sname, scol = (p.strip() for p in pair.split("=", 1))
            stage_targets[sname.casefold()] = "" if scol.lower() in ("none", "-") else scol
            changes.append(f"стадия {sname} -> {scol}")

    if stage_targets:
        stage_cell = confluence._header_cell("Стадия разработки").search(preamble)
        if stage_cell:
            def patch_stage(m: re.Match) -> str:
                tm = _TITLE_PARAM_RE.search(m.group(0))
                cur_t = html.unescape(tm.group(2)).strip() if tm else ""
                if cur_t.casefold() in stage_targets:
                    return _rewrite_status_macro(m.group(0), colour=stage_targets[cur_t.casefold()])
                return m.group(0)

            new_body = _STATUS_MACRO_RE.sub(patch_stage, stage_cell.group(2))
            preamble = preamble[: stage_cell.start(2)] + new_body + preamble[stage_cell.end(2) :]

    return {"storage": preamble + rest, "changes": changes}

def doc_cp(
    page_id: str,
    *,
    cp=(),
    status: str = "ПРОЙДЕНА",
    stages: str = "",
    attempts: str = "",
    today: str = "",
    no_stages: bool = False,
    issue: str = "",
    apply: bool = False,
    force: bool = False,
    base_version: str = "",
    out: str = "",
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Update checkpoint (and stage) status in the header without rebuilding sections."""
    report = _doc_cp(
        page_id,
        cp=cp,
        status=status,
        stages=stages,
        attempts=attempts,
        today=today,
        no_stages=no_stages,
        issue=issue,
        apply=apply,
        force=force,
        base_version=base_version,
        profile=profile,
        base=base,
        user=user,
        password_env=password_env,
        fallback_host=fallback_host,
        verify_tls=verify_tls,
        timeout=timeout,
        client=client,
    )
    if out:
        report["out"] = save_json(out, report)
    return report


def _doc_cp(
    page_id: str,
    *,
    cp=(),
    status: str = "ПРОЙДЕНА",
    stages: str = "",
    attempts: str = "",
    today: str = "",
    no_stages: bool = False,
    issue: str = "",
    apply: bool = False,
    force: bool = False,
    base_version: str = "",
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    from .taskclose import need_profile

    page_id = str(page_id or "").strip()
    if not page_id:
        raise ConfigError("не указан идентификатор страницы Confluence")
    cp_nums = _parse_cp_numbers(cp)
    if not cp_nums and not (stages or "").strip():
        raise ConfigError("укажите номер контрольной точки (--cp 1..4) или стадии (--stage)")

    contour = need_profile(profile)
    today_iso = _parse_iso_date(today)
    _parse_attempts(attempts)
    report: dict = {
        "ok": True,
        "mode": "apply" if apply else "dry-run",
        "page": {"id": page_id},
        "cp": cp_nums,
        "cp-status": status,
        "date": today_iso,
    }
    client = _ensure_client(
        client, profile=contour, base=base, user=user, password_env=password_env,
        fallback_host=fallback_host, verify_tls=verify_tls, timeout=timeout,
    )
    current, err_report = _page_write_guard(
        client, page_id=page_id, issue=issue, base_version=base_version,
        apply=apply, force=force, report=report,
    )
    if err_report is not None:
        return err_report

    storage = confluence.storage_of(current)
    patched = update_cp_header(
        storage,
        cp_numbers=cp_nums,
        status=status,
        today_iso=today_iso,
        attempts=(attempts or "").strip(),
        stages=(stages or "").strip(),
        auto_stages=not bool(no_stages),
    )
    report["changes"] = patched["changes"]
    version = int(report["current"].get("version") or 0)
    if not apply:
        return {
            **report,
            "status": "planned",
            "base-version": report["base-version"] or version,
            "message": f'обновить шапку страницы {page_id}: {", ".join(patched["changes"])}',
            "needs": "--apply" if report["own-page"] else "--apply --force",
        }

    return _apply_page_update(client, page_id=page_id, new_storage=patched["storage"], version=version, report=report)


__all__ = [
    "BASE_XML_NAME",
    "DEFAULT_BUDGETS",
    "DEFAULT_EXPAND_BUDGETS",
    "MANIFEST_NAME",
    "RenderContext",
    "SectionSpan",
    "apply_md_onto_storage",
    "check_storage",
    "compile_local_for_check",
    "compile_section_md",
    "doc_check",
    "doc_cp",
    "doc_journal",
    "doc_pull",
    "extract_jira_link_info",
    "find_section",
    "load_adjacent_manifest",
    "make_render_context",
    "max_task_id",
    "md_inline_to_storage",
    "md_to_storage",
    "parse_budgets",
    "pdoc_typography",
    "preserve_inline_comments",
    "preserve_task_ids",
    "referenced_attachments",
    "scan_sections",
    "section_diff",
    "section_slug",
    "section_word_counts",
    "split_md_sections",
    "storage_to_md",
    "storage_to_text",
    "update_cp_header",
    "update_journal_table",
    "verify_page_attachments",
]

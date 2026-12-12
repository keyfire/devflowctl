"""Confluence storage export from a template page and publication of a prepared file.

Split into two commands because a human authors the content between fetching the template and publishing. Key invariants:
- Template fetch writes full UTF-8 storage to disk and returns only top-two-level headings (`<h1>`/`<h2>`) to keep context small.
- Typography and entity checks reject `&mdash;` and HTML 5 entities unknown to Confluence (e.g. `&numero;`, which causes HTTP 400 "Undeclared general entity"), allowing XML and HTML 4 entities while suggesting numeric character references for others.
- Title uniqueness is checked beforehand since duplicate titles in a space fail with HTTP 400.
- Post-publish verification re-fetches the page and compares extracted text and normalized markup rather than raw length, because Confluence injects `ac:macro-id` on save.
"""

from __future__ import annotations

import dataclasses
import html
import html.entities
import mimetypes
import re
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

from .errors import ConfigError
from .httpjson import JsonApi, basic_headers, bearer_headers
from .httpjson import environ as env_source
from .httpjson import resolve_login, resolve_secret

# Section headings of all levels (tag attributes allowed, as the Confluence editor sometimes
# keeps them); the top two levels form the page outline (see headings).
HEADING = re.compile(r"<h([1-6])(?:\s[^>]*)?>(.*?)</h\1>", re.DOTALL | re.IGNORECASE)
# Number of top heading levels included in the page outline (e.g. h1 and h2, treating h3 as an
# intra-section detail).
OUTLINE_LEVELS = 2
TAG = re.compile(r"<[^>]+>")
CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)

# Inline elements whose surrounding text joins directly without spaces (e.g. "with <code>inline
# code</code>: limit" reads as "with inline code: limit"). Block tags (p, li, br, td), macros,
# and unknown tags separate text with a space.
INLINE_NAMES = (
    "a", "abbr", "acronym", "b", "bdi", "bdo", "big", "cite", "code", "del", "dfn", "em",
    "font", "i", "ins", "kbd", "mark", "q", "s", "samp", "small", "span", "strike",
    "strong", "sub", "sup", "time", "tt", "u", "var",
    # Confluence link and its sub-elements, inline comment marker, emoticon.
    "ac:link", "ac:link-body", "ac:plain-text-link-body", "ac:inline-comment-marker",
    "ac:emoticon", "ri:page", "ri:user", "ri:attachment", "ri:url", "ri:blog-post",
    "ri:space", "ri:content-entity",
)
# Require whitespace, "/", or ">" after the tag name so "a" does not match "abbr" and "s" does
# not match "span".
INLINE_TAG = re.compile(
    r"</?(?:" + "|".join(re.escape(name) for name in INLINE_NAMES) + r")(?=[\s/>])[^>]*>",
    re.IGNORECASE,
)

# Attributes injected by Confluence on save; absent in uploaded storage and ignored during
# post-publish verification.
SERVER_ATTRS = re.compile(
    r"""\s+(?:ac:macro-id|ac:local-id|ri:version-at-save)\s*=\s*("[^"]*"|'[^']*')""",
    re.IGNORECASE,
)
# Placeholder for CDATA sections so tag-stripping preserves literal "<" and ">" inside code and
# HTML snippets.
KEEP = re.compile("\x00(\\d+)\x00")

# Macro parameter (paired or self-closing). Adjacent parameters separated only by whitespace are
# sorted together (see ordered_parameters).
_PARAMETER = r"<ac:parameter\b(?:[^>]*?/>|[^>]*>.*?</ac:parameter>)"
PARAMETER = re.compile(_PARAMETER, re.DOTALL | re.IGNORECASE)
PARAMETER_RUN = re.compile(rf"{_PARAMETER}(?:\s*{_PARAMETER})*", re.DOTALL | re.IGNORECASE)
PARAMETER_NAME = re.compile(r"""\bac:name\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)

# Typography rules: em-dash blocks publication; remaining entries emit warnings (may validly
# appear in quotes or nested macros).
FORBIDDEN = (
    ("&mdash;", "длинное тире сущностью &mdash; – заменить на &ndash;"),
    ("\u2014", "длинное тире символом U+2014 – заменить на среднее U+2013"),
)
SUSPICIOUS = (
    ("\u2026", "многоточие одним символом U+2026 – заменить на три точки"),
    ("&hellip;", "многоточие сущностью &hellip; – заменить на три точки"),
    ("\u201c", "кудрявая кавычка U+201C"),
    ("\u201d", "кудрявая кавычка U+201D"),
)

# Named entities recognized by Confluence without declaration: the five XML entities plus HTML 4
# (e.g. &nbsp;, &ndash;, &rarr;, &mdash;). HTML 5 entities such as &numero; are valid XML but
# trigger HTTP 400 "Undeclared general entity numero" on save and must use numeric references
# (&#8470;).
KNOWN_ENTITIES = frozenset(html.entities.name2codepoint) | {"amp", "lt", "gt", "quot", "apos"}
NAMED_ENTITY = re.compile(r"&([A-Za-z][A-Za-z0-9]*);")

# Issue key in a page title (alphanumeric project key, hyphen, number) followed by end-of-string
# or a non-key delimiter (space, colon, parenthesis) so WEB-175 does not match WEB-1750 and
# "WEB-175:" still matches.
ISSUE_KEY = r"([A-Z][A-Z0-9_]+-\d+)(?![A-Za-z0-9_-])"
ISSUE_KEY_AT_START = re.compile(r"^\s*" + ISSUE_KEY)
ISSUE_KEY_ANYWHERE = re.compile(r"(?<![A-Za-z0-9_-])" + ISSUE_KEY)

# Leftover artifacts from another issue in a template draft: header jira-macro issue key,
# checked checkpoints, dates, and attempt counters.
JIRA_KEY = re.compile(
    r"(<ac:parameter\s+ac:name=\"key\"\s*>)([^<]*)(</ac:parameter>)", re.IGNORECASE
)
TASK_STATUS = re.compile(
    r"(<ac:task-status\s*>)\s*complete\s*(</ac:task-status>)", re.IGNORECASE
)
TIME_STAMP = re.compile(r"<time\s+datetime=\"[^\"]*\"\s*/>", re.IGNORECASE)
#: Checkpoint table row, identified by containing a checkbox.
TABLE_ROW = re.compile(r"<tr\b.*?</tr>", re.DOTALL | re.IGNORECASE)
TABLE_CELL = re.compile(r"(<td\b[^>]*>)(.*?)(</td>)", re.DOTALL | re.IGNORECASE)
#: Index of the "Попыток" (attempts) column in the checkpoint table (index, checkpoint,
#: attempts, passed, date).
ATTEMPTS_CELL = 2

#: REST root for Confluence Server space templates (7.4.6): /rest/api/template/<id> returns 404
#: ("null for uri"), whereas /rest/experimental/template/<id> returns the template with
#: body.storage, and /rest/experimental/template/page?spaceKey=... lists templates (omitting
#: spaceKey returns 500).
TEMPLATE_REST = "experimental"
VERSION_REST = "experimental"
#: Confluence Server inline comments REST root (GET comments?containerId=<pageId>, GET
#: comments/<id>/replies, PUT comments/<id>/resolve/<true|false>/dangling/<true|false>).
#: Standard PUT /rest/api/content/<id> with extensions.resolution.status="resolved" records an
#: anonymous resolvedUser ("Анонимный") and breaks expand=extensions.resolution with HTTP 500.
INLINE_COMMENTS_REST = "inlinecomments/1.0"
FOOTER_COMMENT_EXPAND = (
    "body.storage,version,history.createdBy,"
    "children.comment.body.storage,children.comment.history.createdBy,"
    "children.comment.version"
)
COMMENT_STATUSES = ("open", "resolved", "all")
COMMENT_LOCATIONS = ("inline", "footer", "all")


def fallback_enabled(value: str) -> bool:
    """Whether the fallback URL is enabled; disabled sentinel values match between the client and
    diagnostics.
    """
    return bool(value) and value.lower() not in ("-", "нет", "off")


def api(
    profile,
    base: str = "",
    *,
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    transport=None,
    environ=None,
) -> JsonApi:
    """Confluence client using Basic auth with a proxy-bypass fallback URL."""
    env = env_source(environ)
    root = (base or "").strip()
    if not root:
        for name in profile.confluence.base_env:
            if env.get(name):
                root = env[name].strip()
                break
    if not root:
        root = profile.need("confluence", "base")
    spare = (fallback_host or "").strip()
    if not spare:
        for name in profile.confluence.fallback_env:
            if env.get(name):
                spare = env[name].strip()
                break
    if not spare:
        spare = profile.confluence.fallback_host
    token_names = getattr(profile.confluence, "token_env", ()) or ()
    has_pat = not password_env and any(env.get(name) for name in token_names)
    if has_pat:
        secret_env, pat = resolve_secret(token_names, "", environ)
        login = (user or "").strip() or next((env[n].strip() for n in profile.confluence.user_env if env.get(n)), "")
        headers = bearer_headers(pat)
    else:
        login = resolve_login(user, profile.confluence.user_env, environ)
        secret_env, password = resolve_secret(profile.confluence.password_env, password_env, environ)
        headers = basic_headers(login, password)
    client = JsonApi(
        base=root.rstrip("/") + "/rest/api",
        headers=headers,
        timeout=profile.net.timeout if timeout is None else timeout,
        verify_tls=profile.net.verify_tls if verify_tls is None else verify_tls,
        no_proxy=profile.net.no_proxy,
        fallback_host=spare if fallback_enabled(spare) else "",
        transport=transport,
        name="Confluence",
    )
    client.secret_env = secret_env
    client.login = login
    return client


# -- read ----------------------------------------------------------------------


def page(client, page_id, expand: str = "body.storage,version,space,ancestors"):
    """Full page (storage, version, ancestors); returns (data, response)."""
    reply = client.get(f"content/{page_id}", params={"expand": expand})
    return (reply.data if reply.ok else None), reply


def historical_page(client, page_id, version, expand: str = "body.storage,version,space,ancestors"):
    """Historical page version with storage (or body.view): (data, response)."""
    reply = client.get(
        f"content/{page_id}",
        params={
            "status": "historical",
            "version": int(version),
            "expand": expand,
        },
    )
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def versions(client, page_id, *, limit: int = 100, start: int = 0):
    """Page version history from the experimental REST endpoint: (versions, response)."""
    reply = rest_sibling(client, VERSION_REST).get(
        f"content/{page_id}/version", params={"limit": int(limit), "start": int(start)}
    )
    data = reply.data if reply.ok and isinstance(reply.data, dict) else None
    return (data or {}).get("results") or [], reply


def escape_cql_string(value: str) -> str:
    """Escape a string for a double-quoted CQL string literal."""
    cleaned = re.sub(r"[\r\n]+", " ", str(value or "")).strip()
    return cleaned.replace("\\", "\\\\").replace('"', '\\"')


def build_cql(*, cql: str = "", title: str = "", text: str = "", space: str = "") -> str:
    """Build CQL from an explicit query or simple filters; raise ConfigError if empty or
    conflicting.
    """
    raw_cql = (cql or "").strip()
    title_val = (title or "").strip()
    text_val = (text or "").strip()
    space_val = (space or "").strip()
    has_simple = bool(title_val or text_val or space_val)
    if raw_cql and has_simple:
        raise ConfigError(
            "укажите либо явный запрос --cql, либо простые фильтры (--title / --text / --space), "
            "не одновременно"
        )
    if raw_cql:
        return raw_cql
    if not has_simple:
        raise ConfigError(
            "не задан фильтр поиска: укажите --cql либо хотя бы один из ключей --title, --text, --space"
        )
    clauses = ['type = "page"']
    if space_val:
        clauses.append(f'space = "{escape_cql_string(space_val)}"')
    if title_val:
        clauses.append(f'title ~ "{escape_cql_string(title_val)}"')
    if text_val:
        clauses.append(f'text ~ "{escape_cql_string(text_val)}"')
    return " AND ".join(clauses)


def search(client, cql: str, *, limit: int = 20, start: int = 0):
    """Search Confluence pages by CQL (GET /rest/api/content/search): (data|None, response)."""
    reply = client.get(
        "content/search",
        params={
            "cql": cql,
            "limit": int(limit),
            "start": int(start),
            "expand": "version,space",
        },
    )
    data = reply.data if reply.ok and isinstance(reply.data, dict) else None
    if data:
        base = ((data.get("_links") or {}).get("base") or "").rstrip("/")
        if base:
            for item in data.get("results") or []:
                if isinstance(item, dict):
                    item.setdefault("_links", {}).setdefault("base", base)
                    if isinstance(item.get("content"), dict):
                        item["content"].setdefault("_links", {}).setdefault("base", base)
    return data, reply


def search_result_card(item, base: str = "") -> dict:
    """Compact card for a Confluence search result."""
    if not isinstance(item, dict):
        return {}
    node = item.get("content") if isinstance(item.get("content"), dict) else item
    links = node.get("_links") or item.get("_links") or {}
    root = (links.get("base") or base or "").rstrip("/")
    webui = links.get("webui") or ""
    return {
        "id": node.get("id"),
        "title": node.get("title"),
        "space": (node.get("space") or {}).get("key"),
        "type": node.get("type"),
        "version": (node.get("version") or {}).get("number"),
        "url": (root + webui) if webui else "",
    }


def root_client(client):
    """Same client pointed at the Confluence root without /rest/api (for downloading attachments).
    """
    base = str(client.base or "")
    root = base[: -len("/rest/api")] if base.endswith("/rest/api") else base.split("/rest/", 1)[0]
    other = dataclasses.replace(client, base=root.rstrip("/"))
    for attribute in ("login", "secret_env"):
        if hasattr(client, attribute):
            setattr(other, attribute, getattr(client, attribute))
    return other


def download_attachment(client, page_id: str, card: dict):
    """Download attachment binary content via the existing client: (bytes|None, response)."""
    root_api = root_client(client)
    root = str(root_api.base or "").rstrip("/")
    root_parts = urlsplit(root)
    raw_url = str((card or {}).get("url") or "").strip()
    path = ""
    if raw_url:
        if raw_url.startswith(root + "/"):
            path = raw_url[len(root) :]
        elif "://" in raw_url:
            parts = urlsplit(raw_url)
            expected_origin = (root_parts.scheme.casefold(), root_parts.netloc.casefold())
            actual_origin = (parts.scheme.casefold(), parts.netloc.casefold())
            if not parts.netloc or actual_origin != expected_origin:
                raise ConfigError(
                    f"ссылка вложения ведет на другой сервер ({parts.scheme}://{parts.netloc}), "
                    f"ожидался {root_parts.scheme}://{root_parts.netloc}"
                )
            rel_path = parts.path
            root_prefix = root_parts.path.rstrip("/")
            if root_prefix and (rel_path == root_prefix or rel_path.startswith(root_prefix + "/")):
                rel_path = rel_path[len(root_prefix) :]
            path = rel_path + (f"?{parts.query}" if parts.query else "")
        else:
            path = raw_url
    if not path:
        title = str((card or {}).get("title") or "").strip()
        path = f"/download/attachments/{page_id}/{quote(title, safe='')}"
    reply = root_api.get(path.lstrip("/"), headers={"Accept": "*/*"})
    return (reply.body if reply.ok else None), reply


def by_title(client, space: str, title: str):
    """Pages in the space with the given title (for duplicate checks before creation).

    Propagates the top-level base URL from the search envelope into each item so links are
    absolute rather than relative ("/pages/viewpage.action?pageId=...").
    """
    reply = client.get(
        "content", params={"spaceKey": space, "title": title, "expand": "version"}
    )
    data = reply.data if reply.ok else None
    results = (data or {}).get("results") or []
    base = ((data or {}).get("_links") or {}).get("base") or ""
    if base:
        for item in results:
            item.setdefault("_links", {}).setdefault("base", base)
    return results, reply


def create(client, *, space: str, title: str, parent: str, storage: str):
    """Create a page under the specified parent."""
    payload = {
        "type": "page",
        "title": title,
        "space": {"key": space},
        "body": {"storage": {"value": storage, "representation": "storage"}},
    }
    if parent:
        payload["ancestors"] = [{"id": str(parent)}]
    reply = client.post("content", payload=payload)
    return (reply.data if reply.ok else None), reply


def update(
    client,
    *,
    page_id,
    title: str,
    storage: str,
    version: int,
    parent: str = "",
    message: str = "",
):
    """Update an existing page (incrementing the current version by one).

    If parent is non-empty, moves the page via `ancestors` in the same request. If message
    is non-empty, sets `version.message` in Confluence version history.
    """
    version_payload = {"number": int(version) + 1}
    version_message = (message or "").strip()
    if version_message:
        version_payload["message"] = version_message
    payload = {
        "id": str(page_id),
        "type": "page",
        "title": title,
        "version": version_payload,
        "body": {"storage": {"value": storage, "representation": "storage"}},
    }
    if parent:
        payload["ancestors"] = [{"id": str(parent)}]
    reply = client.put(f"content/{page_id}", payload=payload)
    return (reply.data if reply.ok else None), reply


def children(client, page_id, *, limit: int = 100, start: int = 0):
    """Child pages as (items, response), with each item formatted as page_card.

    Used before publishing new documents to avoid duplicates, propagating the response
    envelope base URL into each item so links are absolute.
    """
    reply = client.get(
        f"content/{page_id}/child/page",
        params={"expand": "version", "limit": int(limit), "start": int(start)},
    )
    data = reply.data if reply.ok else None
    results = (data or {}).get("results") or []
    base = ((data or {}).get("_links") or {}).get("base") or ""
    if base:
        for item in results:
            item.setdefault("_links", {}).setdefault("base", base)
    return results, reply


def attachments(client, page_id, *, limit: int = 200, start: int = 0):
    """Page attachments as (items, response), with each item formatted as attachment_card.

    Used to inspect existing attachments and update matching filenames in place with a new
    version instead of creating suffixed duplicates.
    """
    reply = client.get(
        f"content/{page_id}/child/attachment",
        params={"expand": "version", "limit": int(limit), "start": int(start)},
    )
    data = reply.data if reply.ok else None
    results = (data or {}).get("results") or []
    base = ((data or {}).get("_links") or {}).get("base") or ""
    if base:
        for item in results:
            item.setdefault("_links", {}).setdefault("base", base)
    return results, reply


def attachment_card(data) -> dict:
    """Compact attachment summary card for reporting."""
    if not data:
        return {}
    version = data.get("version") or {}
    extensions = data.get("extensions") or {}
    links = data.get("_links") or {}
    return {
        "id": data.get("id"),
        "title": data.get("title"),
        "size": extensions.get("fileSize"),
        "media-type": extensions.get("mediaType"),
        "version": version.get("number"),
        "url": (links.get("base") or "") + (links.get("download") or links.get("webui") or ""),
    }


def _disposition_quote(value: str) -> str:
    """Escape a quoted parameter value for Content-Disposition."""
    return str(value).replace("\\", "\\\\").replace('"', r'\"')


def multipart(fields, files) -> tuple:
    """Build a stdlib-only multipart/form-data body, returning (content_type, body_bytes).

    Each text part explicitly sets Content-Type: text/plain; charset=utf-8 because
    Confluence Server's Apache Commons FileUpload otherwise decodes UTF-8 comments as
    ISO-8859-1, inflating byte/char length past VARCHAR(255) and causing HTTP 500. Filenames
    are sent directly as UTF-8 in headers.
    """
    boundary = "----devflow" + uuid.uuid4().hex
    body = bytearray()
    for name, value in fields:
        field_name = _disposition_quote(name)
        body += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"\r\n'
            "Content-Type: text/plain; charset=utf-8\r\n\r\n"
            f"{value}\r\n"
        ).encode("utf-8")
    for name, path in files:
        path = Path(path)
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        field_name = _disposition_quote(name)
        filename = _disposition_quote(path.name)
        body += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; '
            f'filename="{filename}"\r\nContent-Type: {kind}\r\n\r\n'
        ).encode("utf-8")
        body += path.read_bytes() + b"\r\n"
    body += f"--{boundary}--\r\n".encode("ascii")
    return f"multipart/form-data; boundary={boundary}", bytes(body)


def attach(client, page_id, path, *, attachment_id: str = "", comment: str = ""):
    """Upload a page attachment, returning (data, response).

    Creates a new attachment or uploads a new version to an existing attachment ID at its
    dedicated endpoint. Requires X-Atlassian-Token: nocheck to pass Confluence CSRF
    protection.
    """
    fields = [("minorEdit", "true")]
    if comment:
        fields.append(("comment", comment))
    kind, body = multipart(fields, [("file", path)])
    target = (
        f"content/{page_id}/child/attachment/{attachment_id}/data"
        if attachment_id
        else f"content/{page_id}/child/attachment"
    )
    reply = client.post(
        target,
        data=body,
        headers={"Content-Type": kind, "X-Atlassian-Token": "nocheck"},
    )
    return (reply.data if reply.ok else None), reply


def delete_attachment(client, attachment_id):
    """Delete a page attachment by content ID, returning (ok, response).

    Sends DELETE /rest/api/content/{id} with retry=False to avoid repeating the mutation on
    a dropped response.
    """
    reply = client.delete(
        f"content/{attachment_id}",
        headers={"X-Atlassian-Token": "nocheck"},
        retry=False,
    )
    return reply.ok, reply


def has_more(reply) -> bool:
    """Return whether a paginated list response has a next page."""
    data = getattr(reply, "data", None) or {}
    return bool((data.get("_links") or {}).get("next"))


def rest_sibling(client, name: str):
    """Return a client sharing credentials, fallback URL, and transport on a sibling REST root
    (/rest/<name> instead of /rest/api), such as TEMPLATE_REST for space templates.
    """
    base = str(client.base or "")
    root = base[: -len("/rest/api")] if base.endswith("/rest/api") else base.split("/rest/", 1)[0]
    other = dataclasses.replace(client, base=f"{root}/rest/{name}")
    for attribute in ("login", "secret_env"):
        if hasattr(client, attribute):
            setattr(other, attribute, getattr(client, attribute))
    return other


def user(client, login: str = ""):
    """Confluence user account as (card|None, response); defaults to the authenticated user when no
    username is given.

    User mentions in storage markup require `userKey` rather than username, returned by `GET
    /user/current` or `/user?username=<username>`.
    """
    login = (login or "").strip()
    reply = client.get("user", params={"username": login}) if login else client.get("user/current")
    data = reply.data if reply.ok and isinstance(reply.data, dict) else None
    return data, reply


def user_by_key(client, userkey: str):
    """Confluence user account by `userKey` as (card|None, response)."""
    key = (userkey or "").strip()
    if not key:
        return None, None
    reply = client.get("user", params={"key": key})
    data = reply.data if reply.ok and isinstance(reply.data, dict) else None
    return data, reply


def template(client, template_id):
    """Full space template (storage, name, space) as (data, response)."""
    reply = rest_sibling(client, TEMPLATE_REST).get(
        f"template/{template_id}", params={"expand": "body.storage"}
    )
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def space_templates(client, space: str, *, limit: int = 100, start: int = 0):
    """Space page templates without storage markup as (list, response).

    The response envelope provides the server base URL once in `_links.base`, so the caller
    builds template URLs from it (see `template_card`).
    """
    reply = rest_sibling(client, TEMPLATE_REST).get(
        "template/page", params={"spaceKey": space, "limit": int(limit), "start": int(start)}
    )
    data = reply.data if reply.ok and isinstance(reply.data, dict) else None
    return (data or {}).get("results") or [], reply


def template_card(data, base: str = "") -> dict:
    """Short template summary: id, name, description, space, and human-facing URL.

    REST responses only include the API link, so the web view URL is constructed as
    `pages/templates2/viewpagetemplate.action` with template ID and space key (verified on
    7.4.6).
    """
    if not data:
        return {}
    space = (data.get("space") or {}).get("key")
    root = base or ((data.get("_links") or {}).get("base") or "")
    template_id = data.get("templateId")
    url = (
        f"{root}/pages/templates2/viewpagetemplate.action?entityId={template_id}&key={space}"
        if root and space and template_id
        else None
    )
    return {
        "template": template_id,
        "name": data.get("name"),
        "description": data.get("description") or None,
        "type": data.get("templateType"),
        "space": space,
        "labels": [
            label.get("name")
            for label in data.get("labels") or []
            if isinstance(label, dict) and label.get("name")
        ],
        "url": url,
    }


def template_explain(reply, template_id: str = "") -> str:
    """Human-readable reason why the template failed to load; template 404 differs from page 404.
    """
    if reply.status == 404:
        return (
            f"шаблон {template_id} не найден (HTTP 404): проверьте идентификатор. Идентификатор "
            "страницы сюда не годится – страницу читает confluence-get"
        )
    return explain(reply, f"шаблон {template_id}".strip())


# -- parsing and validation (pure functions) ----------------------------------


def storage_of(data) -> str:
    """Storage markup from the response ("" if not requested)."""
    return (((data or {}).get("body") or {}).get("storage") or {}).get("value") or ""


def view_of(data) -> str:
    """Rendered HTML (body.view) from the response ("" if not requested)."""
    return (((data or {}).get("body") or {}).get("view") or {}).get("value") or ""


def page_card(data) -> dict:
    """Short page summary for reporting."""
    if not data:
        return {}
    version = data.get("version") or {}
    space = data.get("space") or {}
    ancestors = data.get("ancestors") or []
    links = data.get("_links") or {}
    return {
        "id": data.get("id"),
        "title": data.get("title"),
        "space": space.get("key"),
        "version": version.get("number"),
        "version-by": version_author(data),
        "parent": ancestors[-1].get("id") if ancestors else None,
        "url": (links.get("base") or "") + (links.get("webui") or ""),
    }


def version_author(data) -> str:
    """Author of the latest page version ("" if omitted by the response).

    Takes the first non-empty identifier among `username`/`userKey` (Server) and `accountId`
    (Cloud). An empty string means ownership cannot be determined, so the caller must fall
    back to its prior rule rather than treating the page as foreign.
    """
    by = ((data or {}).get("version") or {}).get("by") or {}
    for key in ("username", "userKey", "accountId", "email", "displayName"):
        value = str(by.get(key) or "").strip()
        if value:
            return value
    return ""


def version_card(data) -> dict:
    """Short version history entry: version number, author, timestamp, and message."""
    item = data or {}
    by = item.get("by") or {}
    author = ""
    for key in ("username", "userKey", "accountId", "email", "displayName"):
        value = str(by.get(key) or "").strip()
        if value:
            author = value
            break
    return {
        "number": item.get("number"),
        "author": author,
        "time": item.get("when") or "",
        "comment": item.get("message") or "",
    }


def same_account(author: str, login: str) -> bool:
    """Whether the version author matches the current account.

    Case-insensitive comparison; domain-qualified usernames (`DOMAIN\\user`, `user@host`)
    are normalized to the bare username returned by Confluence.
    """
    author = _bare_login(author)
    login = _bare_login(login)
    return bool(author) and bool(login) and author == login


def _bare_login(value: str) -> str:
    text = str(value or "").strip().lower()
    if "\\" in text:
        text = text.rsplit("\\", 1)[-1]
    if "@" in text:
        text = text.split("@", 1)[0]
    return text


def headings(storage: str) -> list[dict]:
    """Top two heading levels on the page in document order: level and plain text.

    Exposes document outline without loading full storage markup. Levels are relative to the
    highest heading level present on the page (e.g., if a page starts at `h3`, `h3` and `h4`
    are returned rather than an empty list).
    """
    found = []
    for match in HEADING.finditer(storage or ""):
        text = TAG.sub("", match.group(2))
        # Unescape entities for display only (`&nbsp;` and `&quot;` clutter the outline while
        # the saved storage file stays intact).
        text = html.unescape(text).replace("\xa0", " ")
        text = re.sub(r"\s+", " ", text).strip()
        found.append({"level": int(match.group(1)), "text": text})
    top = sorted({item["level"] for item in found})[:OUTLINE_LEVELS]
    return [item for item in found if item["level"] in top]


def blank_template(storage: str, issue: str) -> dict:
    """Reset a reference document for reuse by stripping the previous issue's state; returns what
    was cleared.

    Replaces the Jira macro issue key, unchecks checkpoint boxes, clears checkpoint dates,
    and resets attempt counters to 1 while keeping section prose intact.
    """
    text = storage or ""
    changes: list[str] = []
    key = (issue or "").strip().upper()

    if key:
        replaced = 0

        def swap(match: re.Match) -> str:
            nonlocal replaced
            if match.group(2).strip() == key:
                return match.group(0)
            replaced += 1
            return match.group(1) + key + match.group(3)

        text = JIRA_KEY.sub(swap, text)
        if replaced:
            changes.append(f"ключ задачи в шапке заменён на {key}")

    text, passed, dates, attempts = _blank_checkpoints(text)
    if passed:
        changes.append(f"контрольных точек снято с пройденных: {passed}")
    if dates:
        changes.append(f"дат контрольных точек убрано: {dates}")
    if attempts:
        changes.append(f"счётчиков попыток возвращено к единице: {attempts}")

    return {"storage": text, "changes": changes}


def _blank_checkpoints(storage: str) -> tuple[str, int, int, int]:
    """Reset checkpoint table rows to an unchecked state.

    Operates per row, matching only rows containing a checkpoint checkbox to uncheck it,
    clear its date, and reset the attempt count to 1. Dates in other tables (such as work
    logs) are left untouched.
    """
    passed = dates = attempts = 0

    def row(match: re.Match) -> str:
        nonlocal passed, dates, attempts
        block = match.group(0)
        if "<ac:task-status" not in block:
            return block
        block, unchecked = TASK_STATUS.subn(r"\1incomplete\2", block)
        passed += unchecked
        block, removed = TIME_STAMP.subn("", block)
        dates += removed
        cells = list(TABLE_CELL.finditer(block))
        if len(cells) > ATTEMPTS_CELL:
            cell = cells[ATTEMPTS_CELL]
            if cell.group(2).strip() not in ("1", ""):
                attempts += 1
                block = block[: cell.start(2)] + "1" + block[cell.end(2):]
        return block

    return TABLE_ROW.sub(row, storage or ""), passed, dates, attempts


# -- project document from space template -------------------------------------
#
# Build new project documents from the space template rather than cloning a past project page.
# The template provides the standard header, unchecked checkpoints, and section placeholders;
# the command fills in known metadata (author, Jira issue macro, and first work-log row) while
# the author writes the sections.

#: Template tip callout ("move large parts to separate pages"): stripped from task documents.
TIP_MACRO = re.compile(
    r"<ac:structured-macro\s+ac:name=\"tip\"[^>]*>.*?</ac:structured-macro>", re.DOTALL
)
#: Work log section and its row number.
JOURNAL_HEADING = re.compile(r"<h1>\s*Работа над проектом\s*</h1>", re.IGNORECASE)
JOURNAL_FIRST_ROW = re.compile(
    r"<tr>\s*<td\s+class=\"numberingColumn\"[^>]*>\s*1\s*</td>.*?</tr>", re.DOTALL
)
#: Empty template cell: newline, content wrapper, non-breaking space.
EMPTY_CELL = re.compile(r"<br\s*/?>|</?div[^>]*>|</?p>|&nbsp;|\xa0|\s")
#: Template placeholder text to be replaced by the author.
PLACEHOLDER = re.compile(r"<ac:placeholder\b", re.IGNORECASE)
#: Document section: first-level heading.
SECTION = re.compile(r"<h1>(.*?)</h1>", re.DOTALL | re.IGNORECASE)


def user_link(userkey: str) -> str:
    """Confluence user mention by `userKey` in editor storage format."""
    return f"<ac:link><ri:user ri:userkey=\"{html.escape(str(userkey), quote=True)}\" /></ac:link>"


def jira_macro(key: str, *, server: str = "", server_id: str = "") -> str:
    """Jira issue macro: `server` is the application link name and `serverId` is its ID."""
    parts = [f"<ac:parameter ac:name=\"server\">{html.escape(server)}</ac:parameter>"] if server else []
    if server_id:
        parts.append(f"<ac:parameter ac:name=\"serverId\">{html.escape(server_id)}</ac:parameter>")
    parts.append(f"<ac:parameter ac:name=\"key\">{html.escape(key)}</ac:parameter>")
    return (
        "<ac:structured-macro ac:name=\"jira\" ac:schema-version=\"1\">"
        + "".join(parts) + "</ac:structured-macro>"
    )


def _header_cell(name: str) -> re.Pattern:
    """Document header cell matched by row title: (open, content, close)."""
    return re.compile(
        r"(<th\b[^>]*>\s*" + re.escape(name) + r"\s*</th>\s*<td\b[^>]*>)(.*?)(</td>)",
        re.DOTALL,
    )


def fill_space_template(storage: str, *, task: str = "", author: str = "", today: str = "") -> dict:
    """Populate a space template with known metadata and report what was filled in.

    `task` fills the "Задача" cell (Jira issue macro or link), `author` is a `user_link`
    mention, and `today` is the first work-log row date (YYYY-MM-DD). Strips the `tip`
    callout and records any missing fields in `notes` so the author can fill them manually.
    """
    text = storage or ""
    changes: list[str] = []
    notes: list[str] = []
    task_words = "задача jira-макросом" if "ac:name=\"jira\"" in (task or "") else "задача ссылкой"
    for name, value, words in (
        ("Автор проекта", author, "автор проекта"),
        ("Задача", task, task_words),
    ):
        if not value:
            continue
        found = _header_cell(name).search(text)
        if not found:
            notes.append(f"в шаблоне нет ячейки \"{name}\": в шапку не вписаны {words}")
            continue
        body = value if name == "Автор проекта" else (
            f"<div class=\"content-wrapper\"><p>{value}</p></div>"
        )
        text = text[: found.start(2)] + body + text[found.end(2):]
        changes.append(f"в шапке: {words}")
    text, tips = TIP_MACRO.subn("", text)
    if tips:
        changes.append("врезка-совет шаблона (tip) снята")
    if today or author:
        heading = JOURNAL_HEADING.search(text)
        row = JOURNAL_FIRST_ROW.search(text, heading.end()) if heading else None
        if not row:
            notes.append("в шаблоне нет первой строки журнала \"Работа над проектом\"")
        else:
            cells = list(TABLE_CELL.finditer(row.group(0)))
            block = row.group(0)
            filled = []
            # Right-to-left: replacing a right-hand cell preserves offsets of cells to its left.
            for index, value, words in (
                (2, author and f"<div class=\"content-wrapper\"><p>{author}</p></div>", "участник"),
                (1, today and f"<div class=\"content-wrapper\"><p><time datetime=\"{today}\" /></p></div>",
                 f"дата {today}"),
            ):
                if not value or len(cells) <= index:
                    continue
                if EMPTY_CELL.sub("", cells[index].group(2)):
                    notes.append(f"первая строка журнала уже заполнена ({words.split()[0]} не тронут)")
                    continue
                block = block[: cells[index].start(2)] + value + block[cells[index].end(2):]
                filled.append(words)
            if filled:
                text = text[: row.start()] + block + text[row.end():]
                changes.append("первая строка журнала: " + ", ".join(reversed(filled)))
    return {"storage": text, "changes": changes, "notes": notes}


def placeholders(storage: str) -> list:
    """Sections still containing template placeholders: [{"section", "count"}] in document order.

    Highlights sections not yet filled by the author before publishing.
    """
    text = storage or ""
    marks = list(SECTION.finditer(text))
    found = []
    for index, mark in enumerate(marks):
        stop = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        count = len(PLACEHOLDER.findall(text, mark.end(), stop))
        if count:
            title = html.unescape(TAG.sub("", mark.group(1))).replace("\xa0", " ").strip()
            found.append({"section": re.sub(r"\s+", " ", title), "count": count})
    return found


#: Confluence storage XML namespaces: XML parsing fails on prefixes without these declarations.
STORAGE_NAMESPACES = (
    "xmlns:ac=\"http://atlassian.com/content\" "
    "xmlns:ri=\"http://atlassian.com/resource/identifier\" "
    "xmlns:at=\"http://atlassian.com/template\""
)


def markup_problem(storage: str) -> str:
    """Reason storage markup fails XML parsing ("" if valid).

    HTML 4 named entities accepted by Confluence are converted to numeric character
    references before parsing, while unknown entities are caught by typography checks.
    Returns the line and column of the error in the source file.
    """
    import xml.etree.ElementTree as ElementTree

    def numeric(match: re.Match) -> str:
        name = match.group(1)
        if name in ("amp", "lt", "gt", "quot", "apos"):
            return match.group(0)
        code = html.entities.name2codepoint.get(name)
        return f"&#{code};" if code else match.group(0)

    opening = f"<root {STORAGE_NAMESPACES}>"
    text = NAMED_ENTITY.sub(numeric, storage or "")
    try:
        ElementTree.fromstring(opening + text + "</root>")
    except ElementTree.ParseError as error:
        line, column = getattr(error, "position", (0, 0))
        # Wrapper prefix sits at the start of line 1, shifting column offsets on that line by
        # its length.
        column = max(0, column - len(opening)) if line == 1 else column
        reason = str(error).split(": line ", 1)[0]
        return f"строка {line}, позиция {column + 1}: {reason}"
    return ""


def numeric_entity(name: str) -> str:
    """Numeric character reference for a named entity ("" if absent from the HTML5 table)."""
    text = html.entities.html5.get(name + ";") or ""
    return "".join(f"&#{ord(char)};" for char in text)


def unknown_entities(storage: str) -> list[dict]:
    """Named entities unsupported by the server: entity and its numeric replacement.

    Skips CDATA sections, where `&numero;` is literal text rather than an entity.
    """
    found = {}
    for match in NAMED_ENTITY.finditer(CDATA.sub("", storage or "")):
        name = match.group(1)
        if name in KNOWN_ENTITIES or name in found:
            continue
        found[name] = {"entity": f"&{name};", "numeric": numeric_entity(name)}
    return list(found.values())


def title_issue_key(title: str, anywhere: bool = False) -> str:
    """Issue key extracted from the page title ("" if absent).

    By default, matches only at the start of the title to verify page ownership; `anywhere`
    is used for error hints without treating the page as owned by the issue.
    """
    pattern = ISSUE_KEY_ANYWHERE if anywhere else ISSUE_KEY_AT_START
    match = pattern.search(title or "")
    return match.group(1) if match else ""


def typography(storage: str) -> dict:
    """Validate typography and entities, returning errors and warnings separately.

    Unknown named entities are errors rather than warnings because the markup stays valid
    XML locally, yet the server rejects it on upload without suggesting a replacement.
    """
    text = storage or ""
    problems = [note for token, note in FORBIDDEN if token in text]
    warnings = [note for token, note in SUSPICIOUS if token in text]
    forbidden = {token for token, _ in FORBIDDEN}
    entities = unknown_entities(text)
    for item in entities:
        if item["entity"] in forbidden:
            # Handled by its own error message; a second check would be redundant.
            continue
        hint = (
            f"замените числовой ссылкой {item['numeric']}"
            if item["numeric"]
            else "замените символом или числовой ссылкой на его код"
        )
        problems.append(
            f"сущность {item['entity']} серверу Confluence неизвестна (он ответит HTTP 400 "
            f"\"Undeclared general entity\") – {hint}"
        )
    return {
        "ok": not problems,
        "problems": problems,
        "warnings": warnings,
        "unknown-entities": [item["entity"] for item in entities],
    }


def normalization_warning(page_id) -> str:
    """Warn when Confluence rewrites markup on save.

    Confluence strips some wrappers (e.g., `span` with `letter-spacing`) when saving, so
    targeted replacements based on the uploaded file (`text.count(old) == 1`) fail unless
    built from a fresh pull.
    """
    return (
        "страница нормализована сервером: разметка в Confluence отличается от "
        "отправленной (текст совпал) – шаблоны точечных замен стройте по свежей "
        f"выгрузке (confluence-get {page_id} --out <файл>), а не по отправленному файлу"
    )


def normalize_storage(storage: str) -> str:
    """Normalize storage markup for structural comparison.

    Strips server-generated attributes (`ac:macro-id`, etc.), inter-tag indentation (which
    Confluence removes on save), and `&nbsp;` spacing; word-level spacing is checked
    separately via `plain_text`.
    """
    text = SERVER_ATTRS.sub("", storage or "")
    text = text.replace("\xa0", " ").replace("&nbsp;", " ")
    text = re.sub(r"\s+", " ", text)
    return re.sub(r">\s+<", "><", text).strip()


def ordered_parameters(storage: str) -> str:
    """Sort consecutive macro parameters by `ac:name` within each macro.

    Confluence reorders macro parameters on save (e.g., `language` before `collapse` in
    `code` macros), which otherwise causes false text-diff mismatches ("true py" vs "py
    true"). Parameter values remain visible to catch missing or changed values, and CDATA
    sections are left untouched.
    """
    kept: list[str] = []

    def hide(match):
        kept.append(match.group(0))
        return f"\x00{len(kept) - 1}\x00"

    def by_name(parameter: str) -> str:
        found = PARAMETER_NAME.search(parameter.split(">", 1)[0])
        return (found.group(1) if found.group(1) is not None else found.group(2)) if found else ""

    def reorder(match):
        return "".join(sorted(PARAMETER.findall(match.group(0)), key=by_name))

    text = CDATA.sub(hide, storage or "")
    text = PARAMETER_RUN.sub(reorder, text)
    return KEEP.sub(lambda match: kept[int(match.group(1))], text)


def plain_text(storage: str) -> str:
    """Page text without markup - what a human sees and compares visually.

    `CDATA` blocks (code snippets) are extracted and restored verbatim without stripping
    tags, since "<" and ">" are valid there. Inline element tags (`INLINE_TAG`) are removed
    without a trace, while block and macro tags become a single space. `CDATA` itself adds
    no space: surrounding macro tags provide spacing for code snippets, while link labels
    flow inline as rendered on the page.
    """
    kept: list[str] = []

    def hide(match):
        kept.append(match.group(1))
        return f"\x00{len(kept) - 1}\x00"

    text = CDATA.sub(hide, storage or "")
    text = INLINE_TAG.sub("", text)
    text = TAG.sub(" ", text)
    text = html.unescape(text)
    text = KEEP.sub(lambda match: kept[int(match.group(1))], text)
    text = text.replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _chars(count: int) -> str:
    """Pluralize the word for character count in human-readable notes (1, 2, 91 forms)."""
    tail, last = count % 100, count % 10
    if 11 <= tail <= 14:
        return f"{count} символов"
    return f"{count} " + {1: "символ", 2: "символа", 3: "символа", 4: "символа"}.get(
        last, "символов"
    )


def difference(sent: str, stored: str, span: int = 60) -> dict:
    """First difference between two strings: offset and a snippet from each side."""
    limit = min(len(sent), len(stored))
    at = next((i for i in range(limit) if sent[i] != stored[i]), limit)
    start = max(0, at - span // 3)
    return {
        "at": at,
        "sent": sent[start : at + span],
        "stored": stored[start : at + span],
    }


def compare(sent: str, stored: str) -> dict:
    """Compare submitted markup against the re-read page storage.

    Comparison checks rendered page text rather than storage length, because Confluence
    injects `ac:macro-id` attributes and strips indentation on save. Outcomes:

    - text differs: real content mismatch, reported as an error;
    - text matches, markup rewritten by server: note only, content was saved;
    - exact match: success (length delta is normal and noted).

    Macro parameter order is syntactic, so text comparison uses name-sorted parameters
    (`ordered_parameters`) while reporting reordering in the note and
    `parameters-reordered`.
    """
    result = {
        "same": True,
        # Markup was rewritten by the server while text matched; flags replacement-template
        # warnings (see `normalization_warning`).
        "normalized": False,
        "sent-length": len(sent or ""),
        "stored-length": len(stored or ""),
        "notes": [],
    }
    delta = result["stored-length"] - result["sent-length"]
    result["length-delta"] = delta

    # Macro parameters appear in the same order on both sides; Confluence parameter reordering
    # is not treated as a text mismatch (see `ordered_parameters`).
    sent_ordered, stored_ordered = ordered_parameters(sent), ordered_parameters(stored)
    sent_text, stored_text = plain_text(sent_ordered), plain_text(stored_ordered)
    if sent_text != stored_text:
        spot = difference(sent_text, stored_text)
        result["same"] = False
        result["text-difference"] = spot
        result["reason"] = (
            f"текст расходится с позиции {spot['at']}: отправлено "
            f"\"{spot['sent'][:120]}\", сохранено \"{spot['stored'][:120]}\""
        )
        return result

    if delta > 0:
        result["notes"].append(
            f"storage длиннее отправленного на {_chars(delta)} – Confluence "
            "проставляет макросам свои ac:macro-id; текст страницы совпал"
        )
    elif delta < 0:
        result["notes"].append(
            f"storage короче отправленного на {_chars(-delta)} – Confluence "
            "переписала разметку; текст страницы совпал"
        )

    sent_markup, stored_markup = normalize_storage(sent), normalize_storage(stored)
    if sent_markup != stored_markup:
        spot = difference(sent_markup, stored_markup)
        result["markup-changed"] = spot
        result["normalized"] = True
        # Markup differs only in parameter order, as explained in the note. Keep `normalized`
        # set because a parameter-spanning replacement against the submitted file will not match
        # the saved page.
        if normalize_storage(sent_ordered) == normalize_storage(stored_ordered):
            result["parameters-reordered"] = True
            result["notes"].append(
                "Confluence переставила параметры макросов в свой порядок (текст страницы "
                f"совпал), с позиции {spot['at']}: отправлено \"{spot['sent'][:120]}\", "
                f"сохранено \"{spot['stored'][:120]}\""
            )
        else:
            result["notes"].append(
                "Confluence изменила разметку (текст страницы совпал), с позиции "
                f"{spot['at']}: отправлено \"{spot['sent'][:120]}\", сохранено "
                f"\"{spot['stored'][:120]}\""
            )
    return result


# -- checklist tasks -------------------------------------------------------------
#
# A Confluence checklist consists of `ac:task` items inside `ac:task-list`, each with
# `ac:task-id`, `ac:task-status` (`complete` or `incomplete`), and `ac:task-body`. In tables, a
# checkbox often sits in an otherwise empty Stage/Prod column while the description is in a
# sibling cell of the same row. Parsing indexes tasks by section, table row, and column; writing
# updates only the text inside `ac:task-status`, leaving all other markup byte-identical.

#: Tags that structure a checklist: tasks, section headings, and tables. Requiring whitespace,
#: "/", or ">" after the name prevents `th` from matching `thead` and `ac:task` from matching
#: `ac:task-list`.
TASK_TOKEN = re.compile(
    r"<(?P<close>/?)(?P<name>ac:task-list|ac:task-id|ac:task-status|ac:task-body|ac:task"
    r"|h[1-6]|table|tr|td|th)(?P<attrs>(?:\s[^>]*?)?)(?P<empty>/?)>",
    re.IGNORECASE,
)
TASK_LIST_TOKEN = re.compile(r"<(/?)ac:task-list(?:\s[^>]*?)?(/?)>", re.IGNORECASE)
COLSPAN = re.compile(r"""\bcolspan\s*=\s*["']?(\d+)""", re.IGNORECASE)
COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
#: Valid task status values in storage format.
TASK_DONE = "complete"
TASK_OPEN = "incomplete"
#: Max characters of task text in the listing; table rows and section titles use shorter limits.
TASK_TEXT_LIMIT = 300
TASK_CONTEXT_LIMIT = 160
#: Fallback section name for tasks appearing before the first page heading (typically a header
#: metadata table). Pages with no headings at all receive no section labels.
TASK_TOP_SECTION = "начало страницы"


def _masked(storage: str) -> str:
    """Return storage markup with CDATA blocks and comments replaced by equal-length spaces.

    Code snippets can contain example markup such as `<ac:task>` that must not be parsed as
    real tasks. Preserving exact length ensures offsets in the masked string match the
    original.
    """

    def blank(match):
        return " " * len(match.group(0))

    return COMMENT.sub(blank, CDATA.sub(blank, storage or ""))


def _without_task_lists(markup: str) -> str:
    """Strip nested `ac:task-list` blocks so an item's text excludes its subtasks."""
    pieces, depth, cut = [], 0, 0
    for match in TASK_LIST_TOKEN.finditer(_masked(markup)):
        if match.group(2):
            continue
        if match.group(1):
            if depth:
                depth -= 1
                if not depth:
                    cut = match.end()
            continue
        if not depth:
            pieces.append(markup[cut:match.start()])
        depth += 1
    if not depth:
        pieces.append(markup[cut:])
    return " ".join(pieces)


def _clipped(text: str, limit: int) -> str:
    """Truncate string to at most `limit` characters, replacing any overflow with `...`."""
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def task_marks(storage: str) -> list[dict]:
    """Parse page tasks in document order along with their markup spans.

    Internal representation used by `task_card` and `with_task_statuses`: `status-span` is
    the text span inside `ac:task-status` (`None` if missing) and `body-span` is the span of
    `ac:task-body`. Table tasks include table index, 1-based data row index (excluding
    all-`th` header rows), `colspan`-aware column index, header column name, and `row-name`
    from any leading `th` cell; tasks before the first heading on headed pages get
    `TASK_TOP_SECTION`.
    """
    text = storage or ""
    marks: list[dict] = []
    open_tasks: list[dict] = []
    tables: list[dict] = []
    heading = None
    section = None
    headed = False
    count = 0
    for match in TASK_TOKEN.finditer(_masked(text)):
        name = match.group("name").lower()
        closing = bool(match.group("close"))
        empty = bool(match.group("empty")) and not closing
        if name[0] == "h" and name[1:].isdigit():
            if closing and heading is not None:
                section = plain_text(text[heading:match.start()]) or section
                heading = None
            elif not closing and not empty:
                heading = match.end()
                headed = True
        elif name == "table":
            if closing and tables:
                tables.pop()
            elif not closing and not empty:
                count += 1
                tables.append({"number": count, "rows": 0, "header": None, "row": None})
        elif name == "tr" and tables:
            table = tables[-1]
            if not closing and not empty:
                table["row"] = {
                    "start": match.start(), "end": None, "number": None,
                    "column": 1, "cell": None, "names": [], "label": None,
                }
            elif closing and table["row"] is not None:
                row = table["row"]
                row["end"] = match.end()
                # A row containing only `th` cells is a header row used to name task columns.
                if row["number"] is None and table["header"] is None and row["names"]:
                    table["header"] = row["names"]
                table["row"] = None
        elif name in ("td", "th") and tables and tables[-1]["row"] is not None:
            table, row = tables[-1], tables[-1]["row"]
            if closing:
                cell = row["cell"]
                if cell is not None and name == "th":
                    title = plain_text(text[cell["start"]:match.start()])
                    row["names"].extend([title] * cell["width"])
                    if cell["column"] == 1:
                        row["label"] = title
                row["cell"] = None
                continue
            span = COLSPAN.search(match.group("attrs") or "")
            width = max(1, int(span.group(1))) if span else 1
            if name == "td" and row["number"] is None:
                table["rows"] += 1
                row["number"] = table["rows"]
            if name == "th" and empty:
                row["names"].extend([""] * width)
            row["cell"] = None if empty else {
                "column": row["column"], "width": width, "start": match.end(),
            }
            row["column"] += width
        elif name == "ac:task":
            if closing and open_tasks:
                open_tasks.pop()
            elif not closing and not empty:
                mark = {"id": None, "status": None, "status-span": None, "body-span": None,
                        "section": section, "table": None, "_top": not headed}
                table = tables[-1] if tables else None
                row = table["row"] if table else None
                if row is not None:
                    mark["table"] = table["number"]
                    mark["row"] = row["number"]
                    mark["column"] = row["cell"]["column"] if row["cell"] else None
                    mark["_table"], mark["_row"] = table, row
                marks.append(mark)
                open_tasks.append(mark)
        elif open_tasks and name in ("ac:task-id", "ac:task-status", "ac:task-body"):
            mark = open_tasks[-1]
            if empty:
                if name == "ac:task-body":
                    mark["body-span"] = (match.end(), match.end())
                continue
            if not closing:
                mark["_open"] = (name, match.end())
                continue
            opened = mark.pop("_open", None)
            if not opened or opened[0] != name:
                continue
            start, end = opened[1], match.start()
            if name == "ac:task-id":
                mark["id"] = text[start:end].strip() or None
            elif name == "ac:task-status":
                mark["status-span"] = (start, end)
                mark["status"] = text[start:end].strip().lower() or None
            else:
                mark["body-span"] = (start, end)
    for mark in marks:
        mark.pop("_open", None)
        if mark.pop("_top") and headed:
            mark["section"] = TASK_TOP_SECTION
        table, row = mark.pop("_table", None), mark.pop("_row", None)
        if table is None:
            continue
        if row["label"] and (mark.get("column") or 0) > 1:
            mark["row-name"] = row["label"]
        header = table["header"] or []
        column = mark.get("column")
        mark["column-name"] = (
            header[column - 1] if column and column <= len(header) and header[column - 1] else None
        )
        end = row["end"] if row["end"] is not None else (mark["body-span"] or (0, len(text)))[1]
        mark["row-span"] = (row["start"], end)
    return marks


def task_card(mark: dict, storage: str) -> dict:
    """Build a report card for a task: index, status, text, section, and table position.

    Because table checkboxes often have empty task text with the description in a sibling
    cell, the card also carries `row-text` to identify the item.
    """
    text = storage or ""
    body = mark.get("body-span")
    own = plain_text(_without_task_lists(text[body[0]:body[1]])) if body else ""
    card = {
        "id": mark.get("id"),
        "status": mark.get("status") or TASK_OPEN,
        "text": _clipped(own, TASK_TEXT_LIMIT),
    }
    if mark.get("section"):
        card["section"] = _clipped(mark["section"], TASK_CONTEXT_LIMIT)
    if mark.get("table") is not None:
        card["table"] = mark["table"]
        card["row"] = mark.get("row")
        card["column"] = mark.get("column")
        if mark.get("column-name"):
            card["column-name"] = mark["column-name"]
        if mark.get("row-name"):
            card["row-name"] = _clipped(mark["row-name"], TASK_CONTEXT_LIMIT)
        span = mark.get("row-span")
        if span:
            card["row-text"] = _clipped(
                plain_text(_without_task_lists(text[span[0]:span[1]])), TASK_CONTEXT_LIMIT
            )
    return card


def tasks(storage: str) -> list[dict]:
    """Return page tasks as `task_card` dicts in markup order."""
    return [task_card(mark, storage) for mark in task_marks(storage)]


def with_task_statuses(storage: str, changes: dict) -> str:
    """Return storage markup with updated statuses for tasks in `changes` (`{index: status}`).

    Only the text inside `ac:task-status` is replaced so the rest of the markup stays
    byte-identical. Index is the 0-based position in `task_marks`; raises `ValueError` if a
    targeted task lacks an `ac:task-status` element.
    """
    text = storage or ""
    marks = task_marks(text)
    spans = []
    for index, status in changes.items():
        span = marks[index].get("status-span")
        if span is None:
            raise ValueError(f"у флажка {marks[index].get('id') or index + 1} нет элемента статуса")
        spans.append((span, status))
    for (start, end), status in sorted(spans, reverse=True):
        text = text[:start] + status + text[end:]
    return text


# -- page comments ---------------------------------------------------------------
#
# Confluence Server inline comments live under `/rest/inlinecomments/1.0`, exposing
# `originalSelection`, `markerRef`, `resolveProperties`, and `replies`, and its `PUT
# .../resolve/{true|false}/dangling/{true|false}` endpoint updates resolution cleanly without
# corrupting `extensions.resolution` (unlike `PUT /rest/api/content/{id}`). Footer comments are
# fetched with pagination via `/rest/api/content/{pageId}/child/comment`.


def _comment_list(data) -> list[dict]:
    """Extract a comment list from an API response (bare array or `results`/`comments`/`replies`
    wrapper).
    """
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("results", "comments", "replies"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def inline_comments(client, page_id):
    """Fetch page inline comments via `/rest/inlinecomments/1.0`, returning `(items, response)`."""
    reply = rest_sibling(client, INLINE_COMMENTS_REST).get(
        "comments", params={"containerId": str(page_id)}
    )
    items = _comment_list(reply.data) if reply.ok else []
    return items, reply


def inline_comment_replies(client, comment_id):
    """Fetch the reply thread for an inline comment, returning `(items, response)`."""
    reply = rest_sibling(client, INLINE_COMMENTS_REST).get(f"comments/{comment_id}/replies")
    items = _comment_list(reply.data) if reply.ok else []
    return items, reply


def resolve_inline_comment(client, comment_id, *, resolved: bool = True, dangling: bool = False):
    """Resolve or reopen an inline comment, returning `(data|None, response)`.

    Uses `PUT
    /rest/inlinecomments/1.0/comments/{id}/resolve/{true|false}/dangling/{true|false}` with
    `Content-Type: application/json`, `X-Atlassian-Token: no-check`, and an empty body
    (`Content-Length: 0`); without explicit `Content-Type`, `urllib` sends
    `application/x-www-form-urlencoded` for `data=b""` and Confluence Server returns HTTP
    415.
    """
    state = "true" if resolved else "false"
    dangling_flag = "true" if dangling else "false"
    reply = rest_sibling(client, INLINE_COMMENTS_REST).put(
        f"comments/{comment_id}/resolve/{state}/dangling/{dangling_flag}",
        data=b"",
        headers={
            "Content-Type": "application/json",
            "X-Atlassian-Token": "no-check",
        },
    )
    return (reply.data if reply.ok else None), reply


def footer_comments(client, page_id, *, limit: int = 100, start: int = 0):
    """Fetch a single page of footer comments for a page, returning `(items, response)`."""
    reply = client.get(
        f"content/{page_id}/child/comment",
        params={
            "location": "footer",
            "expand": FOOTER_COMMENT_EXPAND,
            "limit": int(limit),
            "start": int(start),
        },
    )
    items = _comment_list(reply.data) if reply.ok else []
    return items, reply


def _child_comments_all(client, content_id, *, limit: int = 100):
    """Fetch all direct replies to a comment across pages, returning `(items, last_response)`."""
    collected: list[dict] = []
    start = 0
    last_reply = None
    while True:
        reply = client.get(
            f"content/{content_id}/child/comment",
            params={
                "expand": FOOTER_COMMENT_EXPAND,
                "limit": int(limit),
                "start": int(start),
            },
        )
        last_reply = reply
        if not reply.ok:
            return collected, reply
        batch = _comment_list(reply.data)
        if not batch:
            break
        collected.extend(batch)
        if not has_more(reply):
            break
        start += len(batch)
    return collected, last_reply


def all_footer_comments(client, page_id, *, limit: int = 100):
    """Fetch all footer comments for a page across pages, returning `(items, last_response)`."""
    collected: list[dict] = []
    start = 0
    last_reply = None
    while True:
        batch, reply = footer_comments(client, page_id, limit=limit, start=start)
        last_reply = reply
        if not reply.ok:
            return collected, reply
        if not batch:
            break
        for item in batch:
            child_block = ((item.get("children") or {}).get("comment")) or {}
            if (child_block.get("_links") or {}).get("next") and item.get("id"):
                replies_all, rep_reply = _child_comments_all(client, item["id"], limit=limit)
                if not rep_reply.ok:
                    return collected, rep_reply
                item = dict(item)
                item["children"] = {
                    **(item.get("children") or {}),
                    "comment": {"results": replies_all},
                }
            collected.append(item)
        if not has_more(reply):
            break
        start += len(batch)
    return collected, last_reply


def comment_text(raw) -> str:
    """Convert a comment's HTML/storage body into readable plain text."""
    return plain_text(str(raw or ""))


def _user_name(value) -> str:
    """Extract a display name from a Confluence user string or user dict."""
    if isinstance(value, dict):
        for key in ("displayName", "username", "userKey", "accountId", "email"):
            text = str(value.get(key) or "").strip()
            if text:
                return text
        return ""
    return str(value or "").strip()


def _comment_author(data: dict) -> str:
    """Extract the author of an inline or footer comment."""
    if not isinstance(data, dict):
        return ""
    for key in ("authorDisplayName", "authorUserName"):
        value = str(data.get(key) or "").strip()
        if value:
            return value
    created_by = ((data.get("history") or {}).get("createdBy")) or {}
    author = _user_name(created_by)
    if author:
        return author
    return _user_name(((data.get("version") or {}).get("by")) or {})


def _comment_created(data: dict) -> str:
    """Return the comment creation timestamp if provided by the server."""
    if not isinstance(data, dict):
        return ""
    for key in ("createTime", "createdTime", "lastModificationDate"):
        value = data.get(key)
        if value not in (None, ""):
            return str(value)
    created = (data.get("history") or {}).get("createdDate")
    if created:
        return str(created)
    when = (data.get("version") or {}).get("when")
    return str(when) if when else ""


def inline_reply_card(data: dict) -> dict:
    """Normalize a reply to an inline comment into a summary dict."""
    card = {
        "id": str(data.get("id") or ""),
        "author": _comment_author(data),
        "body": comment_text(data.get("body") or ""),
    }
    created = _comment_created(data)
    if created:
        card["created"] = created
    return card


def inline_comment_card(data: dict, replies=()) -> dict:
    """Normalize an inline comment into a summary dict."""
    resolve_props = data.get("resolveProperties") or {}
    resolved = bool(resolve_props.get("resolved"))
    card = {
        "id": str(data.get("id") or ""),
        "location": "inline",
        "status": "resolved" if resolved else "open",
        "author": _comment_author(data),
        "selection": str(data.get("originalSelection") or ""),
        "marker_ref": str(data.get("markerRef") or ""),
        "body": comment_text(data.get("body") or ""),
        "resolved_by": _user_name(resolve_props.get("resolvedUser")),
        "dangling": bool(resolve_props.get("resolvedByDangling")),
        "replies": [inline_reply_card(item) for item in (replies or ()) if isinstance(item, dict)],
    }
    resolved_time = resolve_props.get("resolvedTime")
    if resolved and resolved_time not in (None, ""):
        card["resolved_at"] = str(resolved_time)
    created = _comment_created(data)
    if created:
        card["created"] = created
    return card


def _flatten_footer_replies(items) -> list[dict]:
    """Flatten a footer comment's reply tree into an ordered list of summary dicts."""
    flat: list[dict] = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        card = {
            "id": str(item.get("id") or ""),
            "author": _comment_author(item),
            "body": comment_text(storage_of(item) or item.get("body") or ""),
        }
        created = _comment_created(item)
        if created:
            card["created"] = created
        flat.append(card)
        nested = (((item.get("children") or {}).get("comment") or {}).get("results")) or []
        if nested:
            flat.extend(_flatten_footer_replies(nested))
    return flat


def footer_comment_card(data: dict) -> dict:
    """Normalize a footer comment into a summary dict."""
    nested = (((data.get("children") or {}).get("comment") or {}).get("results")) or []
    card = {
        "id": str(data.get("id") or ""),
        "location": "footer",
        "status": "open",
        "author": _comment_author(data),
        "selection": "",
        "marker_ref": "",
        "body": comment_text(storage_of(data)),
        "resolved_by": "",
        "dangling": False,
        "replies": _flatten_footer_replies(nested),
    }
    created = _comment_created(data)
    if created:
        card["created"] = created
    return card


def comment_counts(comments: list[dict], *, shown: int | None = None) -> dict:
    """Compute summary counts for comments: total, `open`, `resolved`, `inline`, `footer`, and
    `replies`.
    """
    counts = {
        "total": len(comments),
        "open": sum(1 for item in comments if item.get("status") == "open"),
        "resolved": sum(1 for item in comments if item.get("status") == "resolved"),
        "inline": sum(1 for item in comments if item.get("location") == "inline"),
        "footer": sum(1 for item in comments if item.get("location") == "footer"),
        "replies": sum(len(item.get("replies") or ()) for item in comments),
    }
    if shown is not None:
        counts["shown"] = shown
    return counts


def explain(reply, what: str = "страница") -> str:
    """Format a human-readable reason for a Confluence API failure."""
    status = reply.status
    if status == 404:
        return f"{what} не найдена (HTTP 404): проверьте идентификатор"
    if status == 401:
        return (
            "Confluence не приняла реквизиты (HTTP 401): логин – не почта, "
            "пароль – из переменной окружения"
        )
    if status == 403:
        return f"нет прав на {what} (HTTP 403)"
    if status == 400:
        return (
            "Confluence отвергла запрос (HTTP 400). Частая причина – страница с таким "
            f"названием в пространстве уже есть. Ответ: {reply.text[:300]}"
        )
    if status == 409:
        return "версия страницы устарела (HTTP 409): перечитайте страницу и повторите"
    return f"Confluence ответила HTTP {status}: {reply.text[:300]}"


__all__ = [
    "COMMENT_LOCATIONS",
    "COMMENT_STATUSES",
    "FOOTER_COMMENT_EXPAND",
    "INLINE_COMMENTS_REST",
    "all_footer_comments",
    "api",
    "build_cql",
    "by_title",
    "comment_counts",
    "comment_text",
    "compare",
    "create",
    "difference",
    "download_attachment",
    "escape_cql_string",
    "explain",
    "fill_space_template",
    "footer_comment_card",
    "footer_comments",
    "headings",
    "historical_page",
    "inline_comment_card",
    "inline_comment_replies",
    "inline_comments",
    "inline_reply_card",
    "jira_macro",
    "markup_problem",
    "normalization_warning",
    "normalize_storage",
    "numeric_entity",
    "ordered_parameters",
    "page",
    "page_card",
    "placeholders",
    "plain_text",
    "resolve_inline_comment",
    "rest_sibling",
    "root_client",
    "search",
    "search_result_card",
    "space_templates",
    "storage_of",
    "task_card",
    "task_marks",
    "tasks",
    "template",
    "template_card",
    "template_explain",
    "title_issue_key",
    "typography",
    "unknown_entities",
    "update",
    "user",
    "user_by_key",
    "user_link",
    "version_card",
    "versions",
    "view_of",
    "with_task_statuses",
]

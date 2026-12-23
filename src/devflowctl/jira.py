"""Jira (on-prem Server/DC): issue operations, status transitions, creation screens, and fields,
with pure response parsers and profile-driven URLs, transition IDs, and target statuses.

Invariants: 404 is returned as a response to distinguish a missing issue from auth failures
(401/403); transitions are verified by re-reading the issue because Jira returns an empty 204,
and open/closed state is checked by status name since transitions can remain available on closed
issues. Issue types and fields come from /issue/createmeta per project; type names can collide,
so resolution checks for ambiguity across unfiltered metadata, and field value shapes are
derived from field schemas rather than field names. Because createmeta required flags miss
workflow validators, server 400 responses guide remediation while required-fields in the profile
enables dry-run checks, and assignee is updated via PUT /issue/<key>/assignee to work even when
omitted from edit screens.
"""

from __future__ import annotations

import difflib
import re
from urllib.parse import quote, urlsplit

from .errors import ConfigError
from .httpjson import DEFAULT_TIMEOUT, JsonApi, basic_headers, bearer_headers
from .httpjson import environ as env_source
from .httpjson import resolve_login, resolve_secret

# Default fallback fields when not specified by the profile: summary for MR titles and status
# for closed-state checks.
FIELDS = "summary,status,issuetype,assignee"

# Fields requested by issue-get: all issue fields (including customfield_* and attachments)
# except heavy comment and worklog lists.
ISSUE_GET_FIELDS = "*all,-comment,-worklog"

# Default compact field set for JQL issue search (issue-search).
SEARCH_FIELDS = "summary,status,issuetype,assignee,priority,updated"

# Field schema types where Jira expects an object reference ({"id": ...} when allowedValues
# supplies an ID, otherwise {"name": ...}), keyed by schema type rather than field name.
BY_NAME_KINDS = (
    "version",
    "component",
    "user",
    "group",
    "priority",
    "resolution",
    "issuetype",
    "securitylevel",
)


def api(
    profile,
    base: str = "",
    *,
    user: str = "",
    password_env: str = "",
    verify_tls=None,
    timeout=None,
    transport=None,
    environ=None,
) -> JsonApi:
    """Jira client using Basic auth with a password from an environment variable (Bearer tokens are
    not accepted by this server).
    """
    env = env_source(environ)
    root = (base or "").strip()
    if not root:
        for name in profile.jira.base_env:
            if env.get(name):
                root = env[name].strip()
                break
    if not root:
        root = profile.need("jira", "base")
    token_names = getattr(profile.jira, "token_env", ()) or ()
    has_pat = not password_env and any(env.get(name) for name in token_names)
    if has_pat:
        secret_env, pat = resolve_secret(token_names, "", environ)
        login = (user or "").strip() or next((env[n].strip() for n in profile.jira.user_env if env.get(n)), "")
        headers = bearer_headers(pat)
    else:
        login = resolve_login(user, profile.jira.user_env, environ)
        secret_env, password = resolve_secret(profile.jira.password_env, password_env, environ)
        headers = basic_headers(login, password)
    client = JsonApi(
        base=root.rstrip("/") + "/rest/api/2",
        headers=headers,
        timeout=profile.net.timeout if timeout is None else timeout,
        verify_tls=profile.net.verify_tls if verify_tls is None else verify_tls,
        no_proxy=profile.net.no_proxy,
        transport=transport,
        name="Jira",
    )
    client.secret_env = secret_env
    client.login = login
    client.issue_fields = profile.jira.issue_fields or FIELDS
    return client


def issue(client, key: str, fields: str = "", *, expand: str = ""):
    """Return (issue, response) or (None, response) so callers can distinguish 404 from 401."""
    wanted = fields or getattr(client, "issue_fields", "") or FIELDS
    params = {"fields": wanted}
    if expand:
        params["expand"] = expand
    reply = client.get(f"issue/{key}", params=params)
    return (reply.data if reply.ok else None), reply


def search(client, jql: str, *, limit: int = 20, start: int = 0, fields: str = ""):
    """Search issues by JQL (GET /rest/api/2/search), returning (data|None, response)."""
    wanted = (fields or "").strip() or SEARCH_FIELDS
    params = {
        "jql": jql,
        "maxResults": int(limit),
        "startAt": int(start),
        "fields": wanted,
    }
    reply = client.get("search", params=params)
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def remote_links(client, key: str):
    """Fetch remote issue links (Confluence pages, GitLab MRs) as (links, response) via a separate
    endpoint since they are omitted from issue fields.
    """
    reply = client.get(f"issue/{key}/remotelink")
    return (reply.data if reply.ok and isinstance(reply.data, list) else []), reply


def server_root(client) -> str:
    """Base server URL without /rest/api/2, used to construct human-facing issue URLs."""
    base = str(getattr(client, "base", "") or "")
    return base.split("/rest/api/", 1)[0] if "/rest/api/" in base else base.rstrip("/")


def transitions(client, key: str, *, fields: bool = False):
    """Return available issue transitions; set fields=True (expand=transitions.fields) to include
    screen fields, required flags, and allowed values (e.g., resolution can only be set on a
    transition screen, not via issue edit).
    """
    params = {"expand": "transitions.fields"} if fields else None
    reply = client.get(f"issue/{key}/transitions", params=params)
    data = reply.data if reply.ok else None
    return (data or {}).get("transitions", []), reply


def do_transition(client, key: str, transition_id, fields=None):
    """Execute an issue transition (Jira returns an empty body on success, so verify by
    re-reading).

    Optional fields supplies transition screen values (e.g., {"resolution": {"id": "1"}});
    when omitted, only the transition ID is sent.
    """
    payload = {"transition": {"id": str(transition_id)}}
    if fields:
        payload["fields"] = fields
    return client.post(f"issue/{key}/transitions", payload=payload)


def transitions_named(items, spec) -> list:
    """Find transitions by ID or case-insensitive name.

    IDs are preferred because workflow transition names can repeat across statuses, whereas
    an ID is unique in the current status.
    """
    wanted = str(spec or "").strip()
    if not wanted:
        return []
    by_id = [item for item in items or [] if str(item.get("id")) == wanted]
    if by_id:
        return by_id
    folded = wanted.casefold()
    return [
        item for item in items or [] if str(item.get("name") or "").strip().casefold() == folded
    ]


def transition_words(items) -> str:
    """Format transitions as an error summary string, e.g., "171 Close -> Closed, 181 Reject ->
    Closed".
    """
    return ", ".join(
        f"{item.get('id')} {item.get('name')} → {(item.get('to') or {}).get('name')}"
        for item in items or []
    )


def allowed_match(meta, spec) -> list:
    """Return allowed field values matching spec by ID or otherwise by name.

    Returns a list because display names are not guaranteed unique (e.g., "Done" may map to
    multiple IDs), so picking one silently risks writing the wrong value.
    """
    wanted = str(spec or "").strip()
    values = [item for item in (meta or {}).get("allowedValues") or [] if isinstance(item, dict)]
    by_id = [item for item in values if str(item.get("id")) == wanted]
    if by_id:
        return by_id
    folded = wanted.casefold()
    return [
        item for item in values
        if str(item.get("value") or item.get("name") or "").strip().casefold() == folded
    ]


def allowed_label(item) -> str:
    """Format an allowed value with its ID and name, e.g., "1 Done"."""
    item = item or {}
    name = item.get("value") or item.get("name") or ""
    number = item.get("id")
    return f"{number} {name}".strip() if number is not None else str(name)


def is_empty(value) -> bool:
    """Return True if an issue field is empty (None, empty string, empty list, or empty dict)."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict)):
        return not value
    return False


_LIST_SPLIT = re.compile(r"[,;]")
_WORD_SPLIT = re.compile("[\\s/,.;:()\\[\\]{}\u00ab\u00bb\"'\u2013\u2014-]+")
ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")


def normalize_issue_key(value, *, label: str = "ключ задачи") -> str:
    """Normalize a Jira issue key (strip and uppercase) and validate PROJECT-123 format."""
    raw = value.get("key") if isinstance(value, dict) else value
    text = ("" if raw is None else str(raw)).strip().upper()
    if not text or not ISSUE_KEY_RE.match(text):
        shown = "" if value is None else str(value).strip()
        raise ConfigError(
            f"некорректный {label} \"{shown}\": ожидается ключ задачи Jira вида PROJ-123"
        )
    return text


def parent_key(data) -> str:
    """Parent issue key from a Jira issue payload, or "" if not a subtask."""
    parent = ((data or {}).get("fields") or {}).get("parent")
    if not isinstance(parent, dict):
        return ""
    return str(parent.get("key") or "").strip().upper()


def _split_list_tokens(text: str) -> list[str]:
    """Split a value on commas or semicolons into non-empty parts."""
    return [part.strip() for part in _LIST_SPLIT.split(str(text or "")) if part.strip()]


def expand_array_values(meta: dict, values, *, match_fn) -> list[str]:
    """Safely expand delimited values ("A,B" or "A; B") for array fields with allowedValues.

    Splits only when: (1) schema.type == "array" and allowedValues is present; (2) the full
    input string does not already match an allowed value (preserving names with commas); and
    (3) splitting on "," or ";" yields 2+ parts that each unambiguously match an allowed
    value via match_fn.
    """
    items = [str(one).strip() for one in (values if isinstance(values, (list, tuple)) else [values])]
    meta = meta or {}
    kind = (meta.get("schema") or {}).get("type")
    if kind != "array" or not (meta.get("allowedValues") or []):
        return items
    expanded: list[str] = []
    for one in items:
        if not one or match_fn(one):
            expanded.append(one)
            continue
        if _LIST_SPLIT.search(one):
            parts = _split_list_tokens(one)
            if len(parts) >= 2 and all(match_fn(part) for part in parts):
                expanded.extend(parts)
                continue
        expanded.append(one)
    return expanded


def close_allowed_values(
    candidates: list[tuple[str, str]], queries: list[str], *, limit: int = 8
) -> list[str]:
    """Rank nearest allowed values using case-exact match, substrings, word overlap, and difflib.

    candidates is a sequence of (search_text, display_text) pairs in server order; ties
    prefer later entries because newer Jira versions appear at the end of allowedValues.
    """
    clean_queries = [str(q or "").strip().casefold() for q in (queries or ()) if str(q or "").strip()]
    if not candidates or not clean_queries:
        return []
    indexed = [
        (idx, str(match or "").strip().casefold(), display)
        for idx, (match, display) in enumerate(candidates)
        if str(match or "").strip() and str(display or "").strip()
    ]
    if not indexed:
        return []

    scored: dict[str, tuple[int, float, int]] = {}

    def record(display: str, tier: int, score: float, idx: int) -> None:
        rank = (tier, -score, -idx)
        prev = scored.get(display)
        if prev is None or rank < prev:
            scored[display] = rank

    by_folded: dict[str, list[tuple[int, str]]] = {}
    for idx, folded, display in indexed:
        by_folded.setdefault(folded, []).append((idx, display))
    unique_folded = list(dict.fromkeys(folded for _, folded, _ in reversed(indexed)))

    for q in clean_queries:
        q_words = [w for w in _WORD_SPLIT.split(q) if len(w) >= 3]
        for idx, folded, display in indexed:
            if folded == q:
                record(display, 0, 1.0, idx)
                continue
            if q in folded or (len(folded) >= 3 and folded in q):
                ratio = min(len(q), len(folded)) / max(len(q), len(folded))
                record(display, 1, ratio, idx)
                continue
            if q_words:
                hits = sum(1 for w in q_words if w in folded)
                if hits:
                    record(display, 2, hits / len(q_words), idx)
        for hit in difflib.get_close_matches(q, unique_folded, n=limit * 2, cutoff=0.48):
            ratio = difflib.SequenceMatcher(None, q, hit).ratio()
            for idx, display in by_folded[hit]:
                record(display, 3, ratio, idx)

    ordered = sorted(scored.items(), key=lambda pair: pair[1])
    return [display for display, _ in ordered[:limit]]


def invalid_allowed_error(
    meta: dict,
    unknown: list[str],
    *,
    field_name: str = "",
    with_ids: bool = False,
    match_fn=None,
    limit: int = 8,
) -> str:
    """Format a clear error message for an invalid field value with allowed options and close
    suggestions.
    """
    meta = meta or {}
    name = field_name or meta.get("name") or "поле"
    kind = (meta.get("schema") or {}).get("type")
    raw_allowed = [item for item in meta.get("allowedValues") or [] if isinstance(item, dict)]
    if with_ids:
        candidates = [
            (str(item.get("value") or item.get("name") or item.get("id") or ""), allowed_label(item))
            for item in raw_allowed
        ]
    else:
        plain = allowed_values(meta)
        candidates = [(text, text) for text in plain]

    allowed_set = {text for text, _ in candidates}
    check = match_fn or (lambda s: s in allowed_set)

    bad = [str(one).strip() for one in unknown]
    parts = [f"поле \"{name}\" не принимает значение " + ", ".join(f"\"{one}\"" for one in bad)]

    search_queries: list[str] = []
    list_hint = ""
    unmatched_tokens: list[str] = []
    if kind == "array":
        for one in bad:
            tokens = _split_list_tokens(one) if _LIST_SPLIT.search(one) else []
            if len(tokens) >= 2:
                matched = [tok for tok in tokens if check(tok)]
                missing = [tok for tok in tokens if not check(tok)]
                unmatched_tokens.extend(missing)
                search_queries.extend(missing or tokens)
                if not list_hint:
                    if matched:
                        example = f"{name}={matched[0]}&{name}=<значение>"
                    else:
                        example = f"{name}=значение1&{name}=значение2"
                    list_hint = (
                        "для нескольких значений списочного поля повторяйте имя через \"&\", "
                        f"например: \"{example}\""
                    )
            else:
                search_queries.append(one)
    else:
        search_queries.extend(bad)

    if unmatched_tokens:
        unique_missing = list(dict.fromkeys(unmatched_tokens))
        parts[0] += " (не найдено: " + ", ".join(f"\"{tok}\"" for tok in unique_missing) + ")"
    if list_hint:
        parts.append(list_hint)

    if candidates:
        total = len(candidates)
        if total <= limit:
            parts.append("допустимые: " + ", ".join(display for _, display in candidates))
        else:
            close = close_allowed_values(candidates, search_queries, limit=limit)
            if close:
                parts.append(f"похожие допустимые (из {total}): " + ", ".join(close))
            else:
                tail = [display for _, display in candidates[-limit:]]
                parts.append(
                    f"допустимые (последние {len(tail)} из {total}): " + ", ".join(tail)
                )
    return "; ".join(parts)


def field_choice(meta: dict, values) -> tuple:
    """Resolve a screen field value for submission as (payload_value, display_name, error).

    Fields with allowedValues resolve by ID (explicit IDs pass through; names resolve only
    if unique), while other fields derive their payload shape via field_value. On failure,
    error lists allowed values or colliding IDs.
    """
    meta = meta or {}
    name = meta.get("name") or "поле"
    given = [str(one).strip() for one in (values if isinstance(values, (list, tuple)) else [values])]
    allowed = [item for item in meta.get("allowedValues") or [] if isinstance(item, dict)]
    if not allowed:
        try:
            sent = field_value(meta, given if len(given) > 1 else given[0])
        except ConfigError as error:
            return None, "", str(error)
        return sent, ", ".join(given), ""
    given = expand_array_values(meta, given, match_fn=lambda one: len(allowed_match(meta, one)) == 1)
    chosen = []
    for one in given:
        found = allowed_match(meta, one)
        if not found:
            return None, "", invalid_allowed_error(
                meta, [one], field_name=name, with_ids=True,
                match_fn=lambda item: bool(allowed_match(meta, item)),
            )
        if len(found) > 1:
            return None, "", (
                f"значение \"{one}\" поля \"{name}\" носят несколько вариантов: "
                + ", ".join(allowed_label(item) for item in found)
                + " – назовите номер"
            )
        chosen.append(found[0])
    kind = (meta.get("schema") or {}).get("type")
    shown = ", ".join(allowed_label(item) for item in chosen)
    if kind == "array":
        return [{"id": str(item.get("id"))} for item in chosen], shown, ""
    if len(chosen) != 1:
        return None, "", (
            f"поле \"{name}\" принимает одно значение, а задано {len(chosen)}: {shown}"
        )
    return {"id": str(chosen[0].get("id"))}, shown, ""


def resolution_card(data) -> dict | None:
    """Issue resolution as (id, name), or None if unset."""
    found = ((data or {}).get("fields") or {}).get("resolution")
    if not isinstance(found, dict) or not found:
        return None
    return {"id": str(found.get("id")) if found.get("id") is not None else None, "name": found.get("name")}


# -- issue creation and field updates -------------------------------------------


def createmeta(client, project_key: str, *, type_names=(), type_ids=(), expand: bool = True):
    """Project creation metadata (createmeta): issue types and their screen fields.

    Types and fields are resolved against createmeta rather than the global field catalog,
    because createmeta reflects only fields actually present on the create screen and their
    allowed values. Pass type_names / type_ids to narrow the response (issuetypeNames /
    issuetypeIds) and avoid huge payloads, or expand=False to fetch only the type list.
    Since filtering by name returns only one match when multiple types share a name, resolve
    names via the type list first and query the screen metadata by ID.
    """
    params = {"projectKeys": project_key}
    if type_names:
        params["issuetypeNames"] = ",".join(str(name) for name in type_names)
    if type_ids:
        params["issuetypeIds"] = ",".join(str(item) for item in type_ids)
    if expand:
        params["expand"] = "projects.issuetypes.fields"
    reply = client.get("issue/createmeta", params=params)
    data = reply.data if reply.ok else None
    projects = (data or {}).get("projects") or []
    return (projects[0] if projects else None), reply


def editmeta(client, key: str):
    """Issue edit metadata (editmeta): fields writable on an existing issue.

    Queried separately from createmeta because Jira configures create and edit screens
    independently.
    """
    reply = client.get(f"issue/{key}/editmeta")
    data = reply.data if reply.ok else None
    return ((data or {}).get("fields") or {}), reply


def create_issue(client, fields: dict):
    """Create an issue. The response returns the key; re-read the issue to verify its fields."""
    reply = client.post("issue", payload={"fields": fields})
    return (reply.data if reply.ok else None), reply


def update_issue(client, key: str, fields: dict):
    """Update issue fields. Returns an empty 204 on success, so re-read the issue to verify."""
    return client.put(f"issue/{key}", payload={"fields": fields})


def assign(client, key: str, login: str | None):
    """Assign an issue via the dedicated endpoint (None unassigns); returns empty 204 on success.

    Uses the dedicated assignee endpoint instead of a generic field PUT, which fails with
    400 "not on the appropriate screen" when the assignee field is absent from project
    screens.
    """
    return client.put(f"issue/{key}/assignee", payload={"name": login})


def comments(client, key: str):
    """Issue comments as (list, response), oldest first.

    Jira Server typically returns all comments in a single response; when `total` exceeds
    the returned page size (e.g. Jira Cloud or paginated endpoints), follow `startAt` until
    all pages are collected.
    """
    reply = client.get(f"issue/{key}/comment")
    data = reply.data if reply.ok and isinstance(reply.data, dict) else {}
    collected = list(data.get("comments") or [])
    total = data.get("total")
    while reply.ok and isinstance(total, int) and len(collected) < total:
        page_reply = client.get(f"issue/{key}/comment", params={"startAt": len(collected)})
        if not page_reply.ok or not isinstance(page_reply.data, dict):
            return collected, page_reply
        batch = list(page_reply.data.get("comments") or [])
        if not batch:
            break
        collected.extend(batch)
        reply = page_reply
        page_total = page_reply.data.get("total")
        if isinstance(page_total, int):
            total = page_total
    return collected, reply


def add_comment(client, key: str, body: str):
    """Add a comment. The response returns the comment ID; re-read to verify the text."""
    reply = client.post(f"issue/{key}/comment", payload={"body": body})
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def comment(client, key: str, comment_id, *, expand: str = ""):
    """Issue comment by ID, or None. Second tuple element is the raw response."""
    params = {"expand": expand} if expand else None
    reply = client.get(f"issue/{key}/comment/{comment_id}", params=params)
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def render_markup(client, markup: str, *, issue_key: str = "", renderer: str = "atlassian-wiki-renderer"):
    """Render markup on the Jira server (`POST /rest/api/1.0/render`) without saving.

    Uses `/rest/api/1.0/render` with `Accept: */*` (returns HTML), as `/rest/api/2/render`
    returns 404 on Jira Server 8.13.
    """
    payload = {
        "rendererType": renderer,
        "unrenderedMarkup": markup or "",
    }
    if issue_key:
        payload["issueKey"] = issue_key
    root = server_root(client)
    render_client = JsonApi(
        base=f"{root}/rest/api/1.0",
        headers=dict(getattr(client, "headers", {}) or {}),
        timeout=getattr(client, "timeout", DEFAULT_TIMEOUT),
        total_timeout=getattr(client, "total_timeout", None),
        verify_tls=getattr(client, "verify_tls", True),
        no_proxy=getattr(client, "no_proxy", False),
        fallback_host=getattr(client, "fallback_host", ""),
        transport=getattr(client, "transport", None),
        retries=getattr(client, "retries", 2),
        retry_pause=getattr(client, "retry_pause", 2.0),
        sleep=getattr(client, "sleep", None),
        clock=getattr(client, "clock", None),
        name="JiraRender",
    )
    reply = render_client.post("render", headers={"Accept": "*/*"}, payload=payload)
    return (reply.text if reply.ok else None), reply


def update_comment(client, key: str, comment_id: str, body: str, *, visibility=None, use_fallback=False):
    payload = {"body": body}
    if visibility is not None:
        payload["visibility"] = visibility
    return client.put(
        f"issue/{key}/comment/{comment_id}", payload=payload, retry=False,
        use_fallback=use_fallback,
    )


def comment_text(value) -> str:
    """Comment body normalized for comparison.

    Normalizes \\r\\n storage line endings from Jira to \\n.
    """
    return str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def comment_card(item, root: str, key: str) -> dict:
    """Comment summary card: ID, author, timestamp, and human-facing URL."""
    item = item or {}
    number = str(item.get("id") or "")
    author = item.get("author") or {}
    return {
        "id": number or None,
        "author": author.get("name") or author.get("key") or None,
        "created": item.get("created"),
        "url": (
            f"{root}/browse/{key}?focusedCommentId={number}&page=com.atlassian.jira.plugin."
            f"system.issuetabpanels%3Acomment-tabpanel#comment-{number}"
            if number
            else None
        ),
    }


def comment_details(item, root: str, key: str) -> dict:
    """Comment card with display name, updated timestamp, normalized body, and visibility."""
    item = item or {}
    author = item.get("author") or {}
    body = str(item.get("body") or "").replace("\r\n", "\n").replace("\r", "\n")
    entry = {
        **comment_card(item, root, key),
        "author-name": author.get("displayName") or None,
        "updated": item.get("updated"),
        "body": body,
    }
    if item.get("visibility"):
        entry["visibility"] = item["visibility"]
    return entry


def assignee_login(data) -> str:
    """Assignee login ("" if unassigned or absent in the response).

    Takes the first non-empty value among name, key (Server), and accountId (Cloud).
    """
    who = ((data or {}).get("fields") or {}).get("assignee") or {}
    for key in ("name", "key", "accountId", "emailAddress"):
        value = str(who.get(key) or "").strip()
        if value:
            return value
    return ""


def _bare_login(value: str) -> str:
    text = str(value or "").strip().lower()
    if "\\" in text:
        text = text.rsplit("\\", 1)[-1]
    if "@" in text:
        text = text.split("@", 1)[0]
    return text


def same_login(stored: str, wanted: str) -> bool:
    """Return whether two logins match ignoring case and domain (`DOMAIN\\user`, `user@host`)."""
    stored, wanted = _bare_login(stored), _bare_login(wanted)
    return bool(stored) and bool(wanted) and stored == wanted


def fields_catalog(client):
    """Server field catalog (id, name, schema); fetched once per client.

    Allows configuration profiles to reference custom fields by human-readable name rather
    than opaque IDs like "customfield_10010".
    """
    cached = getattr(client, "_fields_catalog", None)
    if cached is not None:
        return cached
    reply = client.get("field")
    catalog = reply.data if reply.ok else []
    catalog = catalog if isinstance(catalog, list) else []
    client._fields_catalog = catalog
    return catalog


def field_pairs(text: str):
    """Parse a "name=value&name=value" string into a list of (name, value) pairs.

    Repeated --fields flags are joined with "&" (commands.joined) and parsed here so
    repeated keys accumulate values rather than overwriting. Multiple occurrences of the
    same name supply multiple values for list fields (e.g. components, versions).
    """
    pairs = []
    for piece in (text or "").split("&"):
        piece = piece.strip()
        if not piece:
            continue
        if "=" not in piece:
            raise ConfigError(
                f"поле \"{piece}\" задано без значения; ожидается \"имя=значение\", "
                "несколько полей – через \"&\""
            )
        name, value = piece.split("=", 1)
        name = name.strip()
        if not name:
            raise ConfigError(
                "пустое имя поля: ожидается \"имя=значение&имя=значение\"; в bash берите "
                "строку в одинарные кавычки"
            )
        pairs.append((name, value.strip()))
    return pairs


def screen_lookup(meta_fields, spec: str, *, unique=False) -> str:
    """Resolve a screen field ID by its ID or name ("" if absent from the screen).

    Uses createmeta instead of the global field catalog so it confirms the field is actually
    available on the create screen.
    """
    wanted = (spec or "").strip()
    if not wanted:
        return ""
    fields = meta_fields or {}
    if wanted in fields:
        return wanted
    matches = [
        key for key, item in fields.items()
        if ((item or {}).get("name") or "").strip().casefold() == wanted.casefold()
    ]
    if unique and len(matches) > 1:
        identities = ", ".join(matches)
        raise ConfigError(f"для поля \"{wanted}\" укажите один из идентификаторов ({identities})")
    return matches[0] if matches else ""


def screen_names(meta_fields) -> list:
    """Format screen fields as "name (id)" strings for error messages."""
    return sorted(
        f"\"{(item or {}).get('name') or key}\" ({key})"
        for key, item in (meta_fields or {}).items()
    )


def resolve_field(client, spec: str) -> dict:
    """Resolve a field by ID or name to {"id", "name"}.

    Raises an error listing all matches on ambiguous names instead of picking one silently.
    """
    wanted = (spec or "").strip()
    if not wanted:
        raise ConfigError("не задано поле: укажите его идентификатор или имя")
    catalog = fields_catalog(client)
    for item in catalog:
        if str(item.get("id")) == wanted:
            return {"id": item.get("id"), "name": item.get("name")}
    same = [item for item in catalog if (item.get("name") or "").strip().casefold() == wanted.casefold()]
    if len(same) == 1:
        return {"id": same[0].get("id"), "name": same[0].get("name")}
    if len(same) > 1:
        raise ConfigError(
            f"на сервере несколько полей с именем \"{wanted}\": "
            + ", ".join(str(item.get("id")) for item in same)
            + " – укажите в профиле идентификатор поля, а не имя"
        )
    if not catalog:
        raise ConfigError(
            f"справочник полей Jira не прочитан, поле \"{wanted}\" не разрешить: "
            "проверьте реквизиты и права"
        )
    raise ConfigError(
        f"на сервере нет поля \"{wanted}\" (ни по идентификатору, ни по имени) – "
        "проверьте ключ в профиле контура"
    )


# -- response parsing ----------------------------------------------------------


def project_card(project) -> dict:
    """Compact project summary card from a createmeta response."""
    if not project:
        return {}
    return {"key": project.get("key"), "id": project.get("id"), "name": project.get("name")}


def issue_types(project) -> list:
    """Project issue types in the order returned by the server."""
    return list((project or {}).get("issuetypes") or [])


def type_card(item) -> dict:
    """Issue type summary card: ID, name, and subtask flag."""
    if not item:
        return {}
    return {"id": item.get("id"), "name": item.get("name"), "subtask": bool(item.get("subtask"))}


def types_named(types, name: str) -> list:
    """Issue types matching the given name. Returns a list because type names are not unique (a
    project can have multiple types with the same name and different IDs).
    """
    wanted = (name or "").strip().casefold()
    return [item for item in types or [] if (item.get("name") or "").strip().casefold() == wanted]


def type_by_id(types, type_id) -> dict:
    """Issue type by ID, or an empty dict."""
    wanted = str(type_id or "").strip()
    for item in types or []:
        if str(item.get("id")) == wanted:
            return item
    return {}


def screen_field(meta_fields, field_id: str) -> dict:
    """Field descriptor from screen metadata (createmeta/editmeta), or an empty dict."""
    return dict((meta_fields or {}).get(field_id) or {})


def _by_name_value(meta: dict, raw_value) -> dict:
    """Format a BY_NAME_KINDS value as {"id": ...} when allowedValues supplies an ID, else {"name": ...}.

    Jira Server/DC localizes allowedValues names (such as priority names) in createmeta and
    editmeta while the REST setter rejects localized names with HTTP 400 and always accepts IDs.
    """
    text = str(raw_value).strip()
    matched = allowed_item(meta, text)
    if matched is not None:
        item_id = matched.get("id")
        if item_id is not None and str(item_id).strip():
            return {"id": str(item_id).strip()}
    return {"name": text}


def _parent_value(meta: dict, value) -> dict:
    """Format an issuelink parent field value for Jira REST API v2 ({"key": "<KEY>"})."""
    name = (meta or {}).get("name") or "parent"
    if isinstance(value, dict):
        if value.get("key") is not None and str(value.get("key")).strip():
            key = normalize_issue_key(
                value["key"], label=f"ключ родительской задачи для поля \"{name}\""
            )
            return {"key": key}
        if value.get("id") is not None and str(value.get("id")).strip().isdigit():
            return {"id": str(value["id"]).strip()}
        raise ConfigError(
            f"поле \"{name}\" ожидает ключ родительской задачи вида PROJ-123 или {{\"key\": \"PROJ-123\"}}"
        )
    key = normalize_issue_key(value, label=f"ключ родительской задачи для поля \"{name}\"")
    return {"key": key}


def field_value(meta: dict, value):
    """Format a value according to the field's schema.

    Driven by the server-reported schema rather than hardcoding by field name, since the
    same logical field may be a multi-checkbox list in one instance and plain text in
    another.
    """
    schema = (meta or {}).get("schema") or {}
    kind = schema.get("type")
    if isinstance(value, (list, tuple)) and kind != "array":
        # Only list/array fields accept multiple values; silently taking the first would lose
        # data.
        if len(value) != 1:
            raise ConfigError(
                f"поле \"{meta.get('name')}\" принимает одно значение, а задано "
                f"{len(value)}: {', '.join(str(item) for item in value)}"
            )
        value = value[0]
    if kind == "issuelink":
        system = str(schema.get("system") or "").strip().lower()
        if system and system != "parent":
            raise ConfigError(
                f"поле \"{meta.get('name')}\" имеет тип \"{kind}\" – инструмент такие не заполняет; "
                "заполните его в интерфейсе Jira"
            )
        return _parent_value(meta, value)
    text = str(value).strip() if not isinstance(value, (list, tuple)) else value
    if kind == "number":
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ConfigError(
                f"поле \"{meta.get('name')}\" числовое, а значение \"{value}\" числом не читается"
            ) from None
    if kind == "option":
        return {"value": text}
    if kind == "array":
        items = schema.get("items")
        values = list(value) if isinstance(value, (list, tuple)) else [text]
        if items == "option":
            return [{"value": str(item).strip()} for item in values]
        if items == "string":
            return [str(item).strip() for item in values]
        if items in BY_NAME_KINDS:
            return [_by_name_value(meta, item) for item in values]
        raise ConfigError(
            f"поле \"{meta.get('name')}\" – список значений вида \"{items}\", "
            "инструмент такие не заполняет"
        )
    if kind in ("string", "date", "datetime"):
        return text
    if kind in BY_NAME_KINDS:
        return _by_name_value(meta, text)
    raise ConfigError(
        f"поле \"{meta.get('name')}\" имеет тип \"{kind}\" – инструмент такие не заполняет; "
        "заполните его в интерфейсе Jira"
    )


def allowed_canonical(item) -> str:
    """Canonical display string for an allowedValues entry, matching allowed_values()."""
    if not isinstance(item, dict):
        return "" if item is None else str(item).strip()
    text = item.get("value") or item.get("name") or item.get("id")
    return "" if text is None else str(text).strip()


def allowed_item(meta: dict, spec) -> dict | None:
    """Match an allowedValues dict by exact value/name, unique case-insensitive value/name, or ID."""
    wanted = str(spec if spec is not None else "").strip()
    if not wanted:
        return None
    entries = [item for item in (meta or {}).get("allowedValues") or [] if isinstance(item, dict)]
    if not entries:
        return None
    exact = [
        item for item in entries
        if str(item.get("value") or item.get("name") or "").strip() == wanted
    ]
    if len(exact) == 1:
        return exact[0]
    if not exact:
        folded = wanted.casefold()
        ci = [
            item for item in entries
            if str(item.get("value") or item.get("name") or "").strip().casefold() == folded
        ]
        if len(ci) == 1:
            return ci[0]
    by_id = [
        item for item in entries
        if item.get("id") is not None and str(item.get("id")).strip() == wanted
    ]
    if len(by_id) == 1:
        return by_id[0]
    return None


def allowed_values(meta: dict) -> list:
    """Allowed values for a field as a list of strings ([] if unrestricted)."""
    found = []
    for item in (meta or {}).get("allowedValues") or []:
        text = item.get("value") or item.get("name") or item.get("id")
        if text is not None:
            found.append(str(text))
    return found


def field_display(data, field_id: str):
    """Current issue field value normalized to a string or list of strings.

    Unifies Jira's heterogeneous representations (dict for option, list of dicts for
    checkboxes, str for text) to simplify post-write verification.
    """
    raw = ((data or {}).get("fields") or {}).get(field_id)
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw.get("value") or raw.get("name") or raw.get("key") or raw.get("id")
    if isinstance(raw, list):
        return [
            (item.get("value") or item.get("name") or item.get("key") or item.get("id"))
            if isinstance(item, dict)
            else item
            for item in raw
        ]
    return raw


def value_text(item) -> str:
    """Multi-value field item as a string: value for options, name for versions, otherwise id."""
    if isinstance(item, dict):
        found = item.get("value") or item.get("name") or item.get("id")
        return "" if found is None else str(found).strip()
    return "" if item is None else str(item).strip()


def option_closed(item):
    """Whether a multi-value field item is closed: True, False, or None if indeterminate.

    Versions are closed when released or archived; checkbox options when disabled is true.
    Returns None when none of those flags are present.
    """
    if not isinstance(item, dict):
        return None
    flags = [item[key] for key in ("released", "archived", "disabled") if key in item]
    if not flags:
        return None
    return any(bool(flag) for flag in flags)


def last_open(raw) -> dict:
    """Pick the latest open item from a multi-value field.

    Long-lived issues accumulate chronological entries with the oldest first, so this
    selects the last item not marked closed (falling back to the last overall if all are
    closed or lack flags). Returns {"value", "how", "candidates"}, where candidates lists
    all items with their closed status (or None) and how explains the choice.
    """
    candidates = [{"value": value_text(item), "closed": option_closed(item)} for item in raw or []]
    if not candidates:
        return {"value": "", "how": "", "candidates": []}
    total = len(candidates)
    open_ones = [item for item in candidates if item["closed"] is False]
    flagged = any(item["closed"] is not None for item in candidates)
    if total == 1:
        chosen, how = candidates[0], ""
    elif open_ones:
        chosen, how = open_ones[-1], f"последний незакрытый из {total}"
    elif flagged:
        chosen, how = candidates[-1], f"последний из {total} (все закрыты)"
    else:
        chosen, how = candidates[-1], f"последний из {total} (признака закрытости у значений нет)"
    return {"value": chosen["value"], "how": how, "candidates": candidates}


def write_error(reply) -> str:
    """Extract Jira's own rejection reason from a 400 response body (field name and message)."""
    data = reply.data if isinstance(reply.data, dict) else {}
    parts = [str(item) for item in (data.get("errorMessages") or [])]
    for name, note in (data.get("errors") or {}).items():
        parts.append(f"{name}: {note}")
    if parts:
        return "; ".join(parts)
    return (reply.text or "")[:300]


def issue_card(data) -> dict:
    """Compact issue summary card for reporting."""
    if not data:
        return {}
    fields = data.get("fields") or {}
    status = fields.get("status") or {}
    issuetype = fields.get("issuetype") or {}
    card = {
        "id": data.get("id"),
        "key": data.get("key"),
        "summary": fields.get("summary"),
        "status": status.get("name"),
        "status-id": status.get("id"),
        "type": issuetype.get("name"),
    }
    parent = fields.get("parent")
    if isinstance(parent, dict) and parent.get("key"):
        card["parent"] = _other_issue(parent)
    return card


def search_issue_card(data, root: str = "") -> dict:
    """Compact issue summary for issue-search output."""
    if not data:
        return {}
    fields = data.get("fields") or {}
    key = data.get("key")
    card = {
        "id": data.get("id"),
        "key": key,
        "summary": fields.get("summary"),
        "status": (fields.get("status") or {}).get("name"),
        "type": (fields.get("issuetype") or {}).get("name"),
        "assignee": assignee_login(data) or None,
        "priority": (fields.get("priority") or {}).get("name"),
        "updated": fields.get("updated"),
    }
    if root and key:
        card["url"] = f"{root}/browse/{key}"
    return card


def person_card(who) -> dict | None:
    """Issue user account: login and display name as shown by Jira (None if empty).

    Resolves login from name, key (Server), or accountId (Cloud); omits email.
    """
    if not who:
        return None
    login = next((str(who[key]) for key in ("name", "key", "accountId") if who.get(key)), "")
    return {"login": login or None, "name": who.get("displayName") or login or None}


def _other_issue(item, root: str = "") -> dict:
    """Compact linked issue summary: key, summary, status, and URL."""
    item = item or {}
    fields = item.get("fields") or {}
    card = {
        "key": item.get("key"),
        "summary": fields.get("summary"),
        "status": (fields.get("status") or {}).get("name"),
    }
    if root and card["key"]:
        card["url"] = f"{root}/browse/{card['key']}"
    return card


def link_card(link, root: str = "") -> dict:
    """Issue link formatted with Jira's directional label (e.g. "relates to PROJ-123").

    Uses the label matching our side of the link (outward vs. inward).
    """
    kind = (link or {}).get("type") or {}
    outward = (link or {}).get("outwardIssue")
    other = outward or (link or {}).get("inwardIssue") or {}
    return {
        "type": kind.get("name"),
        "relation": kind.get("outward") if outward else kind.get("inward"),
        "direction": "outward" if outward else "inward",
        **_other_issue(other, root),
    }


def attachment_card(item) -> dict:
    """Compact issue attachment summary: ID, filename, size, timestamp, and MIME type."""
    item = item or {}
    return {
        "id": str(item.get("id") or ""),
        "filename": item.get("filename") or "",
        "size": item.get("size"),
        "created": item.get("created"),
        "mime-type": item.get("mimeType"),
    }


def issue_attachments(data) -> list[dict]:
    """Raw attachment list from issue fields (used for listing and downloading)."""
    fields = (data or {}).get("fields") or {}
    raw = fields.get("attachment")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def download_attachment(client, item):
    """Download raw issue attachment content using Jira client authentication.

    Validates that the `content` URL matches the Jira root scheme and host so Basic Auth
    credentials are never sent to a third-party server.
    """
    item = item or {}
    root = server_root(client)
    root_parts = urlsplit(root)
    content = str(item.get("content") or "").strip()
    if content and "://" in content:
        target_parts = urlsplit(content)
        if (
            target_parts.scheme.lower() != root_parts.scheme.lower()
            or target_parts.netloc.lower() != root_parts.netloc.lower()
        ):
            raise ConfigError(
                f"адрес вложения ведёт на сторонний хост ({target_parts.netloc}), "
                "скачивание с реквизитами Jira запрещено"
            )
        origin = f"{target_parts.scheme}://{target_parts.netloc}"
        rel_path = target_parts.path.lstrip("/")
        if target_parts.query:
            rel_path += f"?{target_parts.query}"
    elif content:
        origin = f"{root_parts.scheme}://{root_parts.netloc}" if content.startswith("/") else root
        rel_path = content.lstrip("/")
    else:
        att_id = str(item.get("id") or "").strip()
        if not att_id:
            raise ConfigError("у вложения задачи нет ни адреса content, ни идентификатора id")
        fname = quote(str(item.get("filename") or ""), safe="")
        origin = root
        rel_path = f"secure/attachment/{att_id}/{fname}" if fname else f"secure/attachment/{att_id}"

    dl_client = JsonApi(
        base=origin,
        headers=dict(getattr(client, "headers", {}) or {}),
        timeout=getattr(client, "timeout", DEFAULT_TIMEOUT),
        total_timeout=getattr(client, "total_timeout", None),
        verify_tls=getattr(client, "verify_tls", True),
        no_proxy=getattr(client, "no_proxy", False),
        fallback_host=getattr(client, "fallback_host", ""),
        transport=getattr(client, "transport", None),
        retries=getattr(client, "retries", 2),
        retry_pause=getattr(client, "retry_pause", 2.0),
        sleep=getattr(client, "sleep", None),
        clock=getattr(client, "clock", None),
        name="JiraAttachment",
    )
    reply = dl_client.get(rel_path, headers={"Accept": "*/*"})
    return (reply.body if reply.ok else None), reply


def remote_link_card(item) -> dict:
    """Remote issue link card: title, URL, relationship (e.g. "mentioned in"), and application."""
    item = item or {}
    target = item.get("object") or {}
    return {
        "title": target.get("title"),
        "url": target.get("url"),
        "relationship": item.get("relationship"),
        "application": (item.get("application") or {}).get("name"),
    }


def remote_link_kind(card) -> str:
    """Classify a remote issue link as "mr" (GitLab), "confluence", or "other".

    Matches URL paths from remote_link_card ("/merge_requests/" for MRs,
    "/pages/viewpage.action" for Confluence). The application field also helps identify
    Confluence links, whereas GitLab links omit it and must be distinguished from commits by
    URL alone.
    """
    card = card or {}
    url = str(card.get("url") or "")
    if "/merge_requests/" in url:
        return "mr"
    application = str(card.get("application") or "").casefold()
    if "/pages/viewpage.action" in url or "confluence" in application:
        return "confluence"
    return "other"


def editmeta_fields(meta_fields) -> list:
    """Compact list of edit-screen fields (omitting full allowedValues lists)."""
    rows = []
    for field_id in sorted(meta_fields or {}):
        meta = (meta_fields or {}).get(field_id) or {}
        operations = [str(op) for op in (meta.get("operations") or []) if op]
        schema = meta.get("schema") or {}
        allowed = meta.get("allowedValues") or []
        card = {
            "id": field_id,
            "name": meta.get("name") or field_id,
            "required": bool(meta.get("required")),
            "settable": "set" in operations,
            "operations": operations,
            "type": schema.get("type"),
            "allowed-count": len(allowed),
        }
        if schema.get("items"):
            card["items"] = schema.get("items")
        rows.append(card)
    return rows


def custom_field_value(raw):
    """Format a Jira custom field value into a compact human-readable form."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw
    if isinstance(raw, str):
        text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
        return text or None
    if isinstance(raw, dict):
        value = raw.get("value")
        if value is not None and str(value).strip():
            text = str(value).strip()
            child = custom_field_value(raw.get("child")) if isinstance(raw.get("child"), dict) else None
            return f"{text} / {child}" if child else text
        display = str(raw.get("displayName") or "").strip()
        if display:
            login = next(
                (str(raw[key]).strip() for key in ("name", "key", "accountId") if raw.get(key)),
                "",
            )
            if login and login.casefold() != display.casefold():
                return f"{display} ({login})"
            return display
        for key in ("name", "key", "id"):
            found = raw.get(key)
            if found is not None and str(found).strip():
                return str(found).strip()
        compact = {}
        for key, item in raw.items():
            if key in ("self", "avatarUrls", "iconUrl", "expand"):
                continue
            formatted = custom_field_value(item)
            if not is_empty(formatted):
                compact[key] = formatted
        return compact or None
    if isinstance(raw, (list, tuple)):
        items = []
        for item in raw:
            formatted = custom_field_value(item)
            if not is_empty(formatted):
                items.append(formatted)
        return items or None
    text = str(raw).strip()
    return text or None


def custom_fields(data) -> dict:
    """Non-empty custom fields (customfield_*) mapped to human-readable names.

    Reads names from the expand=names block of GET /issue/...; falls back to the field ID.
    """
    data = data or {}
    fields = data.get("fields") or {}
    names = data.get("names") if isinstance(data.get("names"), dict) else {}
    found = {}
    for field_id in sorted(key for key in fields if str(key).startswith("customfield_")):
        raw = fields[field_id]
        if is_empty(raw):
            continue
        formatted = custom_field_value(raw)
        if is_empty(formatted):
            continue
        label = str(names.get(field_id) or "").strip() or field_id
        found[field_id] = {"name": label, "value": formatted}
    return found


def issue_details(data, root: str = "") -> dict:
    """Readable issue view: summary, status, people, links, and subtasks.

    Omits description so callers control truncation; root is the server base URL used to
    build human-facing links for the issue and its related items.
    """
    data = data or {}
    fields = data.get("fields") or {}
    status = fields.get("status") or {}

    def names(items) -> list:
        return [
            str(item.get("name"))
            for item in items or []
            if isinstance(item, dict) and item.get("name")
        ]

    key = data.get("key")
    return {
        "id": data.get("id"),
        "issue": key,
        "url": f"{root}/browse/{key}" if root and key else None,
        "summary": fields.get("summary"),
        "status": status.get("name"),
        "status-category": (status.get("statusCategory") or {}).get("key"),
        "type": (fields.get("issuetype") or {}).get("name"),
        "priority": (fields.get("priority") or {}).get("name"),
        "resolution": (fields.get("resolution") or {}).get("name"),
        "assignee": person_card(fields.get("assignee")),
        "reporter": person_card(fields.get("reporter")),
        "created": fields.get("created"),
        "updated": fields.get("updated"),
        "labels": list(fields.get("labels") or []),
        "components": names(fields.get("components")),
        "fix-versions": names(fields.get("fixVersions")),
        "parent": _other_issue(fields["parent"], root) if fields.get("parent") else None,
        "subtasks": [_other_issue(item, root) for item in fields.get("subtasks") or []],
        "links": [link_card(link, root) for link in fields.get("issuelinks") or []],
    }


def status_name(data) -> str:
    """Current status name ("" if absent in the response)."""
    return ((data or {}).get("fields", {}).get("status", {}) or {}).get("name") or ""


def _names(statuses) -> list:
    """Normalize status names to a list, accepting a single string or any sequence."""
    if not statuses:
        return []
    if isinstance(statuses, str):
        statuses = [statuses]
    return [str(name).strip().casefold() for name in statuses if str(name).strip()]


def is_done(data, done_status) -> bool:
    """Return whether the issue is already in one of the closing statuses (case-insensitive).

    Requires explicit status names and accepts multiple values because workflows and
    terminal status names vary even across issue types within the same project.
    """
    return status_name(data).strip().casefold() in _names(done_status)


def find_transition(items, transition_id):
    """Transition by ID, or None. Jira returns transition IDs as strings."""
    wanted = str(transition_id)
    for item in items or []:
        if str(item.get("id")) == wanted:
            return item
    return None


def transitions_to(items, done_status) -> list:
    """Transitions leading to a closing status.

    Transition IDs belong to a workflow scheme (a project can have several, e.g., task vs.
    bug) and go stale over time, whereas target status names remain stable.
    """
    wanted = _names(done_status)
    found = []
    for item in items or []:
        target = ((item.get("to") or {}).get("name") or "").strip().casefold()
        if target and target in wanted:
            found.append(item)
    return found


def transition_targets(items) -> list:
    """Statuses reachable by at least one transition, used to report "no transition to this
    status".
    """
    found = {(item.get("to") or {}).get("name") for item in items or []}
    return sorted(name for name in found if name)


def transition_card(item) -> dict:
    """Transition descriptor: the target status matters more than the transition name."""
    if not item:
        return {}
    to = item.get("to") or {}
    return {"id": item.get("id"), "name": item.get("name"), "to": to.get("name")}


def explain(reply, key: str) -> str:
    """Human-readable Jira error explanation derived from the HTTP status code.

    Distinguishes between a missing Jira issue (404) and a missing GitLab branch (404),
    since both can occur at the same step.
    """
    status = reply.status
    if status == 404:
        return (
            f"задачи {key} нет в Jira (HTTP 404): проверьте ключ – "
            "проект и номер, например WEB-33"
        )
    if status == 401:
        return (
            "Jira не приняла реквизиты (HTTP 401): нужен ПАРОЛЬ пользователя, не токен; "
            "проверьте логин (--user) и переменную с паролем. "
            "Не перебирайте варианты – учётную запись блокирует несколько неудачных попыток"
        )
    if status == 403:
        return f"нет прав на задачу {key} (HTTP 403)"
    if status == 400:
        return f"Jira отвергла запрос (HTTP 400): {write_error(reply)}"
    return f"Jira ответила HTTP {status}: {reply.text[:300]}"


__all__ = [
    "BY_NAME_KINDS",
    "FIELDS",
    "ISSUE_GET_FIELDS",
    "ISSUE_KEY_RE",
    "SEARCH_FIELDS",
    "add_comment",
    "allowed_canonical",
    "allowed_item",
    "allowed_label",
    "allowed_match",
    "allowed_values",
    "api",
    "assign",
    "assignee_login",
    "attachment_card",
    "close_allowed_values",
    "comment",
    "comment_card",
    "comment_text",
    "comments",
    "create_issue",
    "createmeta",
    "custom_field_value",
    "custom_fields",
    "do_transition",
    "download_attachment",
    "editmeta",
    "editmeta_fields",
    "expand_array_values",
    "explain",
    "field_choice",
    "field_display",
    "field_pairs",
    "field_value",
    "fields_catalog",
    "find_transition",
    "invalid_allowed_error",
    "is_done",
    "is_empty",
    "issue",
    "issue_attachments",
    "issue_card",
    "issue_details",
    "link_card",
    "normalize_issue_key",
    "parent_key",
    "person_card",
    "project_card",
    "issue_types",
    "last_open",
    "option_closed",
    "remote_link_card",
    "remote_link_kind",
    "remote_links",
    "render_markup",
    "resolution_card",
    "resolve_field",
    "same_login",
    "search",
    "search_issue_card",
    "server_root",
    "screen_field",
    "screen_lookup",
    "screen_names",
    "status_name",
    "transition_card",
    "transition_targets",
    "transition_words",
    "transitions",
    "transitions_named",
    "type_by_id",
    "type_card",
    "types_named",
    "update_issue",
    "value_text",
    "write_error",
]

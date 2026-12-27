"""Read-only search and attachment download: mr-list, issue-search, confluence-search, and
attachment downloads.

Kept in a separate module to avoid bloating taskclose.py and taskstart.py.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from . import confluence, gitlab, jira
from . import profile as profiles
from .errors import ConfigError, TransportError
from .gitlabread import Reader

DEFAULT_MR_LIST_LIMIT = 20
DEFAULT_ISSUE_SEARCH_LIMIT = 20
DEFAULT_CONFLUENCE_SEARCH_LIMIT = 20

MR_LIST_STATES = ("opened", "merged", "closed", "all")
MR_DRAFT_FILTERS = ("yes", "no")


def _need_profile(profile):
    if profile is None:
        return profiles.load()
    if isinstance(profile, str):
        return profiles.load(profile)
    return profile


def _positive_limit(value, default: int, *, maximum: int = 0, flag: str = "--limit") -> int:
    if isinstance(value, bool):
        raise ConfigError(f"предел {flag} должен быть положительным целым числом, получено {value!r}")
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            number = default
        else:
            try:
                number = int(raw)
            except ValueError as error:
                raise ConfigError(
                    f"предел {flag} должен быть положительным целым числом, получено {value!r}"
                ) from error
    else:
        number = default if value is None else int(value)
    if number <= 0:
        raise ConfigError(f"предел {flag} должен быть положительным целым числом, получено {number}")
    if maximum and number > maximum:
        return maximum
    return number


def _resolve_issue_limit(limit, max_results, *, default: int = DEFAULT_ISSUE_SEARCH_LIMIT) -> int:
    """Resolve `limit` and its alias `max_results` before any network call."""
    first = (
        None
        if limit is None or (isinstance(limit, str) and not limit.strip())
        else _positive_limit(limit, default, flag="--limit")
    )
    second = (
        None
        if max_results is None or (isinstance(max_results, str) and not max_results.strip())
        else _positive_limit(max_results, default, flag="--max-results")
    )
    if first is not None and second is not None and first != second:
        raise ConfigError(
            f"указаны два разных предела выдачи: limit={first} и max_results={second}; оставьте один"
        )
    resolved = first if first is not None else second
    return default if resolved is None else resolved


def _non_negative_start(value) -> int:
    number = 0 if value is None else int(value)
    if number < 0:
        raise ConfigError(f"смещение --start не может быть отрицательным, получено {number}")
    return number


def mr_list(
    *,
    state: str = "opened",
    author: str = "",
    reviewer: str = "",
    source_branch: str = "",
    target_branch: str = "",
    search: str = "",
    draft: str = "",
    limit: int = DEFAULT_MR_LIST_LIMIT,
    profile=None,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """List GitLab project merge requests with filters (read-only)."""
    state_val = (state or "opened").strip().lower()
    if state_val not in MR_LIST_STATES:
        raise ConfigError(
            f"неверное значение --state \"{state_val}\"; допустимые: {', '.join(MR_LIST_STATES)}"
        )
    draft_val = (draft or "").strip().lower()
    if draft_val and draft_val not in MR_DRAFT_FILTERS:
        raise ConfigError(
            f"неверное значение --draft \"{draft_val}\"; допустимые: {', '.join(MR_DRAFT_FILTERS)}"
        )
    limit_val = _positive_limit(limit, DEFAULT_MR_LIST_LIMIT, maximum=gitlab.PER_PAGE)
    author_val = (author or "").strip().lstrip("@")
    reviewer_val = (reviewer or "").strip().lstrip("@")
    source_val = (source_branch or "").strip()
    target_val = (target_branch or "").strip()
    search_val = (search or "").strip()

    reader = Reader(
        profile,
        project=project,
        repo=repo,
        client=client,
        gitlab_base=gitlab_base,
        token_env=token_env,
        verify_tls=verify_tls,
        timeout=timeout,
        log=log,
    )
    filters = {"state": state_val, "limit": limit_val}
    if author_val:
        filters["author"] = author_val
    if reviewer_val:
        filters["reviewer"] = reviewer_val
    if source_val:
        filters["source-branch"] = source_val
    if target_val:
        filters["target-branch"] = target_val
    if search_val:
        filters["search"] = search_val
    if draft_val:
        filters["draft"] = draft_val

    try:
        items, reply = gitlab.list_merge_requests(
            reader.client,
            reader.project,
            state=state_val,
            author=author_val,
            reviewer=reviewer_val,
            source_branch=source_val,
            target_branch=target_val,
            search=search_val,
            draft=draft_val,
            limit=limit_val,
        )
    except TransportError as error:
        return reader.refuse(str(error), filters=filters)
    if not reply.ok:
        return reader.refuse(
            gitlab.explain(reply, f"список MR проекта {reader.project}"),
            filters=filters,
            **{"http-status": reply.status},
        )
    cards = [gitlab.mr_list_card(item) for item in items[:limit_val]]
    return reader.report(
        filters=filters,
        count=len(cards),
        **{"merge-requests": cards},
    )


def issue_search(
    jql: str,
    *,
    limit=None,
    max_results=None,
    start: int = 0,
    fields: str = "",
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Search Jira issues by JQL (read-only)."""
    limit_val = _resolve_issue_limit(limit, max_results, default=DEFAULT_ISSUE_SEARCH_LIMIT)
    query = (jql or "").strip()
    if not query:
        raise ConfigError("не указан запрос JQL (--jql)")
    start_val = _non_negative_start(start)
    fields_val = (fields or "").strip() or jira.SEARCH_FIELDS
    if client is None:
        client = jira.api(
            _need_profile(profile),
            base,
            user=user,
            password_env=password_env,
            verify_tls=verify_tls,
            timeout=timeout,
        )
    data, reply = jira.search(client, query, limit=limit_val, start=start_val, fields=fields_val)
    if not data:
        return {
            "ok": False,
            "jql": query,
            "http-status": reply.status,
            "error": jira.explain(reply, query),
        }
    root = jira.server_root(client)
    raw_issues = data.get("issues") or []
    cards = [jira.search_issue_card(item, root) for item in raw_issues if isinstance(item, dict)]
    total = int(data["total"]) if data.get("total") is not None else len(cards)
    start_at = int(data["startAt"]) if data.get("startAt") is not None else start_val
    return {
        "ok": True,
        "jql": query,
        "start": start_at,
        "limit": limit_val,
        "total": total,
        "shown": len(cards),
        "truncated": (start_at + len(cards)) < total,
        "issues": cards,
    }


def confluence_search(
    *,
    cql: str = "",
    title: str = "",
    text: str = "",
    query: str = "",
    space: str = "",
    limit: int = DEFAULT_CONFLUENCE_SEARCH_LIMIT,
    start: int = 0,
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Search Confluence pages by CQL or simple filters (read-only)."""
    first_text = "" if text is None else str(text).strip()
    alias_text = "" if query is None else str(query).strip()
    if first_text and alias_text and first_text != alias_text:
        raise ConfigError(
            f"указаны два разных текста поиска: text={first_text} и query={alias_text}; оставьте один"
        )
    resolved_text = first_text or alias_text
    built = confluence.build_cql(cql=cql, title=title, text=resolved_text, space=space)
    limit_val = _positive_limit(limit, DEFAULT_CONFLUENCE_SEARCH_LIMIT)
    start_val = _non_negative_start(start)
    if client is None:
        client = confluence.api(
            _need_profile(profile),
            base,
            user=user,
            password_env=password_env,
            fallback_host=fallback_host,
            verify_tls=verify_tls,
            timeout=timeout,
        )
    data, reply = confluence.search(client, built, limit=limit_val, start=start_val)
    if not data:
        return {
            "ok": False,
            "cql": built,
            **reply.brief(),
            "error": confluence.explain(reply, "поиск Confluence"),
        }
    base_url = ((data.get("_links") or {}).get("base") or "").rstrip("/")
    raw_results = data.get("results") or []
    cards = [
        confluence.search_result_card(item, base_url)
        for item in raw_results
        if isinstance(item, dict)
    ]
    total = data.get("totalSize")
    if total is None:
        total = data.get("size")
    total_val = int(total) if total is not None else len(cards)
    start_at = int(data["start"]) if data.get("start") is not None else start_val
    truncated = confluence.has_more(reply) or ((start_at + len(cards)) < total_val)
    return {
        "ok": True,
        "cql": built,
        "start": start_at,
        "limit": limit_val,
        "total": total_val,
        "shown": len(cards),
        "truncated": bool(truncated),
        "results": cards,
        "via": reply.via or "",
    }


_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_FORBIDDEN_FILENAME_CHARS = frozenset('<>"|?*')


def _safe_attachment_filename(title: str) -> str:
    """Validate an attachment filename against path traversal, forbidden characters, and Windows
    reserved names.
    """
    raw = str(title or "")
    name = raw.strip()
    if not name or name in (".", ".."):
        raise ConfigError(f"небезопасное имя вложения: \"{raw}\"")
    if "\x00" in raw or "/" in raw or "\\" in raw or ":" in raw or ".." in Path(name).parts:
        raise ConfigError(f"небезопасное имя вложения (path traversal): \"{raw}\"")
    if any(ch in _FORBIDDEN_FILENAME_CHARS or ord(ch) < 32 for ch in raw):
        raise ConfigError(f"небезопасное имя вложения (запрещенные символы): \"{raw}\"")
    if Path(name).name != name:
        raise ConfigError(f"небезопасное имя вложения (path traversal): \"{raw}\"")
    if name.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES:
        name = "_" + name
    return name


def _destination_path(out: str, title: str, *, as_directory: bool) -> Path:
    """Build the destination path for an attachment while preventing directory traversal."""
    target = Path(out)
    if as_directory:
        safe = _safe_attachment_filename(title)
        root = target.resolve()
        dest = (root / safe).resolve()
        try:
            dest.relative_to(root)
        except ValueError as error:
            raise ConfigError(
                f"имя вложения \"{title}\" выводит запись за пределы каталога {root}"
            ) from error
        if dest.parent != root:
            raise ConfigError(
                f"имя вложения \"{title}\" выводит запись за пределы каталога {root}"
            )
        return dest
    return target.resolve()


def download_page_attachments(
    client,
    page_id: str,
    have: list[dict],
    facts: dict,
    *,
    download: list[str],
    download_all: bool,
    out: str,
) -> dict:
    """Read-only download of Confluence page attachments with path traversal checks and SHA-256
    verification.
    """
    by_name = {card.get("title"): card for card in have}
    by_id = {str(card.get("id")): card for card in have if card.get("id") is not None}

    targets: list[dict] = []
    missing: list[str] = []
    seen_ids: set[str] = set()
    if download_all:
        targets = list(have)
    else:
        for spec in download:
            if spec in by_id:
                card = by_id[spec]
            elif spec in by_name:
                card = by_name[spec]
            else:
                missing.append(spec)
                continue
            att_id = str(card.get("id") or "")
            if att_id and att_id in seen_ids:
                continue
            if att_id:
                seen_ids.add(att_id)
            targets.append(card)

    if missing:
        error = f"вложения не найдены на странице {page_id}: {', '.join(missing)}"
        return {
            "ok": False,
            "apply": False,
            "action": "download",
            "downloaded": [],
            "missing": missing,
            "problems": [error],
            "error": error,
            **facts,
        }

    out_text = str(out or "").strip()
    out_path = Path(out_text)
    as_dir = (
        bool(download_all)
        or len(targets) > 1
        or out_text.endswith(("/", "\\"))
        or (out_path.exists() and out_path.is_dir())
    )
    if as_dir and out_path.exists() and out_path.is_file():
        raise ConfigError(
            f"для скачивания нескольких вложений путь --out ({out_text}) должен быть каталогом, а не файлом"
        )

    downloaded: list[dict] = []
    failed: list[dict] = []
    problems: list[str] = []
    for card in targets:
        name = str(card.get("title") or "")
        att_id = card.get("id")
        try:
            dest = _destination_path(out_text, name, as_directory=as_dir)
        except ConfigError as error:
            reason = str(error)
            problems.append(reason)
            failed.append({"id": att_id, "name": name, "how": "скачивание", "error": reason})
            continue
        try:
            body, reply = confluence.download_attachment(client, page_id, card)
        except (ConfigError, TransportError) as error:
            reason = str(error)
            problems.append(f"{name}: {reason}" if name and name not in reason else reason)
            failed.append({"id": att_id, "name": name, "how": "скачивание", "error": reason})
            continue
        if body is None:
            reason = confluence.explain(reply, f"вложение {name} ({att_id})")
            problems.append(reason if name in reason else f"{name}: {reason}")
            failed.append({"id": att_id, "name": name, "how": "скачивание", "error": reason})
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body)
        except OSError as error:
            reason = f"ошибка записи {dest}: {error}"
            problems.append(f"{name}: {reason}" if name and name not in reason else reason)
            failed.append({"id": att_id, "name": name, "how": "скачивание", "error": reason})
            continue
        downloaded.append({
            "id": att_id,
            "name": name,
            "version": card.get("version"),
            "path": str(dest),
            "size": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "how": "скачивание",
        })

    return {
        "ok": not problems,
        "apply": False,
        "action": "download",
        "downloaded": downloaded,
        **({"failed": failed} if failed else {}),
        "problems": problems,
        **facts,
    }


__all__ = [
    "DEFAULT_CONFLUENCE_SEARCH_LIMIT",
    "DEFAULT_ISSUE_SEARCH_LIMIT",
    "DEFAULT_MR_LIST_LIMIT",
    "MR_DRAFT_FILTERS",
    "MR_LIST_STATES",
    "confluence_search",
    "download_page_attachments",
    "issue_search",
    "mr_list",
]

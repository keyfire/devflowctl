"""Jira attachments, comments, issue links, and available transition screens."""

from __future__ import annotations

from hashlib import sha256
from http.client import HTTPException
import re
from pathlib import Path
from uuid import uuid4

from . import jira, jiramarkup, workflow
from .errors import ConfigError, TransportError
from .httpjson import read_text, save_json, save_text

DEFAULT_COMMENTS_LIMIT = 20
COMMENT_ORDERS = ("asc", "desc")


def _key(value, option):
    key = (value or "").strip().upper()
    if not key:
        raise ConfigError(f"укажите ключ задачи в {option}")
    return key


def resolve_issue_key(issue="", key="", option="--issue") -> str:
    """Normalize issue and its key alias into a single issue key, raising ConfigError on conflict
    before any network call.
    """
    issue_key = ("" if issue is None else str(issue)).strip().upper()
    alias_key = ("" if key is None else str(key)).strip().upper()
    if issue_key and alias_key and issue_key != alias_key:
        raise ConfigError(
            f"указаны два разных ключа задачи: issue={issue_key} и key={alias_key}; оставьте один"
        )
    resolved = issue_key or alias_key
    if not resolved:
        raise ConfigError(f"укажите ключ задачи в {option}")
    return resolved


def _read_error(reply, key, message):
    if reply.ok:
        return f"{message}. Jira вернула ответ без запрошенных данных"
    return f"{message}. {jira.explain(reply, key)}"


def _issue_items(client, key, field):
    data, reply = jira.issue(client, key, fields=field)
    fields = data.get("fields") if isinstance(data, dict) else None
    items = fields.get(field) if isinstance(fields, dict) else None
    return data, items if isinstance(items, list) else None, reply


def _write_report(apply, **fields):
    return {
        "ok": True,
        "mode": "apply" if apply else "dry-run",
        **fields,
    }


def _plan(report, existing, field):
    if existing:
        return {**report, "status": "skip", "already": True, field: existing}
    return {**report, "status": "planned", "needs": "--apply"}


def _write_and_verify(report, key, field, write, reread, *, status="added"):
    """Re-read the result if the response is lost; the write itself is sent only once."""
    reply = None
    try:
        reply = write()
    except (TransportError, HTTPException) as error:
        write_error = str(error)
    else:
        write_error = "" if reply.ok else jira.explain(reply, key)
        if not reply.ok and reply.status < 500:
            return {**report, "ok": False, "http-status": reply.status, "error": write_error}

    try:
        stored, mismatch = reread(reply)
    except (TransportError, HTTPException) as error:
        stored, mismatch = None, f"Проверка результата завершилась ошибкой. {error}"
    if not stored:
        return {
            **report, "ok": False, "status": "uncertain" if write_error else "mismatch",
            "verified": False, "error": f"{write_error}. {mismatch}" if write_error else mismatch,
        }
    result = {**report, "status": status, "verified": True, field: stored}
    if write_error:
        result["write-error"] = write_error
    return result


def _comment_snapshot(item, root, key, number):
    if not item or str(item.get("id")) != number or not isinstance(item.get("body"), str):
        return None, ""
    body = item["body"].replace("\r\n", "\n").replace("\r", "\n")
    return {
        **jira.comment_card(item, root, key),
        "sha256": sha256(body.encode("utf-8")).hexdigest(),
        "visibility": item.get("visibility"),
        "updated": item.get("updated"),
    }, body


def _replace_attachments(client, key, body, pairs):
    replacements = {}
    for pair in pairs:
        old, delimiter, new = pair.partition("=")
        if not delimiter or not old or not new or old == new or re.search(r"[!|\[\]\r\n]", pair):
            raise ConfigError("укажите разные имена файлов в --replace-attachment СТАРОЕ=НОВОЕ")
        if old in replacements:
            raise ConfigError(f"имя {old} повторяется в --replace-attachment")
        replacements[old] = new
    matched = set()

    def replace(match):
        group = "image" if match.group("image") is not None else "link"
        name = match.group(group)
        matched.add(name)
        start, end = (offset - match.start() for offset in match.span(group))
        return match.group()[:start] + replacements[name] + match.group()[end:]

    names = "|".join(re.escape(name) for name in replacements)
    reference = re.compile(
        rf"(?<!\\)!(?P<image>{names})(?:\|[^!\r\n]*)?!"
        rf"|(?<!\\)\[(?:[^\[\]|\r\n]+\|)?\^(?P<link>{names})\]"
    )
    desired = reference.sub(replace, body)
    missing = replacements.keys() - matched
    if missing:
        raise ConfigError("в комментарии нет ссылок на вложения: " + ", ".join(sorted(missing)))
    _, attachments, reply = _issue_items(client, key, "attachment")
    if attachments is None:
        raise ConfigError(_read_error(reply, key, "Вложения не прочитаны"))
    for name in dict.fromkeys(replacements.values()):
        if sum(item.get("filename") == name for item in attachments) != 1:
            raise ConfigError(f"Jira должна вернуть ровно одно вложение с именем {name}")
    return desired


def _comment_entry(item, root: str, key: str) -> dict:
    return jira.comment_details(item, root, key)


def issue_comments(
    client,
    issue,
    *,
    author="",
    limit=DEFAULT_COMMENTS_LIMIT,
    order="asc",
    body=False,
    out="",
):
    """Read comments of a Jira issue with optional author filter, ordering, and tail/head limit."""
    key = _key(issue, "--issue")
    resolved_limit = DEFAULT_COMMENTS_LIMIT if limit is None else int(limit)
    if resolved_limit < 0:
        raise ConfigError("значение --limit не может быть отрицательным")
    resolved_order = str(order or "asc").strip().lower()
    if resolved_order not in COMMENT_ORDERS:
        raise ConfigError("допустимый порядок --order: asc или desc")

    raw_comments, reply = jira.comments(client, key)
    if not reply.ok:
        return {
            "ok": False,
            "issue": key,
            "http-status": reply.status,
            "error": _read_error(reply, key, "Комментарии задачи не прочитаны"),
        }

    root = jira.server_root(client)
    cards = [_comment_entry(item, root, key) for item in raw_comments]
    total = len(cards)

    author_text = str(author or "").strip()
    if author_text:
        needle = author_text.lower()
        filtered = [
            card
            for card in cards
            if needle == str(card.get("author") or "").lower()
            or needle in str(card.get("author-name") or "").lower()
        ]
    else:
        filtered = cards
    matched = len(filtered)

    if resolved_order == "desc":
        ordered = list(reversed(filtered))
        shown_cards = ordered[:resolved_limit] if resolved_limit and len(ordered) > resolved_limit else ordered
    else:
        ordered = filtered
        shown_cards = ordered[-resolved_limit:] if resolved_limit and len(ordered) > resolved_limit else ordered

    omitted = len(ordered) - len(shown_cards)
    report = {
        "ok": True,
        "issue": key,
        "url": f"{root}/browse/{key}" if root else None,
        "order": resolved_order,
        "limit": resolved_limit,
        "total": total,
        "matched": matched,
        "shown": len(shown_cards),
        "truncated": omitted > 0,
        "comments": shown_cards,
    }
    if author_text:
        report["author"] = author_text
    if omitted:
        report["omitted"] = omitted
    if body:
        report["full-body"] = True
    if out:
        report["out"] = save_json(out, report)
    return report


def issue_comment_edit(
    client, issue, comment_id, *, body_file="", replace_attachment=(), out="",
    expected_author="", expected_sha256="", apply=False,
):
    key = _key(issue, "--issue")
    number = str(comment_id or "").strip()
    if not re.fullmatch(r"[1-9][0-9]*", number):
        raise ConfigError("укажите положительный номер комментария в --comment-id")
    pairs = [replace_attachment] if isinstance(replace_attachment, str) else replace_attachment
    if body_file and pairs:
        raise ConfigError("выберите --body-file или --replace-attachment")
    editing = bool(body_file or pairs)
    if out and editing:
        raise ConfigError("сохраните исходный текст через --out отдельным вызовом")
    if apply and (not editing or not expected_author or not expected_sha256):
        missing = []
        if not editing:
            missing.append("--body-file или --replace-attachment")
        if not expected_author:
            missing.append("--expected-author")
        if not expected_sha256:
            missing.append("--expected-sha256")
        raise ConfigError(
            "для --apply задайте правку, --expected-author и --expected-sha256 "
            f"(не хватает: {', '.join(missing)})"
        )

    root = jira.server_root(client)
    item, reply = jira.comment(client, key, number)
    before, body = _comment_snapshot(item, root, key, number)
    report = _write_report(apply, issue=key, comment=before)
    if before is None:
        return {**report, "ok": False, "error": _read_error(reply, key, "Комментарий не прочитан")}
    if expected_author and before["author"] != expected_author:
        return {**report, "ok": False, "error": "Автор комментария отличается от ожидаемого"}
    if expected_sha256 and before["sha256"] != expected_sha256.lower():
        return {**report, "ok": False, "error": "Текст изменился. Перечитайте комментарий перед правкой"}
    if not editing:
        if out:
            report["out"] = save_text(out, body)
        return {**report, "status": "read"}

    if body_file:
        raw_text = read_text(body_file)
        norm = jiramarkup.normalize_report(raw_text)
        desired = norm["text"]
        report["markup"] = jiramarkup.markup_summary(norm, include_preview=not apply)
    else:
        desired = _replace_attachments(client, key, body, pairs)
    if not desired.strip():
        raise ConfigError("новый текст комментария пуст")
    report["new-sha256"] = sha256(desired.encode("utf-8")).hexdigest()
    if desired == body:
        return _plan(report, before, "comment")
    if not apply:
        return _plan(report, None, "comment")

    fresh, reply = jira.comment(client, key, number)
    fresh_card, _ = _comment_snapshot(fresh, root, key, number)
    if fresh_card is None:
        return {**report, "ok": False, "error": _read_error(reply, key, "Комментарий не перечитан")}
    if fresh_card != before:
        return {**report, "ok": False, "error": "Комментарий изменился при подготовке правки"}

    def reread(_):
        stored, check = jira.comment(client, key, number, expand="renderedBody")
        card, text = _comment_snapshot(stored, root, key, number)
        if card is None:
            return None, _read_error(check, key, "Комментарий после записи не прочитан")
        if (text, card["author"], card["visibility"]) != (desired, before["author"], before["visibility"]):
            return None, "Jira вернула другой текст, автора или видимость комментария"
        render_check = jiramarkup.check_rendered_field(
            stored.get("renderedBody"),
            source="renderedBody",
        )
        report["render-check"] = render_check
        if not render_check["ok"]:
            return None, "проверка рендера комментария выявила ошибки: " + "; ".join(render_check["problems"])
        return card, ""

    return _write_and_verify(
        report, key, "comment",
        lambda: jira.update_comment(
            client, key, number, desired, visibility=before["visibility"], use_fallback=bool(reply.via),
        ),
        reread, status="updated",
    )


def _attachment_card(item):
    return {name: item.get(name) for name in ("id", "filename", "size")}


def issue_attach(client, issue, file, *, apply=False):
    """Upload an attachment and verify its filename and size against the issue data."""
    key = _key(issue, "--issue")
    if not file:
        raise ConfigError("укажите путь к файлу в --file")
    path = Path(file)
    if not path.is_file():
        raise ConfigError(f"файл не найден – {path}")
    if any(ord(char) < 32 for char in path.name):
        raise ConfigError("имя файла содержит управляющий символ")
    try:
        content = path.read_bytes() if apply else None
        size = len(content) if content is not None else path.stat().st_size
    except OSError as error:
        raise ConfigError(f"не удалось прочитать файл {path} – {error}") from error

    report = _write_report(apply, issue=key, filename=path.name, size=size)
    data, items, reply = _issue_items(client, key, "attachment")
    if items is None:
        return {**report, "ok": False, "error": _read_error(reply, key, "Вложения не прочитаны")}
    key = report["issue"] = data.get("key") or key

    same_name = [item for item in items if item.get("filename") == path.name]
    for item in same_name:
        if item.get("size") == size:
            return _plan(report, _attachment_card(item), "attachment")
    if same_name:
        return {
            **report, "ok": False, "error": "У задачи есть вложение с таким именем и другим размером",
            "existing": [_attachment_card(item) for item in same_name],
        }
    if not apply:
        return _plan(report, None, "attachment")

    def reread(post):
        # Upload response returns the attachment ID; if the connection drops before the response
        # arrives, verify by matching the newly added filename and size.
        created = post.data if post and post.ok else None
        attachment_id = str(created[0].get("id") or "") if isinstance(created, list) and created else ""
        _, stored, check = _issue_items(client, key, "attachment")
        if stored is None:
            return None, _read_error(check, key, "Вложения после отправки не прочитаны")
        matches = [
            item for item in stored
            if item.get("filename") == path.name and item.get("size") == size
            and (not attachment_id or str(item.get("id")) == attachment_id)
        ]
        if len(matches) == 1:
            return _attachment_card(matches[0]), ""
        return None, "Jira не подтвердила одно вложение с ожидаемым именем и размером"

    return _write_and_verify(
        report, key, "attachment",
        lambda: _attach(client, key, path.name, content, use_fallback=bool(reply.via)),
        reread,
    )


def _attach(client, key, filename, content, *, use_fallback):
    boundary = "----devflow" + uuid4().hex
    # Jira Server 8.13 accepts a plain filename with raw UTF-8 bytes.
    filename = filename.replace("\\", "\\\\").replace('"', r'\"')
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
        f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'
    ).encode("utf-8")
    return client.post(
        f"issue/{key}/attachments",
        data=head + content + f"\r\n--{boundary}--\r\n".encode("ascii"),
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Atlassian-Token": "nocheck",
        },
        retry=False,
        use_fallback=use_fallback,
    )


def _link_type_card(item: dict) -> dict:
    return {name: item.get(name) for name in ("id", "name", "inward", "outward")}


def _link_type_label(card: dict) -> str:
    name = str(card.get("name") or card.get("id") or "?")
    details = []
    if card.get("id"):
        details.append(f"id {card['id']}")
    outward = str(card.get("outward") or "").strip()
    inward = str(card.get("inward") or "").strip()
    if outward and inward and outward != inward:
        details.append(f'outward: "{outward}", inward: "{inward}"')
    elif outward:
        details.append(f'"{outward}"')
    elif inward:
        details.append(f'"{inward}"')
    return f"{name} ({', '.join(details)})" if details else name


def _resolve_link_type(client, source, link_type, report):
    types = client.get("issueLinkType")
    if not types.ok or not isinstance(types.data, dict):
        message = (
            "Справочник типов связей недоступен (HTTP 404)" if types.status == 404
            else _read_error(types, source, "Типы связей не прочитаны")
        )
        return None, {**report, "ok": False, "error": message}
    all_types = [
        _link_type_card(item)
        for item in (types.data.get("issueLinkTypes") or [])
        if isinstance(item, dict)
    ]
    found = jira.transitions_named(types.data.get("issueLinkTypes") or [], link_type)
    if len(found) != 1:
        matched_cards = [_link_type_card(item) for item in found if isinstance(item, dict)]
        if len(found) == 0:
            if all_types:
                labels = "; ".join(_link_type_label(card) for card in all_types)
                message = (
                    f'Тип связи "{link_type}" не найден (совпадений: 0). '
                    f"Доступные типы связей: {labels}"
                )
            else:
                message = f'Тип связи "{link_type}" не найден (справочник типов связей Jira пуст)'
        else:
            labels = "; ".join(_link_type_label(card) for card in matched_cards)
            message = (
                f'Укажите однозначный тип связи. Совпадений для "{link_type}" – {len(found)}: '
                f"{labels}"
            )
        error_report = {
            **report,
            "ok": False,
            "error": message,
            "type-ids": [item.get("id") for item in found],
            "available-types": all_types,
        }
        if matched_cards:
            error_report["matched-types"] = matched_cards
        return None, error_report
    kind = _link_type_card(found[0])
    if not kind["id"] or not kind["name"]:
        return None, {**report, "ok": False, "error": "В ответе Jira нет номера или имени типа связи"}
    return kind, None


def issue_link(client, source, target, link_type, *, apply=False):
    """Link two issues and verify the link type and direction on the source issue."""
    source, target = _key(source, "--from"), _key(target, "--to")
    link_type = (link_type or "").strip()
    if not link_type:
        raise ConfigError("укажите имя или номер типа связи в --type")
    if source == target:
        raise ConfigError("укажите разные задачи в --from и --to")

    report = _write_report(apply, **{"from": source, "to": target})
    kind, error = _resolve_link_type(client, source, link_type, report)
    if error is not None:
        return error
    report["type"] = kind

    data, items, reply = _issue_items(client, source, "issuelinks")
    if items is None:
        return {**report, "ok": False, "error": _read_error(reply, source, "Связи не прочитаны")}
    other, target_reply = jira.issue(client, target, fields="summary")
    if not isinstance(other, dict):
        return {
            **report, "ok": False, "error": _read_error(target_reply, target, "Задача не прочитана"),
        }
    source = report["from"] = data.get("key") or source
    target = report["to"] = other.get("key") or target
    if source == target:
        raise ConfigError("оба ключа указывают на одну задачу")

    def matching(links, *, allow_reverse=False):
        for link in links:
            if str((link.get("type") or {}).get("id")) != str(kind["id"]):
                continue
            for end, label in (("outwardIssue", "outward"), ("inwardIssue", "inward")):
                if label == "inward" and not allow_reverse:
                    continue
                if (link.get(end) or {}).get("key") == target:
                    return {"id": link.get("id"), "direction": label, "relationship": kind[label]}
        return None

    symmetric = bool(kind["outward"]) and kind["outward"] == kind["inward"]
    existing = matching(items, allow_reverse=symmetric)
    if existing or not apply:
        return _plan(report, existing, "link")

    def reread(_):
        _, stored, check = _issue_items(client, source, "issuelinks")
        if stored is None:
            return None, _read_error(check, source, "Связи после отправки не прочитаны")
        return matching(stored), "Jira не подтвердила связь с ожидаемым типом и направлением"

    payload = {
        "type": {"name": kind["name"]},
        "inwardIssue": {"key": source},
        "outwardIssue": {"key": target},
    }
    use_fallback = bool(reply.via or target_reply.via)
    return _write_and_verify(
        report, source, "link",
        lambda: client.post("issueLink", payload=payload, retry=False, use_fallback=use_fallback),
        reread,
    )


def issue_unlink(client, source, target, link_type="", *, apply=False):
    """Remove a link between two issues and verify its absence on the source issue."""
    source, target = _key(source, "--from"), _key(target, "--to")
    link_type = (link_type or "").strip()
    if source == target:
        raise ConfigError("укажите разные задачи в --from и --to")

    report = _write_report(apply, **{"from": source, "to": target})
    kind = None
    if link_type:
        kind, error = _resolve_link_type(client, source, link_type, report)
        if error is not None:
            return error
        report["type"] = kind

    data, items, reply = _issue_items(client, source, "issuelinks")
    if items is None:
        return {**report, "ok": False, "error": _read_error(reply, source, "Связи не прочитаны")}
    other, target_reply = jira.issue(client, target, fields="summary")
    if not isinstance(other, dict):
        return {
            **report, "ok": False, "error": _read_error(target_reply, target, "Задача не прочитана"),
        }
    source = report["from"] = data.get("key") or source
    target = report["to"] = other.get("key") or target
    if source == target:
        raise ConfigError("оба ключа указывают на одну задачу")

    matches = []
    for link in items:
        raw_type = link.get("type") or {}
        if kind is not None and str(raw_type.get("id")) != str(kind["id"]):
            continue
        type_card = {name: raw_type.get(name) for name in ("id", "name", "inward", "outward")}
        for end, label in (("outwardIssue", "outward"), ("inwardIssue", "inward")):
            if str((link.get(end) or {}).get("key") or "").upper() == target.upper():
                matches.append({
                    "id": str(link.get("id")) if link.get("id") is not None else None,
                    "type": type_card,
                    "direction": label,
                    "relationship": type_card.get(label),
                })

    if not matches:
        return {**report, "status": "absent", "already": True}

    if len(matches) > 1:
        seen_types = {}
        for item in matches:
            type_info = item["type"]
            type_key = (str(type_info.get("id") or ""), str(type_info.get("name") or ""))
            if type_key not in seen_types:
                seen_types[type_key] = {"id": type_info.get("id"), "name": type_info.get("name")}
        unique_types = list(seen_types.values())
        types_text = ", ".join(
            f'{item["name"]} ({item["id"]})' if item.get("id") and item.get("name")
            else str(item.get("name") or item.get("id") or "?")
            for item in unique_types
        )
        suffix = " – уточните --type" if kind is None and len(unique_types) > 1 else ""
        return {
            **report,
            "ok": False,
            "error": f"Между {source} и {target} найдено несколько связей ({len(matches)}): {types_text}{suffix}",
            "links": matches,
            "types": unique_types,
        }

    match = matches[0]
    link_id = str(match.get("id") or "").strip()
    if not link_id:
        return {**report, "ok": False, "error": "В ответе Jira нет идентификатора связи", "link": match}
    report["type"] = kind or match["type"]
    link_card = {"id": link_id, "direction": match["direction"], "relationship": match["relationship"]}
    if not apply:
        return {**report, "status": "planned", "needs": "--apply", "link": link_card}

    def reread(_):
        _, stored, check = _issue_items(client, source, "issuelinks")
        if stored is None:
            return None, _read_error(check, source, "Связи после удаления не прочитаны")
        if any(str(item.get("id")) == link_id for item in stored):
            return None, f"Связь {link_id} осталась в задаче {source} после удаления"
        return link_card, ""

    use_fallback = bool(reply.via or target_reply.via)
    return _write_and_verify(
        report, source, "link",
        lambda: client.delete(f"issueLink/{link_id}", retry=False, use_fallback=use_fallback),
        reread,
        status="removed",
    )


#: Maximum number of transition field allowed values shown compactly without --field. Jira
#: resolutions typically have up to 10 values, whereas project versions can have hundreds and
#: are omitted.
COMPACT_ALLOWED_LIMIT = 12
#: Default closing status names used when no profile is provided.
_FALLBACK_CLOSING_STATUSES = ("Закрыт", "Готово", "На закрытие", "Done", "Closed")


def _compact_allowed(meta: dict) -> list[str]:
    """Compact labels for field allowed values (e.g., "1 Готово", "11002 Не требуется")."""
    return [
        jira.allowed_label(val)
        for val in (meta or {}).get("allowedValues") or []
        if isinstance(val, dict)
    ]


def _required_field_card(
    field_id: str, meta: dict, *, source: str = "", on_screen: bool = True
) -> dict:
    """Compact summary of a required transition screen field."""
    meta = meta or {}
    schema = meta.get("schema") or {}
    card = {
        "id": field_id,
        "name": meta.get("name") or field_id,
        "required": True,
    }
    if schema.get("type"):
        card["type"] = schema["type"]
    if schema.get("items"):
        card["items"] = schema["items"]
    allowed = _compact_allowed(meta)
    if allowed:
        if len(allowed) <= COMPACT_ALLOWED_LIMIT:
            card["allowed"] = allowed
        else:
            card["allowed"] = allowed[-workflow.ALLOWED_SHOWN:]
            card["allowed-total"] = len(allowed)
    if source:
        card["source"] = source
    if not on_screen:
        card["on-screen"] = False
    return card


def _is_closing_transition(item: dict, closing_statuses) -> bool:
    """Whether the transition targets a closing status (done category or profile done-status)."""
    to = (item or {}).get("to") or {}
    if (to.get("statusCategory") or {}).get("key") == "done":
        return True
    name = str(to.get("name") or "").strip().casefold()
    if not name:
        return False
    return name in {str(s).strip().casefold() for s in closing_statuses if str(s).strip()}


def _issue_context_for_transitions(client, key: str, profile):
    """Fetch issue status, type, and open subtasks without failing issue-transitions on error."""
    try:
        data, reply = jira.issue(client, key, fields="summary,status,issuetype,subtasks")
    except Exception:  # noqa: BLE001 - auxiliary lookup must not break transition display
        return None, None, (), (), []
    if not reply.ok or not isinstance(data, dict):
        return None, None, (), (), []
    fields = data.get("fields") or {}
    current_status = jira.status_name(data)
    settings = profile.settings(key) if profile is not None else None
    kind = fields.get("issuetype") or {}
    flow = (
        settings.workflow_for(str(kind.get("id") or ""), str(kind.get("name") or ""))
        if settings is not None else None
    )
    subtask_targets = tuple(settings.done_status) if settings else ("Закрыт", "Готово")
    closing_statuses = (
        tuple(flow.done_status) if (flow and flow.done_status)
        else (tuple(settings.done_status) if settings else _FALLBACK_CLOSING_STATUSES)
    )
    open_subtasks = [
        workflow.subtask_card(sub)
        for sub in (fields.get("subtasks") or [])
        if workflow.subtask_open(sub, subtask_targets)
    ]
    return current_status or None, flow, closing_statuses, subtask_targets, open_subtasks


def issue_transitions(client, issue="", *, key="", field="", profile=None):
    """Show transition screens, required fields, and open subtasks for an issue.

    Transitions are fetched with expand=transitions.fields. Each field includes its name,
    schema (type/items), required flag (including profile workflow.required), and compact
    allowed values up to COMPACT_ALLOWED_LIMIT; the full raw allowedValues list is returned
    only for the field selected via --field.
    """
    resolved = resolve_issue_key(issue, key, "--issue")
    items, reply = jira.transitions(client, resolved, fields=True)
    if not reply.ok or not isinstance(reply.data, dict) or "transitions" not in reply.data:
        return {
            "ok": False, "issue": resolved, "http-status": reply.status,
            "error": _read_error(reply, resolved, "Переходы не прочитаны"),
        }

    wanted = (field or "").strip().casefold()
    if wanted:
        fields = {
            field_id: meta.get("name") or ""
            for item in items for field_id, meta in (item.get("fields") or {}).items()
        }
        exact = [field_id for field_id in fields if field_id.casefold() == wanted]
        matches = exact or [field_id for field_id, name in fields.items() if name.casefold() == wanted]
        if len(matches) != 1:
            return {
                "ok": False, "issue": resolved,
                "error": f'Укажите однозначное поле. Совпадений для "{field}" – {len(matches)}',
                "field-ids": matches,
            }
        selected = matches[0]
    else:
        selected = None

    current_status, flow, closing_statuses, _subtask_targets, open_subtasks = (
        _issue_context_for_transitions(client, resolved, profile)
    )
    if not closing_statuses:
        settings = profile.settings(resolved) if profile is not None else None
        closing_statuses = (
            tuple(settings.done_status) if settings else _FALLBACK_CLOSING_STATUSES
        )

    rows = []
    for item in items:
        row = jira.transition_card(item)
        screen = item.get("fields") or {}
        target_name = str(row.get("to") or "")
        profile_required_specs = tuple(flow.required_for(target_name)) if flow else ()
        profile_required_ids = {}
        off_screen_required = []
        for spec in profile_required_specs:
            matched_id = jira.screen_lookup(screen, spec)
            if matched_id:
                profile_required_ids[matched_id] = spec
            else:
                off_screen_required.append(spec)

        row["fields"] = {}
        required_fields = []
        for field_id, meta in screen.items():
            meta = meta or {}
            values = meta.get("allowedValues") or []
            schema = meta.get("schema") or {}
            required_by_screen = bool(meta.get("required"))
            required_by_profile = field_id in profile_required_ids
            required = required_by_screen or required_by_profile
            card = {
                "name": meta.get("name"),
                "required": required,
                "countAllowed": len(values),
            }
            if schema.get("type"):
                card["type"] = schema["type"]
            if schema.get("items"):
                card["items"] = schema["items"]
            if required_by_profile and not required_by_screen:
                card["required-source"] = "profile"
            compact = _compact_allowed(meta)
            if compact and len(compact) <= COMPACT_ALLOWED_LIMIT:
                card["allowed"] = compact
            if field_id == selected:
                card["allowedValues"] = values
            row["fields"][field_id] = card
            if required:
                required_fields.append(
                    _required_field_card(
                        field_id,
                        meta,
                        source="profile" if (required_by_profile and not required_by_screen) else "",
                    )
                )
        for spec in off_screen_required:
            required_fields.append(
                _required_field_card(spec, {"name": spec}, source="profile", on_screen=False)
            )
        row["required-fields"] = required_fields
        if _is_closing_transition(item, closing_statuses):
            row["closing"] = True
            if open_subtasks:
                row["open-subtasks"] = [sub["key"] for sub in open_subtasks]
        rows.append(row)

    report = {"ok": True, "issue": resolved, "transitions": rows}
    if current_status:
        report["status"] = current_status
    if open_subtasks:
        report["open-subtasks"] = open_subtasks
    return report

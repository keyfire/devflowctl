"""Read GitLab MR discussions: diff threads, general comments, and counts.

Each discussion has three states:
- "open"     - resolvable discussion with at least one unresolved note;
- "resolved" - resolvable discussion where all resolvable notes are resolved;
- "note"     - general comment without resolution (e.g., a review summary).

The --status filter:
- "open" (default) - shows everything except "resolved" (i.e., "open" and "note") so
general review comments are not hidden;
- "resolved" - only resolved discussions;
- "all" - all discussions.

Purely system discussions and system notes are hidden unless --include-system is passed, while
counts["system"] always reflects the number of system-only discussions. Read-only: issues only
GitLab GET requests and leaves the working directory untouched.
"""

from __future__ import annotations

from . import gitlab
from .errors import ConfigError, TransportError
from .gitlabread import Reader
from .httpjson import read_text, save_json
from .mrget import _resolve_mr
from .mrupdate import find_merge_request

DISCUSSION_STATUSES = ("open", "resolved", "all")
COMMENT_PREVIEW_LIMIT = 140


def _mr_card(mr: dict) -> dict:
    """Compact MR card for the discussions report."""
    author = mr.get("author") or {}
    return {
        "iid": mr.get("iid"),
        "title": mr.get("title"),
        "state": mr.get("state"),
        "url": mr.get("web_url"),
        "source-branch": mr.get("source_branch"),
        "target-branch": mr.get("target_branch"),
        "author": author.get("username") or None,
    }


def _position(note: dict) -> dict:
    """Diff note position: path, old path (if renamed), and line numbers."""
    pos = note.get("position")
    if not isinstance(pos, dict):
        return {}
    new_path = str(pos.get("new_path") or "")
    old_path = str(pos.get("old_path") or "")
    path = new_path or old_path
    result = {}
    if path:
        result["path"] = path
    if old_path and old_path != path:
        result["old-path"] = old_path
    if pos.get("new_line") is not None:
        result["new-line"] = pos["new_line"]
    if pos.get("old_line") is not None:
        result["old-line"] = pos["old_line"]
    return result


def _note_card(raw: dict) -> dict:
    """Normalized note within a discussion."""
    author = raw.get("author") or {}
    resolved_by = raw.get("resolved_by") or {}
    return {
        "id": raw.get("id"),
        "author": author.get("username") or "",
        "author-name": author.get("name") or "",
        "created-at": raw.get("created_at") or "",
        "updated-at": raw.get("updated_at") or "",
        "resolvable": bool(raw.get("resolvable")),
        "resolved": bool(raw.get("resolved")),
        "resolved-by": resolved_by.get("username") or "",
        "system": bool(raw.get("system")),
        "body": str(raw.get("body") or ""),
    }


def _normalize_discussion(raw: dict, *, include_system: bool) -> tuple[dict | None, str]:
    """Normalize a single discussion and return (card | None, bucket for counts).

    bucket is one of "open", "resolved", "notes", or "system".
    """
    raw_notes = [note for note in (raw.get("notes") or []) if isinstance(note, dict)]
    user_notes = [note for note in raw_notes if not note.get("system")]
    is_pure_system = not user_notes

    if is_pure_system:
        bucket = "system"
        if not include_system:
            return None, bucket
        selected_notes = raw_notes
        resolvable = False
        resolved = False
        disc_status = "note"
        position = {}
    else:
        resolvable_notes = [note for note in user_notes if note.get("resolvable")]
        resolvable = bool(resolvable_notes)
        resolved = resolvable and all(bool(note.get("resolved")) for note in resolvable_notes)
        if resolvable:
            disc_status = "resolved" if resolved else "open"
            bucket = disc_status
        else:
            disc_status = "note"
            bucket = "notes"
        selected_notes = raw_notes if include_system else user_notes
        position = _position(user_notes[0])

    card = {
        "id": str(raw.get("id") or ""),
        "status": disc_status,
        "resolvable": resolvable,
        "resolved": resolved,
        "individual-note": bool(raw.get("individual_note")),
    }
    if position:
        card["position"] = position
    card["notes"] = [_note_card(note) for note in selected_notes]
    return card, bucket


def _matches_status(card: dict, status_filter: str) -> bool:
    if status_filter == "all":
        return True
    if status_filter == "resolved":
        return card.get("status") == "resolved"
    # Default (open): unresolved discussions and general comments (note), i.e., everything
    # except resolved.
    return card.get("status") != "resolved"


def mr_discussions(
    *,
    profile=None,
    mr="",
    iid="",
    source: str = "",
    status: str = "open",
    include_system: bool = False,
    out: str = "",
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Read MR discussions with filters and counts. Read-only."""
    resolved_mr = _resolve_mr(mr, iid)
    report = _mr_discussions(
        profile=profile,
        mr=resolved_mr,
        source=source,
        status=status,
        include_system=include_system,
        repo=repo,
        project=project,
        gitlab_base=gitlab_base,
        token_env=token_env,
        verify_tls=verify_tls,
        timeout=timeout,
        client=client,
        log=log,
    )
    if out:
        report["out"] = save_json(out, report)
    return report


def _mr_discussions(
    *,
    profile=None,
    mr="",
    source: str = "",
    status: str = "open",
    include_system: bool = False,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    reader = Reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    wanted_status = str(status or "open").strip().lower()
    if wanted_status not in DISCUSSION_STATUSES:
        return reader.refuse(
            f"неизвестный фильтр статуса \"{wanted_status}\": допустимы "
            + ", ".join(DISCUSSION_STATUSES)
        )
    found = find_merge_request(reader, mr, source)
    if "error" in found:
        return reader.refuse(found["error"])

    full = found["mr"]
    card = _mr_card(full)
    iid = card.get("iid")
    base_facts = {
        "merge-request": card,
        "mr-source": found["source"],
        "url": card.get("url"),
    }

    try:
        raw_items, reply, complete = gitlab.merge_request_discussions(
            reader.client, reader.project, iid
        )
    except TransportError as error:
        return reader.refuse(f"обсуждения MR !{iid} не прочитаны: {error}", **base_facts)
    if reply is not None and not reply.ok:
        return reader.refuse(gitlab.explain(reply, f"обсуждения MR !{iid}"), **base_facts)
    if reply is not None and not isinstance(reply.data, list):
        return reader.refuse(f"обсуждения MR !{iid}: GitLab вернул не список", **base_facts)

    counts = {"total": 0, "open": 0, "resolved": 0, "notes": 0, "system": 0}
    shown: list[dict] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        item, bucket = _normalize_discussion(raw, include_system=bool(include_system))
        counts["total"] += 1
        counts[bucket] += 1
        if item is not None and _matches_status(item, wanted_status):
            shown.append(item)

    message = (
        f"MR !{iid} \"{card.get('title') or ''}\": "
        f"показано {len(shown)} (фильтр {wanted_status}); "
        f"всего {counts['total']} "
        f"(open {counts['open']}, resolved {counts['resolved']}, "
        f"notes {counts['notes']}, system {counts['system']})"
        + ("" if complete else " – перечень неполный")
    )
    reader.say(message)
    return reader.report(
        **base_facts,
        status=wanted_status,
        **{"include-system": bool(include_system)},
        complete=bool(complete),
        counts=counts,
        count=len(shown),
        discussions=shown,
        message=message,
    )


def _preview(text: str, limit: int = COMMENT_PREVIEW_LIMIT) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 3].rstrip() + "..."


def _parse_positive_line(value, flag: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ConfigError(f"ключ {flag} должен быть положительным целым числом")
    try:
        number = int(value)
    except (TypeError, ValueError) as error:
        raise ConfigError(f"ключ {flag} должен быть положительным целым числом, а не \"{value}\"") from error
    if number < 1:
        raise ConfigError(f"ключ {flag} должен быть >= 1, получено {number}")
    return number


def _load_comment_body(body: str, body_file: str) -> tuple[str, str]:
    raw_body = "" if body is None else str(body)
    raw_file = "" if body_file is None else str(body_file).strip()
    if raw_body.strip() and raw_file:
        raise ConfigError(
            "передайте текст либо ключом --body, либо файлом --body-file, но не оба сразу"
        )
    if raw_file:
        text = read_text(raw_file).strip()
        if not text:
            raise ConfigError(f"файл комментария {raw_file} пуст")
        return text, f"файл {raw_file}"
    text = raw_body.strip()
    if not text:
        raise ConfigError("текст комментария пуст: передайте --body или --body-file")
    return text, "параметр --body"


def _validate_comment_target(
    *,
    file: str,
    old_path: str,
    line,
    old_line,
    reply_to: str,
    resolve: bool,
    no_fallback: bool,
) -> dict:
    file_path = str(file or "").strip().replace("\\", "/")
    old_file = str(old_path or "").strip().replace("\\", "/")
    reply_id = str(reply_to or "").strip()
    line_num = _parse_positive_line(line, "--line")
    old_line_num = _parse_positive_line(old_line, "--old-line")

    if reply_id and (file_path or old_file or line_num is not None or old_line_num is not None or no_fallback):
        raise ConfigError(
            "ключ --reply-to нельзя совмещать с параметрами inline-позиции (--file, --old-path, --line, --old-line, --no-fallback)"
        )
    if resolve and not reply_id:
        raise ConfigError(
            "ключ --resolve в mr-comment работает только вместе с --reply-to; "
            "отдельно закрыть обсуждение – команда mr-discussion-resolve"
        )
    if old_file and not file_path:
        raise ConfigError("ключ --old-path требует --file")
    if (line_num is not None or old_line_num is not None) and not file_path:
        raise ConfigError("ключи --line и --old-line требуют --file")
    if file_path and line_num is None and old_line_num is None:
        raise ConfigError("для inline-замечания по --file укажите номер строки --line и/или --old-line")
    if no_fallback and not file_path:
        raise ConfigError("ключ --no-fallback имеет смысл только для inline-замечания с --file")

    if reply_id:
        action = "reply"
    elif file_path:
        action = "inline-discussion"
    else:
        action = "discussion"
    return {
        "action": action,
        "file": file_path,
        "old_path": old_file or file_path,
        "line": line_num,
        "old_line": old_line_num,
        "reply_to": reply_id,
        "resolve": bool(resolve),
        "no_fallback": bool(no_fallback),
    }


def _build_diff_position(mr_raw: dict, target: dict) -> tuple[dict | None, str]:
    refs = mr_raw.get("diff_refs") or {}
    missing = [key for key in ("base_sha", "start_sha", "head_sha") if not refs.get(key)]
    if missing:
        return None, (
            f"у MR !{mr_raw.get('iid')} отсутствуют diff_refs ({', '.join(missing)}); "
            "inline-замечание по диффу невозможно"
        )
    position = {
        "position_type": "text",
        "base_sha": refs["base_sha"],
        "start_sha": refs["start_sha"],
        "head_sha": refs["head_sha"],
        "old_path": target["old_path"],
        "new_path": target["file"],
    }
    if target["line"] is not None:
        position["new_line"] = target["line"]
    if target["old_line"] is not None:
        position["old_line"] = target["old_line"]
    return position, ""


def _note_url(mr_url: str, note_id) -> str:
    if mr_url and note_id:
        return f"{mr_url}#note_{note_id}"
    return mr_url or ""


def _first_note_id(discussion: dict | None):
    notes = (discussion or {}).get("notes") or []
    for note in notes:
        if isinstance(note, dict) and note.get("id") is not None:
            return note["id"]
    return None


def _discussion_resolvable_state(raw: dict) -> tuple[bool, bool]:
    item, _ = _normalize_discussion(raw, include_system=False)
    if item is None:
        return False, False
    return bool(item.get("resolvable")), bool(item.get("resolved"))


def mr_comment(
    *,
    profile=None,
    mr="",
    iid="",
    source: str = "",
    body: str = "",
    body_file: str = "",
    file: str = "",
    old_path: str = "",
    line=None,
    old_line=None,
    reply_to: str = "",
    resolve: bool = False,
    no_fallback: bool = False,
    apply: bool = False,
    out: str = "",
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Create an MR discussion (general or inline) or reply to an existing one with optional
    --resolve.
    """
    resolved_mr = _resolve_mr(mr, iid)
    text, body_source = _load_comment_body(body, body_file)
    target = _validate_comment_target(
        file=file,
        old_path=old_path,
        line=line,
        old_line=old_line,
        reply_to=reply_to,
        resolve=resolve,
        no_fallback=no_fallback,
    )
    report = _mr_comment(
        profile=profile,
        mr=resolved_mr,
        source=source,
        text=text,
        body_source=body_source,
        target=target,
        apply=bool(apply),
        repo=repo,
        project=project,
        gitlab_base=gitlab_base,
        token_env=token_env,
        verify_tls=verify_tls,
        timeout=timeout,
        client=client,
        log=log,
    )
    if out:
        report["out"] = save_json(out, report)
    return report


def _mr_comment(
    *,
    profile=None,
    mr="",
    source: str = "",
    text: str,
    body_source: str,
    target: dict,
    apply: bool,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    mode = "apply" if apply else "dry-run"
    action = target["action"]
    reader = Reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    found = find_merge_request(reader, mr, source)
    if "error" in found:
        return reader.refuse(found["error"], mode=mode, action=action)

    full = found["mr"]
    card = _mr_card(full)
    iid = card.get("iid")
    mr_url = card.get("url") or ""
    base_facts = {
        "mode": mode,
        "action": action,
        "merge-request": card,
        "mr-source": found["source"],
        "url": mr_url,
        "body-source": body_source,
        "body-length": len(text),
        "body-preview": _preview(text),
    }

    position = None
    if action == "inline-discussion":
        position, pos_error = _build_diff_position(full, target)
        if pos_error:
            return reader.refuse(pos_error, **base_facts)
        base_facts["position"] = {
            "path": target["file"],
            **({"old-path": target["old_path"]} if target["old_path"] != target["file"] else {}),
            **({"new-line": target["line"]} if target["line"] is not None else {}),
            **({"old-line": target["old_line"]} if target["old_line"] is not None else {}),
        }
        base_facts["fallback-enabled"] = not target["no_fallback"]

    if action == "reply":
        reply_id = target["reply_to"]
        base_facts["discussion-id"] = reply_id
        try:
            existing, disc_reply = gitlab.merge_request_discussion(
                reader.client, reader.project, iid, reply_id
            )
        except TransportError as error:
            return reader.refuse(f"обсуждение {reply_id} MR !{iid} не прочитано: {error}", **base_facts)
        if not disc_reply.ok or existing is None:
            return reader.refuse(
                gitlab.explain(disc_reply, f"обсуждение {reply_id} MR !{iid}"), **base_facts
            )
        resolvable, already_resolved = _discussion_resolvable_state(existing)
        if target["resolve"] and not resolvable:
            return reader.refuse(
                f"обсуждение {reply_id} MR !{iid} не поддерживает разрешение (resolvable: false); "
                "уберите --resolve, чтобы оставить ответ без закрытия",
                **base_facts,
            )
        base_facts["will-resolve"] = bool(target["resolve"])
        if target["resolve"]:
            base_facts["already-resolved"] = already_resolved

    if not apply:
        if action == "reply":
            tail = " и пометить решенным" if target["resolve"] else ""
            message = f"план: ответить в обсуждение {target['reply_to']} MR !{iid}{tail} ({len(text)} симв.)"
        elif action == "inline-discussion":
            line_ref = target["line"] if target["line"] is not None else target["old_line"]
            message = f"план: inline-обсуждение MR !{iid} {target['file']}:{line_ref} ({len(text)} симв.)"
        else:
            message = f"план: общее обсуждение MR !{iid} ({len(text)} симв.)"
        reader.say(message)
        return reader.report(
            **base_facts,
            status="planned",
            message=message,
            needs="передайте --apply для публикации в GitLab",
        )

    if action == "reply":
        reply_id = target["reply_to"]
        try:
            note, note_reply = gitlab.reply_merge_request_discussion(
                reader.client, reader.project, iid, reply_id, text
            )
        except TransportError as error:
            return reader.refuse(f"ответ в обсуждение {reply_id} MR !{iid} не отправлен: {error}", **base_facts)
        if not note_reply.ok or note is None:
            return reader.refuse(
                gitlab.explain(note_reply, f"ответ в обсуждение {reply_id} MR !{iid}"), **base_facts
            )
        note_id = note.get("id")
        posted_facts = {
            **base_facts,
            "placement": "reply",
            "note-id": note_id,
            "url": _note_url(mr_url, note_id),
        }
        if not target["resolve"]:
            message = f"ответ добавлен в обсуждение {reply_id} MR !{iid} (note {note_id})"
            reader.say(message)
            return reader.report(**posted_facts, status="posted", message=message)

        try:
            _, res_reply = gitlab.resolve_merge_request_discussion(
                reader.client, reader.project, iid, reply_id, resolved=True
            )
        except TransportError as error:
            return reader.refuse(
                f"ответ добавлен (note {note_id}), но обсуждение {reply_id} не разрешено: {error}",
                **posted_facts,
                status="partial",
                resolved=False,
                verified=False,
            )
        if not res_reply.ok:
            return reader.refuse(
                f"ответ добавлен (note {note_id}), но "
                + gitlab.explain(res_reply, f"разрешение обсуждения {reply_id} MR !{iid}"),
                **posted_facts,
                status="partial",
                resolved=False,
                verified=False,
            )
        verified = False
        try:
            reloaded, check_reply = gitlab.merge_request_discussion(
                reader.client, reader.project, iid, reply_id
            )
            if check_reply.ok and reloaded is not None:
                _, is_resolved = _discussion_resolvable_state(reloaded)
                verified = bool(is_resolved)
        except TransportError:
            verified = False
        if not verified:
            return reader.refuse(
                f"ответ добавлен (note {note_id}), но перечитывание не подтвердило закрытие обсуждения {reply_id}",
                **posted_facts,
                status="partial",
                resolved=False,
                verified=False,
            )
        message = f"ответ добавлен в обсуждение {reply_id} MR !{iid} (note {note_id}) и обсуждение решено"
        reader.say(message)
        return reader.report(
            **posted_facts,
            status="posted",
            resolved=True,
            verified=True,
            message=message,
        )

    if action == "inline-discussion":
        line_ref = target["line"] if target["line"] is not None else target["old_line"]
        try:
            created, disc_reply = gitlab.create_merge_request_discussion(
                reader.client, reader.project, iid, text, position=position
            )
        except TransportError as error:
            return reader.refuse(
                f"inline-обсуждение MR !{iid} ({target['file']}:{line_ref}) не создано: {error}",
                **base_facts,
            )
        if disc_reply.ok and created is not None:
            disc_id = str(created.get("id") or "")
            note_id = _first_note_id(created)
            message = f"inline-обсуждение создано в MR !{iid} {target['file']}:{line_ref} ({disc_id})"
            reader.say(message)
            return reader.report(
                **{**base_facts, "url": _note_url(mr_url, note_id)},
                status="posted",
                placement="inline",
                **{"discussion-id": disc_id, "note-id": note_id},
                message=message,
            )
        if disc_reply.status == 400 and not target["no_fallback"]:
            reason = gitlab.server_message(disc_reply) or "HTTP 400"
            fallback_body = f"**`{target['file']}:{line_ref}`**\n\n{text}"
            try:
                fb_created, fb_reply = gitlab.create_merge_request_discussion(
                    reader.client, reader.project, iid, fallback_body
                )
            except TransportError as error:
                return reader.refuse(
                    f"inline-позиция отклонена ({reason}), а запасное общее обсуждение не создано: {error}",
                    **base_facts,
                    **{"fallback-reason": reason},
                )
            if not fb_reply.ok or fb_created is None:
                return reader.refuse(
                    f"inline-позиция отклонена ({reason}), и "
                    + gitlab.explain(fb_reply, f"запасное обсуждение MR !{iid}"),
                    **base_facts,
                    **{"fallback-reason": reason},
                )
            disc_id = str(fb_created.get("id") or "")
            note_id = _first_note_id(fb_created)
            warning = (
                f"inline-позиция {target['file']}:{line_ref} отклонена GitLab ({reason}); "
                "опубликовано общим обсуждением"
            )
            message = f"общее обсуждение (fallback) создано в MR !{iid} ({disc_id})"
            reader.say(warning)
            return reader.report(
                **{**base_facts, "url": _note_url(mr_url, note_id)},
                status="posted",
                placement="fallback-general",
                **{
                    "discussion-id": disc_id,
                    "note-id": note_id,
                    "fallback-reason": reason,
                },
                warning=warning,
                message=message,
            )
        return reader.refuse(
            gitlab.explain(disc_reply, f"inline-обсуждение MR !{iid} ({target['file']}:{line_ref})"),
            **base_facts,
        )

    try:
        created, disc_reply = gitlab.create_merge_request_discussion(
            reader.client, reader.project, iid, text
        )
    except TransportError as error:
        return reader.refuse(f"обсуждение MR !{iid} не создано: {error}", **base_facts)
    if not disc_reply.ok or created is None:
        return reader.refuse(gitlab.explain(disc_reply, f"обсуждение MR !{iid}"), **base_facts)
    disc_id = str(created.get("id") or "")
    note_id = _first_note_id(created)
    message = f"общее обсуждение создано в MR !{iid} ({disc_id})"
    reader.say(message)
    return reader.report(
        **{**base_facts, "url": _note_url(mr_url, note_id)},
        status="posted",
        placement="general",
        **{"discussion-id": disc_id, "note-id": note_id},
        message=message,
    )


def _split_ids(values) -> list[str]:
    if values is None:
        return []
    raw_items = [values] if isinstance(values, (str, int, float)) else list(values)
    result: list[str] = []
    seen: set[str] = set()
    for chunk in raw_items:
        for piece in str(chunk or "").split(","):
            item = piece.strip()
            if item and item not in seen:
                seen.add(item)
                result.append(item)
    return result


def _collect_discussions(raw_items: list) -> tuple[dict[str, dict], dict[str, int]]:
    counts = {"total": 0, "open": 0, "resolved": 0, "notes": 0, "system": 0}
    by_id: dict[str, dict] = {}
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        item, bucket = _normalize_discussion(raw, include_system=False)
        counts["total"] += 1
        counts[bucket] += 1
        if item is not None and item.get("id"):
            by_id[item["id"]] = item
    return by_id, counts


def _resolve_item_card(item: dict, *, from_status: str = "", to_status: str = "", why: str = "", error: str = "") -> dict:
    notes = item.get("notes") or []
    first = notes[0] if notes else {}
    card = {
        "id": item.get("id"),
        "author": first.get("author") or "",
        "body": _preview(first.get("body") or "", 160),
    }
    if item.get("position"):
        card["position"] = item["position"]
    if from_status:
        card["from"] = from_status
    if to_status:
        card["to"] = to_status
    if why:
        card["why"] = why
    if error:
        card["error"] = error
    return card


def mr_discussion_resolve(
    *,
    profile=None,
    mr="",
    iid="",
    source: str = "",
    ids=(),
    all_open: bool = False,
    reopen: bool = False,
    apply: bool = False,
    out: str = "",
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Mark MR discussions as resolved or reopen them (--reopen), then re-read."""
    resolved_mr = _resolve_mr(mr, iid)
    wanted_ids = _split_ids(ids)
    if all_open and wanted_ids:
        raise ConfigError("укажите либо --id, либо --all-open, но не оба сразу")
    if not all_open and not wanted_ids:
        raise ConfigError(
            "укажите обсуждения ключом --id или выберите все открытые ключом --all-open"
        )
    if all_open and reopen:
        raise ConfigError(
            "ключ --all-open нельзя совмещать с --reopen: для переоткрытия перечислите нужные --id"
        )
    report = _mr_discussion_resolve(
        profile=profile,
        mr=resolved_mr,
        source=source,
        wanted_ids=wanted_ids,
        all_open=bool(all_open),
        reopen=bool(reopen),
        apply=bool(apply),
        repo=repo,
        project=project,
        gitlab_base=gitlab_base,
        token_env=token_env,
        verify_tls=verify_tls,
        timeout=timeout,
        client=client,
        log=log,
    )
    if out:
        report["out"] = save_json(out, report)
    return report


def _mr_discussion_resolve(
    *,
    profile=None,
    mr="",
    source: str = "",
    wanted_ids: list[str],
    all_open: bool,
    reopen: bool,
    apply: bool,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    mode = "apply" if apply else "dry-run"
    action = "reopen" if reopen else "resolve"
    target_resolved = not reopen
    target_status = "open" if reopen else "resolved"

    reader = Reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    found = find_merge_request(reader, mr, source)
    if "error" in found:
        return reader.refuse(found["error"], mode=mode, action=action)

    full = found["mr"]
    card = _mr_card(full)
    iid = card.get("iid")
    base_facts = {
        "mode": mode,
        "action": action,
        "target-status": target_status,
        "merge-request": card,
        "mr-source": found["source"],
        "url": card.get("url"),
    }

    try:
        raw_items, reply, complete = gitlab.merge_request_discussions(
            reader.client, reader.project, iid
        )
    except TransportError as error:
        return reader.refuse(f"обсуждения MR !{iid} не прочитаны: {error}", **base_facts)
    if reply is not None and not reply.ok:
        return reader.refuse(gitlab.explain(reply, f"обсуждения MR !{iid}"), **base_facts)
    if reply is not None and not isinstance(reply.data, list):
        return reader.refuse(f"обсуждения MR !{iid}: GitLab вернул не список", **base_facts)

    by_id, counts = _collect_discussions(raw_items)
    base_facts["counts"] = counts
    if not complete:
        base_facts["complete"] = False

    changes: list[dict] = []
    unchanged: list[dict] = []
    unknown_ids: list[str] = []
    problems: list[str] = []

    if all_open:
        for item in by_id.values():
            if item.get("status") == "open":
                changes.append(_resolve_item_card(item, from_status="open", to_status="resolved"))
    else:
        for did in wanted_ids:
            item = by_id.get(did)
            if item is None:
                unknown_ids.append(did)
                problems.append(f"обсуждение {did} не найдено в MR !{iid}")
                continue
            if not item.get("resolvable"):
                problems.append(
                    f"обсуждение {did} в MR !{iid} не поддерживает разрешение (обычная заметка)"
                )
                continue
            current_status = "resolved" if item.get("resolved") else "open"
            if bool(item.get("resolved")) == target_resolved:
                why = "уже открыто" if reopen else "уже решено"
                unchanged.append(_resolve_item_card(item, from_status=current_status, why=why))
            else:
                changes.append(
                    _resolve_item_card(item, from_status=current_status, to_status=target_status)
                )

    if not apply:
        verb = "переоткрыть" if reopen else "пометить решенными"
        if problems:
            message = f"MR !{iid}: обнаружены проблемы ({len(problems)}); к изменению {len(changes)}"
            reader.say(message)
            return reader.report(
                ok=False,
                **base_facts,
                status="refused",
                changes=changes,
                unchanged=unchanged,
                **({"unknown-ids": unknown_ids} if unknown_ids else {}),
                problems=problems,
                error=problems[0],
                message=message,
            )
        if not changes:
            message = f"MR !{iid}: менять нечего (уже в нужном состоянии: {len(unchanged)})"
            reader.say(message)
            return reader.report(
                **base_facts,
                status="unchanged",
                changes=[],
                unchanged=unchanged,
                message=message,
            )
        message = f"план MR !{iid}: {verb} {len(changes)} обсуждений (без изменений: {len(unchanged)})"
        reader.say(message)
        return reader.report(
            **base_facts,
            status="planned",
            changes=changes,
            unchanged=unchanged,
            message=message,
            needs="передайте --apply для изменения статуса в GitLab",
        )

    if problems and not changes:
        message = f"MR !{iid}: операции не выполнены – {problems[0]}"
        reader.say(message)
        return reader.report(
            ok=False,
            **base_facts,
            status="failed",
            changed=[],
            unchanged=unchanged,
            failed=[],
            **({"unknown-ids": unknown_ids} if unknown_ids else {}),
            problems=problems,
            error=problems[0],
            verified=False,
            message=message,
        )

    changed: list[dict] = []
    failed: list[dict] = []
    for item in changes:
        did = item["id"]
        try:
            _, put_reply = gitlab.resolve_merge_request_discussion(
                reader.client, reader.project, iid, did, resolved=target_resolved
            )
        except TransportError as error:
            err = f"обсуждение {did}: {error}"
            failed.append({**item, "error": str(error)})
            problems.append(err)
            continue
        if not put_reply.ok:
            err = gitlab.explain(put_reply, f"обсуждение {did} MR !{iid}")
            failed.append({**item, "error": err})
            problems.append(err)
            continue
        changed.append(item)

    verified = True
    counts_after = None
    if changed:
        try:
            after_items, after_reply, _ = gitlab.merge_request_discussions(
                reader.client, reader.project, iid
            )
            if after_reply is not None and not after_reply.ok:
                verified = False
                problems.append(
                    "перечитывание после записи: "
                    + gitlab.explain(after_reply, f"обсуждения MR !{iid}")
                )
            elif after_reply is not None and not isinstance(after_reply.data, list):
                verified = False
                problems.append(f"перечитывание обсуждений MR !{iid}: GitLab вернул не список")
            else:
                after_by_id, counts_after = _collect_discussions(after_items)
                for item in changed:
                    reloaded = after_by_id.get(item["id"])
                    if reloaded is None or bool(reloaded.get("resolved")) != target_resolved:
                        verified = False
                        problems.append(
                            f"перечитывание MR !{iid}: обсуждение {item['id']} не перешло в {target_status}"
                        )
        except TransportError as error:
            verified = False
            problems.append(f"перечитывание после записи MR !{iid}: {error}")

    ok = not failed and not problems and verified
    if not changes and ok:
        status = "unchanged"
    elif ok:
        status = "applied"
    elif changed:
        status = "partial"
    else:
        status = "failed"

    verb_done = "переоткрыто" if reopen else "решено"
    message = (
        f"MR !{iid}: {verb_done} {len(changed)}, без изменений {len(unchanged)}"
        + (f", ошибок {len(failed)}" if failed else "")
        + ("" if verified else " – перечитывание не подтвердило статус")
    )
    reader.say(message)
    extra = {}
    if counts_after is not None:
        extra["counts-after"] = counts_after
    if unknown_ids:
        extra["unknown-ids"] = unknown_ids
    if problems:
        extra["problems"] = problems
        extra["error"] = problems[0]
    return reader.report(
        ok=ok,
        **base_facts,
        status=status,
        changed=changed,
        unchanged=unchanged,
        failed=failed,
        verified=verified,
        message=message,
        **extra,
    )


__all__ = ["DISCUSSION_STATUSES", "mr_comment", "mr_discussion_resolve", "mr_discussions"]

"""Update an existing MR directly via REST (description from file, draft status via --ready)
without git or branch merges.

Unlike the mr step in mr-create and task-close - which only touches open MRs, merges the target
branch, pushes, and re-triggers the pipeline - this command calls PUT merge_requests/<iid>
directly and re-reads the MR to verify the result.

Invariants:

- **Any MR state for descriptions; open only for --ready.** GitLab allows editing descriptions on merged and closed MRs as well as open ones, whereas draft status can only be cleared on an open MR.
- **No git or workflow steps.** Target the MR by IID or branch (defaulting to the current branch if in a matching repo clone) without merging, pushing, or restarting pipelines.
- **Dry-run by default; idempotent with --apply.** Matching fields are skipped so re-running makes no changes.
- **Verify by re-reading.** The outcome compares the re-fetched description against the file and checks the re-fetched `draft` field rather than trusting the PUT response.
- **Block foreign issue keys before writing.** GitLab-Jira integration permanently links and comments on every Jira issue referenced in an MR description. Dry-run warns on foreign keys, and --apply refuses to write them unless explicitly permitted with --allow-keys.
"""

from __future__ import annotations

import difflib

from . import gitlab
from .errors import ConfigError, TransportError
from .gitlabread import Reader
from .httpjson import read_text
from .mrready import wanted_iids

#: Number of changed lines and characters per line to show in dry-run output.
LINES_SHOWN = 3
LINE_SHOWN = 120


def description_text(value) -> str:
    """Normalize description for comparison; GitLab stores \\r\\n line endings, not the text
    itself.
    """
    return str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _short(line: str) -> str:
    return line if len(line) <= LINE_SHOWN else line[: LINE_SHOWN - 3] + "..."


def first_difference(was: str, wanted: str) -> dict:
    """First changed line hunk: starting line number and truncated old/new previews.

    Helps confirm the right file was selected before overwriting the description.
    """
    old, new = was.split("\n"), wanted.split("\n")
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, old_from, old_to, new_from, new_to in matcher.get_opcodes():
        if tag != "equal":
            return {
                "line": old_from + 1,
                "was": [_short(line) for line in old[old_from:old_to][:LINES_SHOWN]],
                "will-be": [_short(line) for line in new[new_from:new_to][:LINES_SHOWN]],
            }
    return {}


def find_merge_request(reader: Reader, mr, source: str) -> dict:
    """Resolve MR by IID or branch: {"mr", "source"} or {"error"}.

    Shared by mr-update and mr-get: uses explicit IID (including "!62" format), otherwise
    --source branch, otherwise the current branch if the working directory is a clone of
    this project.
    """
    iids, bad = wanted_iids(mr)
    if bad:
        return {"error": f"номер MR – число, а \"{bad}\" им не является"}
    if len(iids) > 1:
        return {
            "error": (
                "один вызов – один MR: назовите один номер (сводку по нескольким MR сразу "
                "даёт mr-ready)"
            )
        }
    if iids:
        iid, origin = iids[0], "аргумент --mr"
    else:
        branch = (source or "").strip()
        origin = f"MR ветки {branch}"
        if not branch:
            branch = reader.current_branch()
            origin = f"MR ветки {branch}, текущая ветка каталога {reader.repo}"
        if not branch:
            return {
                "error": (
                    "не указано, чей MR: номер (--mr) или ветка (--source); ветку по "
                    f"умолчанию взять неоткуда – каталог {reader.repo} не клон этого "
                    "проекта либо его голова отцеплена"
                )
            }
        try:
            found = gitlab.merge_requests(reader.client, reader.project, branch, "", strict=True)
        except TransportError as error:
            return {"error": str(error)}
        picked = gitlab.pick_merge_request(found, "")
        if not picked or not picked.get("iid"):
            return {"error": f"у ветки {branch} в проекте {reader.project} нет MR"}
        iid = picked["iid"]
    try:
        card = gitlab.merge_request(reader.client, reader.project, iid, strict=True)
    except TransportError as error:
        return {"error": f"MR !{iid} не прочитан: {error}"}
    if not card:
        return {"error": f"MR !{iid} в проекте {reader.project} не прочитан"}
    return {"mr": card, "source": origin}


#: Explicit note for plan and summary output stating what clearing draft here does NOT do (the
#: reason to use this instead of the mr step with --ready).
BRANCH_UNTOUCHED = "ветка не тронута: целевая ветка не вливалась, конвейер не перезапускался"
BRANCH_KEPT = "ветку не трогает: целевая ветка не вливается, конвейер не перезапускается"


def _undraft_plan(current: dict, named: str) -> dict:
    """Clear draft status: {"title": new_title, "from"} or {"skip"} / {"error"}.

    Because the GitLab MR update REST API does not accept a draft field directly, the prefix
    is stripped from the title using gitlab.undrafted_title, matching server behavior.
    """
    state = str(current.get("state") or "")
    if state != "opened":
        return {
            "error": (
                f"{named} в состоянии \"{state}\": пометку черновика снимают только у "
                "открытого MR"
            )
        }
    if not gitlab.mr_is_draft(current):
        return {"skip": f"{named} и так не черновик"}
    actual = (current.get("title") or "").strip()
    title = gitlab.undrafted_title(current)
    if not title:
        return {
            "error": (
                f"{named} – черновик, а без пометки от заголовка \"{actual}\" ничего не "
                "остаётся: задайте заголовок в GitLab"
            )
        }
    return {"title": title, "from": actual}


def _plan_words(
    named: str, card: dict, mark: dict, title_change: dict, lengths: tuple, reviewers=(),
) -> str:
    """Human-readable edit plan: update title, mark ready, replace description, and/or assign
    reviewer.

    Phrasing for description replacement and ready marking without --title is kept stable
    for downstream callers.
    """
    was, wanted = lengths
    about_text = f"знаков было {was}, станет {wanted}"
    rev_names = ", ".join(item["username"] for item in reviewers or ())
    rev_part = f"назначить ревьюера {rev_names}" if rev_names else ""
    if title_change:
        arrow = f"\"{title_change['from']}\" -> \"{title_change['to']}\""
        action = (
            f"сменить заголовок и снять пометку черновика с {named}"
            if mark else f"сменить заголовок {named}"
        )
        if wanted is not None:
            base = f"{action} ({arrow}) и заменить описание: {about_text}; {BRANCH_KEPT}"
        else:
            base = f"{action}: {arrow}; {BRANCH_KEPT}"
        return f"{base}; {rev_part}" if rev_part else base
    if mark and wanted is not None:
        base = (
            f"снять пометку черновика с {named} (\"{mark['from']}\" -> \"{mark['title']}\") "
            f"и заменить описание: {about_text}; {BRANCH_KEPT}"
        )
        return f"{base}; {rev_part}" if rev_part else base
    if mark:
        base = (
            f"снять пометку черновика с {named}: \"{mark['from']}\" -> \"{mark['title']}\"; "
            + BRANCH_KEPT
        )
        return f"{base}; {rev_part}" if rev_part else base
    if wanted is not None:
        base = f"заменить описание {named}, состояние \"{card['state']}\": {about_text}"
        return f"{base}; {rev_part}" if rev_part else base
    return f"{rev_part} у {named}" if rev_part else f"обновить {named}"


def mr_update(
    *,
    profile=None,
    mr="",
    source: str = "",
    title: str | None = None,
    description_file: str = "",
    ready: bool = False,
    reviewer: str = "",
    apply: bool = False,
    allow_keys: str = "",
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Update MR title, replace description from a file, mark ready from draft, and/or assign a
    reviewer.

    Runs as a dry run by default and never touches git or the branch. Under apply, rejects
    text (title or description) referencing foreign issue keys unless explicitly listed in
    allow_keys.
    """
    path = (description_file or "").strip()
    new_title = ""
    if title is not None:
        new_title = str(title).strip()
        if not new_title:
            raise ConfigError("новый заголовок MR пуст (--title)")
        if "\n" in new_title or "\r" in new_title:
            raise ConfigError("заголовок MR должен быть одной строкой (--title)")
        if ready and gitlab.is_draft(new_title):
            raise ConfigError(
                "конфликт параметров: --ready снимает пометку черновика, а --title содержит "
                "префикс черновика; уберите префикс из --title либо снимите --ready"
            )
    reviewer_spec = (reviewer or "").strip()
    if not path and not ready and not new_title and not reviewer_spec:
        raise ConfigError(
            "нечего менять: описание задаётся файлом UTF-8 (--description-file), заголовок – "
            "ключом --title, пометку черновика снимает --ready, ревьюера назначает --reviewer"
        )
    allowed = gitlab.allowed_keys(allow_keys)
    text = wanted = ""
    if path:
        text = read_text(path)
        wanted = description_text(text)
        if not wanted:
            raise ConfigError(f"файл описания пуст: {path}")
    reader = Reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    facts = {"mode": "apply" if apply else "dry-run"}
    if new_title:
        facts["title"] = new_title
    if path:
        facts.update({"description-file": path, "length": len(text)})
    if ready:
        facts["ready"] = True
    found = find_merge_request(reader, mr, source)
    if "error" in found:
        return reader.refuse(found["error"], **facts)
    current = found["mr"]
    iid = current.get("iid")
    card = gitlab.mr_card(current)
    facts.update({"merge-request": card, "mr-source": found["source"]})
    # MR IIDs overlap across projects and --project defaults to the working directory, so
    # include both title and project in the output to make a wrong target obvious immediately.
    named = f"MR !{iid} \"{card.get('title') or ''}\" проекта {reader.project}"
    actual_title = (current.get("title") or "").strip()

    skipped = []
    mark = {}
    title_change = {}
    target_title = None
    if new_title:
        if ready:
            state = str(current.get("state") or "")
            if state != "opened":
                return reader.refuse(
                    f"{named} в состоянии \"{state}\": пометку черновика снимают только у "
                    "открытого MR",
                    **facts,
                )
            if gitlab.mr_is_draft(current):
                mark = {"title": new_title, "from": actual_title}
                facts["draft-change"] = {"from": True, "to": False}
            else:
                skipped.append(f"{named} и так не черновик")
        if actual_title != new_title:
            title_change = {"from": actual_title, "to": new_title}
            facts["title-change"] = title_change
            target_title = new_title
        else:
            skipped.append(f"заголовок {named} уже совпадает")
            if mark:
                target_title = new_title
    elif ready:
        mark = _undraft_plan(current, named)
        if mark.get("error"):
            return reader.refuse(mark["error"], **facts)
        if mark.get("skip"):
            skipped.append(mark["skip"])
            mark = {}
        else:
            target_title = mark["title"]
            facts["draft-change"] = {"from": True, "to": False}
            facts["title-change"] = {"from": mark["from"], "to": mark["title"]}

    was = description_text(current.get("description"))
    rewrite = bool(path) and was != wanted
    if new_title or path:
        # Detect foreign issue keys in the new title and description, since GitLab-Jira
        # integration links the MR to every referenced issue. Own keys come from the MR branch
        # and the leading key of its current title; keys in --allow-keys are permitted and do
        # not block the update.
        first = gitlab.JIRA_KEY.match(gitlab.ready_title(actual_title).lstrip())
        own = gitlab.jira_keys(str(current.get("source_branch") or "")) + (
            [first.group(1)] if first else []
        )
        check_title = new_title
        check_desc = text if path else ""
        combined = "\n".join(part for part in (check_title, check_desc) if part)
        mentioned = gitlab.mentioned_keys(combined, own=own, projects=reader.profile.projects)
        writing_title = new_title if title_change else ""
        writing_desc = text if rewrite else ""
        writing_combined = "\n".join(part for part in (writing_title, writing_desc) if part)
        written_foreign = (
            gitlab.mentioned_keys(writing_combined, own=own, projects=reader.profile.projects)["foreign"]
            if writing_combined else []
        )
        blocked_write = [key for key in written_foreign if key not in allowed]
        blocked_all = [key for key in mentioned["foreign"] if key not in allowed]
        permitted = [key for key in mentioned["foreign"] if key in allowed]
        if permitted:
            mentioned["allowed"] = permitted
        if any(mentioned.values()):
            facts["description-keys"] = mentioned
        # Abort before any write, including clearing draft status, so partial edits never
        # happen. Text already present on the MR is not rewritten and does not block the run, as
        # integration has already processed it.
        if blocked_write and apply:
            where = gitlab.keys_place(blocked_write, title=writing_title, description=writing_desc)
            return {
                **reader.refuse(gitlab.foreign_keys_refusal(blocked_write, where=where), **facts),
                "status": "blocked",
            }
        where_warn = gitlab.keys_place(blocked_all, title=check_title, description=check_desc)
        warning = gitlab.foreign_keys_warning(
            blocked_all, stops=bool(blocked_write), where=where_warn
        )
        if warning:
            facts["warning"] = warning
            reader.say(f"внимание: {warning}")
    if path and not rewrite:
        skipped.append(f"описание {named} уже совпадает с файлом")
    resolved_reviewers = []
    set_reviewers = []
    if reviewer_spec:
        resolved_reviewers, rev_error = gitlab.resolve_reviewers(reader.client, reviewer_spec)
        if rev_error:
            return reader.refuse(rev_error, **facts)
        facts["reviewers"] = resolved_reviewers
        current_revs = gitlab.mr_reviewers(current)
        current_ids = [item["id"] for item in current_revs if isinstance(item.get("id"), int)]
        wanted_ids = [item["id"] for item in resolved_reviewers]
        if set(current_ids) == set(wanted_ids):
            names = ", ".join(item["username"] for item in resolved_reviewers)
            skipped.append(f"ревьюер {names} уже назначен у {named}")
        else:
            set_reviewers = resolved_reviewers
            facts["reviewer-change"] = {
                "from": [item["username"] for item in current_revs if item.get("username")],
                "to": [item["username"] for item in resolved_reviewers],
            }
    if target_title is None and not rewrite and not set_reviewers:
        return reader.report(**facts, status="skip", message="; ".join(skipped))
    if rewrite:
        facts["difference"] = first_difference(was, wanted)
    lengths = (len(was), len(wanted) if rewrite else None)
    if not apply:
        return reader.report(
            **facts,
            status="planned",
            needs="--apply",
            message="; ".join(
                [_plan_words(named, card, mark, title_change, lengths, set_reviewers)] + skipped
            ),
        )

    what_parts = []
    if title_change:
        what_parts.append("заголовка")
    if mark:
        what_parts.append("пометки черновика")
    if rewrite:
        what_parts.append("описания")
    if set_reviewers:
        what_parts.append("ревьюеров")
    what = " и ".join(what_parts)
    reader.say(f"правка {what} MR !{iid}")
    updated, reply = gitlab.update_merge_request(
        reader.client, reader.project, iid,
        title=target_title,
        description=text if rewrite else None,
        reviewer_ids=[item["id"] for item in set_reviewers] if set_reviewers else None,
    )
    if not updated:
        if len(what_parts) > 1:
            refused = f"не выполнил правку {what}"
        elif title_change:
            refused = "не сменил заголовок"
        elif mark:
            refused = "не снял пометку черновика с"
        elif set_reviewers:
            refused = "не назначил ревьюера"
        else:
            refused = "не заменил описание"
        return reader.refuse(
            f"GitLab {refused} MR !{iid}: " + gitlab.explain(reply, f"MR !{iid}"), **facts
        )
    try:
        fresh = gitlab.merge_request(reader.client, reader.project, iid, strict=True)
    except TransportError as error:
        fresh, why = None, str(error)
    else:
        why = "" if fresh else "карточка не прочитана"
    if not fresh:
        written = (
            f"правка {what} MR !{iid} записана, но не перечитана"
            if (mark or title_change or set_reviewers)
            else f"описание MR !{iid} записано, но не перечитано"
        )
        return {**reader.refuse(f"{written}: {why}", **facts), "status": "mismatch"}
    facts["merge-request"] = gitlab.mr_card(fresh)
    if rewrite and description_text(fresh.get("description")) != wanted:
        return {
            **reader.refuse(
                f"описание MR !{iid} записано, но перечитанное разошлось с файлом {path}",
                **facts,
            ),
            "status": "mismatch",
            "verified": False,
        }
    if target_title is not None:
        stored_title = (fresh.get("title") or "").strip()
        if stored_title != target_title:
            return {
                **reader.refuse(
                    f"заголовок MR !{iid} записан, но перечитанный \"{stored_title}\" "
                    f"разошёлся с ожидаемым \"{target_title}\"",
                    **facts,
                ),
                "status": "mismatch",
                "verified": False,
            }
    # Rely on the server's draft field rather than parsing the title, as draft prefixes vary
    # across GitLab versions.
    if mark and gitlab.mr_is_draft(fresh):
        return {
            **reader.refuse(
                f"GitLab оставил MR !{iid} черновиком и после правки заголовка на "
                f"\"{fresh.get('title')}\": снимите пометку кнопкой Mark as ready или быстрым "
                "действием /ready в комментарии",
                **facts,
            ),
            "status": "mismatch",
            "verified": False,
        }
    if set_reviewers:
        wanted_ids = {item["id"] for item in set_reviewers}
        actual_ids = set(gitlab.mr_reviewer_ids(fresh))
        if actual_ids != wanted_ids:
            return {
                **reader.refuse(
                    f"ревьюер MR !{iid} записан, но перечитанный список ревьюеров не совпал "
                    f"(ожидались id {sorted(wanted_ids)}, получены {sorted(actual_ids)})",
                    **facts,
                ),
                "status": "mismatch",
                "verified": False,
            }
    rev_names = ", ".join(item["username"] for item in set_reviewers)
    if title_change:
        arrow = f"\"{title_change['from']}\" -> \"{title_change['to']}\""
        extra = []
        if mark:
            extra.append("пометка черновика снята")
        if rewrite:
            extra.append("описание заменено")
        if set_reviewers:
            extra.append(f"ревьюер назначен ({rev_names})")
        if not extra:
            done = f"заголовок {named} сменён ({arrow}) и перечитан"
        elif len(extra) == 1:
            done = f"заголовок {named} сменён ({arrow}) и {extra[0]}, всё перечитано"
        else:
            done = (
                f"заголовок {named} сменён ({arrow}), {', '.join(extra[:-1])} и "
                f"{extra[-1]}, всё перечитано"
            )
    elif mark and rewrite and not set_reviewers:
        done = f"пометка черновика снята и описание {named} заменено, всё перечитано"
    elif mark and not rewrite and not set_reviewers:
        done = f"пометка черновика с {named} снята и перечитана"
    elif rewrite and not mark and not set_reviewers:
        done = f"описание {named} заменено и перечитано"
    elif set_reviewers and not mark and not rewrite:
        done = f"ревьюер {rev_names} назначен у {named} и перечитан"
    else:
        done_parts = []
        if mark:
            done_parts.append("пометка черновика снята")
        if rewrite:
            done_parts.append("описание заменено")
        if set_reviewers:
            done_parts.append(f"ревьюер назначен ({rev_names})")
        done = f"{', '.join(done_parts)} у {named}, всё перечитано"
    message = f"{done}: {card['url']}" + (
        f"; {BRANCH_UNTOUCHED}" if (mark or title_change) else ""
    )
    return reader.report(
        **facts,
        status="updated",
        verified=True,
        message="; ".join([message] + skipped),
    )


__all__ = ["description_text", "find_merge_request", "first_difference", "mr_update"]

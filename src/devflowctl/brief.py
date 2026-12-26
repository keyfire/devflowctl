"""Compact report summary: one line per step instead of parsing raw JSON.

Multi-step workflow reports contain dozens of fields (MR/pipeline cards, job summaries with log
tails, issue cards, profile data). This summary surfaces what each step did, its outcome, and
its key ID or link, printing details only on failure while leaving the full payload in JSON
(--json and --report).

Pure formatting over an already-built report with no network calls or GitLab knowledge, allowing
offline unit testing.
"""

from __future__ import annotations

from . import i18n, jira, workflow
from .taskclose import OK_STATUSES, asleep_words, merged_target_words

#: Indentation for step details printed beneath their step line, not in place of it.
INDENT = "    "
#: Column widths for step name and status; the longest values are "pipeline" and "skip-ci".
NAME_WIDTH = 8
STATUS_WIDTH = 8

#: Fields to display for single-step commands (issue-create, doc-new, confluence-publish),
#: ordered from primary to auxiliary; absent fields are omitted.
PLAIN_KEYS = (
    ("error", "ошибка"),
    ("hint", "подсказка"),
    ("status", "состояние"),
    ("message", "сообщение"),
    ("warning", "внимание"),
    ("version-message-ignored", "внимание"),
    ("issue", "задача"),
    ("key", "ключ"),
    ("parent", "родитель"),
    ("url", "адрес"),
    ("page", "страница"),
    ("title", "заголовок"),
    ("section", "раздел"),
    ("version-message", "комментарий версии"),
    ("version", "версия"),
    ("out", "файл"),
    ("next", "дальше"),
)

MODE_WORDS = {"apply": "выполнение", "dry-run": "сухой прогон", "wait": "ожидание"}


# -- issue remote links (issue-get) ----------------------------------------------
#
# Full remote-links lists mix MRs with every commit referencing the issue, inflating output to
# thousands of characters. The brief form counts links by kind and lists only MRs and Confluence
# pages by name, reporting "other" (commits, etc.) as a count only.
#
# task-close and mr-create do not fetch or print remote links (kept strictly in issue-get):
# their issue step checks issue accessibility, and an unguarded extra Jira request in preflight
# would fail the whole workflow on error while cluttering brief output.


def remote_links_brief(cards) -> dict:
    """Summarize issue remote links as {total, by-kind, mr, confluence}.

    Link kind is classified by jira.remote_link_kind (via URL and application). The mr and
    confluence keys are included only when non-empty.
    """
    mr, confluence, other = [], [], 0
    for card in cards or []:
        kind = jira.remote_link_kind(card)
        if kind == "mr":
            mr.append({"title": card.get("title"), "url": card.get("url")})
        elif kind == "confluence":
            confluence.append({"title": card.get("title"), "url": card.get("url")})
        else:
            other += 1
    by_kind = {}
    if mr:
        by_kind["mr"] = len(mr)
    if confluence:
        by_kind["confluence"] = len(confluence)
    if other:
        by_kind["other"] = other
    summary = {"total": len(cards or []), "by-kind": by_kind}
    if mr:
        summary["mr"] = mr
    if confluence:
        summary["confluence"] = confluence
    return summary


def _remote_links_text_lines(summary: dict) -> list:
    """Format remote links summary as text (issue-get --brief): counts by kind followed by
    MR/Confluence entries indented by INDENT.
    """
    if not summary.get("total"):
        return []
    counts = ", ".join(f"{kind} {count}" for kind, count in summary.get("by-kind", {}).items())
    rows = [f"ссылки: {summary['total']} всего" + (f" ({counts})" if counts else "")]
    for kind, title in (("mr", "MR"), ("confluence", "Confluence")):
        for item in summary.get(kind) or []:
            rows.append(INDENT + f"{title}: {_one_line(item.get('title'))} – {item.get('url')}")
    return rows


def lines(report, name: str = "") -> list:
    """Format a report summary as lines; name is the command name (not included in the report
    dict).
    """
    if not isinstance(report, dict):
        return [str(report)]
    if isinstance(report.get("steps"), list):
        rows = _procedure(report, name)
    elif name == "issue-transitions":
        rows = _issue_transitions(report, name)
    elif name == "ci-jobs":
        rows = _ci_jobs(report, name)
    elif name == "ci-pipelines":
        rows = _ci_pipelines(report, name)
    elif name == "ci-registry":
        rows = _ci_registry(report, name)
    elif name == "ci-packages":
        rows = _ci_packages(report, name)
    elif name == "ci-vars":
        rows = _ci_vars(report, name)
    elif name == "ci-runners":
        rows = _ci_runners(report, name)
    elif name in ("ci-run", "ci-retry", "ci-cancel", "ci-play"):
        rows = _ci_action(report, name)
    elif name == "mr-ready":
        rows = _mr_ready(report, name)
    elif name == "mr-list":
        rows = _mr_list(report, name)
    elif name == "issue-search":
        rows = _issue_search(report, name)
    elif name == "issue-comments":
        rows = _issue_comments(report, name)
    elif name == "confluence-search":
        rows = _confluence_search(report, name)
    elif name == "mr-discussions":
        rows = _mr_discussions(report, name)
    elif name == "mr-discussion-resolve":
        rows = _mr_discussion_resolve(report, name)
    elif name == "confluence-attach":
        rows = _attachments(report, name)
    elif name == "confluence-tasks":
        rows = _tasks(report, name)
    elif name == "confluence-comments":
        rows = _comments(report, name)
    elif name == "confluence-comment-resolve":
        rows = _comment_resolve(report, name)
    elif name == "doc-pull":
        rows = _doc_pull(report, name)
    elif name == "doc-check":
        rows = _doc_check(report, name)
    else:
        rows = _plain(report, name)
    # Surface profile parsing warnings/skipped items for any command without hiding them.
    return rows + [
        "внимание (профиль): " + _one_line(warning) for warning in report.get("profile-warnings") or []
    ]


def text(report, name: str = "") -> str:
    """Same summary formatted as a single newline-joined string for printing."""
    return "\n".join(lines(report, name))


# -- multi-step workflow --------------------------------------------------------


def _procedure(report: dict, name: str) -> list:
    rows = [_header(report, name)]
    for step in report.get("steps") or []:
        rows.extend(_step_rows(step, report))
    rows.append(_outcome(report))
    if report.get("hint"):
        label = "hint" if i18n.get_lang() == "en" else "подсказка"
        rows.append(f"{label}: " + _one_line(report["hint"]))
    if report.get("next"):
        rows.append("дальше: " + _one_line(report["next"]))
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


def _header(report: dict, name: str) -> str:
    """Header: command, issue, source branch and target, and run mode."""
    parts = [part for part in (name, report.get("issue") or "") if part]
    branch = report.get("branch") or ""
    if report.get("wait") == "pipeline" and report.get("pipeline-id"):
        parts.append(f"pipeline #{report['pipeline-id']}")
    elif branch:
        parts.append(f"{branch} -> {report.get('target') or ''}".strip())
    mode = MODE_WORDS.get(report.get("mode") or "", report.get("mode") or "")
    if mode:
        parts.append(mode)
    return " · ".join(parts)


def _outcome(report: dict) -> str:
    stopped = report.get("stopped-at")
    if report.get("ok"):
        if report.get("pending"):
            budget = report.get("mcp-wait-budget")
            cap = f" (лимит MCP {budget} с)" if budget else ""
            if stopped:
                return f"итог: ok, ожидание продолжается на шаге {stopped}{cap}"
            return f"итог: ok, ожидание продолжается{cap}"
        return "итог: ok"
    if stopped and report.get("interrupted"):
        # A cancelled run is not a failure stop: the reason goes into the outcome and follow-up
        # guidance into the next-step line.
        return f"итог: прогон снят ({report['interrupted']}) на шаге {stopped}"
    return f"итог: остановлено на шаге {stopped}" if stopped else "итог: не ok"


def _step_rows(step: dict, report: dict) -> list:
    status = str(step.get("status") or "")
    head = f"{str(step.get('step') or ''):<{NAME_WIDTH}} {status:<{STATUS_WIDTH}} "
    message = _one_line(step.get("message"))
    fact = _fact(step, report)
    passed = status in OK_STATUSES
    tail = (
        _jobs(step, passed) + _poll_failures_row(step) + _target_jobs_error_row(step)
        + _post_check_row(step)
    )
    if not fact:
        # When no metric/ID applies, fall back to the step message: truncated for passed steps,
        # full text for failed/pending steps.
        shown = _short(message, 100) if passed else message
        return [head + shown] + _warning_row(step, shown) + tail
    rows = [head + fact]
    shown = ""
    if not passed and message:
        rows.append(INDENT + message)
        shown = message
    return rows + _warning_row(step, shown) + tail


def _warning_row(step: dict, shown: str) -> list:
    """Emit step warnings on their own line even for passed steps (whose summary line shows only
    the outcome fact, which would otherwise hide warnings like foreign issue keys in MR
    descriptions or cleared resolutions), unless the already-printed step message includes
    it.
    """
    warning = _one_line(step.get("warning"))
    if not warning or warning in shown:
        return []
    return [INDENT + "внимание: " + warning]


def _poll_failures_row(step: dict) -> list:
    """Report polling failures on a separate line when present, even on passed steps, to surface
    transient network recovery; server-errors (5xx responses, counted separately from
    network errors) are appended to the same line only when non-zero.
    """
    failures = step.get("poll-failures")
    if not failures:
        return []
    server_errors = failures.get("server-errors")
    return [
        INDENT + f"сбоев опроса: {failures.get('total')} "
        f"(подряд не больше {failures.get('max-consecutive')})"
        + (f", ответов сервера 5xx: {server_errors}" if server_errors else "")
    ]


def _target_jobs_error_row(step: dict) -> list:
    """List target-branch pipeline jobs that failed to load after merge on a separate line even
    when the merge step is ok (status reflects the merge itself), so incomplete post-merge
    verification stays visible.
    """
    error = step.get("target-jobs-error")
    return [INDENT + f"джобы целевой ветки: {error}"] if error else []


def _post_check_row(step: dict) -> list:
    """Emit post-merge verification failures on a separate line even when the merge step has status
    ok (the merge succeeded, verification is an extra check), preventing failed verification
    from being silently hidden behind the merge-commit summary line.
    """
    check = step.get("post-check")
    if not isinstance(check, dict) or check.get("ok") is not False:
        return []
    return [INDENT + f"проверка после слияния: {check.get('reason')}"]


def _fact(step: dict, report: dict) -> str:
    """Primary step identifier or link: MR IID, pipeline ID, or merge commit."""
    name = step.get("step")
    if name == "issue":
        card = step.get("issue") or {}
        if card.get("key"):
            return f"{card['key']} \"{_short(card.get('summary'), 40)}\" – {card.get('status')}"
    if name == "mr":
        card = step.get("merge-request") or {}
        if card.get("iid"):
            parts = (
                f"MR !{card['iid']}",
                card.get("state") or "",
                "черновик" if card.get("draft") else "",
                card.get("url"),
            )
            # Merged-in target branch is a primary step outcome (it changes the branch HEAD), so
            # keep it in the passed-step summary line rather than omitting it.
            merged_target = merged_target_words(step, report.get("target") or "")
            return " ".join(part for part in parts if part) + (
                f"; {merged_target}" if merged_target else ""
            )
    if name == "pipeline":
        pipeline = step.get("pipeline") or {}
        if pipeline.get("id"):
            total = (step.get("jobs") or {}).get("total")
            return (
                f"конвейер {pipeline['id']} {pipeline.get('status')}"
                + (f", джоб {total}" if total else "")
                + _waiting_words(step)
            )
    if name == "merge":
        commit = step.get("merge-commit") or ""
        if commit:
            fact = f"merge-коммит {commit[:8]}"
            if report.get("target"):
                fact += f" в {report['target']}"
            if step.get("skip-ci"):
                fact += " [skip ci]"
            # Place the merge-status wait info immediately after the commit and state what was
            # waited on (GitLab computing detailed_merge_status), so it is not misread as
            # skipping the target-branch pipeline check.
            fact += _waiting_words(step, "слияния ждали")
            target = step.get("target-pipeline") or {}
            if target.get("id"):
                fact += (
                    f"; конвейер {report.get('target') or 'целевой ветки'} {target['id']} "
                    f"{target.get('status')}"
                )
                if step.get("target-waited") is not None:
                    fact += f", ждали {step['target-waited']} с"
                    asleep = asleep_words(step.get("target-slept"), lead="")
                    fact += f" ({asleep})" if asleep else ""
            return fact
    if name == "jira":
        card = step.get("issue") or {}
        if card.get("status"):
            # Show the full workflow transition chain rather than just the final status so
            # origin and stopping point remain clear.
            hops = step.get("hops") or []
            fact = f"статус \"{card['status']}\""
            if len(hops) > 1:
                chain = [str(hops[0].get("from"))] + [str(hop.get("to")) for hop in hops]
                fact += " (" + " → ".join(chain) + ")"
            return fact + _subtasks_words(step)
    if name == "wait":
        return _wait_fact(step)
    if name == "push":
        return _push_fact(step, report)
    return ""


def _subtasks_words(step: dict) -> str:
    """Format workflow subtasks for the jira step: both closed by the command and waited on.

    Waiting for manually deleted subtasks can take minutes, so the line lists which ones
    were waited on and for how long.
    """
    parts = []
    # Dry-run plan: passed steps only show facts, so state explicitly here that --apply will
    # close or wait for subtasks.
    for key, words in (
        ("subtasks-to-close", "закрыть подзадачи процесса"),
        ("subtasks-to-wait", "дождаться удаления подзадач процесса"),
    ):
        planned = [str(item.get("key")) for item in step.get(key) or []]
        if planned:
            parts.append(f"{words}: " + ", ".join(planned))
    closed = [str(item.get("key")) for item in step.get("subtasks-closed") or []]
    if closed:
        parts.append("закрыты подзадачи процесса: " + ", ".join(closed))
    waves = step.get("subtasks-waits") or []
    gone = [
        str(card.get("key"))
        for wave in waves for card in wave.get("subtasks") or [] if card.get("gone")
    ]
    if gone:
        waited = sum(int(wave.get("waited") or 0) for wave in waves)
        parts.append(f"дождались подзадач процесса: {', '.join(gone)}, ждали {waited} с")
    # Subtasks created upon entering the final workflow status are not waited on, but still need
    # to be deleted.
    left = [str(item.get("key")) for item in step.get("subtasks-left") or []]
    if left:
        parts.append("открыты подзадачи процесса, их удаляет человек: " + ", ".join(left))
    return "".join(f"; {part}" for part in parts)


def _push_fact(step: dict, report: dict) -> str:
    """Format record push as one line: commit SHA and the target-branch HEAD it was pushed onto."""
    commit = step.get("commit") or {}
    if not commit.get("sha"):
        return ""
    target = report.get("target") or ""
    if step.get("pushed") and step.get("status") == "ok":
        carried = step.get("carried") or {}
        if carried.get("from"):
            # Highlight rebase onto a newer HEAD: the pushed commit is a new copy replayed on
            # top of an advanced target branch, not the original local commit.
            return (
                f"перенесён {carried['from'][:8]} -> {commit['sha'][:8]} и запушен в {target}"
            ).rstrip()
        return f"запушен {commit['sha'][:8]} в {target}".rstrip()
    if step.get("status") == "done":
        return f"HEAD {commit['sha'][:8]} уже в {target} – пушить нечего"
    head = (step.get("target-head") or {}).get("sha") or ""
    return (
        f"коммит {commit['sha'][:8]} \"{_short(commit.get('title'), 50)}\""
        + (f" поверх {target} {head[:8]}" if head else "")
    )


#: Format wait duration and poll count uniformly across all waiting steps and brief views (CLI
#: and elemctl), including zero waits, so readers can tell whether a run stalled or progressed
#: without misreading zero wait as skipped. asleep is host sleep time (slept field, excluded
#: from waited), appended when non-zero.
WAIT_WORDS = {
    "ready": "{verb} 0 с",
    "waited": "{verb} {waited} с (тактов: {ticks}{asleep})",
    "expired": "предел исчерпан, {verb} {waited} с (тактов: {ticks}{asleep})",
}


def _waiting_words(step: dict, verb: str = "ждали") -> str:
    """Wait-summary suffix for a step line; returns empty if the step did not report wait stats.

    verb disambiguates what was waited on when a step has multiple waits (e.g., merge wait
    vs. target-branch pipeline wait).
    """
    words = WAIT_WORDS.get(str(step.get("wait-outcome") or ""))
    if not words:
        return ""
    return ", " + words.format(
        verb=verb, waited=step.get("waited") or 0, ticks=step.get("ticks") or 0,
        asleep=asleep_words(step.get("slept")),
    )


def _wait_fact(step: dict) -> str:
    """Format a wait step outcome on one line: what was waited on, result, and elapsed duration.

    Elapsed wait time is always printed even on success so readers can tell whether the run
    stalled or progressed.
    """
    spent = _waiting_words(step)
    if step.get("wait") == "merged":
        card = step.get("merge-request") or {}
        if not card.get("iid"):
            return ""
        merger = step.get("merged-by") or {}
        who = ""
        if merger.get("username"):
            who = f", влил {merger['username']}"
        return f"MR !{card['iid']} {card.get('state') or ''}{who}{spent}".replace("  ", " ")
    if step.get("wait") == "target-free":
        pipeline = step.get("target-pipeline") or {}
        active = step.get("active-merge-requests", step.get("open-merge-requests")) or []
        holders = []
        if pipeline.get("id") and step.get("target-pipeline-active", True):
            holders.append(f"конвейер {pipeline['id']} {pipeline.get('status')}")
        if active:
            holders.append("активные MR " + ", ".join(f"!{item.get('iid')}" for item in active))
        if holders:
            return "занята – " + ", ".join(holders) + spent
        return ("свободна" if step.get("status") in OK_STATUSES else "состояние неизвестно") + spent
    if step.get("wait") == "pipeline":
        pipeline = step.get("pipeline") or {}
        ident = pipeline.get("id") or step.get("pipeline-id")
        if not ident:
            return ""
        status_word = pipeline.get("status") or ""
        total = (step.get("jobs") or {}).get("total")
        fact = f"конвейер {ident}" + (f" {status_word}" if status_word else "")
        if total:
            fact += f", джоб {total}"
        return fact + spent
    if step.get("wait") == "mr-pipelines":
        if step.get("ci") == "disabled":
            return "CI у проекта выключен – конвейеров MR нет"
        running = step.get("running") or []
        if running:
            return "идут конвейеры MR: " + _mr_pipelines(running, status=False) + spent
        waited = step.get("waited-for") or []
        if waited:
            return "дождались: " + _mr_pipelines(waited, status=True) + spent
        return "конвейеров MR не идёт" + spent
    return ""


def _mr_pipelines(cards, *, status: bool) -> str:
    """Format MR pipelines on one line: pipeline ID, MR author/owner, and outcome when completed.
    """
    words = []
    for card in cards:
        whose = f" !{card['merge-request']}" if card.get("merge-request") else ""
        words.append(
            f"{card.get('id')}{whose}" + (f" {card.get('status')}" if status else "")
        )
    return ", ".join(words)


def _jobs(step: dict, passed: bool) -> list:
    """One line per failed job; full log tails remain in JSON."""
    if passed:
        return []
    rows = []
    for key in ("failed-jobs", "target-failed-jobs"):
        for job in step.get(key) or []:
            reason = job.get("failure-reason") or "без указанной причины"
            rows.append(
                INDENT
                + " ".join(
                    part
                    for part in (
                        f"джоба {job.get('name')} ({job.get('stage')}):",
                        reason,
                        job.get("url"),
                    )
                    if part
                )
            )
    return rows


# -- single-step commands --------------------------------------------------------


def _plain(report: dict, name: str) -> list:
    """Summary for stepless command reports: verdict, mode, and key output fields."""
    verdict = "ok" if report.get("ok") else "не ok"
    mode = MODE_WORDS.get(report.get("mode") or "", "")
    rows = [" · ".join(part for part in (name, verdict, mode) if part)]
    for key, title in PLAIN_KEYS:
        value = report.get(key)
        if isinstance(value, dict):
            value = value.get("key") or value.get("id") or value.get("url")
        if value in (None, "", [], {}):
            continue
        if key == "hint":
            label = "hint" if i18n.get_lang() == "en" else title
        elif key == "version-message-ignored":
            label = i18n.t("publish.version-message-ignored-label")
        else:
            label = title
        rows.append(f"{label}: {_one_line(value)}")
    if isinstance(report.get("attachments"), list) and report["attachments"]:
        rows.append(f"вложения: {len(report['attachments'])}")
        for item in report["attachments"]:
            if not isinstance(item, dict):
                continue
            fname = _one_line(item.get("filename") or item.get("title") or item.get("id"))
            meta = []
            if item.get("size") is not None:
                meta.append(f"{item['size']} Б")
            if item.get("id"):
                meta.append(f"id {item['id']}")
            rows.append(INDENT + fname + (f" ({', '.join(meta)})" if meta else ""))
    if isinstance(report.get("downloaded-attachments"), list):
        downloaded = report["downloaded-attachments"]
        rows.append(f"скачано вложений: {len(downloaded)}")
        for item in downloaded:
            if not isinstance(item, dict):
                continue
            rows.append(
                INDENT + f"{item.get('path')} ({item.get('size', 0)} Б)"
            )
    if report.get("format"):
        rows.append(f"формат: {report['format']}")
    if report.get("from-version") is not None and report.get("to-version") is not None:
        state = (
            f"+{report.get('added-lines', 0)}/-{report.get('removed-lines', 0)}"
            if report.get("changed")
            else "без изменений"
        )
        rows.append(
            f"сравнение версий: v{report['from-version']} -> v{report['to-version']} ({state})"
        )
    if isinstance(report.get("remote-links"), list):
        rows.extend(_remote_links_text_lines(remote_links_brief(report["remote-links"])))
    if isinstance(report.get("custom-fields"), dict) and report["custom-fields"]:
        rows.append(f"пользовательские поля: {len(report['custom-fields'])}")
    if isinstance(report.get("editmeta"), list):
        settable = sum(1 for item in report["editmeta"] if isinstance(item, dict) and item.get("settable"))
        rows.append(f"экран редактирования: {len(report['editmeta'])} (записываемых: {settable})")
    if isinstance(report.get("comments"), list):
        rows.append(f"комментарии: {len(report['comments'])}")
    if isinstance(report.get("title-change"), dict):
        tc = report["title-change"]
        if tc.get("from") is not None and tc.get("to") is not None:
            rows.append(f"смена заголовка: \"{_one_line(tc['from'])}\" -> \"{_one_line(tc['to'])}\"")
    rows.extend(_moved_rows(report))
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


#: Format the kept flag in words: whether the field value persisted after the transition.
KEPT_WORDS = {True: "сохранено", False: "не сохранилось"}


def _moved_rows(report: dict) -> list:
    """issue-update: transition screen fields and resolution, noting whether values were kept.

    The message line reports old/new status, while these lines show submitted transition
    fields (matching elemctl update_answer) or allowed values for missing fields in dry-run
    plans.
    """
    rows = []
    for item in report.get("transition-fields") or []:
        if "kept" in item:
            rows.append(
                f"поле перехода: {item.get('name')} = {_one_line(item.get('sent'))} – "
                + KEPT_WORDS[bool(item["kept"])]
            )
    resolution = report.get("resolution")
    if isinstance(resolution, dict) and "kept" in resolution:
        row = (
            f"решение: {_one_line(resolution.get('sent'))} – "
            + KEPT_WORDS[bool(resolution["kept"])]
        )
        if not resolution["kept"]:
            stored = resolution.get("stored")
            row += f", в задаче решение {stored}" if stored else ", в задаче решения нет"
        rows.append(row)
    if report.get("missing-fields"):
        rows.append("недостающие поля: " + workflow.missing_words(report["missing-fields"]))
    if report.get("open-subtasks"):
        rows.append("открытые подзадачи: " + workflow.subtask_words(report["open-subtasks"]))
    return rows


def _issue_transitions(report: dict, name: str) -> list:
    """Jira transitions summary: open subtasks, transitions, and required screen fields."""
    if not report.get("ok"):
        return _plain(report, name)
    open_subtasks = report.get("open-subtasks") or []
    head = [name, "ok", report.get("issue") or ""]
    if report.get("status"):
        head.append(f"статус: {report['status']}")
    if open_subtasks:
        head.append(f"открытых подзадач: {len(open_subtasks)}")
    rows = [" · ".join(str(part) for part in head if part)]
    if open_subtasks:
        rows.append(f"открытые подзадачи ({len(open_subtasks)}):")
        for sub in open_subtasks:
            rows.append(
                f"{INDENT}{sub.get('key')} \"{_one_line(sub.get('summary'))}\" ({sub.get('status')})"
            )
    transitions = report.get("transitions") or []
    if not transitions:
        rows.append("доступных переходов нет")
    for item in transitions:
        closing = " [закрывающий]" if item.get("closing") else ""
        sub_warn = (
            f" (открыты подзадачи: {', '.join(item['open-subtasks'])})"
            if item.get("open-subtasks") else ""
        )
        rows.append(f"{item.get('id')} {item.get('name')} → {item.get('to')}{closing}{sub_warn}")
        for req in item.get("required-fields") or []:
            meta_parts = [str(req.get("id") or "")]
            if req.get("type"):
                kind = str(req["type"])
                if req.get("items"):
                    kind += f"[{req['items']}]"
                meta_parts.append(kind)
            if req.get("source") == "profile":
                meta_parts.append("профиль")
            if req.get("on-screen") is False:
                meta_parts.append("нет на экране")
            allowed_note = ""
            if req.get("allowed"):
                shown = ", ".join(str(v) for v in req["allowed"])
                total = req.get("allowed-total") or len(req["allowed"])
                allowed_note = (
                    f" – допустимые (последние {len(req['allowed'])} из {total}): {shown}"
                    if total > len(req["allowed"]) else f" – допустимые: {shown}"
                )
            rows.append(
                f"{INDENT}обязательно: \"{req.get('name')}\" ({', '.join(p for p in meta_parts if p)})"
                + allowed_note
            )
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


# -- ci-jobs: read-only status, not a workflow ----------------------------------
#
# ci-jobs has no "steps"; the brief summary answers "running or green" with a one-line pipeline
# status header (avoiding the JSON message verdict so failed jobs are not listed twice) followed
# by one line per job (name, status, duration, plus job ID for ci-trace on failures). The full
# report (--json, without --brief) is unchanged.

#: Job duration rounding for display lines: whole seconds, no fractions.
DURATION_UNIT = "с"


def _ci_jobs(report: dict, name: str) -> list:
    if not report.get("ok"):
        return _plain(report, name)
    pipeline = report.get("pipeline") or {}
    header = (
        f"пайплайн {pipeline.get('id')}: {pipeline.get('status')}"
        if pipeline
        else (report.get("message") or "")
    )
    rows = [" · ".join(part for part in (name, header) if part)]
    jobs = report.get("jobs") or []
    if not jobs:
        rows.append("упавших джоб нет" if report.get("failed-only") else "джоб нет")
        return rows
    return rows + [_job_row(job) for job in jobs]


def _job_row(job: dict) -> str:
    """Format a single job on one line; failed jobs also include their job ID for ci-trace."""
    name = job.get("name") or "?"
    status = str(job.get("status") or "?")
    row = f"{name} – {status} – {_duration(job.get('duration'))}"
    if status == "failed" and job.get("id"):
        row += f" – ci-trace --job {job['id']}"
    return row


def _duration(value) -> str:
    """Format job duration as a string, returning "?" while the job is unfinished (duration is
    None).
    """
    if value in (None, ""):
        return "?"
    try:
        return f"{int(round(float(value)))}{DURATION_UNIT}"
    except (TypeError, ValueError):
        return str(value)


def _ci_pipelines(report: dict, name: str) -> list:
    """Pipeline list summary: filter header followed by one line per pipeline."""
    if not report.get("ok"):
        return _plain(report, name)
    filters = report.get("filters") or {}
    filter_parts = []
    if filters.get("mr") is not None:
        filter_parts.append(f"MR !{filters['mr']}")
    for key in ("ref", "status", "source", "sha"):
        if filters.get(key):
            filter_parts.append(f"{key}={filters[key]}")
    pipelines = report.get("pipelines") or []
    count = report.get("count", len(pipelines))
    head = [name, "ok"]
    if filter_parts:
        head.append(", ".join(filter_parts))
    head.append(f"всего: {count}")
    rows = [" · ".join(part for part in head if part)]
    if not pipelines:
        rows.append("конвейеров нет")
    else:
        for item in pipelines:
            sha = str(item.get("sha") or "")[:8]
            parts = [
                f"#{item.get('id')}",
                str(item.get("status") or "?"),
                str(item.get("ref") or ""),
                str(item.get("source") or ""),
                sha,
                str(item.get("url") or ""),
            ]
            rows.append(" – ".join(part for part in parts if part))
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


REGISTRY_BRIEF_TAGS_LIMIT = 8
REGISTRY_ANSWER_TAGS_LIMIT = 20


def _ci_registry(report: dict, name: str) -> list:
    """Container Registry summary: repositories or tags of the selected repository, one per line.
    """
    if not report.get("ok"):
        return _plain(report, name)
    filters = report.get("filters") or {}
    if "repository-id" in report:
        tags = report.get("tags") or []
        count = report.get("count", len(tags))
        head = [name, "ok", f"репозиторий #{report['repository-id']}"]
        if filters.get("tag"):
            head.append(f"tag={filters['tag']}")
        head.append(f"тегов: {count}")
        rows = [" · ".join(part for part in head if part)]
        if not tags:
            rows.append("тегов нет")
        else:
            for item in tags:
                where = item.get("location") or item.get("path") or ""
                parts = [str(item.get("name") or "?"), str(where)]
                rows.append(" – ".join(part for part in parts if part))
    else:
        repos = report.get("repositories") or []
        count = report.get("count", len(repos))
        filter_parts = [
            f"{key}={filters[key]}" for key in ("name", "tag") if filters.get(key)
        ]
        head = [name, "ok"]
        if filter_parts:
            head.append(", ".join(filter_parts))
        head.append(f"всего: {count}")
        rows = [" · ".join(part for part in head if part)]
        if not repos:
            rows.append("репозиториев нет")
        else:
            for item in repos:
                parts = [
                    f"#{item.get('id')}",
                    str(item.get("path") or item.get("name") or "?"),
                ]
                if item.get("tags-count") is not None:
                    parts.append(f"тегов: {item['tags-count']}")
                if item.get("location"):
                    parts.append(str(item["location"]))
                rows.append(" – ".join(part for part in parts if part))
                if isinstance(item.get("tags"), list) and item["tags"]:
                    tag_names = [str(t.get("name") or "?") for t in item["tags"]]
                    shown = ", ".join(tag_names[:REGISTRY_BRIEF_TAGS_LIMIT])
                    more = len(tag_names) - REGISTRY_BRIEF_TAGS_LIMIT
                    tail = f" (+{more} ещё)" if more > 0 else ""
                    rows.append(INDENT + "теги: " + shown + tail)
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


def _ci_packages(report: dict, name: str) -> list:
    """ci-packages summary: package list, package files, file download, or file deletion."""
    if not report.get("ok"):
        return _plain(report, name)
    action = report.get("action") or ""
    pkg_id = report.get("package-id")
    if action == "files":
        files = report.get("files") or []
        head = [name, "ok", f"пакет #{pkg_id}", f"файлов: {report.get('count', len(files))}"]
        rows = [" · ".join(head)]
        if not files:
            rows.append("файлов нет")
        else:
            for item in files:
                parts = [f"#{item.get('id')}", str(item.get("file-name") or "?")]
                if item.get("size") is not None:
                    parts.append(f"{item['size']} байт")
                if item.get("sha256"):
                    parts.append(f"sha256={str(item['sha256'])[:12]}")
                rows.append(" – ".join(parts))
        if report.get("report-file"):
            rows.append("отчёт: " + str(report["report-file"]))
        return rows
    if action == "download":
        head = [name, "ok", f"пакет #{pkg_id}", "download"]
        rows = [" · ".join(head)]
        sha = str(report.get("sha256") or "")[:12]
        rows.append(
            f"{report.get('file-name')} -> {report.get('out')} "
            f"({report.get('bytes', 0)} байт" + (f", sha256={sha}" if sha else "") + ")"
        )
        if report.get("report-file"):
            rows.append("отчёт: " + str(report["report-file"]))
        return rows
    if action == "delete-file":
        mode = MODE_WORDS.get(report.get("mode") or "", report.get("mode") or "")
        head = [part for part in (name, "ok", mode, f"пакет #{pkg_id}") if part]
        rows = [" · ".join(head)]
        if report.get("message"):
            rows.append(_one_line(report["message"]))
        if report.get("needs"):
            rows.append(f"нужен ключ: {report['needs']}")
        if report.get("report-file"):
            rows.append("отчёт: " + str(report["report-file"]))
        return rows
    packages = report.get("packages") or []
    filters = report.get("filters") or {}
    filter_parts = [f"{k}={v}" for k, v in filters.items() if v]
    head = [name, "ok"]
    if filter_parts:
        head.append(", ".join(filter_parts))
    head.append(f"всего: {report.get('count', len(packages))}")
    rows = [" · ".join(head)]
    if not packages:
        rows.append("пакетов нет")
    else:
        for item in packages:
            parts = [
                f"#{item.get('id')}",
                str(item.get("type") or ""),
                f"{item.get('name') or ''} {item.get('version') or ''}".strip(),
            ]
            rows.append(" – ".join(part for part in parts if part))
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


def _ci_vars(report: dict, name: str) -> list:
    """Line-by-line ci-vars summary: variable metadata only, without values."""
    if not report.get("ok"):
        return _plain(report, name)
    filters = report.get("filters") or {}
    filter_parts = [f"{k}={v}" for k, v in filters.items() if v]
    variables = report.get("variables") or []
    head = [name, "ok"]
    if filter_parts:
        head.append(", ".join(filter_parts))
    head.append(f"всего: {report.get('count', len(variables))}")
    rows = [" · ".join(head)]
    if not variables:
        rows.append("переменных нет")
    else:
        for item in variables:
            flags = [
                flag for flag in ("protected", "masked", "raw")
                if item.get(flag)
            ]
            parts = [
                str(item.get("key") or "?"),
                str(item.get("variable-type") or "env_var"),
                f"scope={item.get('environment-scope') or '*'}",
            ]
            if flags:
                parts.append(", ".join(flags))
            if item.get("description"):
                parts.append(_short(item["description"], 60))
            rows.append(" – ".join(parts))
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


def _ci_runners(report: dict, name: str) -> list:
    """Line-by-line ci-runners summary: ID, status, description, type, flags, and tags."""
    if not report.get("ok"):
        return _plain(report, name)
    filters = report.get("filters") or {}
    filter_parts = []
    if filters.get("status"):
        filter_parts.append(f"status={filters['status']}")
    if "paused" in filters and filters["paused"] is not None:
        filter_parts.append(f"paused={str(filters['paused']).lower()}")
    if filters.get("tag"):
        tags_val = filters["tag"]
        filter_parts.append(
            "tag=" + (",".join(tags_val) if isinstance(tags_val, list) else str(tags_val))
        )
    runners = report.get("runners") or []
    head = [name, "ok"]
    if filter_parts:
        head.append(", ".join(filter_parts))
    head.append(f"всего: {report.get('count', len(runners))}")
    rows = [" · ".join(head)]
    if not runners:
        rows.append("раннеров нет")
    else:
        for item in runners:
            parts = [
                f"#{item.get('id')}",
                str(item.get("status") or ("online" if item.get("online") else "offline")),
                _short(item.get("description") or "", 60),
                str(item.get("runner-type") or ""),
            ]
            if item.get("paused"):
                parts.append("paused")
            if item.get("is-shared"):
                parts.append("shared")
            tag_list = item.get("tag-list")
            if isinstance(tag_list, list) and tag_list:
                parts.append("tags: " + ", ".join(str(t) for t in tag_list))
            rows.append(" – ".join(part for part in parts if part))
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


def _ci_action(report: dict, name: str) -> list:
    """Summary for mutating CI commands (ci-run, ci-retry, ci-cancel, ci-play)."""
    if not report.get("ok"):
        return _plain(report, name)
    mode = MODE_WORDS.get(report.get("mode") or "", report.get("mode") or "")
    rows = [" · ".join(part for part in (name, "ok", mode) if part)]
    if report.get("message"):
        rows.append(_one_line(report["message"]))
    if report.get("id") is not None:
        status_word = f" ({report['status']})" if report.get("status") else ""
        ref_word = f" [{report['ref']}]" if report.get("ref") else ""
        rows.append(f"результат: #{report['id']}{status_word}{ref_word}")
    if report.get("web-url") or report.get("url"):
        rows.append(f"адрес: {report.get('web-url') or report.get('url')}")
    keys = report.get("variable-keys") or []
    if keys:
        rows.append("переменные: " + ", ".join(str(k) for k in keys))
    if report.get("needs"):
        rows.append(f"нужен ключ: {report['needs']}")
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


def ci_registry_answer(report, name: str = "") -> dict:
    """Brief ci-registry response for the elemctl/MCP surface."""
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return dict(report)
    answer = _kept(
        report,
        KEEP_ALWAYS + ("project", "repository-id", "filters", "count", "report-file"),
    )
    if isinstance(report.get("tags"), list):
        answer["tags"] = [
            {key: item.get(key) for key in ("name", "location") if item.get(key)}
            for item in report["tags"]
        ]
    elif isinstance(report.get("repositories"), list):
        compact_repos = []
        for item in report["repositories"]:
            card = {
                "id": item.get("id"),
                "path": item.get("path") or "",
                "location": item.get("location") or "",
            }
            if item.get("name"):
                card["name"] = item["name"]
            if item.get("tags-count") is not None:
                card["tags-count"] = item["tags-count"]
            if isinstance(item.get("tags"), list):
                tag_names = [str(t.get("name") or "") for t in item["tags"] if isinstance(t, dict)]
                card["tags"] = tag_names[:REGISTRY_ANSWER_TAGS_LIMIT]
                if len(tag_names) > REGISTRY_ANSWER_TAGS_LIMIT:
                    card["tags-total"] = len(tag_names)
                    card["tags-truncated"] = True
            compact_repos.append(card)
        answer["repositories"] = compact_repos
    return answer


# -- mr-ready: one verdict line per MR ------------------------------------------
#
# The readiness summary answers one question ("can we merge?") across multiple MRs using the
# same layout as ci-jobs: a summary header followed by one line per MR. Each line comes directly
# from the report's card `message` field - rejection reasons are already assembled upstream.


def _mr_ready(report: dict, name: str) -> list:
    if not report.get("merge-requests"):
        return _plain(report, name)
    rows = [" · ".join(part for part in (name, report.get("message") or "") if part)]
    rows.extend(_one_line(card.get("message")) for card in report["merge-requests"])
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


# -- mr-list / issue-search / confluence-search ------------------------------------


def _mr_list(report: dict, name: str) -> list:
    """MR list summary: filter header and one line per MR."""
    if not report.get("ok"):
        return _plain(report, name)
    filters = report.get("filters") or {}
    filter_parts = [
        f"{key}={filters[key]}"
        for key in ("state", "author", "reviewer", "source-branch", "target-branch", "search", "draft")
        if filters.get(key)
    ]
    items = report.get("merge-requests") or []
    count = report.get("count", len(items))
    head = [name, "ok"]
    if filter_parts:
        head.append(", ".join(filter_parts))
    head.append(f"всего: {count}")
    rows = [" · ".join(part for part in head if part)]
    if not items:
        rows.append("MR по фильтру нет")
    else:
        for item in items:
            draft_mark = " (Draft)" if item.get("draft") else ""
            branches = (
                f"{item.get('source-branch')} -> {item.get('target-branch')}"
                if item.get("source-branch") or item.get("target-branch")
                else ""
            )
            parts = [
                f"!{item.get('iid')} [{item.get('state') or '?'}]{draft_mark} {_short(item.get('title') or '', 70)}",
                str(item.get("author") or ""),
                branches,
                str(item.get("web-url") or ""),
            ]
            rows.append(" – ".join(part for part in parts if part))
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


def _issue_search(report: dict, name: str) -> list:
    """Jira issue search summary: total/shown header and one line per issue."""
    if not report.get("ok"):
        return _plain(report, name)
    issues = report.get("issues") or []
    shown = report.get("shown", len(issues))
    total = report.get("total", shown)
    rows = [f"{name} · ok · показано {shown} из {total}"]
    if not issues:
        rows.append("задач не найдено")
    else:
        for item in issues:
            parts = [
                f"{item.get('key') or '?'} [{item.get('status') or '?'}]",
                f"({item.get('type')})" if item.get("type") else "",
                _short(item.get("summary") or "", 80),
                str(item.get("assignee") or "без исполнителя"),
            ]
            rows.append(" – ".join(part for part in parts if part))
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


def _confluence_search(report: dict, name: str) -> list:
    """Confluence page search summary: total/shown header and one line per page."""
    if not report.get("ok"):
        return _plain(report, name)
    results = report.get("results") or []
    shown = report.get("shown", len(results))
    total = report.get("total", shown)
    rows = [f"{name} · ok · показано {shown} из {total}"]
    if not results:
        rows.append("страниц не найдено")
    else:
        for item in results:
            space = f"[{item['space']}] " if item.get("space") else ""
            ver = f" (v{item['version']})" if item.get("version") is not None else ""
            parts = [
                f"{item.get('id') or '?'} {space}{_short(item.get('title') or '', 70)}{ver}",
                str(item.get("url") or ""),
            ]
            rows.append(" – ".join(part for part in parts if part))
    if report.get("report-file"):
        rows.append("отчёт: " + str(report["report-file"]))
    return rows


# -- mr-discussions: MR discussions line by line ---------------------------------

MR_DISCUSSION_BODY_LIMIT = 240
MR_DISCUSSION_REPLY_LIMIT = 180
MR_DISCUSSION_ANSWER_BODY_LIMIT = 500


def _discussion_place(position: dict) -> str:
    """File and line number of a diff discussion: path:new-line (or old-line)."""
    if not isinstance(position, dict) or not position.get("path"):
        return ""
    path = str(position["path"])
    new_line = position.get("new-line")
    old_line = position.get("old-line")
    if new_line is not None and old_line is not None and new_line != old_line:
        return f"{path}:{old_line}->{new_line}"
    line = new_line if new_line is not None else old_line
    return f"{path}:{line}" if line is not None else path


def _discussion_head(item: dict) -> str:
    """Single-line discussion header: status, id, position, first-note author."""
    status = item.get("status") or "note"
    notes = item.get("notes") or []
    first = notes[0] if notes else {}
    head = [f"[{status}] {str(item.get('id') or '?')[:8]}"]
    place = _discussion_place(item.get("position") or {})
    if place:
        head.append(place)
    author = first.get("author") or first.get("author-name") or ""
    if author:
        head.append(str(author))
    if status == "resolved":
        resolver = next((n.get("resolved-by") for n in notes if n.get("resolved-by")), "")
        if resolver:
            head.append(f"решил: {resolver}")
    return " · ".join(head)


def _mr_discussions(report: dict, name: str) -> list:
    """MR discussions summary: header, threads with replies, and counts."""
    if not report.get("ok"):
        return _plain(report, name)
    mr = report.get("merge-request") or {}
    mr_label = f"!{mr['iid']}" if mr.get("iid") else ""
    title = _short(mr.get("title") or "", 60)
    head = [
        name,
        "ok",
        " ".join(part for part in (mr_label, title) if part),
        f"фильтр: {report.get('status', 'open')}",
    ]
    rows = [" · ".join(part for part in head if part)]
    discussions = report.get("discussions") or []
    if not discussions:
        rows.append("обсуждений по фильтру нет")
    for item in discussions:
        rows.append(_discussion_head(item))
        notes = item.get("notes") or []
        if notes and notes[0].get("body"):
            rows.append(INDENT + _short(notes[0]["body"], MR_DISCUSSION_BODY_LIMIT))
        for reply in notes[1:]:
            author = reply.get("author") or reply.get("author-name") or "?"
            body = _short(reply.get("body") or "", MR_DISCUSSION_REPLY_LIMIT)
            rows.append(f"{INDENT}↳ #{reply.get('id') or '?'} · {author}: {body}")
    counts = report.get("counts") or {}
    tail = (
        f"показано: {report.get('count', len(discussions))}, всего: {counts.get('total', 0)} "
        f"(open {counts.get('open', 0)}, resolved {counts.get('resolved', 0)}, "
        f"notes {counts.get('notes', 0)}, system {counts.get('system', 0)})"
    )
    if report.get("complete") is False:
        tail += " – перечень неполный"
    rows.append(tail)
    for key, words in (("url", "адрес"), ("out", "полный отчет"), ("report-file", "отчет")):
        if report.get(key):
            rows.append(f"{words}: {report[key]}")
    return rows


def _mr_discussion_resolve(report: dict, name: str) -> list:
    """Summary of resolving or reopening MR discussions."""
    if not report.get("ok") and not report.get("changes") and not report.get("changed") and not report.get("failed"):
        return _plain(report, name)
    mode = MODE_WORDS.get(report.get("mode"), report.get("mode") or "")
    verdict = "ok" if report.get("ok") else "не ok"
    action = "переоткрытие" if report.get("action") == "reopen" else "разрешение"
    mr = report.get("merge-request") or {}
    mr_label = f"!{mr['iid']}" if mr.get("iid") else ""
    rows = [" · ".join(part for part in (name, verdict, mode, action, mr_label) if part)]
    reopen = report.get("action") == "reopen"
    if report.get("mode") == "apply":
        done_word = "переоткрыто" if reopen else "решено"
        for item in report.get("changed") or []:
            rows.append(_resolve_item_line(item, done_word))
        for item in report.get("failed") or []:
            rows.append(_resolve_item_line(item, "ошибка"))
    else:
        plan_word = "переоткрыть" if reopen else "решить"
        for item in report.get("changes") or []:
            rows.append(_resolve_item_line(item, plan_word))
    for item in report.get("unchanged") or []:
        rows.append(_resolve_item_line(item, item.get("why") or "без изменений"))
    for problem in report.get("problems") or []:
        rows.append("проблема: " + _one_line(problem))
    if report.get("message"):
        rows.append(_one_line(report["message"]))
    if report.get("needs"):
        rows.append(f"дальше: {report['needs']}")
    for key, words in (("url", "адрес"), ("out", "полный отчет"), ("report-file", "отчет")):
        if report.get(key):
            rows.append(f"{words}: {report[key]}")
    return rows


# -- confluence-attach: one line per file -----------------------------------------
#
# After upload, the full report includes both uploaded items and a re-fetched attachment list
# with long encoded URLs (~6 KB for seven files in agent context), whereas only counts, names,
# and `problems` are needed. This summary emits one line per file: name, size, and outcome.


def size_words(value) -> str:
    """Formatted file size for a summary line: "812 Б", "12,3 КБ", "4,7 МБ"; "?" if size is
    missing.
    """
    if not isinstance(value, (int, float)):
        return "?"
    if value < 1024:
        return f"{int(value)} Б"
    for unit, scale in (("КБ", 1024), ("МБ", 1024 ** 2), ("ГБ", 1024 ** 3)):
        if value < scale * 1024 or unit == "ГБ":
            return f"{value / scale:.1f}".replace(".", ",") + f" {unit}"
    return f"{int(value)} Б"  # pragma: no cover - unreachable


def _attachment_fate(item: dict, *, planned: bool = False) -> str:
    """File outcome: created, new version, or deleted (or planned action in dry-run).

    Files skipped as duplicates or rejected by the server are reported explicitly with their
    reason: one line per file means one line for EVERY named file.
    """
    if item.get("how") == "скачивание":
        if item.get("error"):
            return "не скачано: " + _one_line(item["error"])
        path = item.get("path") or ""
        return f"скачано -> {path}" if path else "скачано"
    if item.get("how") == "удаление":
        if item.get("error"):
            return "не удалено: " + _one_line(item["error"])
        return "будет удалено" if planned else "удалено"
    if item.get("how") == "пропуск":
        return "пропущен: " + _one_line(item.get("reason") or "повтор имени")
    if item.get("error"):
        return "не загружен: " + _one_line(item["error"])
    if "attachment-id" in item and "id" not in item:
        return "будет новая версия" if item.get("how") == "обновление" else "будет создано"
    version = item.get("version")
    if item.get("how") == "обновление":
        return f"новая версия {version}" if version is not None else "новая версия"
    return "создано" + (f" (версия {version})" if version not in (None, 1) else "")


def _attachments(report: dict, name: str) -> list:
    """Attachments summary: header, one line per file, problems, and total page attachment count.
    """
    deleting = report.get("action") == "delete"
    downloading = report.get("action") == "download"
    if not report.get("ok") and not report.get("uploaded") and not deleting and not downloading:
        return _plain(report, name)
    if downloading:
        mode = "скачивание"
    elif deleting:
        mode = "удаление" if report.get("apply") else "сухой прогон удаления"
    else:
        mode = "загрузка" if report.get("apply") else (
            "сухой прогон" if report.get("planned") else "перечень"
        )
    verdict = "ok" if report.get("ok") else "не ok"
    title = report.get("title") or report.get("page") or ""
    rows = [" · ".join(part for part in (name, verdict, mode, _short(title, 60)) if part)]
    if downloading:
        for item in (report.get("downloaded") or []) + (report.get("failed") or []):
            rows.append(
                f"{item.get('name')} – {size_words(item.get('size'))} – {_attachment_fate(item)}"
            )
        for absent in report.get("missing") or []:
            rows.append(f"{absent} – не найдено")
        errors = [item.get("error") for item in report.get("failed") or [] if item.get("error")]
        for problem in report.get("problems") or []:
            if not any(error in problem for error in errors) and not report.get("missing"):
                rows.append("проблема: " + _one_line(problem))
    elif deleting:
        if report.get("apply") and (report.get("deleted") is not None or report.get("failed")):
            for item in (report.get("deleted") or []) + (report.get("failed") or []):
                rows.append(
                    f"{item.get('name')} – {size_words(item.get('size'))} – "
                    f"{_attachment_fate(item, planned=False)}"
                )
            errors = [item.get("error") for item in report.get("failed") or [] if item.get("error")]
            for problem in report.get("problems") or []:
                if not any(error in problem for error in errors):
                    rows.append("проблема: " + _one_line(problem))
            if "verified" in report:
                rows.append("сверка: " + ("подтверждено" if report["verified"] else "не подтверждено"))
        else:
            for item in report.get("planned") or []:
                rows.append(
                    f"{item.get('name')} – {size_words(item.get('size'))} – "
                    f"{_attachment_fate(item, planned=True)}"
                )
            for absent in report.get("missing") or []:
                rows.append(f"{absent} – не найдено")
            if report.get("error") and not report.get("missing"):
                rows.append("ошибка: " + _one_line(report["error"]))
    elif report.get("apply"):
        for item in (report.get("uploaded") or []) + (report.get("failed") or []) + (
            report.get("skipped") or []
        ):
            rows.append(
                f"{item.get('name')} – {size_words(item.get('size'))} – {_attachment_fate(item)}"
            )
        # Upload errors are already reported on their file's line; any extra problems (such as a
        # file missing from the re-fetched list) are listed separately.
        errors = [item.get("error") for item in report.get("failed") or [] if item.get("error")]
        for problem in report.get("problems") or []:
            if not any(error in problem for error in errors):
                rows.append("проблема: " + _one_line(problem))
    elif report.get("planned"):
        for item in report["planned"] + (report.get("skipped") or []):
            rows.append(
                f"{item.get('name')} – {size_words(item.get('size'))} – {_attachment_fate(item)}"
            )
    else:
        for item in report.get("attachments") or []:
            version = item.get("version")
            rows.append(
                f"{item.get('title')} – {size_words(item.get('size'))}"
                + (f" – версия {version}" if version is not None else "")
            )
    rows.append(f"вложений у страницы: {report.get('count', 0)}")
    for key, words in (("url", "адрес"), ("out", "полный отчёт"), ("report-file", "отчёт")):
        if report.get(key):
            rows.append(f"{words}: {report[key]}")
    return rows


# -- confluence-tasks: one line per checkbox -------------------------------------
#
# The checkbox list avoids loading full storage XHTML (~130 KB for six checklists) when only
# checkbox number, status, and identifying text are needed. Each line includes those fields, and
# each section header is printed once above its checkboxes.

TASK_MODE_WORDS = {"list": "перечень", "dry-run": "сухой прогон", "apply": "запись"}
TASK_BOXES = {"complete": "[x]", "incomplete": "[ ]"}
#: Max characters of item text included in summary lines and brief responses.
TASK_LABEL_LIMIT = 80


def _task_label(item: dict) -> str:
    """Item label for identification: selection label, checkbox text, or row text."""
    label = item.get("label")
    if label is None:
        label = item.get("text") or item.get("row-text") or ""
    return _short(label, TASK_LABEL_LIMIT)


def _task_place(item: dict) -> str:
    """Checkbox location: table column and row, or empty outside a table.

    Rows with a header cell use `row-name` instead of numeric indices, which are meaningless
    in tables like "Readiness | checkboxes".
    """
    named = item.get("row-name")
    if item.get("row") is None and not item.get("column-name") and not named:
        return ""
    column = item.get("column-name") or (
        f"колонка {item['column']}" if item.get("column") is not None and not named else ""
    )
    row = named or (f"строка {item['row']}" if item.get("row") is not None else "")
    return " · ".join(part for part in (column, row) if part)


def _task_line(item: dict, lead: str) -> str:
    """Checkbox line: check mark or action, number, table location, and item text."""
    parts = (f"{lead} {item.get('id') or '?'}", _task_place(item), _task_label(item))
    return " · ".join(part for part in parts if part)


def _tasks(report: dict, name: str) -> list:
    """Checkboxes summary: header, one line per checkbox (or per selected item), and total."""
    if not report.get("ok") and not report.get("changes"):
        rows = _plain(report, name)
        for item in report.get("ambiguous") or []:
            rows.append(f"подходят к \"{_one_line(item.get('query'))}\":")
            rows.extend(
                INDENT + _task_line(card, TASK_BOXES.get(card.get("status"), "[?]"))
                for card in item.get("candidates") or []
            )
        return rows
    mode = TASK_MODE_WORDS.get(report.get("mode"), report.get("mode") or "")
    verdict = "ok" if report.get("ok") else "не ok"
    version = report.get("version")
    if report.get("version-before") is not None:
        version = f"{version} (была {report['version-before']})"
    head = [name, verdict, mode, _short(report.get("title") or report.get("page") or "", 60)]
    if version is not None:
        head.append(f"версия {version}")
    rows = [" · ".join(str(part) for part in head if part)]
    if report.get("mode") == "list":
        section = None
        for card in report.get("tasks") or []:
            if card.get("section") != section:
                section = card.get("section")
                rows.append(f"раздел: {_short(section, 80)}" if section else "вне разделов")
            rows.append(INDENT + _task_line(card, TASK_BOXES.get(card.get("status"), "[?]")))
    else:
        done = report.get("status") == "done"
        for item in report.get("changes") or []:
            ticked = item.get("to") == "complete"
            word = ("отмечен" if ticked else "снят") if done else ("отметить" if ticked else "снять")
            rows.append(_task_line(item, word))
        for item in report.get("unchanged") or []:
            rows.append(_task_line(item, item.get("why") or "без изменений"))
        for problem in report.get("problems") or []:
            rows.append("проблема: " + _one_line(problem))
    rows.append(
        f"флажков: {report.get('count', 0)}, отмечено {report.get('complete', 0)}, "
        f"не отмечено {report.get('incomplete', 0)}"
    )
    if report.get("message") and report.get("mode") != "list":
        rows.append(_one_line(report["message"]))
    if report.get("needs"):
        rows.append(f"дальше: {report['needs']} --base-version {report.get('base-version')}")
    for key, words in (("url", "адрес"), ("out", "полный отчет"), ("report-file", "отчет")):
        if report.get(key):
            rows.append(f"{words}: {report[key]}")
    return rows


ISSUE_COMMENT_BODY_LIMIT = 600


def _issue_comments(report: dict, name: str) -> list:
    """Jira issue comments summary: header, comment lines with snippet, and counters."""
    if not report.get("ok"):
        return _plain(report, name)
    head = [name, "ok", str(report.get("issue") or "")]
    shown = report.get("shown", len(report.get("comments") or ()))
    total = report.get("total", shown)
    head.append(f"показано: {shown} из {total}")
    if report.get("author"):
        head.append(f"автор: {report['author']}")
    rows = [" · ".join(part for part in head if part)]
    comments = report.get("comments") or []
    if not comments:
        rows.append("комментариев нет")
    for item in comments:
        parts = [f"#{item.get('id') or '?'}"]
        author = item.get("author") or ""
        author_name = item.get("author-name") or ""
        if author and author_name:
            parts.append(f"{author} ({author_name})")
        elif author or author_name:
            parts.append(author or author_name)
        created = str(item.get("created") or "")
        if created:
            parts.append(created[:19].replace("T", " "))
        rows.append(" · ".join(parts))
        if item.get("body"):
            rows.append(INDENT + _short(item["body"], COMMENT_BODY_LIMIT))
    if report.get("omitted"):
        rows.append(f"пропущено: {report['omitted']} (всего: {total})")
    for key, words in (("url", "адрес"), ("out", "полный отчет"), ("report-file", "отчет")):
        if report.get(key):
            rows.append(f"{words}: {report[key]}")
    return rows


# -- confluence-comments / confluence-comment-resolve ------------------------------

COMMENT_SELECTION_LIMIT = 120
COMMENT_BODY_LIMIT = 240
COMMENT_REPLY_LIMIT = 180


def _comment_line(item: dict) -> str:
    """Single-line comment header: status, id, type, author, and quote."""
    status = item.get("status") or "open"
    location = item.get("location") or "inline"
    head = [f"[{status}] #{item.get('id') or '?'} ({location})"]
    if item.get("author"):
        head.append(str(item["author"]))
    if item.get("selection"):
        head.append(f"\"{_short(item['selection'], COMMENT_SELECTION_LIMIT)}\"")
    if status == "resolved" and item.get("resolved_by"):
        head.append(f"решил: {item['resolved_by']}")
    if item.get("dangling"):
        head.append("dangling")
    return " · ".join(head)


def _comments(report: dict, name: str) -> list:
    """Page comments summary: header, threads with replies, and counts."""
    if not report.get("ok"):
        return _plain(report, name)
    head = [
        name,
        "ok",
        _short(report.get("title") or report.get("page") or "", 60),
        f"фильтр: {report.get('status', 'open')}/{report.get('location', 'inline')}",
    ]
    rows = [" · ".join(part for part in head if part)]
    comments = report.get("comments") or []
    if not comments:
        rows.append("комментариев по фильтру нет")
    for item in comments:
        rows.append(_comment_line(item))
        if item.get("body"):
            rows.append(INDENT + _short(item["body"], COMMENT_BODY_LIMIT))
        for reply in item.get("replies") or []:
            author = reply.get("author") or "?"
            body = _short(reply.get("body") or "", COMMENT_REPLY_LIMIT)
            rows.append(f"{INDENT}↳ #{reply.get('id') or '?'} · {author}: {body}")
    counts = report.get("counts") or {}
    rows.append(
        f"показано: {report.get('count', len(comments))}, всего: {counts.get('total', report.get('total', 0))} "
        f"(open {counts.get('open', report.get('open', 0))}, "
        f"resolved {counts.get('resolved', report.get('resolved', 0))}, "
        f"ответов {counts.get('replies', report.get('replies', 0))})"
    )
    for key, words in (("url", "адрес"), ("out", "полный отчет"), ("report-file", "отчет")):
        if report.get(key):
            rows.append(f"{words}: {report[key]}")
    return rows


def _resolve_item_line(item: dict, lead: str) -> str:
    parts = [f"{lead} #{item.get('id') or '?'}"]
    if item.get("author"):
        parts.append(str(item["author"]))
    if item.get("selection"):
        parts.append(f"\"{_short(item['selection'], 80)}\"")
    elif item.get("body"):
        parts.append(_short(item["body"], 80))
    if item.get("error"):
        parts.append(_one_line(item["error"]))
    return " · ".join(parts)


def _comment_resolve(report: dict, name: str) -> list:
    """Summary of resolving or reopening inline comments."""
    if not report.get("ok") and not report.get("changes") and not report.get("failed"):
        return _plain(report, name)
    mode = MODE_WORDS.get(report.get("mode"), report.get("mode") or "")
    verdict = "ok" if report.get("ok") else "не ok"
    action = "переоткрытие" if report.get("action") == "reopen" else "разрешение"
    title = report.get("title") or report.get("page") or ""
    rows = [" · ".join(part for part in (name, verdict, mode, action, _short(title, 60)) if part)]
    reopen = report.get("action") == "reopen"
    if report.get("mode") == "apply":
        done_word = "переоткрыт" if reopen else "решен"
        for item in report.get("changed") or []:
            rows.append(_resolve_item_line(item, done_word))
        for item in report.get("failed") or []:
            rows.append(_resolve_item_line(item, "ошибка"))
    else:
        plan_word = "переоткрыть" if reopen else "решить"
        for item in report.get("changes") or []:
            rows.append(_resolve_item_line(item, plan_word))
    for item in report.get("unchanged") or []:
        rows.append(_resolve_item_line(item, item.get("why") or "без изменений"))
    for problem in report.get("problems") or []:
        rows.append("проблема: " + _one_line(problem))
    if report.get("message"):
        rows.append(_one_line(report["message"]))
    if report.get("needs"):
        rows.append(f"дальше: {report['needs']}")
    for key, words in (("url", "адрес"), ("out", "полный отчет"), ("report-file", "отчет")):
        if report.get(key):
            rows.append(f"{words}: {report[key]}")
    return rows


def _doc_pull(report: dict, name: str) -> list:
    """doc-pull summary: header, directory, and one line per Markdown section."""
    if not report.get("ok"):
        return _plain(report, name)
    version = report.get("base-version")
    head = [name, "ok", _short(report.get("title") or report.get("id") or "", 60)]
    if version is not None:
        head.append(f"версия {version}")
    rows = [" · ".join(str(part) for part in head if part)]
    if report.get("dir"):
        rows.append(f"каталог: {report['dir']}")
    for sec in report.get("sections") or []:
        rows.append(
            f"{INDENT}{sec.get('file')} – {_short(sec.get('title'), 60)} ({sec.get('words', 0)} слов)"
        )
    for key, words in (("url", "адрес"), ("out", "полный отчет"), ("report-file", "отчет")):
        if report.get(key):
            rows.append(f"{words}: {report[key]}")
    return rows


def _doc_check(report: dict, name: str) -> list:
    """doc-check summary: verdict, per-section word counts, and detected issues."""
    verdict = "ok" if report.get("ok") else "не ok"
    target = report.get("file") or report.get("dir") or report.get("title") or report.get("page") or ""
    rows = [" · ".join(part for part in (name, verdict, _short(target, 60)) if part)]
    for sec in report.get("sections") or []:
        words = sec.get("words", 0)
        budget = sec.get("budget")
        exp_words = sec.get("words-with-expand", words)
        exp_budget = sec.get("budget-with-expand")
        line = f"{sec.get('section')}: {words} слов" + (f" / {budget}" if budget is not None else "")
        if exp_words != words or exp_budget is not None:
            line += f" (с expand: {exp_words}" + (f" / {exp_budget}" if exp_budget is not None else "") + ")"
        if sec.get("over-budget"):
            line += " – ПРЕВЫШЕН"
        rows.append(INDENT + line)
    for problem in report.get("problems") or []:
        rows.append("проблема: " + _one_line(problem))
    for key, words in (("out", "полный отчет"), ("report-file", "отчет")):
        if report.get(key):
            rows.append(f"{words}: {report[key]}")
    return rows


# -- compact MCP tool response ---------------------------------------------------
#
# The summaries above are CLI text for humans; MCP tools return dicts under the same constraint
# because the entire response enters agent context. Full operation reports (MR/pipeline cards,
# contour profiles, stage tables, job logs, or all Confluence headings) cost 2-3k tokens per
# call when agents only read the verdict, version, verification, and URL. Compact responses keep
# only those fields; callers can pass `full` for the complete report.

#: Fields copied verbatim into the compact response when present. `exit-code` is the elemctl
#: core exit-status contract (without it, subcommands would infer status from `ok`);
#: `profile-warnings` surfaces skipped profile settings so a long-running MCP server can still
#: explain causes and fixes after an upgrade.
KEEP_ALWAYS = ("ok", "exit-code", "ignored-keys", "profile-warnings")


def procedure_answer(report, name: str = "") -> dict:
    """Compact response for task-close and mr-create: one fact line per step, contour once.

    Each step carries its status and primary ID or link (MR number and URL, pipeline ID,
    merge commit). Full messages are kept for failed steps, and for passed steps only when
    no numeric identifier applies; failed jobs list ID, name, and reason (use ci-trace or
    the full report for log tails).
    """
    if not isinstance(report, dict) or not isinstance(report.get("steps"), list):
        return report
    answer = _kept(report, KEEP_ALWAYS + ("mode", "pending", "mcp-wait-capped", "mcp-wait-budget"))
    contour = _contour(report.get("profile"))
    if contour:
        answer["contour"] = contour
    answer.update(_kept(report, ("issue", "branch", "target")))
    answer["steps"] = [_step_answer(step, report) for step in report["steps"]]
    answer.update(
        _kept(
            report,
            ("stopped-at", "interrupted", "hint", "next", "report-file", "out", "report-error"),
        )
    )
    return answer


def page_answer(report, name: str = "") -> dict:
    """Compact response for confluence-get and confluence-template: card, heading count, file.

    Headings are summarized as a count rather than a full list. Leading storage characters
    are preserved when present in the report (when no output file or `body` was requested),
    and typography checks appear only when issues are found.
    """
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return _kept(
            report,
            KEEP_ALWAYS
            + ("page", "template", "space", "status", "url", "selected-version", "from-version", "to-version", "error"),
        )
    if isinstance(report.get("templates"), list):
        return _kept(report, KEEP_ALWAYS + ("space", "count", "truncated", "templates", "url"))
    answer = _kept(
        report,
        KEEP_ALWAYS
        + (
            "id", "template", "title", "name", "description", "space", "version",
            "base-version", "selected-version", "format", "from-version", "to-version",
            "changed", "added-lines", "removed-lines", "diff-length",
        )
        + ("url", "length", "storage-length"),
    )
    if isinstance(report.get("headings"), list):
        answer["headings-count"] = len(report["headings"])
    answer.update(_typography(report))
    answer.update(
        _kept(
            report,
            (
                "representation",
                "via",
                "out",
                "storage",
                "storage-truncated",
                "view",
                "view-truncated",
                "content",
                "content-truncated",
                "diff",
                "diff-truncated",
                "report-file",
            ),
        )
    )
    return answer



def doc_new_answer(report, name: str = "") -> dict:
    """Short doc-new answer: the page plan, draft path, link status and warnings."""
    if not isinstance(report, dict) or not report.get("ok"):
        return report
    answer = _kept(
        report, KEEP_ALWAYS + (
            "mode", "issue", "title", "space", "stage", "parent",
            "from-md", "updated-sections",
            "page-status", "page-message", "out", "warning", "link-note", "page-note",
        ),
    )
    document = report.get("document")
    if isinstance(document, dict):
        card = _kept(document, ("kind", "id", "length"))
        if card:
            answer["document"] = card
    page = _publish_page(report.get("page"), {}, {})
    if page:
        answer["page"] = page
    link = report.get("link")
    if isinstance(link, dict):
        card = _kept(link, ("status", "field", "url", "message"))
        if card:
            answer["link"] = card
    if isinstance(report.get("headings"), list):
        answer["headings-count"] = len(report["headings"])
    if isinstance(report.get("placeholders"), list):
        answer["placeholders-count"] = len(report["placeholders"])
    answer.update(_typography(report))
    compare = report.get("compare")
    if isinstance(compare, dict):
        answer["compare"] = {
            "same": compare.get("same"), "normalized": bool(compare.get("normalized")),
        }
    return answer


def mr_get_answer(report, name: str = "") -> dict:
    """Short mr-get answer: state, merge readiness, head pipeline and address."""
    if not isinstance(report, dict) or not report.get("ok"):
        return report
    answer = _kept(
        report, KEEP_ALWAYS + (
            "url", "description-length", "description", "out", "message",
            "pipeline-error", "jobs-error", "stale-pipeline",
        ),
    )
    card = report.get("merge-request")
    if isinstance(card, dict):
        selected = _kept(card, (
            "iid", "title", "state", "draft", "readiness", "readiness-reason",
            "has-conflicts", "url", "merged-at", "merged-by", "merge-commit", "closed-at",
        ))
        if selected:
            answer["merge-request"] = selected
    head = report.get("head")
    if isinstance(head, dict):
        selected = _kept(head, ("sha", "source", "card-sha"))
        if selected:
            answer["head"] = selected
    pipeline = report.get("pipeline")
    if isinstance(pipeline, dict):
        selected = _kept(pipeline, ("id", "status", "sha", "url", "found-by"))
        if selected:
            answer["pipeline"] = selected
    jobs = report.get("jobs")
    if isinstance(jobs, dict):
        compact_jobs = {}
        running = jobs.get("running")
        extra_waiting = []
        if isinstance(running, list):
            active = [
                item for item in running
                if not isinstance(item, dict) or item.get("status") == "running"
            ]
            extra_waiting = [
                item for item in running
                if isinstance(item, dict) and item.get("status") != "running"
            ]
            compact_jobs["running"] = active
        if "failed" in jobs:
            compact_jobs["failed"] = jobs["failed"]
        waiting_count = jobs.get("waiting-count")
        if waiting_count is None:
            waiting_list = jobs.get("waiting") if isinstance(jobs.get("waiting"), list) else []
            waiting_count = len(waiting_list) + len(extra_waiting)
        if waiting_count:
            compact_jobs["waiting-count"] = waiting_count
            by_status = jobs.get("waiting-by-status")
            if isinstance(by_status, dict) and by_status:
                compact_jobs["waiting-by-status"] = by_status
            elif extra_waiting:
                counts: dict[str, int] = {}
                for item in extra_waiting:
                    st = str(item.get("status") or "waiting")
                    counts[st] = counts.get(st, 0) + 1
                if counts:
                    compact_jobs["waiting-by-status"] = counts
        answer["jobs"] = compact_jobs
    return answer


def _discussion_note_short(note: dict) -> dict:
    """Compact MR discussion note for MCP brief responses."""
    card = {
        "id": note.get("id"),
        "author": note.get("author") or "",
        "created-at": note.get("created-at") or "",
        "body": _short(note.get("body") or "", MR_DISCUSSION_ANSWER_BODY_LIMIT),
    }
    if note.get("resolved"):
        card["resolved"] = True
        if note.get("resolved-by"):
            card["resolved-by"] = note["resolved-by"]
    if note.get("system"):
        card["system"] = True
    return card


def _discussion_short(item: dict) -> dict:
    """Compact MR discussion card for MCP brief responses."""
    card = {
        "id": item.get("id"),
        "status": item.get("status"),
        "resolvable": bool(item.get("resolvable")),
        "resolved": bool(item.get("resolved")),
    }
    if item.get("position"):
        card["position"] = item["position"]
    card["notes"] = [_discussion_note_short(note) for note in item.get("notes") or []]
    return card


def mr_discussions_answer(report, name: str = "") -> dict:
    """Compact response for mr-discussions: MR card, counts, and compact discussions."""
    if not isinstance(report, dict) or not report.get("ok"):
        return report
    answer = _kept(
        report,
        KEEP_ALWAYS + ("status", "include-system", "complete", "url", "counts", "out", "report-file"),
    )
    card = report.get("merge-request")
    if isinstance(card, dict):
        selected = _kept(
            card, ("iid", "title", "state", "url", "source-branch", "target-branch", "author")
        )
        if selected:
            answer["merge-request"] = selected
    discussions = report.get("discussions") or []
    answer["count"] = report.get("count", len(discussions))
    answer["discussions"] = [_discussion_short(item) for item in discussions]
    return answer


def mr_comment_answer(report, name: str = "") -> dict:
    """Compact response for mr-comment: verdict, action, location, IDs, and URL."""
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return dict(report)
    answer = _kept(
        report,
        KEEP_ALWAYS
        + (
            "mode",
            "action",
            "status",
            "placement",
            "discussion-id",
            "note-id",
            "position",
            "url",
            "warning",
            "fallback-reason",
            "out",
            "report-file",
        ),
    )
    card = report.get("merge-request")
    if isinstance(card, dict):
        selected = _kept(card, ("iid", "state", "url"))
        if selected:
            answer["merge-request"] = selected
    for flag in ("resolved", "verified", "will-resolve"):
        if flag in report and report[flag] is not None:
            answer[flag] = report[flag]
    if report.get("status") == "planned":
        answer.update(_kept(report, ("message", "needs", "body-length")))
    return answer


def _mr_resolve_short(item: dict) -> dict:
    short = {"id": item.get("id")}
    for key in ("from", "to", "author", "why", "error", "position"):
        if item.get(key):
            short[key] = item[key]
    if item.get("body"):
        short["body"] = _short(item["body"], 120)
    return short


def mr_discussion_resolve_answer(report, name: str = "") -> dict:
    """Compact response for mr-discussion-resolve: verdict, action, changed items, counts, and
    `verified`.
    """
    if not isinstance(report, dict):
        return report
    answer = _kept(
        report,
        KEEP_ALWAYS
        + ("mode", "action", "target-status", "status", "message", "needs", "error")
        + ("url", "counts", "counts-after", "unknown-ids"),
    )
    card = report.get("merge-request")
    if isinstance(card, dict):
        selected = _kept(card, ("iid", "title", "state", "url"))
        if selected:
            answer["merge-request"] = selected
    if "verified" in report and report["verified"] is not None:
        answer["verified"] = report["verified"]
    for key in ("changes", "changed", "unchanged", "failed"):
        if report.get(key):
            answer[key] = [_mr_resolve_short(item) for item in report[key]]
    if report.get("problems"):
        answer["problems"] = list(report["problems"])
    answer.update(_kept(report, ("out", "report-file")))
    return answer


def publish_answer(report, name: str = "") -> dict:
    """Compact response for confluence-publish: verdict, before/after version, verification, and
    URL.

    Failures include the diagnostic cause (base version mismatch, foreign page, duplicate
    title). Routine storage-length notes are omitted, while warnings about server-rewritten
    markup are preserved.
    """
    if not isinstance(report, dict):
        return report
    answer = _kept(report, KEEP_ALWAYS + ("mode", "status", "message", "needs", "error", "hint", "warning"))
    result = report.get("result") or {}
    current = report.get("current") or {}
    page = _publish_page(report.get("page"), result, current)
    if page:
        answer["page"] = page
    title = result.get("title") or report.get("title")
    if title:
        answer["title"] = title
    if result.get("version") is not None:
        answer["version"] = result["version"]
        if current.get("version") is not None:
            answer["version-before"] = current["version"]
    elif current.get("version") is not None:
        answer["version"] = current["version"]
    url = result.get("url") or current.get("url")
    if url:
        answer["url"] = url
    if isinstance(report.get("headings"), list):
        answer["headings-count"] = len(report["headings"])
    answer.update(_typography(report))
    compare = report.get("compare")
    if isinstance(compare, dict):
        answer["compare"] = {
            "same": compare.get("same"),
            "normalized": bool(compare.get("normalized")),
        }
    answer.update(
        _kept(
            report,
            (
                "section",
                "updated-sections",
                "missing-attachments",
                "attachments-pending",
                "base-version",
                "base-version-note",
                "base-version-mismatch",
                "version-message",
                "version-message-ignored",
                "own-page",
                "own-page-reason",
                "parent-move",
                "out",
                "report-file",
            ),
        )
    )
    if report.get("status") == "planned":
        answer.update(_kept(report, ("section-diff",)))
    if not report.get("ok") and isinstance(report.get("doc-check"), dict):
        doc_chk = _kept(report["doc-check"], ("sections", "budget-problems"))
        if doc_chk:
            answer["doc-check"] = doc_chk
    if report.get("existing"):
        answer["existing"] = [
            {key: item.get(key) for key in ("id", "title", "url")} for item in report["existing"]
        ]
    return answer


#: Page-card fields retained in the compact publish response.
PAGE_BRIEF_KEYS = ("id", "title", "version", "url")


def _publish_page(page, result: dict, current: dict) -> dict:
    """Return `page` as a card in compact confluence-publish responses, matching the full report.

    Both doc-new and confluence-publish share the `page` key so `page.id` and `page.url`
    parse uniformly regardless of command or response mode. Legacy reports where `page` is a
    string ID and the card lives in `result` or `current` are normalized the same way.
    """
    if not isinstance(page, dict):
        page = result or current or ({"id": page} if page else {})
    return {key: page[key] for key in PAGE_BRIEF_KEYS if page.get(key) is not None}


def issue_answer(report, name: str = "") -> dict:
    """Compact response for issue-get: keep the report, summarize remote links by type with cards
    only for MR and Confluence (see `remote_links_brief`), and replace custom fields with
    `custom-fields-count` to keep the default response small.

    `editmeta` fields (when requested via `--editmeta`) are preserved as is.
    """
    if not isinstance(report, dict):
        return report
    answer = dict(report)
    if isinstance(report.get("remote-links"), list):
        answer["remote-links"] = remote_links_brief(report["remote-links"])
    if isinstance(report.get("custom-fields"), dict):
        count = len(report["custom-fields"])
        answer.pop("custom-fields", None)
        if count:
            answer["custom-fields-count"] = count
    keep_comment_body = bool(answer.pop("comments-full-body", False))
    if isinstance(report.get("comments"), list):
        answer["comments"] = [
            _issue_comment_short(item, keep_body=keep_comment_body)
            for item in report["comments"]
        ]
    return answer


def ci_jobs_answer(report, name: str = "") -> dict:
    """Compact response for ci-jobs: pipeline, brief job cards, and `message`.

    Each job keeps only what is needed to check status or run `ci-trace` on failures: id,
    name, status, duration, and failure reason. `verdict` is omitted because `message`
    already states it (see `gitlabread.ci_jobs`) and job cards name failed jobs, avoiding
    duplicate mentions; full job fields (stage, URL, `allow-failure`), `summary`, and
    metadata (`project-source`, `branch-source`, `pipeline-found-by`) remain gated behind
    `full`, and `count` is redundant with `len(jobs)`.
    """
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return _kept(report, KEEP_ALWAYS + ("error", "pipeline", "branch"))
    answer = _kept(report, KEEP_ALWAYS + ("message", "complete", "failed-only"))
    pipeline = report.get("pipeline") or {}
    if pipeline:
        answer["pipeline"] = {"id": pipeline.get("id"), "status": pipeline.get("status")}
    answer["jobs"] = [_ci_job_card(job) for job in report.get("jobs") or []]
    return answer


def mr_ready_answer(report, name: str = "") -> dict:
    """Compact response for mr-ready: overall verdict and one verdict line per MR.

    Rejection reasons are already spelled out in each line, so detailed check cards
    (pipelines, dry-run merge, target-branch drift, file conflicts) are omitted by default;
    callers wanting the full breakdown can pass `full`.
    """
    if not isinstance(report, dict):
        return report
    if not report.get("merge-requests"):
        return _kept(report, KEEP_ALWAYS + ("error", "message", "project"))
    answer = _kept(report, KEEP_ALWAYS + ("ready", "count", "message"))
    answer["merge-requests"] = [
        _kept(card, ("iid", "ready", "url", "message")) for card in report["merge-requests"]
    ]
    answer.update(_kept(report, ("out", "report-file")))
    return answer


def attach_answer(report, name: str = "") -> dict:
    """Compact response for confluence-attach: verdict, page, one line per file, and problems.

    The re-fetched attachment list with long URLs is reduced to its count (use `full` for
    the full report or `out` to write to a file). In list-only mode (no files uploaded),
    attachments remain as compact cards: name, size, version, and id.
    """
    if not isinstance(report, dict):
        return report
    answer = _kept(report, KEEP_ALWAYS + ("apply", "action", "page", "title", "url", "count", "error"))

    def rows(key):
        return [
            {"name": item.get("name"), "size": item.get("size"), "result": _attachment_fate(item)}
            for item in report.get(key) or []
        ]

    def delete_rows(key, *, planned: bool = False):
        return [
            {
                "id": item.get("id"),
                "name": item.get("name"),
                "size": item.get("size"),
                "result": _attachment_fate(item, planned=planned),
            }
            for item in report.get(key) or []
        ]

    if report.get("action") == "download":
        answer["downloaded"] = [
            _kept(item, ("id", "name", "size", "path", "sha256", "version"))
            for item in report.get("downloaded") or []
        ]
        if report.get("failed"):
            answer["failed"] = [
                _kept(item, ("id", "name", "error")) for item in report.get("failed") or []
            ]
        if report.get("missing"):
            answer["missing"] = list(report.get("missing") or [])
        if report.get("problems"):
            answer["problems"] = list(report.get("problems") or [])
    elif report.get("action") == "delete":
        if report.get("apply") and (report.get("deleted") is not None or report.get("failed")):
            answer["deleted"] = delete_rows("deleted", planned=False)
            if report.get("failed"):
                answer["failed"] = delete_rows("failed", planned=False)
            if "verified" in report:
                answer["verified"] = report["verified"]
            answer["problems"] = list(report.get("problems") or [])
        else:
            answer["planned"] = delete_rows("planned", planned=True)
            if "missing" in report:
                answer["missing"] = list(report.get("missing") or [])
            if report.get("problems"):
                answer["problems"] = list(report.get("problems") or [])
    elif report.get("apply"):
        answer["uploaded"] = rows("uploaded")
        for key in ("failed", "skipped"):
            if report.get(key):
                answer[key] = rows(key)
        answer["problems"] = list(report.get("problems") or [])
    elif report.get("planned"):
        answer["planned"] = rows("planned")
        if report.get("skipped"):
            answer["skipped"] = rows("skipped")
    elif isinstance(report.get("attachments"), list):
        answer["attachments"] = [
            _kept(item, ("id", "title", "size", "version")) for item in report["attachments"]
        ]
    answer.update(_kept(report, ("out", "report-file")))
    return answer


def _task_short(item: dict, tables: bool) -> dict:
    """Compact checkbox entry: number, status or transition, up to 80 chars of text, and table
    location.

    The table index is included only when multiple checkbox tables exist (`tables`), since
    it adds no value for a single-table checklist.
    """
    short = {"id": item.get("id")}
    for key in ("status", "from", "to"):
        if item.get(key):
            short[key] = item[key]
    short["label"] = _task_label(item)
    if tables and item.get("table") is not None:
        short["table"] = item["table"]
    if item.get("row") is not None:
        short["row"] = item["row"]
    if item.get("row-name"):
        short["row-name"] = item["row-name"]
    column = item.get("column-name") or item.get("column")
    if column not in (None, ""):
        short["column"] = column
    for key in ("by", "why"):
        if item.get(key):
            short[key] = item[key]
    return short


def _many_tables(items) -> bool:
    """Checkboxes span multiple tables, so include the table index to disambiguate rows."""
    return len({item.get("table") for item in items if item.get("table") is not None}) > 1


def tasks_answer(report, name: str = "") -> dict:
    """Compact response for confluence-tasks: verdict, version, checkbox count, and list or
    selection.

    Listed items are grouped by section (each header emitted once) with number, status, up
    to 80 chars of text, and table location. Selection mode omits the full list and reports
    only items to check, uncheck, or already in the target state; pass `full` for complete
    item texts.
    """
    if not isinstance(report, dict):
        return report
    answer = _kept(
        report,
        KEEP_ALWAYS
        + ("mode", "status", "message", "needs", "error", "page", "title", "url", "version")
        + ("version-before", "base-version", "count", "complete", "incomplete", "column")
        + ("base-version-mismatch", "base-version-note", "note")
        + ("unknown-ids", "duplicate-ids", "not-found"),
    )
    if isinstance(report.get("tasks"), list):
        tables = _many_tables(report["tasks"])
        sections: list = []
        for card in report["tasks"]:
            section = card.get("section") or ""
            if not sections or sections[-1].get("section", "") != section:
                sections.append({"section": section} if section else {})
                sections[-1]["tasks"] = []
            sections[-1]["tasks"].append(_task_short(card, tables))
        answer["sections"] = sections
    chosen = (report.get("changes") or []) + (report.get("unchanged") or [])
    tables = _many_tables(chosen)
    for key in ("changes", "unchanged", "conflicts"):
        if report.get(key):
            answer[key] = [_task_short(item, tables) for item in report[key]]
    if report.get("ambiguous"):
        answer["ambiguous"] = [
            {
                "query": item.get("query"),
                "candidates": [
                    _task_short(card, _many_tables(item.get("candidates") or []))
                    for card in item.get("candidates") or []
                ],
            }
            for item in report["ambiguous"]
        ]
    if report.get("status") == "done":
        answer["problems"] = list(report.get("problems") or [])
    answer.update(_kept(report, ("out", "report-file")))
    return answer


def _issue_comment_short(item: dict, *, keep_body: bool = False) -> dict:
    """Compact Jira comment card for MCP brief responses."""
    card = {
        "id": item.get("id"),
        "author": item.get("author"),
    }
    if item.get("author-name"):
        card["author-name"] = item["author-name"]
    if item.get("created"):
        card["created"] = item["created"]
    if item.get("updated") and item.get("updated") != item.get("created"):
        card["updated"] = item["updated"]
    if item.get("visibility"):
        card["visibility"] = item["visibility"]
    raw_body = str(item.get("body") or "")
    if keep_body or len(raw_body) <= ISSUE_COMMENT_BODY_LIMIT:
        card["body"] = raw_body
    else:
        card["body"] = raw_body[: ISSUE_COMMENT_BODY_LIMIT - 3].rstrip() + "..."
        card["body-truncated"] = True
        card["body-length"] = len(raw_body)
    return card


def issue_comments_answer(report, name: str = "") -> dict:
    """Compact response for issue-comments: counters and comment cards with moderated body length."""
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return dict(report)
    keep_body = bool(report.get("full-body"))
    answer = _kept(
        report,
        KEEP_ALWAYS
        + ("issue", "url", "author", "order", "limit", "total", "matched", "shown", "truncated", "omitted", "out", "report-file"),
    )
    answer["comments"] = [
        _issue_comment_short(item, keep_body=keep_body) for item in report.get("comments") or []
    ]
    return answer


def _comment_short(item: dict) -> dict:
    """Compact comment card for MCP brief responses."""
    card = {
        "id": item.get("id"),
        "location": item.get("location"),
        "status": item.get("status"),
        "author": item.get("author") or "",
        "selection": _short(item.get("selection") or "", 160),
        "marker_ref": item.get("marker_ref") or "",
        "body": _short(item.get("body") or "", 300),
        "resolved_by": item.get("resolved_by") or "",
        "dangling": bool(item.get("dangling")),
        "replies": [
            {
                "id": reply.get("id"),
                "author": reply.get("author") or "",
                "body": _short(reply.get("body") or "", 200),
            }
            for reply in item.get("replies") or []
        ],
    }
    return card


def comments_answer(report, name: str = "") -> dict:
    """Compact response for confluence-comments: page card, counts, and compact comments."""
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return dict(report)
    answer = _kept(
        report,
        KEEP_ALWAYS + ("page", "title", "url", "version", "status", "location", "counts", "out", "report-file"),
    )
    answer["count"] = report.get("count", len(report.get("comments") or ()))
    answer["comments"] = [_comment_short(item) for item in report.get("comments") or []]
    return answer


def _resolve_short(item: dict) -> dict:
    short = {"id": item.get("id")}
    for key in ("from", "to", "status", "author", "resolved_by", "why", "error"):
        if item.get(key):
            short[key] = item[key]
    if item.get("selection"):
        short["selection"] = _short(item["selection"], 120)
    if item.get("body"):
        short["body"] = _short(item["body"], 160)
    return short


def comment_resolve_answer(report, name: str = "") -> dict:
    """Compact response for confluence-comment-resolve: verdict, action, changed items, and errors.
    """
    if not isinstance(report, dict):
        return report
    answer = _kept(
        report,
        KEEP_ALWAYS
        + ("mode", "action", "target-status", "status", "message", "needs", "error", "note")
        + ("page", "title", "url", "counts", "counts-after", "unknown-ids"),
    )
    if "verified" in report and report["verified"] is not None:
        answer["verified"] = report["verified"]
    for key in ("changes", "changed", "unchanged", "failed"):
        if report.get(key):
            answer[key] = [_resolve_short(item) for item in report[key]]
    if report.get("problems"):
        answer["problems"] = list(report["problems"])
    answer.update(_kept(report, ("out", "report-file")))
    return answer


# -- write commands: issue-update, issue-comment, issue-create, mr-update ---------
#
# Agents invoke these repeatedly in sequence (a single issue workflow can span a dozen
# transitions, where full reports quickly bloat context). Compact output keeps only the verdict
# and written fields, while failures return full details (reason, valid field values, retry key)
# immediately. The `message` field duplicates response fields and is kept only in dry-run plans.

#: Summary of a transition screen field kept in compact `issue-update` output.
MOVED_FIELD_KEYS = ("name", "sent", "kept")


def transitions_answer(report, name: str = "") -> dict:
    """Short issue-transitions response: open subtasks, transitions, and required fields."""
    if not isinstance(report, dict) or not report.get("ok"):
        return dict(report) if isinstance(report, dict) else report
    answer = _kept(report, KEEP_ALWAYS + ("issue", "status", "open-subtasks", "out", "report-file"))
    rows = []
    for item in report.get("transitions") or []:
        card = {"id": item.get("id"), "name": item.get("name"), "to": item.get("to")}
        if item.get("closing"):
            card["closing"] = True
        if item.get("open-subtasks"):
            card["open-subtasks"] = list(item["open-subtasks"])
        req = item.get("required-fields") or []
        if req:
            card["required-fields"] = list(req)
        selected_fields = {}
        optional = []
        for field_id, fmeta in (item.get("fields") or {}).items():
            fmeta = fmeta or {}
            if "allowedValues" in fmeta:
                selected_fields[field_id] = fmeta
            elif not fmeta.get("required"):
                label = fmeta.get("name") or field_id
                optional.append(f"{label} ({field_id})" if label != field_id else field_id)
        if selected_fields:
            card["fields"] = selected_fields
        if optional:
            card["optional-fields"] = optional
        rows.append(card)
    answer["transitions"] = rows
    return answer


def update_answer(report, name: str = "") -> dict:
    """Compact `issue-update` output: prior/new status and transition fields marked `kept`.

    `status-change` records the status before and after the transition, while `already`
    records an unchanged status. Transition screen fields and resolution retain their name,
    submitted value, and `kept` flag; if a transition clears the resolution, `stored` shows
    the value remaining on the issue. Edits without a transition use `changes` and
    `assignee`, dry-run plans include `message`, `needs`, and allowed values for missing
    fields, and `full` restores before/after issue cards, transition metadata, field IDs,
    name-disambiguation details, and profile context.
    """
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return dict(report)
    answer = _kept(report, KEEP_ALWAYS + ("mode", "issue", "status"))
    change = report.get("status-change")
    if isinstance(change, dict):
        answer["status-change"] = {"from": change.get("from"), "to": change.get("to")}
        if change.get("already"):
            answer["status-change"]["already"] = True
    moved = [
        {key: item.get(key) for key in MOVED_FIELD_KEYS}
        for item in report.get("transition-fields") or []
        if "kept" in item
    ]
    if moved:
        answer["transition-fields"] = moved
    resolution = report.get("resolution")
    if isinstance(resolution, dict) and "kept" in resolution:
        answer["resolution"] = {"sent": resolution.get("sent"), "kept": resolution["kept"]}
        if not resolution["kept"]:
            answer["resolution"]["stored"] = resolution.get("stored")
    if report.get("status") == "planned":
        answer.update(_kept(report, ("message", "needs", "missing-fields", "open-subtasks")))
    else:
        answer.update(_kept(report, ("changes", "assignee", "open-subtasks")))
    _markup_brief(answer, report)
    answer.update(_kept(report, ("warning", "out", "report-file")))
    return answer


def _markup_brief(answer: dict, report: dict) -> None:
    """Include markup normalization and render-check details when present."""
    markup = report.get("markup")
    if isinstance(markup, dict) and markup.get("normalized"):
        answer["markup"] = markup
    render_check = report.get("render-check")
    if isinstance(render_check, dict) and render_check.get("checked"):
        answer["render-check"] = render_check


def comment_answer(report, name: str = "") -> dict:
    """Compact `issue-comment` output: verdict and comment ID/URL.

    Both newly added and `already`-existing comments are returned as a `comment` card with
    ID and URL (omitting `message`, which would duplicate the URL). Dry-run plans include
    `message` and `needs`; `full` adds the issue card, source file, text length, author, and
    timestamp.
    """
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return dict(report)
    answer = _kept(report, KEEP_ALWAYS + ("mode", "issue", "status", "verified", "already"))
    comment = report.get("comment")
    if isinstance(comment, dict):
        answer["comment"] = _kept(comment, ("id", "url"))
    if report.get("status") == "planned":
        answer.update(_kept(report, ("message", "needs")))
    _markup_brief(answer, report)
    answer.update(_kept(report, ("warning", "report-file")))
    return answer


def create_answer(report, name: str = "") -> dict:
    """Compact `issue-create` output: verdict, issue key, parent (if subtask), and URL.

    The key appears under both `key` and `issue` as in the full report. Dry-run plans
    include `message` (issue type, parent if any, summary, assignee path) and `needs`;
    `full` adds project, type source, screen and required fields, role fields, assignee,
    and the re-read issue card.
    """
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return dict(report)
    answer = _kept(
        report,
        KEEP_ALWAYS + ("mode", "status", "issue", "key", "parent", "url", "verified"),
    )
    if report.get("status") == "planned":
        answer.update(_kept(report, ("message", "needs", "allowed-values")))
    _markup_brief(answer, report)
    answer.update(_kept(report, ("warning", "out", "report-file")))
    return answer


#: Summary of the MR card kept in compact `mr-update` output.
MR_BRIEF_KEYS = ("iid", "state", "draft", "url")


def mr_update_answer(report, name: str = "") -> dict:
    """Compact `mr-update` output: verdict, message, and a short MR card.

    `message` is always kept because it states the MR title and project (MR IIDs overlap
    across projects) or the skip reason. The MR card contains IID, state, draft flag, and
    URL; dry-run plans add the first modified description hunk (`difference`), and `full`
    adds pipeline details, project/MR resolution sources, issue keys from the description,
    and the updated title.
    """
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return dict(report)
    answer = _kept(report, KEEP_ALWAYS + ("mode", "status", "message", "needs", "verified"))
    card = report.get("merge-request")
    if isinstance(card, dict):
        answer["merge-request"] = {key: card.get(key) for key in MR_BRIEF_KEYS}
    answer.update(_kept(report, ("draft-change", "title-change", "reviewer-change", "reviewers")))
    if report.get("status") == "planned":
        answer.update(_kept(report, ("difference",)))
    answer.update(_kept(report, ("warning", "report-file")))
    return answer


def mr_list_answer(report, name: str = "") -> dict:
    """Short mr-list response for the elemctl/MCP surface."""
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return dict(report)
    answer = _kept(report, KEEP_ALWAYS + ("project", "filters", "count", "report-file"))
    answer["merge-requests"] = list(report.get("merge-requests") or [])
    return answer


def issue_search_answer(report, name: str = "") -> dict:
    """Short issue-search response for the elemctl/MCP surface."""
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return dict(report)
    answer = _kept(
        report,
        KEEP_ALWAYS + ("jql", "start", "limit", "total", "shown", "truncated", "report-file"),
    )
    answer["issues"] = [
        {
            key: item.get(key)
            for key in ("id", "key", "summary", "status", "type", "assignee", "updated")
        }
        for item in report.get("issues") or []
    ]
    return answer


def confluence_search_answer(report, name: str = "") -> dict:
    """Short confluence-search response for the elemctl/MCP surface."""
    if not isinstance(report, dict):
        return report
    if not report.get("ok"):
        return dict(report)
    answer = _kept(
        report,
        KEEP_ALWAYS + ("cql", "start", "limit", "total", "shown", "truncated", "report-file"),
    )
    answer["results"] = [
        {
            key: item.get(key)
            for key in ("id", "title", "space", "type", "version", "url")
        }
        for item in report.get("results") or []
    ]
    return answer


def doc_pull_answer(report, name: str = "") -> dict:
    """Compact `doc-pull` output: page card, output directory, and section list with word counts.
    """
    if not isinstance(report, dict) or not report.get("ok"):
        return report
    answer = _kept(
        report,
        KEEP_ALWAYS + ("id", "title", "space", "url", "base-version", "dir", "manifest", "count", "out", "report-file"),
    )
    if isinstance(report.get("sections"), list):
        answer["sections"] = [
            _kept(sec, ("index", "title", "file", "words", "budget"))
            for sec in report["sections"]
        ]
    return answer


def doc_journal_answer(report, name: str = "") -> dict:
    """Compact `doc-journal` output: verdict, page, journal row number, and verification status."""
    if not isinstance(report, dict) or not report.get("ok"):
        return report
    answer = _kept(
        report,
        KEEP_ALWAYS + ("mode", "status", "message", "needs", "date", "author", "how", "row", "base-version", "out", "report-file"),
    )
    page = _publish_page(report.get("page"), report.get("result") or {}, report.get("current") or {})
    if page:
        answer["page"] = page
    compare = report.get("compare")
    if isinstance(compare, dict):
        answer["compare"] = {"same": compare.get("same"), "normalized": bool(compare.get("normalized"))}
    return answer


def doc_cp_answer(report, name: str = "") -> dict:
    """Compact `doc-cp` output: verdict, page, updated checkpoints and stages, and verification
    status.
    """
    if not isinstance(report, dict) or not report.get("ok"):
        return report
    answer = _kept(
        report,
        KEEP_ALWAYS + ("mode", "status", "message", "needs", "cp", "cp-status", "date", "changes", "base-version", "out", "report-file"),
    )
    page = _publish_page(report.get("page"), report.get("result") or {}, report.get("current") or {})
    if page:
        answer["page"] = page
    compare = report.get("compare")
    if isinstance(compare, dict):
        answer["compare"] = {"same": compare.get("same"), "normalized": bool(compare.get("normalized"))}
    return answer


def doc_check_answer(report, name: str = "") -> dict:
    """Compact `doc-check` output: verdict, section counts, and list of violations."""
    if not isinstance(report, dict):
        return report
    answer = _kept(
        report,
        KEEP_ALWAYS
        + ("file", "dir", "page", "title", "xml-valid", "markup", "budget-ok", "sections")
        + ("referenced-attachments", "missing-attachments", "problems", "error", "out", "report-file"),
    )
    answer.update(_typography(report))
    return answer


def _ci_job_card(job: dict) -> dict:
    """Short job card: always includes ID, name, and status; duration and failure reason appear
    only when present (avoids trailing `null` on running jobs).
    """
    card = {"id": job.get("id"), "name": job.get("name"), "status": job.get("status")}
    if job.get("duration") is not None:
        card["duration"] = job["duration"]
    if job.get("failure-reason"):
        card["failure-reason"] = job["failure-reason"]
    return card


def _kept(report: dict, keys) -> dict:
    """Include only non-empty report fields from the allowlist."""
    return {key: report[key] for key in keys if report.get(key) not in (None, "", [], {})}


def _contour(card) -> str:
    """Single-line profile context: profile name and its resolution source."""
    if not isinstance(card, dict) or not card.get("name"):
        return ""
    source = str(card.get("source") or "")
    return source if card["name"] in source else " – ".join(
        part for part in (str(card["name"]), source) if part
    )


def _step_answer(step: dict, report: dict) -> dict:
    status = str(step.get("status") or "")
    row = {"step": step.get("step"), "status": status}
    passed = status in OK_STATUSES
    fact = _fact(step, report)
    if fact:
        row["fact"] = fact
    message = _one_line(step.get("message"))
    if message and not passed:
        row["message"] = message
    elif message and not fact:
        row["message"] = _short(message, 160)
    for key in (
        "warning",
        "hint",
        "needs",
        "transition-snapshots",
        "mcp-wait-capped",
        "mcp-wait-budget",
        "skip-ci",
        "reviewers",
        "verified",
    ):
        if step.get(key):
            row[key] = step[key]
    if step.get("draft-change"):
        row["draft-change"] = step["draft-change"]
    source_branch = step.get("source-branch")
    if isinstance(source_branch, dict) and (
        source_branch.get("removed") is False or source_branch.get("deleted-by-devflow")
    ):
        row["source-branch"] = source_branch
    jobs = [
        {
            "id": job.get("id"),
            "name": job.get("name"),
            "stage": job.get("stage"),
            "reason": job.get("failure-reason"),
            "url": job.get("url"),
        }
        for key in ("failed-jobs", "target-failed-jobs")
        for job in step.get(key) or []
    ]
    if jobs and not passed:
        row["failed-jobs"] = jobs
    if step.get("poll-failures"):
        # Keep on passed steps as well to prove network resilience, not only on failures.
        row["poll-failures"] = step["poll-failures"]
    if step.get("target-jobs-error"):
        # Keep on passed `merge` steps too: merge status reflects the merge itself, while the
        # target-branch pipeline may still have no jobs.
        row["target-jobs-error"] = step["target-jobs-error"]
    post_check = step.get("post-check")
    if isinstance(post_check, dict) and post_check.get("ok") is False:
        # Same rationale: `merge` stays `ok` once merged, while post-merge checks may fail and
        # would otherwise only appear in `message` (omitted on compact passed steps).
        row["post-check"] = post_check
    return row


def _typography(report: dict) -> dict:
    """Typography check results: report findings only so clean checks take no space."""
    checks = report.get("typography")
    if not isinstance(checks, dict):
        return {}
    found = {key: checks[key] for key in ("problems", "warnings") if checks.get(key)}
    return {"typography": found} if found else {}


# -- helpers --------------------------------------------------------------------


def _one_line(value) -> str:
    """Single-line value: newlines break the summary layout."""
    return " ".join(str(value if value is not None else "").split())


def _short(value, limit: int) -> str:
    text_value = _one_line(value)
    return text_value if len(text_value) <= limit else text_value[: limit - 3].rstrip() + "..."

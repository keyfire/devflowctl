"""Read an MR by number: state, merge readiness, conflicts, and head pipeline.

Unlike mr-ready, this only inspects the MR card and its head pipeline without running a trial
merge or checking sibling MRs. Merged MRs report who merged them (via gitlab.merged_by, handling
both merge_user and merged_by), when, and with which commit; open MRs resolve the head commit
from the source branch rather than the lagging card sha and look up the pipeline by commit when
head_pipeline is stale. Running or failed pipelines include their active or failed jobs.
Read-only: uses only GitLab GET requests and never touches the working directory.
"""

from __future__ import annotations

from . import gitlab
from .errors import ConfigError, TransportError
from .gitlabread import Reader
from .httpjson import save_text
from .mrready import wanted_iids
from .mrupdate import find_merge_request
from .taskclose import duration_words


def _pipeline_of_head(reader: Reader, mr: dict, head: str) -> dict:
    """Head pipeline info: {"pipeline", "found-by", "stale"} from the MR card or commit lookup."""
    carded = mr.get("head_pipeline") or None
    if carded and gitlab.pipeline_fresh(carded, head):
        return {"pipeline": carded, "found-by": "карточка MR"}
    facts = {}
    if carded:
        facts["stale"] = {"id": carded.get("id"), "sha": carded.get("sha")}
    try:
        found = gitlab.pick_pipeline(gitlab.pipelines_for_sha(reader.client, reader.project, head), head)
    except TransportError as error:
        return {**facts, "pipeline": None, "error": str(error)}
    if found:
        return {**facts, "pipeline": found, "found-by": "поиск по коммиту головы"}
    return {**facts, "pipeline": None}


def _jobs_of(reader: Reader, pipeline: dict) -> dict:
    """Running, pending, and failed pipeline jobs: {"running", "failed", ...} or {"error"}."""
    try:
        jobs, reply, _ = gitlab.pipeline_jobs_listing(reader.client, reader.project, pipeline["id"])
    except TransportError as error:
        return {"error": str(error)}
    if not reply.ok:
        return {"error": gitlab.explain(reply, f"джобы конвейера {pipeline['id']}")}
    summary = gitlab.summarize_jobs(jobs)
    in_progress = gitlab.jobs_in_progress(jobs)
    running = [job for job in in_progress if job.get("status") == "running"]
    waiting = [job for job in in_progress if job.get("status") != "running"]
    result = {
        "running": running,
        "failed": [
            {"id": job.get("id"), "name": job.get("name"), "reason": job.get("failure-reason")}
            for job in summary.get("failed") or []
        ],
    }
    if waiting:
        by_status: dict[str, int] = {}
        for job in waiting:
            status = str(job.get("status") or "waiting")
            by_status[status] = by_status.get(status, 0) + 1
        result["waiting-count"] = len(waiting)
        result["waiting-by-status"] = by_status
        result["waiting"] = waiting
    return result


def _jobs_words(jobs: dict) -> str:
    """Format pipeline jobs as a single line: running jobs with duration, pending count, and failed
    jobs with IDs.
    """
    parts = []
    extra_waiting = 0
    for job in jobs.get("running") or []:
        seconds = job.get("seconds")
        if job.get("status") == "running":
            spent = f" {duration_words(seconds)}" if isinstance(seconds, (int, float)) else ""
            parts.append(f"идёт {job.get('name')}{spent}")
        else:
            extra_waiting += 1
    waiting_count = jobs.get("waiting-count")
    if waiting_count is None:
        waiting_count = len(jobs.get("waiting") or []) + extra_waiting
    if waiting_count:
        parts.append(f"ждут раннера: {waiting_count}")
    for job in jobs.get("failed") or []:
        parts.append(f"упала {job.get('name')} (ci-trace --job {job.get('id')})")
    return ", ".join(parts)


def _card(mr: dict) -> dict:
    """MR card for reporting: state, branches, participants, timestamps, and merge readiness."""
    readiness = gitlab.merge_readiness(mr)
    merger = gitlab.merged_by(mr)
    author = mr.get("author") or {}
    closer = mr.get("closed_by") or {}
    card = {
        **gitlab.mr_card(mr),
        "source-branch": mr.get("source_branch"),
        "target-branch": mr.get("target_branch"),
        "author": author.get("username") or None,
        "created-at": mr.get("created_at"),
        "updated-at": mr.get("updated_at"),
        "readiness": readiness.get("state"),
        "readiness-reason": readiness.get("reason") or None,
    }
    if merger:
        card["merged-by"] = merger
    if mr.get("merged_at"):
        card["merged-at"] = mr.get("merged_at")
    if mr.get("state") == "closed":
        card["closed-at"] = mr.get("closed_at")
        card["closed-by"] = closer.get("username") or None
    card.pop("pipeline", None)
    return card


def _state_words(card: dict) -> str:
    """Human-readable MR state: merged (by whom and when), closed, or open with merge readiness."""
    state = card.get("state")
    if state == "merged":
        merger = card.get("merged-by") or {}
        who = f" ({merger.get('username')})" if merger.get("username") else ""
        when = f" {card['merged-at']}" if card.get("merged-at") else ""
        commit = card.get("merge-commit") or ""
        return f"слит{when}{who}" + (f", merge-коммит {commit[:8]}" if commit else "")
    if state == "closed":
        return "закрыт без слияния" + (f" {card['closed-at']}" if card.get("closed-at") else "")
    detailed = card.get("detailed-merge-status") or "статус не назван"
    ready = card.get("readiness") == "ready"
    words = f"открыт{', черновик' if card.get('draft') else ''}, {detailed}"
    # GitLab's status is not a final verdict: it ignores the target branch pipeline and sibling
    # MRs; only mr-ready determines whether an MR can be merged.
    words += " – GitLab слиянию не препятствует" if ready else (
        f" – {card['readiness-reason']}" if card.get("readiness-reason") else ""
    )
    if card.get("has-conflicts") is True and card.get("detailed-merge-status") != "conflict":
        words += ", есть конфликты с целевой веткой"
    elif card.get("has-conflicts") is False:
        words += ", конфликтов нет"
    return words


def _resolve_mr(mr="", iid="", mr_iid="") -> str:
    """Normalize mr and its aliases iid / mr_iid to a single value; raise ConfigError before
    network calls if they conflict.
    """
    given: list[tuple[str, str]] = []
    for name, value in (("mr", mr), ("iid", iid), ("mr_iid", mr_iid)):
        raw = "" if value is None else str(value).strip()
        if raw:
            given.append((name, raw))
    if not given:
        return ""
    if len(given) == 1:
        return given[0][1]
    parsed: list[tuple[str, int]] = []
    for name, raw in given:
        iids, bad = wanted_iids(raw)
        if bad or len(iids) > 1:
            return raw
        if iids:
            parsed.append((name, iids[0]))
    if not parsed:
        return ""
    unique = dict.fromkeys(num for _, num in parsed)
    if len(unique) == 1:
        return str(next(iter(unique)))
    if len(parsed) == 2:
        raise ConfigError(
            f"указаны два разных номера MR: {parsed[0][0]}={parsed[0][1]} и "
            f"{parsed[1][0]}={parsed[1][1]}; оставьте один"
        )
    details = ", ".join(f"{name}={num}" for name, num in parsed)
    raise ConfigError(f"указаны разные номера MR: {details}; оставьте один")


def mr_get(
    *,
    profile=None,
    mr="",
    iid="",
    mr_iid="",
    source: str = "",
    body: bool = False,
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
    """Read an MR: card, merge readiness, head pipeline, and its jobs. Read-only.

    Identify the MR by number (mr or alias iid / mr_iid) or source branch (source); if omitted,
    uses the MR for the current working directory branch when it clones this project. The
    response includes only the description length; pass body for the full text or out to
    write it to a UTF-8 file (use mr-update to edit it).
    """
    resolved_mr = _resolve_mr(mr, iid, mr_iid)
    reader = Reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    found = find_merge_request(reader, resolved_mr, source)
    if "error" in found:
        return reader.refuse(found["error"])
    full = found["mr"]
    card = _card(full)
    iid = card.get("iid")
    description = str(full.get("description") or "")
    facts = {
        "merge-request": card,
        "mr-source": found["source"],
        "url": card.get("url"),
        "description-length": len(description),
    }
    if body:
        facts["description"] = description
    if out:
        facts["out"] = save_text(out, description)

    head, head_source = str(full.get("sha") or ""), "карточка MR"
    if card.get("state") == "opened" and card.get("source-branch"):
        # An open MR's head comes from the branch: the card's sha lags briefly after a push.
        try:
            branch_head = gitlab.branch_head(reader.client, reader.project, card["source-branch"])
        except TransportError as error:
            reader.say(f"голова ветки {card['source-branch']} не прочитана: {error}")
            branch_head = ""
        if branch_head:
            head, head_source = branch_head, f"ветка {card['source-branch']}"
    facts["head"] = {"sha": head or None, "source": head_source}
    if head and head != full.get("sha"):
        facts["head"]["card-sha"] = full.get("sha")

    pipeline_words = "конвейера у головы нет"
    if head:
        located = _pipeline_of_head(reader, full, head)
        pipeline = located.get("pipeline")
        if pipeline:
            facts["pipeline"] = {
                **gitlab.pipeline_card(pipeline),
                "found-by": located.get("found-by"),
            }
            state = gitlab.pipeline_state(pipeline)
            jobs = _jobs_of(reader, pipeline) if state in ("running", "failed") else {}
            if jobs.get("error"):
                facts["jobs-error"] = jobs["error"]
            elif jobs:
                facts["jobs"] = jobs
            listed = _jobs_words(jobs) if not jobs.get("error") else ""
            pipeline_words = (
                f"конвейер {pipeline.get('id')} у головы {head[:8]}: {pipeline.get('status')}"
                + (f" ({listed})" if listed else "")
            )
        elif located.get("error"):
            facts["pipeline-error"] = located["error"]
            pipeline_words = f"конвейер головы не прочитан: {located['error']}"
        if located.get("stale"):
            facts["stale-pipeline"] = located["stale"]
            if not pipeline:
                pipeline_words += (
                    f" (карточка ещё держит конвейер {located['stale']['id']} прежнего коммита "
                    f"{str(located['stale'].get('sha') or '')[:8]})"
                )
    message = (
        f"MR !{iid} \"{card.get('title') or ''}\" {_state_words(card)}; {pipeline_words}"
    )
    reader.say(message)
    return reader.report(**facts, message=message)


__all__ = ["mr_get"]

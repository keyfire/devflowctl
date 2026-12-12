"""MR readiness summary: per-MR verdict and rejection reasons.

Verifies that the verdict aggregates six checks (MR state, head pipeline, target branch
pipeline, trial merge, target branch changes since base, and files shared with open sibling
MRs), access denials or missing MRs render as single lines instead of tracebacks, and all
requests are read-only.

Runs offline against recorded responses; trial merge and target diff run against a real git repo
to prove actual conflict detection rather than just call shapes.
"""

from __future__ import annotations

import subprocess

from devflowctl import brief, gitlab, mrready
from devflowctl.httpjson import JsonApi

from fixtures import (
    CONTOUR,
    HEAD_SHA,
    MR_CONFLICT,
    MR_OPEN,
    MR_RUNNING_PIPELINE,
    MR_STALE_PIPELINE,
    OLD_SHA,
    PIPELINE_RUNNING,
    PIPELINE_SUCCESS,
    RouteTransport,
)

PROJECT = "acme/web"
NEIGHBOUR = {
    **MR_OPEN,
    "iid": 63,
    "title": "Соседняя задача",
    "source_branch": "feature/WEB-34",
    "web_url": "https://git.example.com/acme/web/-/merge_requests/63",
}


def client(transport):
    return JsonApi(base="https://git.example.com/api/v4", transport=transport)


def queue(transport, mr="62", **kwargs):
    """Command with stubbed GitLab: project is passed explicitly with no default clone directory.
    """
    kwargs.setdefault("project", PROJECT)
    kwargs.setdefault("repo", "нет-такого-каталога")
    return mrready.mr_ready(profile=CONTOUR, client=client(transport), mr=mr, **kwargs)


def routes(cards=None, *, target_pipeline=None, opened=(), files=None,
           pipelines_refusal=None, opened_refusal=None):
    """Stubbed GitLab responses: MR details by IID, target branch pipelines, open MRs targeting it,
    and changed files per MR.

    pipelines_refusal and opened_refusal replace the 200 response with (code, body) to
    verify that failures in these two reads do not crash the whole summary. The diffs route
    is registered before MR details because the stub matches the first substring hit, and
    "/merge_requests/62" is a prefix of ".../merge_requests/62/diffs".
    """
    cards = {62: MR_OPEN} if cards is None else cards
    transport = RouteTransport()
    for iid, paths in (files or {}).items():
        transport.add(
            "GET",
            f"/merge_requests/{iid}/diffs",
            200,
            [{"old_path": path, "new_path": path} for path in paths],
        )
    for iid, card in cards.items():
        transport.add("GET", f"/merge_requests/{iid}", 200, card)
    if opened_refusal:
        transport.add("GET", "/merge_requests?", *opened_refusal)
    else:
        transport.add("GET", "/merge_requests?", 200, list(opened))
    if pipelines_refusal:
        transport.add("GET", "/pipelines", *pipelines_refusal)
    else:
        transport.add("GET", "/pipelines", 200, [target_pipeline] if target_pipeline else [])
    return transport


def card_of(report, iid: int = 62) -> dict:
    return next(item for item in report["merge-requests"] if item["iid"] == iid)


# -- single-MR verdict ---------------------------------------------------------


def test_a_mergeable_mr_with_a_green_head_pipeline_is_ready():
    report = queue(routes())

    assert report["ok"] is True and report["ready"] is True
    card = card_of(report)
    assert card["ready"] is True and card["reasons"] == []
    assert card["pipeline"]["fresh"] is True
    assert "готов к слиянию" in card["message"] and f"!{card['iid']}" in card["message"]


def test_a_running_head_pipeline_holds_the_merge():
    report = queue(routes({62: MR_RUNNING_PIPELINE}))

    card = card_of(report)
    assert report["ready"] is False and card["ready"] is False
    assert any(str(PIPELINE_RUNNING["id"]) in reason for reason in card["reasons"])
    assert "не готов" in card["message"]


def test_a_pipeline_of_another_commit_is_not_the_head_pipeline():
    """Key pitfall: an old green pipeline for a previous head must not pass as checking the new
    head.
    """
    report = queue(routes({62: MR_STALE_PIPELINE}))

    card = card_of(report)
    assert card["ready"] is False and card["pipeline"]["fresh"] is False
    reason = "; ".join(card["reasons"])
    assert OLD_SHA[:8] in reason and HEAD_SHA[:8] in reason


def test_a_conflicting_merge_status_is_named_in_words():
    """detailed_merge_status uses the same wording as the merge step."""
    report = queue(routes({62: MR_CONFLICT}))

    card = card_of(report)
    assert card["ready"] is False
    assert gitlab.MERGE_BLOCKERS["conflict"] in card["reasons"]


def test_a_draft_is_answered_with_the_command_that_removes_the_mark_only():
    """Draft with a green pipeline: clear draft status without git, otherwise the mr step with
    --ready would merge ahead master first and retrigger the pipeline.
    """
    draft = {**MR_OPEN, "title": "Draft: " + MR_OPEN["title"], "draft": True,
             "detailed_merge_status": "draft_status"}
    report = queue(routes({62: draft}))

    card = card_of(report)
    assert card["ready"] is False
    assert any("mr-update 62 --ready --apply" in reason for reason in card["reasons"])
    assert "mr-update 62 --ready --apply" in card["message"]


def test_a_running_pipeline_of_the_target_branch_holds_the_queue():
    """Master pipeline is running: merging on top risks compounding failures in the queue."""
    report = queue(routes(target_pipeline={**PIPELINE_RUNNING, "id": 165999, "ref": "master"}))

    card = card_of(report)
    assert card["ready"] is False
    assert card["target-pipeline"]["id"] == 165999
    assert any("master" in reason for reason in card["reasons"])


def test_files_shared_with_a_neighbour_mr_are_named():
    """File overlap with a sibling open MR is a warning, not a blocker: merging is allowed, but a
    human decides the merge order.
    """
    transport = routes(
        opened=(MR_OPEN, NEIGHBOUR),
        files={62: ["acme/tasks/словарь.json", "acme/tasks/Главная.py"],
               63: ["acme/tasks/словарь.json"]},
    )
    report = queue(transport)

    card = card_of(report)
    assert card["ready"] is True, "общие файлы слиянию не мешают"
    assert card["shared-files"] == [
        {"iid": 63, "files": ["acme/tasks/словарь.json"], "count": 1}
    ]
    assert "словарь.json" in card["message"]


# -- multiple MRs per call and refusals ----------------------------------------


def test_several_mrs_are_answered_in_one_call():
    report = queue(
        routes({62: MR_OPEN, 63: {**NEIGHBOUR, "head_pipeline": PIPELINE_RUNNING}}),
        mr="62, !63",
    )

    assert [card["iid"] for card in report["merge-requests"]] == [62, 63]
    assert card_of(report, 62)["ready"] is True
    assert card_of(report, 63)["ready"] is False
    assert report["ready"] is False
    assert "!62" in report["message"] and "!63" in report["message"]


def test_a_refused_mr_is_a_line_and_the_rest_are_still_answered():
    transport = routes({62: MR_OPEN})
    transport.add("GET", "/merge_requests/999", 403, {"message": "403 Forbidden"})
    report = queue(transport, mr="62,999")

    assert report["ok"] is False, "про названный MR ответить не удалось"
    refused = card_of(report, 999)
    assert refused["ready"] is False and "403" in refused["error"]
    assert "999" in refused["message"]
    assert card_of(report, 62)["ready"] is True


def test_a_missing_mr_is_a_line_too():
    transport = routes({62: MR_OPEN})
    transport.add("GET", "/merge_requests/999", 404, {"message": "404 Not found"})
    report = queue(transport, mr="999")

    assert report["ok"] is False
    assert "404" in card_of(report, 999)["error"]


def test_a_refused_target_pipeline_read_is_a_note_not_a_crash():
    """A 403 on target branch pipelines (the second read, after MR details) previously raised an
    uncaught GitLabRefusal, which
    test_a_refused_mr_is_a_line_and_the_rest_are_still_answered missed by failing on the
    first read. Both MRs target the same branch so pipelines are queried once via
    Ready._targets cache, yet the failure must affect only this MR's check without breaking
    the sibling's output.
    """
    transport = routes(
        {62: MR_OPEN, 63: NEIGHBOUR},
        pipelines_refusal=(403, {"message": "403 Forbidden"}),
    )

    report = queue(transport, mr="62,63")

    assert report["ok"] is True, "карточки обоих MR прочитались – отказ не в них"
    for iid in (62, 63):
        card = card_of(report, iid)
        assert card.get("read") is not False, f"MR !{iid} остаётся прочитанным"
        assert card["target-pipeline"] is None
        assert any("403" in note for note in card["notes"])
    assert card_of(report, 63)["ready"] is True, "сосед получает свой вердикт, а не падение"


def test_a_refused_neighbours_read_is_a_note_not_a_crash():
    """A 403 on open target MRs occurs while checking shared_files, which also lacked error
    handling. With two MRs targeting the same branch, the second must still receive a
    response.
    """
    transport = routes(
        {62: MR_OPEN, 63: NEIGHBOUR},
        opened_refusal=(403, {"message": "403 Forbidden"}),
    )

    report = queue(transport, mr="62,63")

    assert report["ok"] is True
    for iid in (62, 63):
        card = card_of(report, iid)
        assert card.get("read") is not False, f"MR !{iid} остаётся прочитанным"
        assert card["shared-files"] == []
        assert any("403" in note for note in card["notes"])
    assert card_of(report, 63)["ready"] is True, "сосед получает свой вердикт, а не падение"


def test_garbage_instead_of_a_number_is_refused_with_the_word():
    report = queue(routes(), mr="62, ветка")

    assert report["ok"] is False and "ветка" in report["error"]


def test_the_command_only_reads():
    transport = routes()
    queue(transport)

    assert {call["method"] for call in transport.calls} == {"GET"}


# -- trial merge and target branch changes: real git ---------------------------


def git(tree, *args):
    return subprocess.run(
        ["git", "-C", str(tree), *args], check=True, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
     stdin=subprocess.DEVNULL).stdout.strip()


def clone(tmp_path, *, conflict: bool):
    """Git repo with origin/master and the feature branch head; when conflict is set, the target
    branch modifies the same file so the trial merge must detect it.
    """
    tree = tmp_path / "клон"
    tree.mkdir()
    git(tree, "init", "-q", "-b", "master", ".")
    git(tree, "config", "user.email", "тест@тест")
    git(tree, "config", "user.name", "тест")
    (tree / "общий.txt").write_text("база\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "база")
    base = git(tree, "rev-parse", "HEAD")
    git(tree, "checkout", "-q", "-b", "задача")
    (tree / "общий.txt").write_text("ветка задачи\n", encoding="utf-8")
    git(tree, "commit", "-qam", "правка ветки")
    head = git(tree, "rev-parse", "HEAD")
    git(tree, "checkout", "-q", "master")
    if conflict:
        (tree / "общий.txt").write_text("правка целевой\n", encoding="utf-8")
    else:
        (tree / "соседний.txt").write_text("правка целевой\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "правка целевой")
    target = git(tree, "rev-parse", "HEAD")
    git(tree, "update-ref", "refs/remotes/origin/master", target)
    return tree, base, head, target


def test_a_trial_merge_finds_the_conflict_without_a_working_tree(tmp_path):
    tree, _, head, _ = clone(tmp_path, conflict=True)
    before = git(tree, "for-each-ref", "--format=%(refname) %(objectname)")

    report = queue(routes({62: {**MR_OPEN, "sha": head,
                                "head_pipeline": {**PIPELINE_SUCCESS, "sha": head}}}),
                   repo=str(tree))

    card = card_of(report)
    assert card["trial-merge"] == {"checked": True, "clean": False, "conflicts": ["общий.txt"]}
    assert card["ready"] is False
    assert "общий.txt" in "; ".join(card["reasons"])
    # Leaves working tree, branches, and current HEAD completely untouched.
    assert git(tree, "status", "--porcelain") == ""
    assert git(tree, "for-each-ref", "--format=%(refname) %(objectname)") == before


def test_a_clean_trial_merge_names_what_the_target_branch_moved(tmp_path):
    tree, base, head, target = clone(tmp_path, conflict=False)

    report = queue(routes({62: {**MR_OPEN, "sha": head,
                                "head_pipeline": {**PIPELINE_SUCCESS, "sha": head}}}),
                   repo=str(tree))

    card = card_of(report)
    assert card["trial-merge"]["clean"] is True and card["ready"] is True
    assert card["target-moved"]["commits"] == 1
    assert card["target-moved"]["files"] == ["соседний.txt"]
    assert base and target


def test_without_the_commits_the_trial_merge_says_so_instead_of_guessing(tmp_path):
    """A repo missing the required commits reports "not checked" with a reason rather than silently
    claiming "no conflicts".
    """
    tree, _, _, _ = clone(tmp_path, conflict=False)

    report = queue(routes(), repo=str(tree))

    card = card_of(report)
    assert card["trial-merge"]["checked"] is False
    assert HEAD_SHA[:8] in card["trial-merge"]["reason"]
    assert card["ready"] is True, "непроверенное пробное слияние – не отказ"
    assert any(HEAD_SHA[:8] in note for note in card["notes"])


# -- short forms ---------------------------------------------------------------


def test_the_brief_form_prints_a_line_per_mr():
    report = queue(routes({62: MR_OPEN, 63: {**NEIGHBOUR, "head_pipeline": PIPELINE_RUNNING}}),
                   mr="62,63")

    rows = brief.lines(report, "mr-ready")

    assert len(rows) == 3, "шапка и по строке на MR"
    assert "!62" in rows[1] and "готов к слиянию" in rows[1]
    assert "!63" in rows[2] and "не готов" in rows[2]


def test_the_compact_answer_keeps_the_verdict_and_drops_the_cards():
    report = queue(routes())

    answer = brief.mr_ready_answer(report, "mr-ready")

    assert answer["ready"] is True and answer["ok"] is True
    card = answer["merge-requests"][0]
    assert set(card) == {"iid", "ready", "url", "message"}
    assert "pipeline" not in card and "trial-merge" not in card

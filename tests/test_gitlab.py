"""GitLab response parsing: pipeline, jobs, and MR readiness.

Verifies core parsing behavior using recorded responses (no network): distinguishing new vs old
pipelines, identifying failed jobs and causes, and explaining merge blocks.
"""

from __future__ import annotations

from devflowctl import gitlab

from fixtures import (
    BRANCH,
    COMMIT_CODE,
    COMMIT_SKIP_CI,
    COMMITS_ALL_SKIP_CI,
    COMMITS_SKIP_CI_HEAD,
    HEAD_SHA,
    JOB_ALLOWED,
    JOB_FAILED,
    JOB_OK,
    JOB_RUNNING,
    JOB_TRACE,
    JOB_TRACE_TIMESTAMPED,
    TRACE_RELEASE_TAIL,
    TRACE_STAMPED,
    MR_CHECKING,
    MR_CONFLICT,
    MR_MERGED,
    MR_OPEN,
    OLD_SHA,
    PIPELINE_FAILED,
    PIPELINE_RUNNING,
    PIPELINE_STALE,
    PIPELINE_SUCCESS,
    RouteTransport,
    branch_card,
)
import pytest

from devflowctl.errors import GitLabRefusal, GitLabServerError, TransportError
from devflowctl.httpjson import HttpResponse, JsonApi

# -- pipeline status ------------------------------------------------------------


def test_pipeline_state_recognizes_success_running_and_failure():
    assert gitlab.pipeline_state(PIPELINE_SUCCESS) == "success"
    assert gitlab.pipeline_state(PIPELINE_RUNNING) == "running"
    assert gitlab.pipeline_state(PIPELINE_FAILED) == "failed"
    assert gitlab.pipeline_state(None) == "absent"


def test_unknown_status_counts_as_running():
    """Unknown status should keep waiting rather than be treated as success."""
    assert gitlab.pipeline_state({"status": "чего-то новое"}) == "running"


def test_manual_pipeline_is_blocked_not_success():
    assert gitlab.pipeline_state({"status": "manual"}) == "blocked"


def test_stale_pipeline_is_not_fresh():
    """Main post-push pitfall: GitLab can return the pipeline of the PREVIOUS commit."""
    assert gitlab.pipeline_fresh(PIPELINE_SUCCESS, HEAD_SHA) is True
    assert gitlab.pipeline_fresh(PIPELINE_STALE, HEAD_SHA) is False
    assert gitlab.pipeline_fresh(None, HEAD_SHA) is False


def test_pipeline_of_old_commit_differs_from_new_one():
    """Negative control: old and new pipelines have different id and sha."""
    assert PIPELINE_STALE["id"] != PIPELINE_SUCCESS["id"]
    assert PIPELINE_STALE["sha"] == OLD_SHA != HEAD_SHA


def test_pick_pipeline_takes_the_newest_run_of_the_commit():
    """A commit can have multiple pipeline runs (retries); evaluate the latest one."""
    older = {**PIPELINE_SUCCESS, "id": 165000, "status": "failed"}
    newer = {**PIPELINE_SUCCESS, "id": 165766}
    assert gitlab.pick_pipeline([older, newer, PIPELINE_STALE], HEAD_SHA)["id"] == 165766
    # Never fall back to another commit's pipeline: an empty result is safer than a mismatch.
    assert gitlab.pick_pipeline([PIPELINE_STALE], HEAD_SHA) is None
    assert gitlab.pick_pipeline([], HEAD_SHA) is None


# -- [skip ci] marker on HEAD ---------------------------------------------------


def test_skip_ci_mark_is_recognized_in_both_forms():
    """GitLab accepts both forms in any case; the check must match the same."""
    assert gitlab.skip_ci_marked("Хэндофф: задача закрыта [skip ci]")
    assert gitlab.skip_ci_marked("[CI SKIP] скиллы сессии")
    assert gitlab.skip_ci_marked("Документы [skip-ci]")
    # Negative control: plain words without brackets are not a skip marker.
    assert not gitlab.skip_ci_marked("Пропускаем ci в этом коммите")
    assert not gitlab.skip_ci_marked("")


def test_skip_ci_state_finds_the_head_by_sha_not_by_order():
    """Response ordering is a server contract that this step decision relies on."""
    state = gitlab.skip_ci_state(list(reversed(COMMITS_SKIP_CI_HEAD)), HEAD_SHA)
    assert state["head"]["id"] == HEAD_SHA
    assert state["head-marked"] is True
    assert state["total"] == 2 and state["marked"] == 1
    assert state["all-marked"] is False


def test_an_mr_of_only_marked_commits_is_all_marked():
    state = gitlab.skip_ci_state(COMMITS_ALL_SKIP_CI, HEAD_SHA)
    assert state["all-marked"] is True and state["marked"] == 2


def test_a_truncated_listing_never_says_all_are_marked():
    """An unmarked commit might reside on an unread page, so we cannot assume it is absent."""
    state = gitlab.skip_ci_state(COMMITS_ALL_SKIP_CI, HEAD_SHA, complete=False)
    assert state["all-marked"] is False and state["listing-complete"] is False


def test_a_head_outside_the_listing_leaves_no_verdict():
    """HEAD is missing from the list; do not guess which commit is HEAD."""
    assert gitlab.skip_ci_state([COMMIT_CODE], HEAD_SHA) == {}
    assert gitlab.skip_ci_state([], HEAD_SHA) == {}


def test_the_mark_is_read_from_the_whole_message_not_only_the_title():
    """The marker can appear in the commit body as well as the title."""
    commit = {"id": HEAD_SHA, "title": "Хэндофф", "message": "Хэндофф\n\n[skip ci]\n"}
    assert gitlab.commit_card(commit)["skip-ci"] is True


# -- jobs -----------------------------------------------------------------------


def test_green_pipeline_jobs_are_ok():
    summary = gitlab.summarize_jobs([JOB_OK])
    assert summary["ok"] is True
    assert summary["names"] == ["code-lint"]
    assert gitlab.job_verdict(summary) == ""


def test_failed_job_is_named_with_reason():
    """After waiting, jobs determine the verdict: which job failed and why."""
    summary = gitlab.summarize_jobs([JOB_FAILED])
    assert summary["ok"] is False
    assert summary["failed"][0]["name"] == "code-lint"
    verdict = gitlab.job_verdict(summary)
    assert "code-lint" in verdict and "runner_system_failure" in verdict


def test_allowed_failure_does_not_break_the_pipeline():
    """allow_failure jobs are failed but do not fail the pipeline: keep them in separate lists."""
    summary = gitlab.summarize_jobs([JOB_OK, JOB_ALLOWED])
    assert summary["failed"] == []
    assert summary["failed-allowed"][0]["name"] == "typo-check"
    assert summary["ok"] is True


def test_running_job_is_not_a_verdict_yet():
    summary = gitlab.summarize_jobs([JOB_RUNNING])
    assert summary["ok"] is False
    assert "ещё идут" in gitlab.job_verdict(summary)


def test_pipeline_without_jobs_is_reported_as_such():
    assert gitlab.job_verdict(gitlab.summarize_jobs([])) == "у пайплайна нет джоб"


def test_failed_job_card_carries_its_id_for_the_trace():
    """Logs are fetched by job ID; omitting it forces a manual trip back to GitLab."""
    assert gitlab.summarize_jobs([JOB_FAILED])["failed"][0]["id"] == JOB_FAILED["id"]


# -- job log --------------------------------------------------------------------


def test_log_tail_strips_ansi_codes_and_section_marks():
    """Traces contain ANSI codes and section markers that garble Windows console output."""
    tail = gitlab.log_tail(JOB_TRACE.decode("utf-8"), 30)
    assert tail[-1] == "ERROR: Job failed: exit code 1"
    assert "$ code-lint acme/tasks" in tail
    assert 'E001 неизвестный тип "Строкa"' in " ".join(tail)
    assert all("\x1b" not in line and "section_" not in line and "\r" not in line for line in tail)


def test_log_tail_strips_the_time_and_stream_stamps_of_gitlab_17():
    """GitLab 17 prefixes each log line with a timestamp and stream tag; strip them from the
    human-readable tail, and drop timestamp-only blank lines.
    """
    tail = gitlab.log_tail(JOB_TRACE_TIMESTAMPED.decode("utf-8"), 30)
    assert tail == [
        "записано файлов: 1090 -> build-out/site-en/acme/tasks",
        "Cleaning up project directory and file based variables",
        "ERROR: Job failed: exit code 1",
    ]


def test_log_tail_glues_the_pieces_before_it_strips_the_codes():
    """Runner 19.x can split "\\x1b[0K" across chunks so the continuation starts with "K".

    Stripping codes before reassembling left fragments like "\\x1b[0", "K", and "KCleaning
    up project directory...". Now the tail contains no partial escape sequences,
    single-letter "K" lines, or trailing "\\x1b[0" fragments.
    """
    tail = gitlab.log_tail(TRACE_RELEASE_TAIL.decode("utf-8"), 30)
    assert tail == [
        "upload: build/site.zip to s3://releases/site.zip",
        "Cleaning up project directory and file based variables",
        "Job succeeded",
    ]
    stamped = gitlab.clean_trace(TRACE_STAMPED.decode("utf-8"))
    assert 'Preparing the "docker" executor' in stamped
    assert all("\x1b" not in line and line.strip() != "K" for line in stamped), stamped
    assert not [line for line in stamped if line.startswith("K")], stamped


def test_logical_lines_glue_the_continuation_and_keep_the_stamp_of_the_first_piece():
    lines = gitlab.logical_lines(
        "2026-09-24T23:47:38.612092Z 00O section_start:1:prepare\r\x1b[0\n"
        "2026-09-24T23:47:38.612104Z 00O+K\x1b[0Kready\n"
        "без метки\n"
    )
    assert lines == [
        ["2026-09-24T23:47:38.612092Z", "section_start:1:prepare\r\x1b[0K\x1b[0Kready"],
        [None, "без метки"],
        [None, ""],
    ]


def test_jobs_in_progress_name_the_running_job_and_its_time_first():
    """Progress line needs the running job name and elapsed time (duration, or from started_at).
    Pending jobs follow without elapsed time; finished jobs are omitted.
    """
    now = gitlab.parse_time("2026-09-25T10:10:00Z")
    jobs = [
        {"name": "lint", "status": "success", "duration": 30.0},
        {"name": "deploy-docs", "status": "pending"},
        {"name": "build-app", "status": "running", "started_at": "2026-09-25T10:02:30Z"},
        {"name": "test", "status": "running", "duration": 95.5},
    ]
    assert gitlab.jobs_in_progress(jobs, now=now) == [
        {"name": "build-app", "status": "running", "seconds": 450.0},
        {"name": "test", "status": "running", "seconds": 95.5},
        {"name": "deploy-docs", "status": "pending", "seconds": None},
    ]
    assert gitlab.jobs_in_progress(None) == []


def test_log_tail_keeps_only_the_last_lines():
    assert gitlab.log_tail("a\nb\nc\n", 2) == ["b", "c"]
    assert gitlab.log_tail("a\n\n\nb", 5) == ["a", "b"]
    assert gitlab.log_tail("a\nb", 0) == []


def test_pipeline_jobs_are_read_from_all_the_pages():
    """Without per_page, GitLab returns only 20 jobs and a failed 21st job would be missed."""
    first = [{**JOB_OK, "id": 1000 + n, "name": f"job-{n}"} for n in range(gitlab.PER_PAGE)]
    transport = RouteTransport().sequence(
        "GET", "/pipelines/165901/jobs",
        [(200, first, {"X-Next-Page": "2"}), (200, [JOB_FAILED], {"X-Next-Page": ""})],
    )
    jobs = gitlab.pipeline_jobs(client(transport), 4242, 165901)
    assert len(jobs) == gitlab.PER_PAGE + 1 and jobs[-1]["id"] == JOB_FAILED["id"]
    urls = [c["url"] for c in transport.calls]
    assert "page=1" in urls[0] and "page=2" in urls[1] and all("per_page=100" in u for u in urls)


def test_paging_without_the_header_stops_at_a_short_page_and_is_capped():
    short = RouteTransport().add("GET", "/things", 200, [1, 2, 3])
    items, reply, complete = gitlab.paged(client(short), "things")
    assert items == [1, 2, 3] and complete is True and len(short.calls) == 1
    endless = RouteTransport().add("GET", "/things", 200, list(range(gitlab.PER_PAGE)))
    items, reply, complete = gitlab.paged(client(endless), "things", limit=3)
    assert len(items) == 3 * gitlab.PER_PAGE and complete is False and len(endless.calls) == 3
    failed = RouteTransport().add("GET", "/things", 403, {"message": "403 Forbidden"})
    items, reply, complete = gitlab.paged(client(failed), "things")
    assert items == [] and reply.status == 403 and complete is False


def test_a_job_is_found_by_exact_name_then_case_then_substring():
    jobs = [JOB_OK, JOB_ALLOWED]
    assert gitlab.find_job(jobs, "code-lint")[0] is JOB_OK
    assert gitlab.find_job(jobs, "TYPO-CHECK")[0] is JOB_ALLOWED
    assert gitlab.find_job(jobs, "typo")[0] is JOB_ALLOWED
    # Two matches are ambiguous: return no job and list the candidates.
    found, candidates = gitlab.find_job([JOB_OK, JOB_FAILED], "code-lint")
    assert found is None and len(candidates) == 2
    found, candidates = gitlab.find_job(jobs, "-")
    assert found is None and len(candidates) == 2
    assert gitlab.find_job(jobs, "deploy") == (None, [])
    assert gitlab.find_job(jobs, "") == (None, [])


def test_a_404_is_explained_by_the_word_in_the_server_message():
    """GitLab 404 covers branches, files, and jobs; extract the subject from message."""
    from devflowctl.httpjson import Reply

    def reply(message, status=404):
        return Reply(status=status, data={"message": message}, text=message)

    assert "нет такой ветки или коммита" in gitlab.explain(reply("404 Commit Not Found"), "файл a")
    assert "нет такого файла" in gitlab.explain(reply("404 File Not Found"), "файл a")
    assert "нет такой джобы" in gitlab.explain(reply("404 Job Not Found"), "джоба 1")
    assert "нет такого проекта" in gitlab.explain(reply("404 Project Not Found"), "джоба 1")
    generic = gitlab.explain(reply("404 Not Found"), "артефакт x")
    assert generic.startswith("не найдено: артефакт x") and "404 Not Found" in generic
    assert "токен" in gitlab.explain(reply("401 Unauthorized", 401))
    assert "HTTP 500" in gitlab.explain(Reply(status=500, text="boom"), "что-то")


def test_job_trace_is_asked_as_plain_text():
    transport = RouteTransport().add("GET", "/jobs/900910/trace", 200, JOB_TRACE)
    text, reply = gitlab.job_trace(client(transport), 4242, 900910)
    assert reply.ok and "ERROR: Job failed" in text
    assert transport.calls[-1]["url"].endswith("/projects/4242/jobs/900910/trace")


# -- MR readiness ---------------------------------------------------------------


def test_mergeable_mr_is_ready():
    assert gitlab.merge_readiness(MR_OPEN)["state"] == "ready"


def test_conflict_is_explained_by_words_and_warns_about_shared_files():
    readiness = gitlab.merge_readiness(MR_CONFLICT)
    assert readiness["state"] == "blocked"
    assert "конфликт" in readiness["reason"]
    assert "общий файл" in readiness["reason"]


def test_checking_is_waiting_not_blocked():
    """While GitLab is still computing merge status, do not reject; poll again."""
    assert gitlab.merge_readiness(MR_CHECKING)["state"] == "waiting"


def test_merged_mr_is_recognized_and_carries_merge_commit():
    readiness = gitlab.merge_readiness(MR_MERGED)
    assert readiness["state"] == "merged"
    assert readiness["merge-commit"] == MR_MERGED["merge_commit_sha"]


def test_unknown_detailed_status_is_blocked_with_its_name():
    readiness = gitlab.merge_readiness({**MR_OPEN, "detailed_merge_status": "новый_статус"})
    assert readiness["state"] == "blocked"
    assert "новый_статус" in readiness["reason"]


def test_old_gitlab_without_detailed_status_falls_back_to_merge_status():
    readiness = gitlab.merge_readiness(
        {**MR_OPEN, "detailed_merge_status": "", "merge_status": "can_be_merged"}
    )
    assert readiness["state"] == "ready"


# -- MR selection and title -----------------------------------------------------


def test_open_mr_wins_over_merged_one():
    """A branch may have leftover merged MRs; pick the open one."""
    picked = gitlab.pick_merge_request([MR_MERGED, {**MR_OPEN, "iid": 70}])
    assert picked["iid"] == 70


def test_merged_mr_is_taken_when_nothing_is_open():
    assert gitlab.pick_merge_request([MR_MERGED])["iid"] == 62


def test_mr_of_another_target_is_ignored():
    assert gitlab.pick_merge_request([{**MR_OPEN, "target_branch": "release"}]) is None


def test_title_carries_the_issue_key():
    title = gitlab.expected_title("WEB-33", "Тёмная схема")
    assert title == "WEB-33 Тёмная схема"
    assert gitlab.title_matches(title, "WEB-33")
    assert not gitlab.title_matches("Тёмная схема", "WEB-33")
    # Negative control: a different issue key in the title does not match.
    assert not gitlab.title_matches("WEB-3 Тёмная схема", "WEB-33")


def test_a_separator_after_the_key_still_counts_as_the_key():
    """A title like "PROJ-123: ..." failed when matching required a trailing space after the key.
    Jira matches issue keys on word boundaries (any non-alphanumeric delimiter), while extra
    key characters represent a different key.
    """
    assert gitlab.title_matches("WEB-175: хвост ревизии", "WEB-175")
    assert gitlab.title_matches("WEB-175 – хвост ревизии", "WEB-175")
    assert gitlab.title_matches("WEB-175", "WEB-175")
    assert not gitlab.title_matches("WEB-1750 тема", "WEB-175")
    assert not gitlab.title_matches("WEB-175-2 тема", "WEB-175")
    assert not gitlab.title_matches("тема WEB-175", "WEB-175")
    assert not gitlab.title_matches("WEB-175 тема", "")


def test_mr_card_keeps_pipeline_and_urls():
    card = gitlab.mr_card(MR_MERGED)
    assert card["iid"] == 62
    assert card["pipeline"]["id"] == PIPELINE_SUCCESS["id"]
    assert card["url"].endswith("/merge_requests/62")
    assert card["draft"] is False


# -- draft marker ---------------------------------------------------------------


def test_the_draft_marks_of_the_server_are_recognized_in_any_form():
    """GitLab 19 recognizes "[Draft]", "(Draft)", and "Draft:" at the start of the title,
    case-insensitively.
    """
    marked = ("Draft: тема", "[Draft] тема", "(draft) тема", "DRAFT:тема", "Draft: [Draft] тема")
    for title in marked:
        assert gitlab.is_draft(title), title
        assert gitlab.ready_title(title) == "тема", title
    # Negative check: a marker not at the start or a legacy "WIP:" does not mark an MR as draft.
    for title in ("тема Draft: хвост", "WIP: тема", "Черновик: тема", "Drafted тема"):
        assert not gitlab.is_draft(title), title
        assert gitlab.ready_title(title) == title, title
    assert gitlab.draft_title("[Draft] тема") == "[Draft] тема"


def test_the_server_field_decides_whether_the_mr_is_a_draft():
    """The card's draft field takes precedence over the title; when absent, fall back to
    work_in_progress, status, and title prefix.
    """
    assert gitlab.mr_is_draft({"title": "тема", "draft": True}) is True
    assert gitlab.mr_is_draft({"title": "Draft: тема", "draft": False}) is False
    assert gitlab.mr_is_draft({"title": "тема", "work_in_progress": True}) is True
    assert gitlab.mr_is_draft({"title": "тема", "detailed_merge_status": "draft_status"}) is True
    assert gitlab.mr_is_draft({"title": "Draft: тема"}) is True
    assert gitlab.mr_is_draft(MR_OPEN) is False
    assert gitlab.mr_is_draft(None) is False


def test_wip_is_taken_off_only_where_the_server_calls_the_mr_a_draft():
    """In GitLab 19, "WIP:" is plain text: it is stripped only for drafts on older server versions.
    """
    assert gitlab.undrafted_title({"title": "WIP: тема", "draft": True}) == "тема"
    assert gitlab.undrafted_title({"title": "WIP: тема", "draft": False}) == ""
    # When a modern draft prefix is present, only that prefix is stripped and "WIP:" remains as
    # plain text.
    assert gitlab.undrafted_title({"title": "Draft: WIP: тема", "draft": True}) == "WIP: тема"


def test_a_draft_is_blocked_with_its_sign_even_while_gitlab_counts():
    """A draft MR cannot be merged regardless of GitLab's state: the draft flag requires --ready.
    """
    for detailed in ("draft_status", "checking", "mergeable"):
        readiness = gitlab.merge_readiness(
            {**MR_OPEN, "draft": True, "detailed_merge_status": detailed}
        )
        assert readiness["state"] == "blocked", detailed
        assert readiness["draft"] is True and "черновиком" in readiness["reason"]
    # Negative check: a regular MR does not carry the draft flag.
    assert "draft" not in gitlab.merge_readiness(MR_OPEN)


def test_the_issue_key_after_any_draft_mark_still_counts():
    assert gitlab.title_matches("[Draft] WEB-33 тема", "WEB-33")
    assert gitlab.title_matches("(Draft) WEB-33: тема", "WEB-33")
    assert not gitlab.title_matches("[Draft] тема WEB-33", "WEB-33")


# -- API calls (via stub transport) --------------------------------------------


def client(transport):
    return JsonApi(base="https://git.example.com/api/v4", transport=transport)


def test_missing_branch_is_none_not_an_exception():
    """A 404 for a branch is a valid answer: the function must report that the branch does not
    exist rather than raise.
    """
    transport = RouteTransport().add("GET", "/branches/", 404, {"message": "404 Branch Not Found"})
    assert gitlab.branch(client(transport), 4242, "feature/WEB-9999") is None


def test_branch_head_is_the_commit_of_the_branch():
    """The branch HEAD is the anchor for the pipeline step, and it is queried from the branch."""
    transport = RouteTransport().add("GET", "/repository/branches", 200, branch_card(HEAD_SHA))
    assert gitlab.branch_head(client(transport), 4242, BRANCH) == HEAD_SHA


def test_a_deleted_branch_has_no_head_and_that_is_an_answer():
    """GitLab deletes the branch after merge: 404 is an expected result, not an error."""
    transport = RouteTransport().add("GET", "/repository/branches", 404, {"message": "404"})
    assert gitlab.branch_head(client(transport), 4242, BRANCH) == ""


def test_merge_request_commits_are_asked_of_the_mr():
    transport = RouteTransport().add("GET", "/commits", 200, [COMMIT_SKIP_CI])
    found, _, complete = gitlab.merge_request_commits(client(transport), 4242, 62)
    assert [c["id"] for c in found] == [HEAD_SHA] and complete is True
    assert "/merge_requests/62/commits" in transport.calls[-1]["url"]


def test_pipelines_are_searched_by_sha_not_by_branch_name():
    """An MR pipeline lives on ref refs/merge-requests/..., so look it up by sha."""
    transport = RouteTransport().add("GET", "/pipelines", 200, [PIPELINE_SUCCESS])
    gitlab.pipelines_for_sha(client(transport), 4242, HEAD_SHA)
    assert f"sha={HEAD_SHA}" in transport.calls[-1]["url"]


def test_mr_diffs_are_asked_of_the_new_method_and_give_paths():
    """Use /diffs instead of deprecated /changes: only file paths are needed to detect overlapping
    MRs.
    """
    transport = RouteTransport().add(
        "GET", "/diffs", 200, [{"old_path": "acme/tasks/Главная.py", "new_path": "acme/tasks/Главная.py"}]
    )
    found, reply, complete = gitlab.merge_request_diffs(client(transport), 4242, 62)
    assert "/merge_requests/62/diffs" in transport.calls[-1]["url"]
    assert reply.ok and complete is True
    assert gitlab.diff_paths(found) == ["acme/tasks/Главная.py"]


def test_a_renamed_file_counts_under_both_names():
    """A parallel MR editing a file under its old name conflicts with a rename just like an edit,
    so include both paths without duplicates.
    """
    diffs = [
        {"old_path": "было.py", "new_path": "стало.py"},
        {"old_path": "стало.py", "new_path": "стало.py"},
        {"old_path": "", "new_path": "новый.py"},
    ]
    assert gitlab.diff_paths(diffs) == ["стало.py", "было.py", "новый.py"]
    assert gitlab.diff_paths([]) == [] and gitlab.diff_paths(None) == []


def test_merge_sends_sha_as_a_race_guard():
    transport = RouteTransport().add("PUT", "/merge", 200, MR_MERGED)
    gitlab.accept(client(transport), 4242, 62, sha=HEAD_SHA)
    assert HEAD_SHA.encode() in transport.calls[-1]["data"]


# -- Non-retryable poll failures (strict) --------------------------------------
#
# Previously, merge_requests, merge_request, and pipelines_for_sha collapsed any non-2xx
# response (401/403/404/5xx) into []/None, making errors indistinguishable from "not ready yet".
# With strict=True (used only by taskclose._poll and its three direct callers): 401/403 always
# fail immediately; 404 fails immediately where it is meaningful (single MR by iid missing, or
# branch MR list when the project is inaccessible to the token), while pipelines_for_sha still
# treats 404 as empty since access is already confirmed; 5xx raises GitLabServerError (a
# TransportError subclass counted separately from network errors by _poll). Without strict
# (default), existing behavior is preserved identically.


def test_strict_off_by_default_keeps_the_old_silence():
    transport = RouteTransport().add("GET", "/merge_requests", 401, {"message": "401"})
    assert gitlab.merge_requests(client(transport), 4242, BRANCH) == []
    transport = RouteTransport().add("GET", "/merge_requests/62", 404, {"message": "404"})
    assert gitlab.merge_request(client(transport), 4242, 62) is None
    transport = RouteTransport().add("GET", "/pipelines", 500, {"message": "500"})
    assert gitlab.pipelines_for_sha(client(transport), 4242, HEAD_SHA) == []


def test_strict_raises_at_once_on_401_and_403_for_all_three_readers():
    for status in (401, 403):
        transport = RouteTransport().add("GET", "/merge_requests", status, {"message": str(status)})
        with pytest.raises(GitLabRefusal, match=str(status)):
            gitlab.merge_requests(client(transport), 4242, BRANCH, strict=True)
        transport = RouteTransport().add(
            "GET", "/merge_requests/62", status, {"message": str(status)}
        )
        with pytest.raises(GitLabRefusal, match=str(status)):
            gitlab.merge_request(client(transport), 4242, 62, strict=True)
        transport = RouteTransport().add("GET", "/pipelines", status, {"message": str(status)})
        with pytest.raises(GitLabRefusal, match=str(status)):
            gitlab.pipelines_for_sha(client(transport), 4242, HEAD_SHA, strict=True)


def test_strict_raises_not_found_when_the_project_or_the_mr_is_gone():
    """A 404 when reading a specific MR by iid (missing MR) or listing branch MRs (project
    invisible to token) fails immediately. For pipelines_for_sha, strict callers already
    have confirmed project access, so 404 stays empty just like before.
    """
    transport = RouteTransport().add("GET", "/merge_requests/62", 404, {"message": "404 Not Found"})
    with pytest.raises(GitLabRefusal, match="62"):
        gitlab.merge_request(client(transport), 4242, 62, strict=True)
    transport = RouteTransport().add(
        "GET", "/merge_requests", 404, {"message": "404 Project Not Found"}
    )
    with pytest.raises(GitLabRefusal, match="404"):
        gitlab.merge_requests(client(transport), 4242, BRANCH, strict=True)
    transport = RouteTransport().add("GET", "/pipelines", 404, {"message": "404"})
    assert gitlab.pipelines_for_sha(client(transport), 4242, HEAD_SHA, strict=True) == []


def test_a_deleted_mr_still_answers_with_an_empty_list_not_404():
    """Negative check: a deleted MR never returns 404 in a list - GitLab simply omits it and
    returns 200 []. strict leaves this unchanged because "not yet" and "no longer" are
    indistinguishable here.
    """
    transport = RouteTransport().add("GET", "/merge_requests", 200, [])
    assert gitlab.merge_requests(client(transport), 4242, BRANCH, strict=True) == []


def test_strict_5xx_is_its_own_class_not_a_refusal_and_not_a_plain_transport_error():
    """5xx raises GitLabServerError: a TransportError subclass (so callers catching transport
    failures handle it uniformly), not GitLabRefusal, allowing _poll to count it separately
    instead of aborting immediately.
    """
    transport = RouteTransport().add("GET", "/merge_requests/62", 503, {"message": "503"})
    with pytest.raises(GitLabServerError) as error:
        gitlab.merge_request(client(transport), 4242, 62, strict=True)
    assert isinstance(error.value, TransportError)
    assert not isinstance(error.value, GitLabRefusal)


def test_strict_empty_successful_answer_still_means_not_yet():
    """200 with an empty body means "not ready yet", unchanged under strict."""
    transport = RouteTransport().add("GET", "/merge_requests", 200, [])
    assert gitlab.merge_requests(client(transport), 4242, BRANCH, strict=True) == []
    transport = RouteTransport().add("GET", "/merge_requests/62", 200, None)
    assert gitlab.merge_request(client(transport), 4242, 62, strict=True) is None
    transport = RouteTransport().add("GET", "/pipelines", 200, [])
    assert gitlab.pipelines_for_sha(client(transport), 4242, HEAD_SHA, strict=True) == []


# -- transport: transient network errors ---------------------------------------


class BlinkingTransport:
    """The first `fails` requests raise a network error, and subsequent requests succeed."""

    def __init__(self, fails):
        self.fails = fails
        self.attempts = 0

    def request(self, method, url, *, headers=None, data=None, timeout=60.0):
        self.attempts += 1
        if self.attempts <= self.fails:
            raise TransportError(f"сетевая ошибка {method} {url}: [Errno 11001] getaddrinfo failed")
        return HttpResponse(200, {}, b"[]")


def test_a_blinking_host_is_retried_not_reported_as_a_failure():
    """Internal host DNS is flaky: a single failure must not fail the entire step."""
    transport = BlinkingTransport(fails=1)
    paused = []
    api = JsonApi(
        base="https://git.example.com/api/v4", transport=transport,
        retry_pause=7.0, sleep=paused.append,
    )
    reply = api.get("/projects/4242/pipelines")
    assert reply.ok
    assert transport.attempts == 2  # initial attempt plus one retry
    assert paused == [7.0]  # delay between attempts comes from config
    assert api.retried == 1


def test_a_host_that_is_really_down_still_fails():
    """Negative check: retries are bounded, so an unreachable host still raises an error."""
    transport = BlinkingTransport(fails=99)
    api = JsonApi(
        base="https://git.example.com/api/v4", transport=transport, retries=2, sleep=lambda _: None,
    )
    with pytest.raises(TransportError):
        api.get("/projects/4242/pipelines")
    assert transport.attempts == 3  # initial attempt plus two retries, then fail


# -- branch indexing race ------------------------------------------------------

_BRANCH_NOT_INDEXED = {"message": {"source_branch": ["does not exist"]}}
_CREATED_MR = {"iid": 227, "web_url": "https://git.example.com/mr/227", "sha": "abc"}


def _api(transport):
    return JsonApi(base="https://git.example.com/api/v4", transport=transport, sleep=lambda _: None)


def test_mr_creation_survives_the_race_with_branch_indexing():
    """Right after a successful push, GitLab may respond that the branch does not exist, then
    succeed on the same request seconds later.
    """
    transport = RouteTransport().sequence(
        "POST", "/merge_requests",
        [(400, _BRANCH_NOT_INDEXED), (201, _CREATED_MR)],
    )
    paused = []

    created, reply = gitlab.create_merge_request(
        _api(transport), 4242, source="feature/WEB-111", target="master", title="Тема",
        pause=5.0, sleep=paused.append,
    )

    assert created == _CREATED_MR and reply.ok
    assert paused == [5.0], "повтор пошёл без паузы"


def test_a_refusal_on_the_merits_is_not_retried():
    """Negative check: only retry on the branch indexing race; otherwise real failures stall on
    retry delays and obscure the root cause.
    """
    transport = RouteTransport().add(
        "POST", "/merge_requests", 409, {"message": ["Another open merge request already exists"]}
    )
    paused = []

    created, reply = gitlab.create_merge_request(
        _api(transport), 4242, source="feature/WEB-111", target="master", title="Тема",
        sleep=paused.append,
    )

    assert created is None and reply.status == 409
    assert paused == []
    assert len([c for c in transport.calls if c["method"] == "POST"]) == 1


def test_the_race_retry_is_finite():
    """A branch that genuinely does not exist still fails: retries are bounded."""
    transport = RouteTransport().add("POST", "/merge_requests", 400, _BRANCH_NOT_INDEXED)

    created, reply = gitlab.create_merge_request(
        _api(transport), 4242, source="feature/нет-такой", target="master", title="Тема",
        retries=2, pause=0.0, sleep=lambda _: None,
    )

    assert created is None and reply.status == 400
    assert len([c for c in transport.calls if c["method"] == "POST"]) == 3


def test_mr_creation_diagnostic_switches_to_project_id_and_records_verdict():
    """On 400 for a project path, reconciliation falls back to the numeric ID and records the
    mismatch.
    """
    sha = "a" * 40
    transport = (
        RouteTransport()
        .add("POST", "/projects/acme%2Fweb/merge_requests", 400, _BRANCH_NOT_INDEXED)
        .add("GET", "/projects/acme%2Fweb?", 200, {
            "id": 4242,
            "path_with_namespace": "acme/web",
            "web_url": "https://git.example.com/acme/web",
        })
        .add("GET", "/projects/acme%2Fweb", 200, {
            "id": 4242,
            "path_with_namespace": "acme/web",
            "web_url": "https://git.example.com/acme/web",
        })
        .add("GET", "/projects/4242/merge_requests", 200, [])
        .add("GET", "/projects/4242/repository/branches/feature%2FWEB-474", 200, {
            "name": "feature/WEB-474",
            "commit": {"id": sha},
        })
        .add("POST", "/projects/4242/merge_requests", 201, _CREATED_MR)
    )
    diag = {}
    logs = []
    created, reply = gitlab.create_merge_request(
        _api(transport), "acme/web", source="feature/WEB-474", target="master",
        title="WEB-474 Тема", pause=0.0, sleep=lambda _: None,
        diagnose=True, expected_sha=sha, diagnostics=diag, log=logs.append,
    )

    assert created == _CREATED_MR and reply.ok
    assert diag["project-requested"] == "acme/web"
    assert diag["project-used"] == "4242"
    assert diag["project-resolved"]["id"] == 4242
    assert diag["api-branch-sha"] == sha
    assert diag["verdict"] == "confirmed-mismatch"
    assert diag["attempts"][0]["switched-to-project"] == "4242"
    assert any("ID проекта 4242" in line for line in logs)


def test_mr_creation_diagnostic_finds_existing_mr_before_retry():
    """If reconciliation finds an already open MR before retrying, skip the duplicate POST."""
    sha = "b" * 40
    transport = (
        RouteTransport()
        .add("POST", "/projects/4242/merge_requests", 400, _BRANCH_NOT_INDEXED)
        .add("GET", "/projects/4242/merge_requests", 200, [_CREATED_MR])
        .add("GET", "/projects/4242/repository/branches/feature%2FWEB-477", 200, {
            "name": "feature/WEB-477",
            "commit": {"id": sha},
        })
        .add("GET", "/projects/4242", 200, {
            "id": 4242,
            "path_with_namespace": "acme/web",
            "web_url": "https://git.example.com/acme/web",
        })
    )
    diag = {}
    created, _reply = gitlab.create_merge_request(
        _api(transport), 4242, source="feature/WEB-477", target="master",
        title="WEB-477 Тема", pause=0.0, sleep=lambda _: None,
        diagnose=True, expected_sha=sha, diagnostics=diag,
    )

    assert created == _CREATED_MR
    assert diag["verdict"] == "mr-already-exists"
    assert diag["existing-mr"]["iid"] == 227
    assert len([c for c in transport.calls if c["method"] == "POST"]) == 1


def test_mr_creation_diagnostic_strips_credentials_from_urls_on_failure():
    """When a mismatch is confirmed, diagnostics record the URL and verdict without credentials."""
    sha = "c" * 40
    transport = (
        RouteTransport()
        .add("POST", "/projects/4242/merge_requests", 400, _BRANCH_NOT_INDEXED)
        .add("GET", "/projects/4242/merge_requests", 200, [])
        .add("GET", "/projects/4242/repository/branches/feature%2FWEB-473", 200, {
            "name": "feature/WEB-473",
            "commit": {"id": sha},
        })
        .add("GET", "/projects/4242", 200, {
            "id": 4242,
            "path_with_namespace": "acme/web",
            "web_url": "https://secret:pass@git.example.com/acme/web?private_token=leak",
        })
    )
    api = JsonApi(
        base="https://secret:pass@git.example.com/api/v4",
        headers={"PRIVATE-TOKEN": "glpat-secret"},
        transport=transport,
        sleep=lambda _: None,
    )
    diag = {}
    created, reply = gitlab.create_merge_request(
        api, 4242, source="feature/WEB-473", target="master",
        title="WEB-473 Тема", retries=1, pause=0.0, sleep=lambda _: None,
        diagnose=True, expected_sha=sha, diagnostics=diag,
    )

    assert created is None and reply.status == 400
    assert diag["verdict"] == "confirmed-mismatch"
    assert diag["request-url"] == "https://git.example.com/api/v4/projects/4242/merge_requests"
    assert diag["project-resolved"]["web-url"] == "https://git.example.com/acme/web"
    text = str(diag)
    assert "secret" not in text and "glpat" not in text and "private_token" not in text

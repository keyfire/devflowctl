"""Task-closing workflow: step ordering, checks, and guards.

Two kinds of tests are used:
- stubbed API responses verifying that steps inspect actual response payloads and send zero write requests when blocked;
- real local Git repos (no network) covering merges, conflicts, and `git merge-base --is-ancestor` verification.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import shlex
import subprocess
import time

import pytest

from devflowctl import brief, cli, commands, gitlab, profile, taskclose, vcs
from devflowctl.errors import ConfigError, Interrupted, TransportError
from devflowctl.httpjson import HttpResponse, JsonApi

from fixtures import (
    BASE_CONTOUR,
    BRANCH,
    COMMITS_ALL_SKIP_CI,
    COMMITS_SKIP_CI_HEAD,
    CONTOUR,
    EVENT_BRANCH_AFTER,
    EVENT_TARGET_AFTER,
    EVENT_TARGET_BEFORE,
    HEAD_SHA,
    ISSUE_DONE,
    ISSUE_NOT_FOUND,
    ISSUE_TODO,
    JOB_FAILED,
    JOB_OK,
    JOB_RUNNING,
    JOB_TRACE,
    MERGE_COMMIT,
    MR_CHECKING,
    MR_MERGED,
    MR_OPEN,
    MR_RUNNING_PIPELINE,
    MR_SKIPPED,
    MR_STALE_HEAD,
    MR_STALE_PIPELINE,
    OLD_SHA,
    PIPELINE_CANCELED,
    PIPELINE_RUNNING,
    PIPELINE_STALE,
    PIPELINE_SUCCESS,
    RouteTransport,
    TARGET_PUSH_SHA,
    TRANSITIONS,
    TRANSITIONS_OLD_PROCESS,
    branch_card,
    old_process_issue,
    push_event,
)
from jira_process import BUG, FAST, TASK, ProcessJira
from jira_process import issue as process_issue
from jira_process import status_card as process_status


# -- pure functions ------------------------------------------------------------


def test_steps_run_in_order_by_default():
    assert taskclose.steps_to_run("") == ("mr", "pipeline", "merge", "jira")
    assert taskclose.steps_to_run("all") == ("mr", "pipeline", "merge", "jira")


def test_one_step_can_be_asked_for():
    """`--step` is used to resume the workflow from the middle."""
    assert taskclose.steps_to_run("merge") == ("merge",)


def test_unknown_step_is_refused_with_the_list():
    with pytest.raises(ConfigError) as error:
        taskclose.steps_to_run("документы")
    assert "pipeline" in str(error.value)


def test_branch_name_comes_from_the_contour_profile():
    """Branch name template is a configurable convention, not hardcoded."""
    assert CONTOUR.branch_for("WEB-33") == "feature/WEB-33"


def test_irreversible_steps_demand_force_on_top_of_apply():
    assert taskclose.force_needed("merge", apply=True, force=False)
    assert taskclose.force_needed("jira", apply=True, force=False)
    # Negative control: reversible steps and dry-run do not require `--force`.
    assert taskclose.force_needed("mr", apply=True, force=False) == ""
    assert taskclose.force_needed("merge", apply=False, force=False) == ""
    assert taskclose.force_needed("merge", apply=True, force=True) == ""


def test_hint_after_a_dry_run_names_the_flags_needed():
    report = {"steps": [{"step": "merge", "status": "planned"}]}
    assert taskclose.next_hint(report, apply=False, force=False) == "повторить с --apply --force"


def test_hint_when_everything_is_already_done():
    report = {"steps": [{"step": name, "status": "skip"} for name in taskclose.STEPS]}
    assert "делать нечего" in taskclose.next_hint(report, apply=False, force=False)


def test_hint_after_one_step_names_the_ones_left():
    """Running with `--step` skips remaining steps (e.g. merge succeeded while the issue stayed
    open), so the hint must not claim the workflow is finished.

    The continuation hint suggests a single command rather than per-step `--step`
    invocations.
    """
    report = {"steps": [{"step": "merge", "status": "ok"}]}

    hint = taskclose.next_hint(report, apply=True, force=True)

    assert "осталось" in hint and "jira" in hint and "--from-step" in hint


def test_hint_after_the_last_steps_does_not_call_back_to_the_passed_ones():
    """`--from-step merge` intentionally skips `mr` and `pipeline` as already completed; the hint
    must not suggest restarting from them after a successful merge.
    """
    report = {
        "steps": [
            {"step": "issue", "status": "ok"},
            {"step": "merge", "status": "ok"},
            {"step": "jira", "status": "ok"},
        ]
    }

    hint = taskclose.next_hint(report, apply=True, force=True)

    assert "осталось" not in hint
    assert "процедура выполнена" in hint


# -- resuming the workflow from a step to completion ---------------------------


def test_from_step_runs_the_named_step_and_everything_after_it():
    """Primary use case for this flag: one command to finish after resolving a conflict."""
    assert taskclose.steps_to_run(from_step="pipeline") == ("pipeline", "merge", "jira")
    assert taskclose.steps_to_run(from_step="mr") == taskclose.STEPS
    assert taskclose.steps_to_run(from_step="jira") == ("jira",)


def test_step_still_runs_exactly_one_step():
    """Regression check: existing `--step` behavior is unchanged."""
    assert taskclose.steps_to_run("merge") == ("merge",)
    assert taskclose.steps_to_run(from_step="all") == taskclose.STEPS


def test_step_and_from_step_together_are_refused():
    with pytest.raises(ConfigError) as error:
        taskclose.steps_to_run("merge", "pipeline")
    assert "--from-step" in str(error.value)


def test_unknown_from_step_is_refused_with_the_list():
    with pytest.raises(ConfigError) as error:
        taskclose.steps_to_run(from_step="документы")
    assert "pipeline" in str(error.value)


# -- stub clients --------------------------------------------------------------


def gitlab_api(transport):
    return JsonApi(base="https://git.example.com/api/v4", transport=transport)


def flaky_gitlab_api(transport):
    """GitLab client with `JsonApi` internal retries disabled (`retries=0`).

    Needed for wait-loop resilience tests so `JsonApi._attempt` does not swallow
    `TransportError` internally (with real sleep delays) before the polling loop sees it.
    """
    return JsonApi(base="https://git.example.com/api/v4", transport=transport, retries=0, sleep=lambda seconds: None)


class FlakyRoute:
    """Route reply queue where selected calls raise exceptions.

    `breaks` maps 1-based call index to exception; other calls pop from `replies`, repeating
    the last reply indefinitely like `RouteTransport.sequence`.
    """

    def __init__(self, replies, breaks=None):
        self.replies = list(replies)
        self.breaks = dict(breaks or {})
        self.calls = 0

    def __len__(self):
        # Intentionally not 1, so `RouteTransport` calls `pop()` instead of reading `replies[0]`
        # directly and bypassing call counting and `breaks`.
        return max(2, len(self.replies))

    def pop(self, _index=0):
        self.calls += 1
        if self.calls in self.breaks:
            raise self.breaks[self.calls]
        if len(self.replies) > 1:
            return self.replies.pop(0)
        return self.replies[0]


def network_blip(call: int) -> TransportError:
    """Transient single-poll network failure (e.g. a brief DNS blip)."""
    return TransportError(
        f"сетевая ошибка GET /merge_requests: попытка {call} – "
        "[Errno 11001] getaddrinfo failed"
    )


class Outage:
    """Transport wrapper: when toggled on, every subsequent request to any route fails with
    `TransportError`, simulating a full host outage rather than a single flaky endpoint.
    """

    def __init__(self, inner):
        self.inner = inner
        self.down = False

    def request(self, method, url, **kwargs):
        if self.down:
            raise TransportError(f"сетевая ошибка {method} {url}: [Errno 11001] getaddrinfo failed")
        return self.inner.request(method, url, **kwargs)


class Revoked:
    """Transport wrapper: when toggled on, every subsequent request returns the given HTTP status
    (e.g. 401/403 for auth/access or 5xx for transient server errors, not `TransportError`).
    Defaults to 401 (expired token).
    """

    def __init__(self, inner, status: int = 401, body: bytes = b'{"message": "denied"}'):
        self.inner = inner
        self.status = status
        self.body = body
        self.revoked = False
        self.count = 0

    def request(self, method, url, **kwargs):
        if self.revoked:
            self.count += 1
            return HttpResponse(self.status, {}, self.body)
        return self.inner.request(method, url, **kwargs)


def jira_api(transport):
    return JsonApi(base="https://issues.example.com/rest/api/2", transport=transport)


def jira_routes(issue=ISSUE_DONE):
    return (
        RouteTransport()
        .add("GET", "/transitions", 200, TRANSITIONS)
        .add("POST", "/transitions", 204, None)
        .add("GET", "/issue/", 200, issue)
    )


def gitlab_routes(mr=MR_MERGED, jobs=(JOB_OK,), trace=JOB_TRACE, trace_status=200,
                  head=HEAD_SHA, pipelines=(PIPELINE_SUCCESS,), commits=None):
    # Register the trace route before the jobs list: matching uses substring search, and "/jobs"
    # also matches ".../jobs/<id>/trace".
    #
    # The branch route returns the HEAD SHA for the pipeline step to verify; `head=None`
    # simulates a deleted post-merge branch (404).
    routes = (
        RouteTransport()
        .add("GET", "/trace", trace_status, trace)
        .add("GET", "/jobs", 200, list(jobs))
        .add("GET", "/pipelines?", 200, list(pipelines))
    )
    if commits is not None:
        routes.add("GET", "/commits", 200, list(commits))
    if head is None:
        routes.add("GET", "/repository/branches", 404, {"message": "404 Branch Not Found"})
    else:
        routes.add("GET", "/repository/branches", 200, branch_card(head))
    return (
        routes
        .add("GET", "/merge_requests/62", 200, mr)
        .add("GET", "/merge_requests?", 200, [mr])
    )


def flaky_pipeline_routes(mr_replies, *, head=HEAD_SHA, jobs=(JOB_OK,)):
    """Like `gitlab_routes()`, but serves the MR detail route by `iid` from the `mr_replies` queue.

    Each `load_mr(refresh=True)` poll makes two requests: the MR list (only `iid`) and the
    MR detail (with `head_pipeline`), so the queue and fault injection attach to the detail
    route.
    """
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, list(jobs))
        .add("GET", "/repository/branches", 200, branch_card(head))
        .add("GET", "/merge_requests?", 200, [MR_OPEN])
    )
    transport.routes.append(["GET", "/merge_requests/62", mr_replies])
    return transport


def closing(tmp_path, *, gitlab_transport=None, jira_transport=None, **kwargs):
    kwargs.setdefault("repo", str(tmp_path))
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    clock = kwargs.pop("clock", FakeClock())
    given_sleep = kwargs.pop("sleep", None)

    def sleep(seconds):
        if given_sleep is None or given_sleep == clock.sleep:
            clock.sleep(seconds)
            return
        given_sleep(seconds)
        clock.sleep(seconds)

    return taskclose.Closing(
        kwargs.pop("issue", "WEB-33"),
        kwargs.pop("branch", BRANCH),
        profile=kwargs.pop("profile", CONTOUR),
        # Resilience tests provide their own `gitlab_client` with `JsonApi` retries disabled
        # (`retries=0`) so internal retries (with real sleep) do not consume failures before the
        # polling loop sees them.
        gitlab_client=kwargs.pop("gitlab_client", None) or gitlab_api(gitlab_transport or gitlab_routes()),
        jira_client=jira_api(jira_transport or jira_routes()),
        # Preserve the external sleep handler, while ensuring the fake clock always advances.
        sleep=sleep,
        clock=clock,
        **kwargs,
    )


# -- dry-run on an already closed issue ----------------------------------------


def test_dry_run_of_a_closed_task_reports_everything_as_done(tmp_path):
    """No branch, MR merged, issue already in "Готово" - not an error, just nothing to do."""
    report = closing(tmp_path).run()
    statuses = {step["step"]: step["status"] for step in report["steps"]}
    assert statuses == {
        "issue": "ok",
        "mr": "done",
        "pipeline": "done",
        "merge": "done",
        "jira": "skip",
    }
    assert report["ok"] is True
    assert "делать нечего" in report["next"]


def test_dry_run_writes_nothing(tmp_path):
    """Dry run is read-only: no POST or PUT requests."""
    gitlab_transport = gitlab_routes()
    jira_transport = jira_routes()
    closing(tmp_path, gitlab_transport=gitlab_transport, jira_transport=jira_transport).run()
    methods = {call["method"] for call in gitlab_transport.calls + jira_transport.calls}
    assert methods == {"GET"}


# -- negative controls ---------------------------------------------------------


def test_missing_issue_stops_before_git_and_gitlab(tmp_path):
    """Nonexistent KEY produces its own error message and never reaches GitLab."""
    gitlab_transport = gitlab_routes()
    report = closing(
        tmp_path,
        issue="WEB-9999",
        gitlab_transport=gitlab_transport,
        jira_transport=RouteTransport().add("GET", "/issue/", 404, ISSUE_NOT_FOUND),
    ).run()
    assert report["ok"] is False
    assert report["stopped-at"] == "issue"
    assert "нет в Jira" in report["steps"][0]["message"]
    assert gitlab_transport.calls == []


def test_missing_branch_says_something_else_entirely(tmp_path):
    """Nonexistent BRANCH with a live issue fails at a different step with a different message."""
    empty = RouteTransport().add("GET", "/merge_requests?", 200, [])
    report = closing(tmp_path, branch="feature/NOPE", gitlab_transport=empty).run()
    assert report["stopped-at"] == "mr"
    message = report["steps"][-1]["message"]
    assert "ветки feature/NOPE нет ни локально, ни в origin" in message
    assert "нет в Jira" not in message


# -- issue remote links - issue-get only, NOT the issue step ---------------------
#
# task-close (and mr-create) never fetch or print issue remote links in preflight(), the issue
# step report, or short CLI/MCP outputs. An unguarded Jira call in preflight() would abort the
# entire run on failure, and the multi-step default output is already long. issue-get serves a
# single-issue lookup role and prints a link summary (see the rest of this file).


def test_the_issue_step_does_not_read_remote_links(tmp_path):
    """preflight() must never request /remotelink for any issue; the issue step checks issue
    accessibility, and an extra call here was previously added and reverted.
    """
    transport = jira_routes(ISSUE_TODO)
    step = closing(tmp_path, jira_transport=transport)
    checked = step.preflight()
    assert checked["status"] == "ok"
    assert "remote-links" not in checked
    assert not transport.made("GET", "/remotelink")


# -- initial MR read in waiting steps is part of the wait ------------------------
#
# load_mr reads strictly, and both pipeline and merge call it once before entering _poll.
# Without retry protection, a single 5xx or network blip on that initial read aborted the step
# even though the next _poll tick would have recovered. step_mr reads once outside a wait loop
# and remains strict without this guard.


def test_a_single_502_on_the_first_pipeline_read_is_waited_out(tmp_path):
    """A single 502 on the initial MR read must not fail the pipeline step; the next _poll tick
    should retry and wait for it, just like a mid-wait blip (see
    test_one_network_blip_during_the_wait_does_not_fail_the_step).
    """
    green = {**MR_OPEN, "head_pipeline": {**PIPELINE_SUCCESS, "sha": HEAD_SHA}}
    routes = flaky_pipeline_routes([(502, {"message": "502 Bad Gateway"}), (200, green)])
    # On the first tick, mr is still None (502 on the MR card), so the pipeline is searched by
    # commit SHA and returns empty; the second tick finds it on the fresh MR card without
    # calling this fallback again.
    routes.add("GET", "/pipelines?", 200, [])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(routes), apply=True, pipeline_timeout=5,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert step["poll-failures"] == {"total": 0, "max-consecutive": 0, "server-errors": 1}


def test_a_single_network_blip_on_the_first_pipeline_read_is_waited_out(tmp_path):
    """Same behavior for a real network error (non-HTTP failure) on the initial MR read."""
    green = {**MR_OPEN, "head_pipeline": {**PIPELINE_SUCCESS, "sha": HEAD_SHA}}
    routes = FlakyRoute([(200, green)], breaks={1: network_blip(1)})
    transport = flaky_pipeline_routes(routes)
    transport.add("GET", "/pipelines?", 200, [])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, pipeline_timeout=5,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert step["poll-failures"] == {"total": 1, "max-consecutive": 1}


def test_a_single_502_on_the_first_merge_read_is_waited_out(tmp_path):
    """Same for the merge step: under --apply it re-reads the MR via load_mr(refresh=True) before
    merging, so a single 502 must not abort an otherwise valid merge.
    """
    transport = flaky_pipeline_routes([(502, {"message": "502 Bad Gateway"}), (200, MR_OPEN)])
    transport.add("GET", "/pipelines?", 200, [PIPELINE_SUCCESS])
    transport.add("PUT", "/merge", 200, merged_reply(HEAD_SHA))
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, force=True,
        pipeline_timeout=5,
    ).run("merge")

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert transport.made("PUT", "/merge"), "слияние должно было состояться после повтора"


def test_a_single_network_blip_on_the_first_merge_read_is_waited_out(tmp_path):
    """A network error (non-HTTP failure) on the initial MR read in merge is also part of the wait
    rather than a step failure; the next read succeeds normally.
    """
    routes = FlakyRoute([(200, MR_OPEN)], breaks={1: network_blip(1)})
    transport = flaky_pipeline_routes(routes)
    transport.add("GET", "/pipelines?", 200, [PIPELINE_SUCCESS])
    transport.add("PUT", "/merge", 200, merged_reply(HEAD_SHA))
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, force=True,
        pipeline_timeout=5,
    ).run("merge")

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert transport.made("PUT", "/merge"), "слияние должно было состояться после повтора"


def test_poll_failures_one_stops_the_first_pipeline_mr_read_immediately(tmp_path):
    """--poll-failures 1 exhausts the retry budget on the very first MR read failure
    (see _read_mr_for_wait); it must not attempt a second tick or report a normal
    --pipeline-timeout expiration.
    """
    transport = RouteTransport()
    transport.routes.append(["GET", "/merge_requests?", FlakyRoute(
        [(200, [])], breaks={call: network_blip(call) for call in range(1, 5)},
    )])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, pipeline_timeout=5,
        poll_failures=1,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "timeout", step
    assert step["poll-failures"] == {"total": 1, "max-consecutive": 1}
    assert sum(1 for c in transport.calls if "/merge_requests?" in c["url"]) == 1


def test_poll_failures_one_ignores_a_pipeline_mr_read_that_would_have_recovered(tmp_path):
    """--poll-failures 1 exhausts the budget on the first failure even if the next
    attempt would succeed (same principle as post-merge waiting; see
    test_poll_failures_one_stops_the_post_merge_wait_at_the_first_failure).
    """
    transport = RouteTransport()
    green = {**MR_OPEN, "head_pipeline": {**PIPELINE_SUCCESS, "sha": HEAD_SHA}}
    transport.routes.append(["GET", "/merge_requests?", FlakyRoute(
        [(200, [green])], breaks={1: network_blip(1)},
    )])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, pipeline_timeout=5,
        poll_failures=1,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "timeout", step
    assert step["poll-failures"] == {"total": 1, "max-consecutive": 1}
    assert sum(1 for c in transport.calls if "/merge_requests?" in c["url"]) == 1


def test_poll_failures_one_stops_the_first_merge_mr_read_immediately(tmp_path):
    """Same as the neighboring pipeline step tests, applied to the merge step."""
    transport = RouteTransport().add("PUT", "/merge", 405, {"message": "405 probe stop"})
    transport.routes.append(["GET", "/merge_requests?", FlakyRoute(
        [(200, [])], breaks={call: network_blip(call) for call in range(1, 5)},
    )])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, force=True,
        pipeline_timeout=5, poll_failures=1,
    ).run("merge")

    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    assert step["poll-failures"] == {"total": 1, "max-consecutive": 1}
    assert not transport.made("PUT", "/merge")


# -- initial-read decisions use the actual fetched MR ----------------------------
#
# Previously, an initial read failure substituted readiness with "waiting" and jumped straight
# into the wait loop, skipping initial-read checks ([skip ci], draft, already merged, or missing
# MR). Now _read_mr_for_wait waits for the response itself, so the step evaluates the real MR
# just like a clean read.


def test_a_502_on_the_mr_list_then_no_mr_still_blocks_even_with_a_pipeline_by_sha(tmp_path):
    """The first MR list read returns 502 once, and the retry gets 200 [] (no MR). Even if a head
    pipeline was found by SHA, the step must still decide "MR not found" just like a clean
    read (see test_a_deleted_mr_is_an_empty_list_not_a_refusal) instead of passing green.
    """
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/repository/branches", 200, branch_card(HEAD_SHA))
        .add("GET", "/pipelines?", 200, [PIPELINE_SUCCESS])
    )
    transport.routes.append(["GET", "/merge_requests?", [(502, {"message": "502 Bad Gateway"}), (200, [])]])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, pipeline_timeout=5,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    assert step["message"] == "MR не найден – ждать нечего (сначала шаг mr)"


def test_a_502_on_the_mr_list_then_no_mr_no_pipeline_blocks_at_once(tmp_path):
    """Same as above, except no pipeline is found by SHA either: "MR not found" must not wait until
    --pipeline-timeout for a pipeline that cannot exist.
    """
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/repository/branches", 200, branch_card(HEAD_SHA))
        .add("GET", "/pipelines?", 200, [])
    )
    transport.routes.append(["GET", "/merge_requests?", [(502, {"message": "502 Bad Gateway"}), (200, [])]])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, pipeline_timeout=2,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    assert step["message"] == "MR не найден – ждать нечего (сначала шаг mr)"


def test_a_502_on_the_mr_card_then_ok_populates_the_full_mr_card_not_an_empty_one(tmp_path):
    """The MR-by-iid call returns 502 once while the head pipeline is already found green by commit
    SHA. The report must still include the real MR payload (iid, title, ...), not an empty
    dict, because the initial MR read waits independently.
    """
    transport = flaky_pipeline_routes([(502, {"message": "502 Bad Gateway"}), (200, MR_OPEN)])
    transport.add("GET", "/pipelines?", 200, [PIPELINE_SUCCESS])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, pipeline_timeout=5,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert step["merge-request"].get("iid") == MR_OPEN["iid"]


def test_a_502_on_the_mr_card_then_draft_is_undrafted_and_merged_with_ready(tmp_path):
    """The MR-by-iid call returns 502 once and the second read finds a draft MR. With --ready, the
    draft decision must use the real fetched MR so undrafting and merging proceed instead of
    stalling on an unread-MR placeholder.
    """
    draft = {**MR_OPEN, "title": "Draft: WEB-33 тема", "draft": True,
             "detailed_merge_status": "draft_status"}
    undrafted = {**MR_OPEN, "title": "WEB-33 тема", "draft": False}
    # The third MR response is for _undraft() re-reading the MR after PUT to confirm the draft
    # flag was cleared (see devflow/taskclose.py:_undraft); without it, the mock queue would
    # repeat the second (still-draft) response.
    transport = flaky_pipeline_routes(
        [(502, {"message": "502 Bad Gateway"}), (200, draft), (200, undrafted)]
    )
    transport.add("PUT", "/merge_requests/62", 200, undrafted)
    transport.add("PUT", "/merge", 200, merged_reply(HEAD_SHA))
    transport.add("GET", "/pipelines?", 200, [PIPELINE_SUCCESS])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, force=True,
        ready=True, pipeline_timeout=5,
    ).run("merge")

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert transport.made("PUT", "/merge_requests/62"), "пометка черновика должна была сняться"
    assert transport.made("PUT", "/merge"), "слияние должно было состояться"


def test_the_wait_for_a_readable_mr_counts_its_time(tmp_path):
    """The MR-read wait line includes the branch and elapsed time so the terminal status updates
    instead of appearing frozen.
    """
    lines = []
    transport = flaky_pipeline_routes([(502, {"message": "502"}), (200, MR_MERGED)])
    # Under --apply, the merge step waits on the target branch pipeline for an already-merged
    # MR.
    transport.add("GET", "/pipelines?", 200, [PIPELINE_SUCCESS])
    closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, force=True,
        pipeline_timeout=5, log=lines.append,
    ).run("merge")
    assert f"MR ветки {BRANCH} ещё не прочитан, прошло 0 с из 5 с, опрос через 15 с" in lines, lines


def test_a_502_on_the_mr_card_then_already_merged_gives_done(tmp_path):
    """The MR-by-iid call returns 502 once and the second read finds the MR already merged. It must
    resolve as status done just like a clean read, not refuse with an unread-MR message.
    """
    transport = flaky_pipeline_routes([(502, {"message": "502"}), (200, MR_MERGED)])
    transport.add("GET", "/pipelines?", 200, [PIPELINE_SUCCESS])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, force=True,
        pipeline_timeout=5,
    ).run("merge")

    step = report["steps"][-1]
    assert step["status"] == "done", step
    assert "уже слит" in step["message"]
    # Under --apply, a merged MR is verified via the target-branch pipeline of its merge commit.
    assert step["post-check"] == {"ok": True}, step
    assert step["merge-commit"] == MERGE_COMMIT


def test_a_502_on_the_mr_list_then_absent_gives_mr_not_found_not_still_waiting(tmp_path):
    """The MR list returns 502 once and the second read returns 200 [] (no MR). It must resolve
    like a clean read ("no MR found - nothing to merge" after the already-merged check)
    rather than claiming polling will continue.
    """
    transport = RouteTransport().add("PUT", "/merge", 405, {"message": "405 probe stop"})
    transport.routes.append(["GET", "/merge_requests?", [(502, {"message": "502"}), (200, [])]])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, force=True,
        pipeline_timeout=5,
    ).run("merge")

    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    assert step["message"] == "MR не найден – сливать нечего"


def test_a_502_on_the_mr_card_without_force_still_asks_for_force_not_still_waiting(tmp_path):
    """The MR card returns 502 once, the second read succeeds, and --force is not set: the hint
    must name the missing flag (as on a clean read) rather than getting stuck on an
    unread-MR polling message.
    """
    green = {**MR_OPEN, "head_pipeline": {**PIPELINE_SUCCESS, "sha": HEAD_SHA}}
    transport = flaky_pipeline_routes([(502, {"message": "502"}), (200, green)])
    transport.add("GET", "/pipelines?", 200, [PIPELINE_SUCCESS])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, force=False,
        pipeline_timeout=5,
    ).run("merge")

    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    assert step["needs"] == "--apply --force"
    assert "MR ещё не прочитан" not in step["message"]


def test_repo_that_is_not_a_git_tree_is_named(tmp_path):
    plain = tmp_path / "нерепозиторий"
    plain.mkdir()
    step = taskclose.Closing(
        "WEB-33",
        BRANCH,
        profile=CONTOUR,
        repo=str(plain),
        gitlab_client=gitlab_api(gitlab_routes(MR_OPEN)),
        jira_client=jira_api(jira_routes()),
    )
    with pytest.raises(ConfigError) as error:
        step.step_mr()
    assert "не является рабочим деревом git" in str(error.value)


# -- guards and refusals -------------------------------------------------------


def test_merge_under_apply_without_force_sends_no_write(tmp_path):
    gitlab_transport = gitlab_routes(MR_OPEN)
    report = closing(
        tmp_path,
        gitlab_transport=gitlab_transport,
        jira_transport=jira_routes(ISSUE_TODO),
        apply=True,
    ).run("merge")
    step = report["steps"][-1]
    assert step["status"] == "blocked"
    assert "--force" in step["message"]
    assert not gitlab_transport.made("PUT", "/merge")
    assert report["ok"] is False


def test_jira_transition_under_apply_without_force_sends_no_write(tmp_path):
    jira_transport = jira_routes(ISSUE_TODO)
    report = closing(tmp_path, jira_transport=jira_transport, apply=True).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "blocked"
    assert not jira_transport.made("POST", "/transitions")


def test_closed_task_is_skipped_even_with_force(tmp_path):
    """Issue is already in "Готово" - no transition happens even with --force."""
    jira_transport = jira_routes(ISSUE_DONE)
    report = closing(tmp_path, jira_transport=jira_transport, apply=True, force=True).run("jira")
    assert report["steps"][-1]["status"] == "skip"
    assert not jira_transport.made("POST", "/transitions")


# -- transition resolved by target status, not ID ------------------------------


def test_transition_is_chosen_by_the_target_status(tmp_path):
    """Profile has no transition ID - resolved by closing status name."""
    report = closing(tmp_path, jira_transport=jira_routes(ISSUE_TODO)).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "planned"
    assert step["transition"]["id"] == "31"
    assert step["transition-chosen"] == "найден по целевому статусу"


def test_no_transition_to_the_status_names_the_available_ones(tmp_path):
    """Different workflow uses another closing status name - refusal must explain why."""
    contour = profile.parse(
        {
            **BASE_CONTOUR,
            "jira": {"base": "https://issues.example.com", "done-status": ["Закрыто"]},
        },
        source="тест",
    )
    report = closing(
        tmp_path, profile=contour, jira_transport=jira_routes(ISSUE_TODO)
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "blocked"
    assert "нет перехода в статус Закрыто" in step["message"]
    assert "31 Выполнено → Готово" in step["message"]


def test_ambiguous_transition_asks_the_human(tmp_path):
    """Two transitions lead to the same status - require explicit human choice."""
    double_trans = {
        "transitions": [
            {"id": "31", "name": "Выполнено", "to": {"name": "Готово"}},
            {"id": "41", "name": "Принято", "to": {"name": "Готово"}},
        ]
    }
    transport = (
        RouteTransport()
        .add("GET", "/transitions", 200, double_trans)
        .add("GET", "/issue/", 200, ISSUE_TODO)
    )
    report = closing(tmp_path, jira_transport=transport).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "blocked"
    assert "--transition" in step["message"]
    assert not transport.made("POST", "/transitions")


# -- transition by name, resolution by name or ID -------------------------------
#
# On the legacy "Standard Development" workflow, transitions 171 ("Закрыть") and 181
# ("Прекратить") both lead to "Закрыт", with screen 171 requiring fields.resolution (previously
# worked around via raw REST calls when the jira step lacked a resolution option).

CLOSED_CONTOUR = profile.parse(
    {
        **BASE_CONTOUR,
        "jira": {"base": "https://issues.example.com", "done-status": ["Закрыт"]},
        "projects": {"WEB": {"gitlab-project": 4242}},
    },
    source="тест",
)


def old_process_routes(after):
    """Legacy workflow transitions and issue fixture: "Новый" before transition, `after` afterward.
    """
    before = old_process_issue("WEB-33")
    return (
        RouteTransport()
        .add("GET", "/transitions", 200, TRANSITIONS_OLD_PROCESS)
        .add("POST", "/transitions", 204, None)
        .sequence("GET", "/issue/", [(200, before), (200, before), (200, after)])
    )


def test_the_jira_step_takes_the_transition_by_name_and_the_resolution_by_number(tmp_path):
    closed = old_process_issue("WEB-33", "Закрыт", {"id": "10602", "name": "Готово"})
    transport = old_process_routes(closed)
    report = closing(
        tmp_path, profile=CLOSED_CONTOUR, jira_transport=transport, apply=True, force=True,
        transition="Закрыть", resolution="10602",
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert step["transition"]["id"] == "171" and step["transition-chosen"] == "задан ключом --transition"
    posts = [call for call in transport.calls if call["method"] == "POST"]
    assert json.loads(posts[0]["data"]) == {
        "transition": {"id": "171"},
        "fields": {"resolution": {"id": "10602"}},
    }
    assert step["resolution"] == {"sent": "10602 Готово", "stored": "10602 Готово", "kept": True}


def test_the_jira_step_refuses_two_transitions_into_the_closing_status(tmp_path):
    transport = old_process_routes(old_process_issue("WEB-33"))
    report = closing(
        tmp_path, profile=CLOSED_CONTOUR, jira_transport=transport, apply=True, force=True,
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "blocked"
    assert "171 Закрыть → Закрыт" in step["message"] and "181 Прекратить → Закрыт" in step["message"]
    assert "--transition <имя или номер>" in step["message"]
    assert not transport.made("POST", "/transitions")


def test_the_jira_step_asks_for_the_resolution_the_screen_requires(tmp_path):
    """Screen 171 requires a resolution and the issue has none: stop with a prompt and ready-to-run
    command instead of hitting a 400 error from Jira.
    """
    transport = old_process_routes(old_process_issue("WEB-33"))
    report = taskclose.close(
        "WEB-33", profile=CLOSED_CONTOUR, repo=str(tmp_path), step="jira", apply=True,
        force=True, transition="Закрыть",
        gitlab_client=gitlab_api(gitlab_routes()), jira_client=jira_api(transport),
    )
    step = report["steps"][-1]
    assert step["status"] == "blocked"
    assert [item["id"] for item in step["missing-fields"]] == ["resolution"]
    assert "10602 Готово" in step["message"] and "не угадывает" in step["message"]
    assert not transport.made("POST", "/transitions")
    args = rerun_args(report["next"], "task-close")
    assert (args.transition, args.resolution) == ("Закрыть", "<номер>")
    assert (args.step, args.apply, args.force) == ("jira", True, True)


def test_the_jira_step_resolution_by_a_shared_name_is_refused_with_the_numbers(tmp_path):
    transport = old_process_routes(old_process_issue("WEB-33"))
    report = closing(
        tmp_path, profile=CLOSED_CONTOUR, jira_transport=transport, apply=True, force=True,
        transition="171", resolution="готово",
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "blocked"
    assert "1 Готово" in step["message"] and "10602 Готово" in step["message"]
    assert not transport.made("POST", "/transitions")


def test_the_jira_step_warns_when_the_process_wipes_the_resolution(tmp_path):
    wiped = old_process_issue("WEB-33", "Закрыт", None)
    report = closing(
        tmp_path, profile=CLOSED_CONTOUR, jira_transport=old_process_routes(wiped), apply=True,
        force=True, transition="Закрыть", resolution="10602",
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "ok"
    assert step["resolution"]["kept"] is False
    assert "постфункция" in step["warning"] and "администратора Jira" in step["warning"]


def test_the_rerun_command_carries_the_transition_and_the_resolution(tmp_path):
    """Stopping without --force prints a continuation command preserving the same transition flags.
    """
    report = taskclose.close(
        "WEB-33", profile=CLOSED_CONTOUR, repo=str(tmp_path), step="jira", apply=True,
        transition="Закрыть", resolution="10602",
        gitlab_client=gitlab_api(gitlab_routes()),
        jira_client=jira_api(old_process_routes(old_process_issue("WEB-33"))),
    )
    assert report["stopped-at"] == "jira"
    args = rerun_args(report["next"], "task-close")
    assert (args.transition, args.resolution, args.force) == ("Закрыть", "10602", True)


# -- workflow path: Bug issue type -----------------------------------------------
#
# The Bug type (id 1) has no direct "Готово" status, so closing previously required chaining
# issue-update --status calls one step at a time. These tests verify the multi-step path
# configured in the profile against a stubbed Jira workflow with recorded transition
# screens (using test server URLs).


def web_of_the_default_profile():
    from jira_process import synthetic_contour

    packaged = synthetic_contour()
    return dataclasses.replace(CONTOUR, projects={"WEB": packaged.projects["WEB"]})


def bug(status, key="WEB-310", **fields):
    return process_issue(key, BUG, status, kind=("1", "Ошибка"), **fields)


def test_the_bug_path_of_the_default_profile_is_planned_from_the_current_status(tmp_path):
    jira_server = ProcessJira(bug("Проработка"))
    report = closing(
        tmp_path, issue="WEB-310", profile=web_of_the_default_profile(),
        jira_transport=jira_server,
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "planned", step
    assert step["workflow"] == "Standard Task (bug)"
    assert step["path"] == ["Проработка", "В плане", "В работе", "Проверка", "Закрыт"]
    assert "Проработка → В плане → В работе → Проверка → Закрыт" in step["message"]
    assert "221 \"В план на исправление\"" in step["message"]
    assert step["needs"] == "--apply --force"
    assert not jira_server.made("POST", "/transitions")
    assert report["next"] == "повторить с --apply --force"


def test_the_bug_is_walked_to_closed_transition_by_transition(tmp_path):
    jira_server = ProcessJira(bug("Проработка"))
    report = closing(
        tmp_path, issue="WEB-310", profile=web_of_the_default_profile(),
        jira_transport=jira_server, apply=True, force=True,
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert jira_server.status("WEB-310") == "Закрыт"
    # Resolution is sent with transition 121 from the profile; both 1 and 10602 carry the name
    # "Готово".
    assert jira_server.moves() == [
        ("WEB-310", "221", {}),
        ("WEB-310", "11", {}),
        ("WEB-310", "301", {}),
        ("WEB-310", "121", {"resolution": {"id": "1"}}),
    ]
    assert [hop["to"] for hop in step["hops"]] == ["В плане", "В работе", "Проверка", "Закрыт"]
    assert "Проработка → В плане → В работе → Проверка → Закрыт" in step["message"]
    assert step["resolution"] == {"sent": "1 Готово", "stored": "1 Готово", "kept": True}
    assert report["ok"] is True


def test_the_bug_path_goes_on_from_the_status_the_issue_is_in(tmp_path):
    jira_server = ProcessJira(bug("В работе"))
    report = closing(
        tmp_path, issue="WEB-310", profile=web_of_the_default_profile(),
        jira_transport=jira_server, apply=True, force=True,
    ).run("jira")
    assert report["steps"][-1]["status"] == "ok"
    assert [move[1] for move in jira_server.moves()] == ["301", "121"]


def test_a_closed_bug_is_skipped(tmp_path):
    jira_server = ProcessJira(bug("Закрыт"))
    report = closing(
        tmp_path, issue="WEB-310", profile=web_of_the_default_profile(),
        jira_transport=jira_server, apply=True, force=True,
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "skip" and "уже в статусе \"Закрыт\"" in step["message"]
    assert not jira_server.made("GET", "/transitions")


def test_a_bug_off_the_path_is_left_for_manual_handling(tmp_path):
    """Only an auditor can advance out of "Аудит", not a developer; the path bypasses it and the
    step refuses to guess where to route the issue.
    """
    jira_server = ProcessJira(bug("Аудит"))
    report = closing(
        tmp_path, issue="WEB-310", profile=web_of_the_default_profile(),
        jira_transport=jira_server, apply=True, force=True,
    ).run("jira")
    step = report["steps"][-1]
    assert report["ok"] is True
    assert step["status"] == "skip"
    assert "задача ведется вручную" in step["message"]
    assert "не на пути процесса \"Standard Task (bug)\"" in step["message"]
    assert "Новый → Проработка → В плане" in step["message"]
    assert "задача ведется вручную" in brief.text(report, "task-close")
    assert not jira_server.made("POST", "/transitions")


def test_the_done_status_key_ends_the_path_in_the_middle(tmp_path):
    jira_server = ProcessJira(bug("Проработка"))
    report = closing(
        tmp_path, issue="WEB-310", profile=web_of_the_default_profile(),
        jira_transport=jira_server, apply=True, force=True, done_status="В работе",
    ).run("jira")
    assert report["steps"][-1]["status"] == "ok"
    assert jira_server.status("WEB-310") == "В работе"
    # An issue already past the target status on the workflow path is treated as already there.
    ahead = ProcessJira(bug("Проверка"))
    step = closing(
        tmp_path, issue="WEB-310", profile=web_of_the_default_profile(),
        jira_transport=ahead, apply=True, force=True, done_status="В работе",
    ).run("jira")["steps"][-1]
    assert step["status"] == "skip" and "дальше по пути" in step["message"]
    assert not ahead.made("POST", "/transitions")


def test_the_old_bug_type_is_not_led_by_the_new_path(tmp_path):
    """Legacy "Ошибка" (type 10603) shares the same name but uses a different workflow; the path is
    keyed by type ID, so this type still closes in a single transition.
    """
    old = process_issue("WEB-290", BUG, "Проработка", kind=("10603", "Ошибка"))
    report = closing(
        tmp_path, issue="WEB-290", profile=web_of_the_default_profile(),
        jira_transport=ProcessJira(old),
    ).run("jira")
    step = report["steps"][-1]
    assert "workflow" not in step
    assert step["status"] == "blocked"
    assert "нет перехода в статус Закрыт" in step["message"]


def test_without_a_path_the_step_says_how_to_describe_it(tmp_path):
    """The old hint to check the status name in the profile was misleading when the name is valid
    but requires a multi-hop path; the hint now names the profile section and bypass path.
    """
    report = closing(
        tmp_path, issue="WEB-310", profile=CLOSED_CONTOUR, jira_transport=ProcessJira(bug("Проработка")),
    ).run("jira")
    message = report["steps"][-1]["message"]
    assert "нет перехода в статус Закрыт (доступны: 221 В план на исправление → В плане" in message
    assert "[projects.<КЛЮЧ>.workflow" in message and "issue-update --status" in message
    assert "проверьте имя статуса" not in message


def test_the_brief_line_of_a_walked_path_names_the_chain(tmp_path):
    report = closing(
        tmp_path, issue="WEB-310", profile=web_of_the_default_profile(),
        jira_transport=ProcessJira(bug("В работе")), apply=True, force=True,
    ).run("jira")
    line = next(row for row in brief.lines(report, "task-close") if row.startswith("jira"))
    assert "статус \"Закрыт\"" in line and "В работе → Проверка → Закрыт" in line


# -- workflow path: Task ("Standard Workflow") ----------------------------------
#
# This workflow has no direct transition to "Закрыт": closing requires eight transitions,
# workflow-created blocking subtasks, and validators for time spent, developer, stage, design
# doc, autotest, deployment, MR link, fix version, and "Описание задачи". The path is configured
# in the profile.

DOCUMENT_URL = "https://wiki.example.com/pages/viewpage.action?pageId=200263"
TASK_PAGE_URL = "https://wiki.example.com/pages/viewpage.action?pageId=200275"


def task(status, key="WEB-311", **fields):
    fields.setdefault("description", "Описание разработки.")
    return process_issue(key, TASK, status, kind=("10001", "Задача"), **fields)


def task_closing(tmp_path, jira_server, *, gitlab_transport=None, **kwargs):
    """Run using a built-in profile; Jira uses an account providing `{login}`."""
    step = closing(
        tmp_path, issue="WEB-311", profile=web_of_the_default_profile(),
        jira_transport=jira_server, gitlab_transport=gitlab_transport, **kwargs,
    )
    step.jira.login = "tester"
    return step


READY_TASK = dict(
    customfield_10072=2.0,
    customfield_10021=DOCUMENT_URL,
    fixVersions=[{"id": "18041", "name": "1.0.3-7"}],
)


class Human:
    """Simulates a user in the Jira UI removing open subtasks during poll pauses.

    Deletes outside REST, as if done manually - the CLI never sends such requests. `after`
    sets which poll pause after a subtask appears triggers deletion; `by_hand_close` closes
    instead of deleting.
    """

    def __init__(self, server, parent="WEB-311", *, after=1, by_hand_close=False):
        self.server = server
        self.parent = parent
        self.after = after
        self.by_hand_close = by_hand_close
        self.seen = {}
        self.removed = []

    def __call__(self, seconds):
        for key in self.server.children(self.parent, opened=True):
            self.seen[key] = self.seen.get(key, 0) + 1
            if self.seen[key] >= self.after:
                if self.by_hand_close:
                    self.server.close_by_hand(key)
                else:
                    self.server.delete(key)
                self.removed.append(key)


@pytest.mark.parametrize(
    ("status", "target", "field", "value", "on_screen"),
    [
        ("Новый", "Проработка", "description", None, True),
        ("В плане", "Анализ", "customfield_10071", [], False),
    ],
)
def test_web_development_asks_for_fields_required_by_hidden_validators(
    tmp_path, status, target, field, value, on_screen,
):
    jira_server = ProcessJira(task(status, **READY_TASK, **{field: value}))
    screen = next(t["fields"] for t in jira_server.screen("WEB-311") if t["to"]["name"] == target)
    assert not screen.get(field, {}).get("required")
    report = task_closing(tmp_path, jira_server, force=True).run("jira")
    step = report["steps"][-1]
    missing = {item["id"]: item for item in step.get("missing-fields", [])}
    assert field in missing, step
    assert missing[field]["status"] == target
    if not on_screen:
        assert missing[field]["on-screen"] is False
    assert not jira_server.moves()


def test_the_task_is_walked_to_awaiting_closure_with_the_fields_of_every_transition(tmp_path):
    jira_server = ProcessJira(task("Новый", **READY_TASK))
    report = task_closing(
        tmp_path, jira_server, apply=True, force=True, sleep=Human(jira_server),
        fields=f"Описание задачи={TASK_PAGE_URL}",
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert jira_server.status("WEB-311") == "На закрытие"
    moves = {number: sent for key, number, sent in jira_server.moves("WEB-311")}
    assert list(moves) == ["231", "11", "41", "51", "61", "111", "121", "131", "141", "151", "181"]
    # Fields already populated on the issue are not sent: the validator sees them.
    assert moves["11"] == {} and moves["51"] == {}
    # Profile values: run account, project stage option ID, and site responses.
    assert moves["41"] == {"customfield_10206": {"name": "tester"}, "customfield_10071": [{"id": "12107"}]}
    assert moves["111"] == {"customfield_11300": {"id": "12102"}}
    assert moves["121"] == {
        "customfield_10900": {"id": "11002"},
        "customfield_10700": MR_MERGED["web_url"],
    }
    # The `--fields` option is submitted on the first transition whose screen includes the
    # field.
    assert moves["131"] == {"customfield_10703": TASK_PAGE_URL}
    assert moves["181"] == {"resolution": {"id": "1"}}
    assert step["path"][0] == "Новый" and step["path"][-1] == "На закрытие"
    assert len(step["hops"]) == 11


def closing_profile(**flow_keys):
    """Built-in profile whose WEB issue workflow uses overridden subtask keys.

    WEB used to close workflow subtasks automatically (`close-subtasks`); the option
    remains, and tests for its behavior rely on this override.
    """
    web_proj = web_of_the_default_profile().projects["WEB"]
    flow = web_proj.workflow["Standard Workflow"]
    flows = {**web_proj.workflow, flow.name: dataclasses.replace(flow, **flow_keys)}
    return dataclasses.replace(
        CONTOUR, projects={"WEB": dataclasses.replace(web_proj, workflow=flows)}
    )


CLOSING_STARTS = ("Аудит:", "Тестирование:", "Документирование:", "Запуск задачи:")


def test_the_subtasks_the_process_opens_are_closed_by_the_word_of_the_profile(tmp_path):
    jira_server = ProcessJira(task("Разработка", **READY_TASK))
    step = closing(
        tmp_path, issue="WEB-311", jira_transport=jira_server, apply=True, force=True,
        profile=closing_profile(close_subtasks=CLOSING_STARTS, wait_subtasks=()),
        fields=f"Описание задачи={TASK_PAGE_URL}",
    )
    step.jira.login = "tester"
    report = step.run("jira")
    step = report["steps"][-1]
    assert step["status"] == "ok", step
    closed = [item["summary"].split(":", 1)[0] for item in step["subtasks-closed"]]
    assert closed == ["Аудит", "Тестирование", "Документирование", "Запуск задачи"]
    assert all(jira_server.status(item["key"]) == "Закрыт" for item in step["subtasks-closed"])
    # A subtask is closed via the "Закрыть" transition from its current status, with no fields.
    assert {number for key, number, _ in jira_server.moves() if key != "WEB-311"} == {"131"}
    assert "закрыты подзадачи процесса" in step["message"]


def test_a_dry_run_names_every_field_the_path_will_ask_for(tmp_path):
    """Jira does not expose a distant transition screen until the issue reaches that status, so it
    is predicted from the profile. All prompts are asked upfront and carried as presets on
    retry.
    """
    jira_server = ProcessJira(task("Новый"))
    report = taskclose.close(
        "WEB-311", profile=web_of_the_default_profile(), repo=str(tmp_path), step="jira",
        gitlab_client=gitlab_api(gitlab_routes()), jira_client=_login(jira_api(jira_server)),
    )
    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    asked = {item["name"]: item["status"] for item in step["missing-fields"]}
    assert asked == {
        "Плановые трудозатраты в днях": "Согласование",
        "Проектный документ": "Анализ",
        "Исправить в версиях": "Проверка",
        "Описание задачи": "Проверка",
    }
    assert "провести задачу по процессу \"Standard Workflow\"" in step["message"]
    assert not jira_server.made("POST", "/transitions")
    args = rerun_args(report["next"], "task-close")
    # Repeatable option: the parser returns a list, while the retry command uses a single flag.
    assert args.fields == [
        "Плановые трудозатраты в днях=<значение>&Проектный документ=<значение>"
        "&Исправить в версиях=<значение>&Описание задачи=<значение>"
    ]
    assert (args.step, args.apply, args.force) == ("jira", True, True)


def _login(client, login="tester"):
    client.login = login
    return client


def test_the_question_keeps_the_fields_given_before(tmp_path):
    jira_server = ProcessJira(task("Новый", customfield_10072=2.0))
    report = taskclose.close(
        "WEB-311", profile=web_of_the_default_profile(), repo=str(tmp_path), step="jira",
        fields=f"Проектный документ={DOCUMENT_URL}",
        gitlab_client=gitlab_api(gitlab_routes()), jira_client=_login(jira_api(jira_server)),
    )
    args = rerun_args(report["next"], "task-close")
    assert args.fields == [
        f"Проектный документ={DOCUMENT_URL}&Исправить в версиях=<значение>&Описание задачи=<значение>"
    ]


def test_the_walk_stops_before_a_transition_it_cannot_fill_and_keeps_what_it_did(tmp_path):
    jira_server = ProcessJira(task("Разработка", customfield_10072=2.0, customfield_10021=DOCUMENT_URL))
    report = task_closing(tmp_path, jira_server, apply=True, force=True).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "blocked"
    assert jira_server.status("WEB-311") == "Аудит"
    assert step["message"].startswith("задача проведена Разработка → Аудит; дальше: переходу 131")
    assert {item["id"] for item in step["missing-fields"]} == {"fixVersions", "customfield_10703"}
    assert "1.0.3-7" in step["message"]
    # Subtask "Аудит:" is still open: the workflow cannot advance further anyway.
    assert not [move for move in jira_server.moves() if move[0] != "WEB-311"]


def test_a_foreign_open_subtask_is_a_question_not_a_closure(tmp_path):
    """A subtask not created by the workflow is owned by its assignee: the step leaves it alone."""
    jira_server = ProcessJira(
        task("Проверка", **READY_TASK, customfield_10703=TASK_PAGE_URL),
        process_issue("WEB-312", FAST, "В работе", kind=("5", "Подзадача"),
                      summary="Ревью кода", parent="WEB-311"),
    )
    report = task_closing(tmp_path, jira_server, apply=True, force=True).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "blocked"
    assert "WEB-312 \"Ревью кода\" (В работе)" in step["message"]
    assert "close-subtasks" in step["message"]
    assert not jira_server.made("POST", "/transitions")


def test_without_the_word_of_the_profile_process_subtasks_are_not_touched(tmp_path):
    """In APP, workflow subtasks are handled by their assignees: the path has neither
    `close-subtasks` nor `wait-subtasks`, so an open subtask halts the step with a prompt.
    """
    jira_server = ProcessJira(
        task("Аудит", **READY_TASK, customfield_10703=TASK_PAGE_URL),
        process_issue("WEB-312", FAST, "Новый", kind=("5", "Подзадача"),
                      summary="Аудит:Список пользователей админки", parent="WEB-311"),
    )
    step = closing(
        tmp_path, issue="WEB-311", profile=closing_profile(close_subtasks=(), wait_subtasks=()),
        jira_transport=jira_server, apply=True, force=True, sleep=Human(jira_server),
    ).run("jira")["steps"][-1]
    assert step["status"] == "blocked" and "WEB-312" in step["message"]
    assert "subtasks-waits" not in step
    assert not jira_server.made("POST", "/transitions")
    # No waiting occurred: the run stopped before the first pause, leaving the subtask
    # untouched.
    assert jira_server.status("WEB-312") == "Новый"


def test_a_dry_run_plans_the_closure_of_process_subtasks(tmp_path):
    jira_server = ProcessJira(
        task("Аудит", **READY_TASK, customfield_10703=TASK_PAGE_URL),
        process_issue("WEB-312", FAST, "Новый", kind=("5", "Подзадача"),
                      summary="Аудит:Список пользователей админки", parent="WEB-311"),
    )
    step = closing(
        tmp_path, issue="WEB-311", jira_transport=jira_server,
        profile=closing_profile(close_subtasks=CLOSING_STARTS, wait_subtasks=()),
    ).run("jira")["steps"][-1]
    assert step["status"] == "planned", step
    assert [item["key"] for item in step["subtasks-to-close"]] == ["WEB-312"]
    assert "закрыть подзадачи процесса: WEB-312" in step["message"]
    assert not jira_server.made("POST", "/transitions")


# -- Workflow subtasks removed by a human (wait-subtasks) ----------------------------
#
# With "Автотесты" = "Нет" and "Порядок выкладки" = "Не требуется", subtasks do not block
# creation; the workflow spawns them in three waves and a human removes them. The step neither
# closes nor deletes them: it names each wave, waits until it disappears, and advances the
# issue, using the `Human` stub on poll pauses.


def audit_subtask(key="WEB-312", status="Новый"):
    """Subtask "Аудит:" created by the workflow when the issue enters "Аудит"."""
    return process_issue(key, FAST, status, kind=("5", "Подзадача"),
                         summary="Аудит:Список пользователей админки", parent="WEB-311")


def audited_task():
    """Issue in "Аудит" with its subtask: everything for transition 131 is ready except the
    subtask.
    """
    return task("Аудит", **READY_TASK, customfield_10703=TASK_PAGE_URL), audit_subtask()


def test_each_wave_of_process_subtasks_is_named_and_waited_until_a_human_deletes_it(tmp_path):
    jira_server = ProcessJira(task("Разработка", **READY_TASK))
    human = Human(jira_server, after=2)
    events = []
    report = task_closing(
        tmp_path, jira_server, apply=True, force=True, sleep=human, events=events.append,
        fields=f"Описание задачи={TASK_PAGE_URL}",
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert jira_server.status("WEB-311") == "На закрытие"
    # Subtasks were removed by a human: the command neither transitioned nor deleted them.
    assert {key for key, _number, _sent in jira_server.moves()} == {"WEB-311"}
    assert not any(call["method"] == "DELETE" for call in jira_server.calls)
    waves = [
        [card["summary"].split(":", 1)[0] for card in wave["subtasks"]]
        for wave in step["subtasks-waits"]
    ]
    assert waves == [["Аудит"], ["Тестирование", "Документирование"], ["Запуск задачи"]]
    keys = [card["key"] for wave in step["subtasks-waits"] for card in wave["subtasks"]]
    assert keys == human.removed == ["WEB-401", "WEB-402", "WEB-403", "WEB-404"]
    assert all(
        card["gone"] == "удалена" for wave in step["subtasks-waits"] for card in wave["subtasks"]
    )
    assert [(wave["waited"], wave["ticks"]) for wave in step["subtasks-waits"]] == [(30, 2)] * 3
    # Each wave is named in a progress line while open and in a summary line once gone.
    named = [line for line in events if "ждем, пока удалят подзадачи процесса" in line]
    assert len(named) == 3
    assert named[0].startswith("WEB-311: ждем, пока удалят подзадачи процесса WEB-401 ")
    assert "команда их не закрывает и не удаляет" in named[0]
    assert "WEB-402" in named[1] and "WEB-403" in named[1]
    finals = [line for line in events if "подзадач процесса больше нет" in line]
    assert finals[0].startswith("WEB-311: подзадач процесса больше нет – WEB-401 удалена")
    assert len(finals) == 3
    assert (
        "дождались удаления подзадач процесса: WEB-401, WEB-402, WEB-403, WEB-404"
        in step["message"]
    )
    line = next(row for row in brief.lines(report, "task-close") if row.startswith("jira"))
    assert "дождались подзадач процесса: WEB-401, WEB-402, WEB-403, WEB-404, ждали 90 с" in line


def test_process_subtasks_nobody_deletes_stop_the_step_without_touching_them(tmp_path):
    jira_server = ProcessJira(*audited_task())
    events = []
    report = task_closing(
        tmp_path, jira_server, apply=True, force=True, pipeline_timeout=60, events=events.append,
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "timeout", step
    assert (
        "подзадачи процесса не исчезли (за 60 с): WEB-312 \"Аудит:Список пользователей "
        "админки\" (Новый). Их удаляет человек, а команда их не закрывает и не удаляет"
    ) in step["message"]
    assert "шаг jira с --apply --force" in step["message"] and "--pipeline-timeout" in step["message"]
    # Clean failure: neither the issue nor the subtask was transitioned.
    assert not jira_server.made("POST", "/transitions")
    assert (jira_server.status("WEB-311"), jira_server.status("WEB-312")) == ("Аудит", "Новый")
    (wave,) = step["subtasks-waits"]
    assert (wave["wait-outcome"], wave["waited"], wave["ticks"], wave["limit"]) == ("expired", 60, 4, 60)
    assert wave["subtasks"][0]["gone"] is None
    # State unchanged within a minute: only one progress line is emitted, not one per tick.
    assert len([line for line in events if "ждем, пока удалят" in line]) == 1
    assert report["ok"] is False and report["stopped-at"] == "jira"
    assert report["next"].startswith("разобраться с шагом jira")


def test_a_dry_run_names_the_process_subtasks_it_would_wait_for(tmp_path):
    jira_server = ProcessJira(*audited_task())
    step = task_closing(tmp_path, jira_server).run("jira")["steps"][-1]
    assert step["status"] == "planned", step
    assert [item["key"] for item in step["subtasks-to-wait"]] == ["WEB-312"]
    assert (
        "дождаться, пока удалят подзадачи процесса: WEB-312 (команда их не закрывает и не "
        "удаляет)"
    ) in step["message"]
    assert not jira_server.made("POST", "/transitions")


def test_a_subtask_closed_instead_of_deleted_lets_the_task_go_and_the_last_wave_is_left(tmp_path):
    """A closed subtask does not block the issue, so it counts as resolved. On the final status of
    the path, a new wave blocks nothing: no wait is needed, and the report lists it.
    """
    jira_server = ProcessJira(*audited_task())
    report = task_closing(
        tmp_path, jira_server, apply=True, force=True, done_status="Проверка",
        sleep=Human(jira_server, by_hand_close=True),
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert jira_server.status("WEB-311") == "Проверка"
    assert step["subtasks-waits"][0]["subtasks"][0]["gone"] == "закрыта"
    assert "подзадачи процесса закрыл человек: WEB-312" in step["message"]
    left = [card["summary"].split(":", 1)[0] for card in step["subtasks-left"]]
    assert left == ["Тестирование", "Документирование"]
    assert "открыты подзадачи процесса, их удаляет человек: WEB-401, WEB-402" in step["message"]
    assert {key for key, _number, _sent in jira_server.moves()} == {"WEB-311"}


def test_a_5xx_of_jira_during_the_wait_is_skipped_and_counted(tmp_path):
    jira_server = ProcessJira(*audited_task())
    pauses = []

    def human(seconds):
        pauses.append(seconds)
        if len(pauses) == 1:
            jira_server.replies["WEB-311"] = [(502, {"errorMessages": ["Bad Gateway"]})]
        if len(pauses) == 2:
            jira_server.delete("WEB-312")

    events = []
    report = task_closing(
        tmp_path, jira_server, apply=True, force=True, done_status="Проверка", sleep=human,
        events=events.append,
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert step["poll-failures"] == {"total": 0, "max-consecutive": 0, "server-errors": 1}
    assert any(line.startswith("сбой опроса (сервер): Jira ответила HTTP 502") for line in events)
    assert step["subtasks-waits"][0]["subtasks"][0]["gone"] == "удалена"


def test_a_refusal_of_jira_during_the_wait_stops_it_at_once(tmp_path):
    jira_server = ProcessJira(*audited_task())

    def human(seconds):
        jira_server.replies["WEB-311"] = [(401, {})]

    report = task_closing(
        tmp_path, jira_server, apply=True, force=True, sleep=human,
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    assert step["message"].startswith(
        "подзадачи процесса не дождались: задача не перечитана – Jira не приняла реквизиты (HTTP 401)"
    )
    assert step["subtasks-waits"][0]["subtasks"][0]["gone"] is None
    assert not jira_server.made("POST", "/transitions")
    assert jira_server.status("WEB-312") == "Новый"


def test_the_wait_for_subtasks_says_first_how_to_go_on_if_the_run_is_stopped(tmp_path):
    """Waiting can take minutes and the run may be aborted: the resume hint is printed before the
    first wait line, resuming with the same `jira` step.
    """
    jira_server = ProcessJira(*audited_task())
    events = []
    report = taskclose.close(
        "WEB-311", profile=web_of_the_default_profile(), repo=str(tmp_path), step="jira",
        apply=True, force=True, done_status="Проверка", events=events.append,
        sleep=Human(jira_server),
        gitlab_client=gitlab_api(gitlab_routes()), jira_client=_login(jira_api(jira_server)),
    )
    assert report["steps"][-1]["status"] == "ok", report["steps"][-1]
    first = next(index for index, line in enumerate(events) if "ждем, пока удалят" in line)
    resume = events[first - 1]
    assert resume.startswith("если прогон снимут, продолжить – devflowctl task-close --issue WEB-311")
    assert "--step jira --apply --force" in resume


def test_a_run_stopped_during_the_wait_names_the_transitions_it_made(tmp_path):
    jira_server = ProcessJira(task("Разработка", **READY_TASK))

    def stop(seconds):
        raise KeyboardInterrupt

    report = task_closing(
        tmp_path, jira_server, apply=True, force=True, sleep=stop,
        fields=f"Описание задачи={TASK_PAGE_URL}",
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "interrupted"
    assert [hop["to"] for hop in step["hops"]] == ["Аудит"]
    assert step["message"] == "задача проведена Разработка → Аудит; дальше: шаг снят (Ctrl+C) до своего итога"
    assert report["interrupted"] == "Ctrl+C"
    assert jira_server.children("WEB-311") == ["WEB-401"]


def test_the_task_moved_by_hand_during_the_wait_goes_on_from_its_new_status(tmp_path):
    """While waiting for a subtask, the issue was transitioned in the UI: the transition chosen for
    the old status is skipped, and the path continues from the new status.
    """
    jira_server = ProcessJira(*audited_task())

    def human(seconds):
        if "WEB-312" in jira_server.issues:
            jira_server.delete("WEB-312")
            jira_server.issues["WEB-311"]["fields"]["status"] = process_status("Проверка")

    report = task_closing(
        tmp_path, jira_server, apply=True, force=True, done_status="Развертывание", sleep=human,
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert [number for _key, number, _sent in jira_server.moves("WEB-311")] == ["141"]
    assert jira_server.status("WEB-311") == "Развертывание"


def test_a_resolution_by_a_shared_name_is_told_apart_by_the_process_values(tmp_path):
    """On transition 181, "Готово" maps to both 1 and 10602; the right value is 1, supplied by the
    issue workflow's `values`. Without a profile, the user must choose.
    """
    jira_server = ProcessJira(task("Продуктив", **READY_TASK))
    report = task_closing(
        tmp_path, jira_server, apply=True, force=True, resolution="Готово",
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert jira_server.moves() == [("WEB-311", "181", {"resolution": {"id": "1"}})]
    assert step["resolution"] == {"sent": "1 Готово", "stored": "1 Готово", "kept": True}
    assert step["picked"] == {"Решение": [{
        "name": "Готово", "namesakes": ["1", "10602"], "chosen": "1",
        "source": "values процесса \"Standard Workflow\"",
    }]}
    assert (
        "Решение: 1 Готово (имя \"Готово\" носят 1 и 10602 – взят 1 из values процесса "
        "\"Standard Workflow\")"
    ) in step["message"]


def test_the_jira_step_saves_each_full_transition_response_before_post(tmp_path):
    folder = tmp_path / "transition screens"

    class SnapshotJira(ProcessJira):
        def move(self, key, payload):
            number = payload["transition"]["id"]
            paths = list(folder.glob(f"{key}-{number}-*.json"))
            assert len(paths) == 1
            snapshot = json.loads(paths[0].read_text(encoding="utf-8"))
            status = self.card(key)["fields"]["status"]
            assert snapshot["issue"] == key
            assert snapshot["source-status"] == {"id": status["id"], "name": status["name"]}
            assert snapshot["transition-id"] == number
            assert snapshot["response"] == {"transitions": self.screen(key)}
            return super().move(key, payload)

    jira_server = SnapshotJira(
        task("Развертывание", **READY_TASK),
        process_issue("WEB-312", FAST, "Новый", kind=("5", "Подзадача"),
                      summary="Запуск задачи:Тестовый запуск", parent="WEB-311"),
    )
    step = closing(
        tmp_path, issue="WEB-311", jira_transport=jira_server, apply=True, force=True,
        profile=closing_profile(close_subtasks=CLOSING_STARTS, wait_subtasks=()),
        transitions_out=str(folder),
    ).run("jira")["steps"][-1]
    assert step["status"] == "ok", step
    assert {number for _, number, _ in jira_server.moves()} == {"131", "151", "181"}
    assert set(step["transition-snapshots"]) == {str(path) for path in folder.glob("*.json")}
    assert len(step["transition-snapshots"]) == len(jira_server.moves())


def test_the_jira_step_keeps_the_snapshot_directory_in_a_dry_run(tmp_path):
    folder = tmp_path / "transition screens"
    jira_server = ProcessJira(task("Новый"))
    report = taskclose.close(
        "WEB-311", profile=web_of_the_default_profile(), repo=str(tmp_path), step="jira",
        gitlab_client=gitlab_api(gitlab_routes()), jira_client=_login(jira_api(jira_server)),
        transitions_out=str(folder),
    )
    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    path, = list(folder.glob("*.json"))
    assert step["transition-snapshots"] == [str(path)]
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    assert snapshot["transition-id"] == "231"
    assert snapshot["issue-type"] == {"id": "10001", "name": "Задача"}
    assert snapshot["response"] == {"transitions": jira_server.screen("WEB-311")}
    args = rerun_args(report["next"], "task-close")
    assert args.transitions_out == str(folder)
    assert brief.procedure_answer(report)["steps"][-1]["transition-snapshots"] == [str(path)]
    assert not jira_server.moves()


def test_the_jira_step_does_not_move_if_it_cannot_save_the_requested_snapshot(tmp_path):
    folder = tmp_path / "file-instead-of-directory"
    folder.touch()
    jira_server = ProcessJira(task("Продуктив", **READY_TASK))
    step = task_closing(
        tmp_path, jira_server, apply=True, force=True, transitions_out=str(folder),
    ).run("jira")["steps"][-1]
    assert step["status"] == "blocked", step
    assert "transitions.fields" in step["message"] and str(folder) in step["message"]
    assert not jira_server.moves()


def test_a_wrong_value_in_the_fields_key_is_refused_with_the_allowed_ones(tmp_path):
    jira_server = ProcessJira(task("Разработка", **READY_TASK))
    step = task_closing(
        tmp_path, jira_server, apply=True, force=True, fields="Порядок выкладки=Иногда",
    ).run("jira")["steps"][-1]
    assert step["status"] == "blocked"
    assert "не принимает значение \"Иногда\"" in step["message"] and "11002 Не требуется" in step["message"]
    assert not jira_server.made("POST", "/transitions")


def test_the_mr_link_is_a_question_when_the_branch_has_no_mr(tmp_path):
    jira_server = ProcessJira(task("Разработка", **READY_TASK))
    no_mr = RouteTransport().add("GET", "/merge_requests?", 200, [])
    step = task_closing(
        tmp_path, jira_server, gitlab_transport=no_mr, apply=True, force=True,
    ).run("jira")["steps"][-1]
    assert step["status"] == "blocked"
    missing = {item["id"]: item for item in step["missing-fields"]}
    assert list(missing) == ["customfield_10700"]
    assert "{mr}" in missing["customfield_10700"]["reason"] and "нет MR" in missing["customfield_10700"]["reason"]


def test_a_field_key_no_screen_of_the_path_takes_is_named_at_the_end(tmp_path):
    jira_server = ProcessJira(task("Развертывание", **READY_TASK))
    step = task_closing(
        tmp_path, jira_server, apply=True, force=True, fields="Срок исполнения=2026-10-01",
    ).run("jira")["steps"][-1]
    assert step["status"] == "ok"
    assert step["fields-unused"] == ["Срок исполнения"]
    assert "не понадобились" in step["warning"]


# -- GitLab project resolved from working directory remote -----------------------


def test_remote_url_is_split_into_host_and_path():
    """Pure function: both URL forms produce a valid project identifier."""
    assert vcs.split_remote("git@git.example.com:acme/lib.git") == ("git.example.com", "acme/lib")
    assert vcs.split_remote("https://git.example.com/acme/app.git") == ("git.example.com", "acme/app")
    assert vcs.split_remote("https://user@git.example.com/группа/проект") == (
        "git.example.com",
        "группа/проект",
    )
    # Negative control: unparseable remotes fail rather than returning a bogus ID.
    assert vcs.split_remote("") == ("", "")
    assert vcs.split_remote("локальный-путь") == ("", "")


def test_project_comes_from_the_working_copy_when_the_profile_is_silent(tmp_path):
    """Default case: the repo already knows its clone origin, so no project ID is needed."""
    tree = tmp_path / "клон"
    subprocess.run(["git", "init", "-q", str(tree)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    subprocess.run(
        ["git", "-C", str(tree), "remote", "add", "origin", "git@git.example.com:acme/agent.git"],
        check=True,
        capture_output=True,
     stdin=subprocess.DEVNULL)
    step = taskclose.Closing(
        "SVC-1",
        "feature/SVC-1",
        profile=profile.parse(BASE_CONTOUR, source="тест"),
        repo=str(tree),
        gitlab_client=gitlab_api(gitlab_routes()),
        jira_client=jira_api(jira_routes()),
    )
    assert step.need_project() == "acme/agent"
    assert "remote origin" in step.project_source


def test_remote_of_another_server_is_refused(tmp_path):
    """Host mismatch fails immediately with a clear error instead of a confusing 404 later."""
    tree = tmp_path / "чужой"
    subprocess.run(["git", "init", "-q", str(tree)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    subprocess.run(
        ["git", "-C", str(tree), "remote", "add", "origin", "git@github.com:кто-то/репо.git"],
        check=True,
        capture_output=True,
     stdin=subprocess.DEVNULL)
    step = taskclose.Closing(
        "SVC-1",
        "feature/SVC-1",
        profile=profile.parse(BASE_CONTOUR, source="тест"),
        repo=str(tree),
        gitlab_client=gitlab_api(gitlab_routes()),
        jira_client=jira_api(jira_routes()),
    )
    with pytest.raises(ConfigError) as error:
        step.need_project()
    assert "github.com" in str(error.value) and "git.example.com" in str(error.value)


def test_repo_without_remote_says_what_to_do(tmp_path):
    tree = tmp_path / "без-remote"
    subprocess.run(["git", "init", "-q", str(tree)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    step = taskclose.Closing(
        "SVC-1",
        "feature/SVC-1",
        profile=profile.parse(BASE_CONTOUR, source="тест"),
        repo=str(tree),
        gitlab_client=gitlab_api(gitlab_routes()),
        jira_client=jira_api(jira_routes()),
    )
    with pytest.raises(ConfigError) as error:
        step.need_project()
    assert "--project" in str(error.value) and "[projects.SVC]" in str(error.value)


# -- pipeline ------------------------------------------------------------------


def _running_then_green(ticks):
    """Transport for the `pipeline` step: previous run, then `ticks` polls of the new run in
    progress, then success.
    """
    return (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/pipelines?", 200, [])
        .add("GET", "/repository/branches", 200, branch_card(HEAD_SHA))
        .sequence(
            "GET",
            "/merge_requests/62",
            [(200, MR_STALE_PIPELINE)] + [(200, MR_RUNNING_PIPELINE)] * ticks + [(200, MR_OPEN)],
        )
        .add("GET", "/merge_requests?", 200, [MR_STALE_PIPELINE])
    )


def test_a_wait_prints_its_line_when_the_state_changes_not_on_every_tick(tmp_path):
    """Ten polls of the same running pipeline emit one progress line, not ten."""
    lines = []
    report = closing(
        tmp_path, gitlab_transport=_running_then_green(10), apply=True, log=lines.append,
    ).run("pipeline")
    assert report["steps"][-1]["status"] == "ok"
    waits = [line for line in lines if "опрос через" in line]
    running = [line for line in waits if PIPELINE_RUNNING["status"] in line]
    assert len(running) == 1, waits
    assert len(waits) < 4, waits


def test_a_long_unchanged_wait_still_says_it_is_alive(tmp_path):
    """Without a state change, the progress line repeats once every `PROGRESS_HEARTBEAT` seconds.
    """
    lines = []
    poll = taskclose.PROGRESS_HEARTBEAT // 2 + 1
    report = closing(
        tmp_path, gitlab_transport=_running_then_green(5), apply=True, log=lines.append,
        poll=poll,
    ).run("pipeline")
    assert report["steps"][-1]["status"] == "ok"
    running = [line for line in lines if "опрос через" in line and PIPELINE_RUNNING["status"] in line]
    # Five ticks of `poll` seconds: one line at start, then once every two ticks.
    assert 2 <= len(running) <= 3, running


# -- progress line: job, summary, key lines, interactive terminal ----------------

JOB_COMPILING = {**JOB_RUNNING, "name": "build-app", "duration": 125.4}
JOB_QUEUED = {**JOB_OK, "id": 900913, "name": "deploy-docs", "status": "pending"}


def _running_with_jobs(ticks):
    """Like `_running_then_green`, but the progress line has active jobs to name: one running, one
    pending a runner. The final jobs response is all green for the step report.
    """
    transport = _running_then_green(ticks)
    transport.routes = [route for route in transport.routes if route[1] != "/jobs"]
    transport.routes.insert(
        0, ["GET", "/jobs", [(200, [JOB_COMPILING, JOB_QUEUED]), (200, [JOB_OK])]]
    )
    return transport


def test_the_wait_line_names_the_running_job_and_ends_with_the_final_state(tmp_path):
    """Avoids silent waits where an agent would otherwise poll `ci-jobs` manually. The progress
    line names the active job and its duration, formats elapsed time in minutes, and ends a
    completed wait with the terminal state line without "опрос через".
    """
    lines = []
    report = closing(
        tmp_path, gitlab_transport=_running_with_jobs(3), apply=True, log=lines.append,
    ).run("pipeline")
    assert report["steps"][-1]["status"] == "ok", report["steps"][-1]

    running = [line for line in lines if "опрос через" in line and "running" in line]
    assert running == [
        f"конвейер {PIPELINE_RUNNING['id']} у головы {HEAD_SHA[:8]}: running (джобы build-app "
        "2 мин 5 с, deploy-docs ждёт раннера), прошло 15 с из 45 мин, опрос через 15 с"
    ], lines
    final = [line for line in lines if "success" in line and "опрос через" not in line]
    assert final == [
        f"конвейер {PIPELINE_SUCCESS['id']} у головы {HEAD_SHA[:8]}: success, прошло 1 мин из 45 мин"
    ], lines
    # The summary line precedes the step marker: first what finished waiting, then the step
    # outcome.
    assert lines.index(final[0]) < lines.index("шаг pipeline: ok")


def test_the_main_lines_go_to_their_own_channel_and_the_details_do_not(tmp_path):
    """Compact CLI output prints only key lines: step markers, wait lines, and failed jobs. Failed
    job log tails are verbose details and are omitted.
    """
    main, details = [], []
    closing(
        tmp_path, gitlab_transport=gitlab_routes(MR_OPEN, jobs=(JOB_FAILED,)), apply=True,
        log=details.append, events=main.append,
    ).run("pipeline")

    assert "шаг pipeline: failed" in main and "шаг issue: ok" in main
    assert any(line.startswith("упала джоба code-lint") for line in main), main
    assert any("ERROR: Job failed" in line for line in details), details
    assert not [line for line in main if line.startswith("  ")], main
    assert not set(main) & set(details), "строка идёт в один канал, а не в оба"


def _with_recent_pipelines(transport):
    """Recent successful MR pipelines as a baseline for typical duration: 20, 22, and 25 minutes
    from creation to completion (median 22 minutes).
    """
    listed = [{"id": 170001 + index} for index in range(3)]
    cards = {
        170001: ("2026-09-25T10:00:00Z", "2026-09-25T10:20:00Z"),
        170002: ("2026-09-25T11:00:00.123Z", "2026-09-25T11:22:00.123Z"),
        170003: ("2026-09-25T12:00:00Z", "2026-09-25T12:25:00Z"),
    }
    for ident, (created, finished) in cards.items():
        transport.routes.insert(0, [
            "GET", f"/pipelines/{ident}",
            [(200, {**PIPELINE_SUCCESS, "id": ident, "created_at": created, "finished_at": finished})],
        ])
    transport.routes.insert(0, ["GET", "status=success", [(200, listed)]])
    return transport


def test_in_a_terminal_the_wait_line_lives_in_place_on_every_tick(tmp_path):
    """In an interactive TTY, the wait line updates in place on every poll tick so long waits do
    not look stalled. The initial line is preserved in history along with the median
    duration of recent successful pipelines, and state changes keep the prior line in
    history.
    """
    lines, live = [], []
    transport = _with_recent_pipelines(_running_with_jobs(4))
    report = closing(
        tmp_path, gitlab_transport=transport, apply=True, log=lines.append,
        live=lambda text, changed: live.append((text, changed)),
    ).run("pipeline")
    assert report["steps"][-1]["status"] == "ok", report["steps"][-1]

    first = [line for line in lines if "опрос через" in line]
    assert len(first) == 1, lines
    assert first[0].endswith(
        "; такие конвейеры обычно идут 22 мин (медиана 3 последних успешных)"
    ), first
    in_place = [text for text, changed in live if not changed]
    assert len(in_place) >= 3, live
    assert all("running" in text and "опрос через" in text for text in in_place), live
    # Elapsed seconds advance in the in-place line, showing live progress rather than static
    # repeats.
    assert len({text for text in in_place}) == len(in_place), in_place
    assert live[-1] == (
        f"конвейер {PIPELINE_SUCCESS['id']} у головы {HEAD_SHA[:8]}: success, прошло 1 мин 15 с "
        "из 45 мин",
        True,
    )
    assert transport.made("GET", "source=merge_request_event")


def test_outside_a_terminal_the_typical_duration_is_not_asked(tmp_path):
    """Negative control: non-TTY output stays unchanged, and the baseline (five extra API calls) is
    not fetched.
    """
    transport = _with_recent_pipelines(_running_with_jobs(2))
    closing(tmp_path, gitlab_transport=transport, apply=True).run("pipeline")
    assert not transport.made("GET", "status=success")


def test_the_typical_duration_is_the_median_wall_time_of_the_recent_pipelines():
    cards = [
        {"created_at": "2026-09-25T10:00:00Z", "finished_at": "2026-09-25T10:20:00Z"},
        {"created_at": "2026-09-25T10:00:00Z", "duration": 600, "queued_duration": 60},
        {"created_at": "2026-09-25T10:00:00Z"},
    ]
    assert [gitlab.pipeline_seconds(card) for card in cards] == [1200.0, 660.0, None]
    assert taskclose.duration_words(1320) == "22 мин"
    assert taskclose.duration_words(125.4) == "2 мин 5 с"
    assert taskclose.duration_words(45) == "45 с"
    assert taskclose.duration_words(3900) == "1 ч 5 мин"


def test_stale_pipeline_is_waited_out_not_accepted(tmp_path):
    """The first response after push returns the PREVIOUS commit's pipeline; wait for the new one.
    """
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/pipelines?", 200, [])
        .add("GET", "/repository/branches", 200, branch_card(HEAD_SHA))
        .sequence(
            "GET",
            "/merge_requests/62",
            [(200, MR_STALE_PIPELINE), (200, MR_RUNNING_PIPELINE), (200, MR_OPEN)],
        )
        .add("GET", "/merge_requests?", 200, [MR_STALE_PIPELINE])
    )
    lines = []
    report = closing(
        tmp_path, gitlab_transport=transport, apply=True, log=lines.append,
    ).run("pipeline")
    step = report["steps"][-1]
    assert step["status"] == "ok"
    assert step["fresh"] is True
    assert step["pipeline"]["id"] == PIPELINE_SUCCESS["id"]
    # The poll line names the pipeline, status, and elapsed time so progress and target pipeline
    # are visible externally without extra API calls.
    waits = [line for line in lines if "опрос через" in line]
    assert waits, lines
    assert all("прошло" in line for line in waits)
    # The wait line includes the HEAD SHA so observers can tell whose pipeline is being watched.
    assert all(HEAD_SHA[:8] in line for line in waits)
    # The report confirms it waited for the NEW run rather than accepting the stale one.
    assert step["new-run"] is True
    assert "дождались за" in step["message"] and "это новый прогон" in step["message"]


def test_pipeline_that_never_becomes_fresh_is_a_timeout(tmp_path):
    """A pipeline belonging to another commit at HEAD is a timeout, not a hard failure.

    Previously reported as `blocked`, it shares the same recovery (waiting longer), so wait
    outcomes are unified under `timeout` and distinguished by message.
    """
    transport = gitlab_routes(MR_STALE_PIPELINE, pipelines=())
    report = closing(
        tmp_path, gitlab_transport=transport, apply=True, pipeline_timeout=0
    ).run("pipeline")
    step = report["steps"][-1]
    assert step["status"] == "timeout"
    assert "а не к голове ветки" in step["message"]
    assert "--from-step pipeline" in step["message"]
    # A zero timeout means no wait was attempted rather than "waited 0s", and the message must
    # reflect that.
    assert "--pipeline-timeout 0" in step["message"]
    assert report["ok"] is False and report["stopped-at"] == "pipeline"


def test_a_head_without_any_pipeline_is_a_timeout_too(tmp_path):
    """No pipeline on HEAD at all is also a timeout.

    It must be distinguished from a stale-commit pipeline in the message for clarity, but
    both share the same `timeout` status and resume path.
    """
    transport = gitlab_routes(
        {**MR_OPEN, "head_pipeline": None}, pipelines=(), commits=[]
    )
    report = closing(
        tmp_path, gitlab_transport=transport, apply=True, pipeline_timeout=0
    ).run("pipeline")
    step = report["steps"][-1]
    assert step["status"] == "timeout"
    assert "так и не появилось" in step["message"]
    assert "--from-step pipeline" in step["message"]
    assert report["ok"] is False and report["stopped-at"] == "pipeline"


def test_an_exhausted_wait_names_the_seconds_it_waited(tmp_path):
    """A nonzero timeout prints the actual duration so callers can decide whether to wait longer.

    Both clock and sleep are mocked; with a real clock, a no-op sleep spun thousands of
    ticks per second, giving 0.99s elapsed and flakily printing 0s.
    """
    clock = FakeClock()
    transport = gitlab_routes(MR_STALE_PIPELINE, pipelines=())
    step = closing(
        tmp_path, gitlab_transport=transport, apply=True, pipeline_timeout=1, poll=1,
        sleep=clock.sleep, clock=clock,
    ).run("pipeline")["steps"][-1]
    assert step["status"] == "timeout"
    assert "ждали 1 с" in step["message"]


def test_head_moved_during_the_wait_is_picked_up(tmp_path):
    """If a fix is pushed to the branch while waiting, evaluate the NEW HEAD.

    Previously HEAD was sampled once, causing the new commit's pipeline to be treated as
    stale data and errors to cite an obsolete commit.
    """
    moved_sha = "cd6385731111111111111111111111111111abcd"
    moved_pipeline = {**PIPELINE_SUCCESS, "id": 165999, "sha": moved_sha}
    # First poll sees the old HEAD with a running pipeline; next poll sees the new HEAD with a
    # green pipeline (previously rejected as a foreign commit).
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .sequence(
            "GET",
            "/repository/branches",
            [(200, branch_card(HEAD_SHA)), (200, branch_card(moved_sha))],
        )
        .sequence(
            "GET",
            "/merge_requests/62",
            [
                (200, MR_RUNNING_PIPELINE),
                (200, {**MR_OPEN, "sha": moved_sha, "head_pipeline": moved_pipeline}),
            ],
        )
        .add("GET", "/merge_requests?", 200, [MR_RUNNING_PIPELINE])
    )
    lines = []
    report = closing(
        tmp_path, gitlab_transport=transport, apply=True, log=lines.append,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "ok"
    assert step["expected-sha"] == moved_sha
    assert step["pipeline"]["id"] == moved_pipeline["id"]
    # A HEAD change is announced in progress output: silently switching targets is worse than
    # failing.
    assert any("голова ветки" in line and "сменилась" in line for line in lines)
    # The final HEAD is recorded in the report so the reader knows which commit was verified.
    assert step["head"]["moved"] == [f"{HEAD_SHA[:8]} -> {moved_sha[:8]}"]
    assert step["head"]["source"] == "ветка GitLab"


@pytest.mark.parametrize(("head_source", "origin"), [
    ("origin", "moving"),
    ("карточка MR", "unavailable"),
    ("карточка MR", "unchanged"),
    ("карточка MR", "foreign"),
])
def test_an_unavailable_branch_api_does_not_hide_a_push_during_the_wait(
    tmp_path, monkeypatch, head_source, origin
):
    old, new = HEAD_SHA, "cd6385731111111111111111111111111111abcd"
    remote_sha = old
    origin_project = "other" if origin == "foreign" else "site"
    monkeypatch.setattr(vcs, "remote_url", lambda _repo: f"git@git.example.com:group/{origin_project}.git")
    monkeypatch.setattr(vcs, "local_sha", lambda _repo, _ref: old)
    monkeypatch.setattr(vcs, "remote_sha", lambda _repo, _branch, _remote='origin': remote_sha)
    old_running = {**PIPELINE_RUNNING, "sha": old}
    old_green = {**PIPELINE_SUCCESS, "id": old_running["id"], "sha": old}
    new_green = {**PIPELINE_SUCCESS, "id": 165999, "sha": new}
    first = {
        **MR_OPEN, "sha": old, "head_pipeline": old_running,
        "web_url": "https://git.example.com/group/site/-/merge_requests/62",
    }
    stale = {**first, "head_pipeline": old_green}
    if head_source == "карточка MR":
        stale["sha"] = new
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/repository/branches", 404, {"message": "404 Branch Not Found"})
        .add("GET", "/merge_requests?", 200, [first])
        .sequence("GET", "/merge_requests/62", [(200, first), (200, stale)])
        .sequence("GET", "/pipelines?", [(200, []), (200, [new_green])])
    )

    def push_during_wait(_):
        nonlocal remote_sha
        remote_sha = {"moving": new, "unavailable": "", "foreign": OLD_SHA}.get(origin, old)

    lines = []
    step = closing(
        tmp_path, gitlab_transport=transport, apply=True, project="group/site",
        sleep=push_during_wait, log=lines.append,
    ).run("pipeline")["steps"][-1]

    assert step.get("expected-sha") == new, step
    assert step["status"] == "ok", step
    assert step["head"]["source"] == head_source
    assert step["pipeline"]["id"] == new_green["id"]
    assert step["head"]["moved"] == [f"{old[:8]} -> {new[:8]}"]
    assert any("сменилась" in line for line in lines)


def test_a_temporarily_missing_mr_does_not_revive_its_old_pipeline(tmp_path):
    old, new = HEAD_SHA, "cd6385731111111111111111111111111111abcd"
    running = {**MR_OPEN, "sha": old, "head_pipeline": {**PIPELINE_RUNNING, "sha": old}}
    green = {**running, "head_pipeline": {**PIPELINE_SUCCESS, "sha": old}}
    new_pipeline = {**PIPELINE_SUCCESS, "id": 165999, "sha": new}
    missing = (404, {"message": "404 Branch Not Found"})
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .sequence("GET", "/repository/branches", [(200, branch_card(new)), missing])
        .sequence("GET", "/merge_requests?", [(200, [running]), (200, []), (200, [green])])
        .sequence("GET", "/merge_requests/62", [(200, running), (200, green)])
        .sequence("GET", "/pipelines?", [(200, []), (200, []), (200, [new_pipeline])])
    )
    step = closing(tmp_path, gitlab_transport=transport, apply=True).run("pipeline")["steps"][-1]

    assert step.get("expected-sha") == new, step
    assert step["status"] == "ok", step
    assert step["pipeline"]["id"] == new_pipeline["id"]
    assert step["head"]["moved"] == []


def test_the_mr_pipeline_is_waited_for_even_with_no_wait_target(tmp_path):
    """`--no-wait-target` skips waiting ONLY for the target branch pipeline.

    When a single flag controlled both, full runs with it stopped at the `pipeline` step
    with "джобы ещё идут" - the very wait that step exists to perform.
    """
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/repository/branches", 200, branch_card(HEAD_SHA))
        .sequence("GET", "/merge_requests/62", [(200, MR_RUNNING_PIPELINE), (200, MR_OPEN)])
        .add("GET", "/merge_requests?", 200, [MR_RUNNING_PIPELINE])
    )
    report = closing(
        tmp_path, gitlab_transport=transport, apply=True, wait_target=False,
    ).run("pipeline")

    assert report["steps"][-1]["status"] == "ok"


def test_deadline_with_a_running_pipeline_is_a_timeout_not_a_failure(tmp_path):
    """Exhausting the wait timeout is not a job failure: the pipeline is still running and can be
    resumed with the same step, whereas `failed` sent callers to inspect non-existent logs.
    """
    transport = gitlab_routes(MR_RUNNING_PIPELINE, jobs=(JOB_RUNNING,))
    report = closing(
        tmp_path, gitlab_transport=transport, apply=True, pipeline_timeout=0
    ).run("pipeline")
    step = report["steps"][-1]
    assert step["status"] == "timeout"
    assert "предел ожидания" in step["message"]
    assert "--from-step pipeline" in step["message"]
    # The run stops: merging does not proceed while a pipeline is still running.
    assert report["ok"] is False and report["stopped-at"] == "pipeline"


# -- pipeline wait survives transient polling network errors --------------------
#
# `mr-create --step pipeline --apply` polls GitLab every `--poll` seconds; a single failed
# request ("urlopen error [Errno 11001] getaddrinfo failed") used to fail the run (`ok: false`)
# even when the pipeline succeeded a minute later.


def test_one_network_blip_during_the_wait_does_not_fail_the_step(tmp_path):
    """Error then green pipeline: a single failed poll is skipped rather than failing the wait."""
    routes = FlakyRoute(
        [(200, MR_RUNNING_PIPELINE), (200, MR_OPEN)], breaks={2: network_blip(2)}
    )
    transport = flaky_pipeline_routes(routes)
    lines = []
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, log=lines.append,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert step["poll-failures"] == {"total": 1, "max-consecutive": 1}
    assert any("сбой опроса" in line for line in lines)


def test_consecutive_network_failures_past_the_limit_fail_the_step(tmp_path):
    """N consecutive failures (default 3) fail the step; the report records the count and last
    error.
    """
    routes = FlakyRoute(
        [(200, MR_RUNNING_PIPELINE)],
        breaks={call: network_blip(call) for call in range(2, 10)},
    )
    transport = flaky_pipeline_routes(routes)
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True,
    ).run("pipeline")

    step = report["steps"][-1]
    # Exhaustion reports `timeout`: recovery matches a running pipeline (wait longer with
    # `--from-step pipeline`), keeping wait outcomes consistent.
    assert step["status"] == "timeout", step
    assert step["poll-failures"] == {"total": 3, "max-consecutive": 3}
    assert "getaddrinfo" in step["message"]
    assert "сбоев опроса подряд: 3" in step["message"]
    assert "--from-step pipeline" in step["message"]
    assert report["ok"] is False and report["stopped-at"] == "pipeline"


def test_pipeline_step_says_jobs_unread_not_zero_when_the_jobs_read_answers_5xx(tmp_path):
    """The pipeline is visible and keeps running until the deadline, ending in a normal timeout
    rather than retry exhaustion. The final jobs request returns 503, so the report must not
    claim the pipeline has no jobs - jobs simply could not be read.
    """
    running = {**MR_OPEN, "head_pipeline": {**PIPELINE_RUNNING, "sha": HEAD_SHA}}
    transport = (
        RouteTransport()
        .add("GET", "/repository/branches", 200, branch_card(HEAD_SHA))
        .add("GET", "/merge_requests?", 200, [running])
        .add("GET", "/merge_requests/62", 200, running)
        .add("GET", "/jobs", 503, {"message": "503 Service Unavailable"})
    )
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, pipeline_timeout=1,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "timeout", step
    assert "джобы не прочитаны" in step["message"]
    assert "нет джоб" not in step["message"]


def test_pipeline_step_says_jobs_unread_not_zero_when_the_jobs_read_is_a_network_blip(tmp_path):
    """Same scenario as above, except `pipeline_jobs_listing` raises `TransportError` instead of
    returning an error status; this must also be caught so the step does not crash with an
    unhandled exception and lose the collected report.
    """
    running = {**MR_OPEN, "head_pipeline": {**PIPELINE_RUNNING, "sha": HEAD_SHA}}
    transport = (
        RouteTransport()
        .add("GET", "/repository/branches", 200, branch_card(HEAD_SHA))
        .add("GET", "/merge_requests?", 200, [running])
        .add("GET", "/merge_requests/62", 200, running)
    )
    # Jobs are read twice: in the progress line (best-effort, failure is swallowed) and at the
    # end for the report. Both reads fail.
    transport.routes.append(
        ["GET", "/jobs", FlakyRoute([(200, [])], breaks={1: network_blip(1), 2: network_blip(2)})]
    )
    lines = []
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, pipeline_timeout=1,
        log=lines.append,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "timeout", step
    assert step["jobs-error"] == "джобы не прочитаны"
    assert step["pipeline"]["id"] == PIPELINE_RUNNING["id"]
    assert "poll-failures" not in step, "чтение джоб - не такт ожидания, счёт сбоев его не видит"
    assert "--from-step pipeline" in step["message"]
    # A progress line whose informational jobs read failed is still printed without job details
    # instead of being dropped.
    assert [line for line in lines if "опрос через" in line and "(джоб" not in line], lines


def test_pipeline_wait_survives_alternating_5xx_and_network_ticks_then_a_network_jobs_read(tmp_path):
    """The first MR read succeeds; subsequent pipeline poll ticks alternate between 5xx and a
    network failure on the MR card so 5xx resets the consecutive network failure counter
    (N4), letting the deadline expire normally. Both the final report jobs read and the
    preceding progress-line jobs read also fail with the same network error on a different
    route.
    """
    running = {**MR_OPEN, "head_pipeline": {**PIPELINE_RUNNING, "sha": HEAD_SHA}}
    transport = (
        RouteTransport()
        .add("GET", "/repository/branches", 200, branch_card(HEAD_SHA))
        .add("GET", "/merge_requests?", 200, [running])
    )
    transport.routes.append(["GET", "/merge_requests/62", FlakyRoute(
        [(200, running), (503, {"message": "503"})],
        breaks={3: network_blip(3), 5: network_blip(5)},
    )])
    transport.routes.append(
        ["GET", "/jobs", FlakyRoute([(200, [])], breaks={1: network_blip(1), 2: network_blip(2)})]
    )
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, pipeline_timeout=1,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "timeout", step
    assert step["jobs-error"] == "джобы не прочитаны"
    assert step["poll-failures"]["max-consecutive"] < 3, step["poll-failures"]
    assert "--from-step pipeline" in step["message"]


def test_a_lower_limit_can_be_asked_for(tmp_path):
    """The limit is configurable via the CLI flag (--poll-failures) and the poll_failures parameter
    here.
    """
    routes = FlakyRoute(
        [(200, MR_RUNNING_PIPELINE)],
        breaks={call: network_blip(call) for call in range(2, 10)},
    )
    transport = flaky_pipeline_routes(routes)
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, poll_failures=1,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "timeout", step
    assert step["poll-failures"] == {"total": 1, "max-consecutive": 1}


def test_alternating_network_failures_do_not_accumulate(tmp_path):
    """Alternating failure and success does not accumulate: each successful tick resets the
    consecutive failure counter.
    """
    routes = FlakyRoute(
        [
            (200, MR_RUNNING_PIPELINE),
            (200, MR_RUNNING_PIPELINE),
            (200, MR_RUNNING_PIPELINE),
            (200, MR_OPEN),
        ],
        breaks={2: network_blip(2), 4: network_blip(4), 6: network_blip(6)},
    )
    transport = flaky_pipeline_routes(routes)
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    # Three failures total, never consecutive, so the consecutive limit (3) is never reached.
    assert step["poll-failures"] == {"total": 3, "max-consecutive": 1}


def test_a_server_error_between_network_blips_resets_the_consecutive_streak(tmp_path):
    """A server response (even 5xx) proves the network works and resets the consecutive network
    failure counter just like a success, so two failures, a 5xx, and two more failures must
    not add up to four in a row and exhaust the default limit of 3.
    """
    green = {**MR_OPEN, "head_pipeline": {**PIPELINE_SUCCESS, "sha": HEAD_SHA}}
    routes = FlakyRoute(
        [(200, MR_RUNNING_PIPELINE), (502, {"message": "502 Bad Gateway"}), (200, green)],
        breaks={2: network_blip(2), 3: network_blip(3), 5: network_blip(5), 6: network_blip(6)},
    )
    transport = flaky_pipeline_routes(routes)
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert step["poll-failures"] == {"total": 4, "max-consecutive": 2, "server-errors": 1}


def test_a_persistent_http_401_refuses_the_wait_at_once(tmp_path):
    """Help and README state that HTTP 401/403/404 fails immediately instead of waiting for poll
    ticks: load_mr uses strict=True during polling, so an access error stops the loop on the
    first tick it occurs.
    """
    revoked = Revoked(flaky_pipeline_routes(FlakyRoute([(200, MR_RUNNING_PIPELINE)])), status=401)

    def sleep(_seconds):
        revoked.revoked = True
        time.sleep(0.01)

    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(revoked), apply=True, sleep=sleep,
        pipeline_timeout=1,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "failed", step
    assert "GitLab не принял токен" in step["message"] and "401" in step["message"]
    assert "poll-failures" not in step, "401 – не временный сбой, счёт устойчивости его не видит"
    assert revoked.count > 0, "опрос действительно дошёл до сервера хотя бы раз"
    assert revoked.count == 1, "второго такта после отказа быть не должно – цикл остановился сразу"


def test_a_persistent_http_403_refuses_the_wait_at_once_too(tmp_path):
    """HTTP 403 is an access failure just like 401 (valid token, insufficient permissions) and
    receives the same treatment: fail immediately instead of waiting until
    --pipeline-timeout.
    """
    revoked = Revoked(flaky_pipeline_routes(FlakyRoute([(200, MR_RUNNING_PIPELINE)])), status=403)

    def sleep(_seconds):
        revoked.revoked = True
        time.sleep(0.01)

    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(revoked), apply=True, sleep=sleep,
        pipeline_timeout=1,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "failed", step
    assert "403" in step["message"]
    assert "poll-failures" not in step


def test_a_404_on_the_mr_list_refuses_at_once_the_project_is_not_visible(tmp_path):
    """Realistic 404: the branch MR listing endpoint itself returns 404 on the very first read
    before any MR card lookup (a deleted MR simply disappears from the listing with 200 [],
    see negative control below). A 404 on the listing means the project itself is not
    visible to the token.
    """
    transport = RouteTransport().add(
        "GET", "/merge_requests?", 404, {"message": "404 Project Not Found"}
    )
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, pipeline_timeout=5,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "failed", step
    assert "404" in step["message"]
    assert "poll-failures" not in step
    assert not transport.made("GET", "/repository/branches"), "до состояния ветки дело не дошло"


def test_a_deleted_mr_is_an_empty_list_not_a_refusal(tmp_path):
    """Negative control: a deleted MR does not return 404 anywhere - the listing simply omits it
    with 200 []. Even under strict reading, this still means "MR not found - run step mr
    first" rather than an error.
    """
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True, pipeline_timeout=5,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    assert "MR не найден" in step["message"]


def test_a_persistent_5xx_during_the_wait_does_not_exhaust_the_network_limit(tmp_path):
    """5xx is a transient server fault, not an access or network failure; counting it toward
    --poll-failures would abort polling in ~45 seconds by default while a GitLab restart
    takes minutes of 502/503. 5xx ticks are tracked in a separate server-errors counter and
    do not count toward consecutive network failures, so polling survives any number of them
    until --pipeline-timeout.
    """
    unstable = Revoked(flaky_pipeline_routes(FlakyRoute([(200, MR_RUNNING_PIPELINE)])), status=503)

    def sleep(_seconds):
        unstable.revoked = True
        time.sleep(0.01)

    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(unstable), apply=True, sleep=sleep,
        poll=1, pipeline_timeout=4,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "timeout", step
    # Outcome is expired --pipeline-timeout (expired), not network limit exhaustion (exhausted,
    # message "сбоев опроса подряд"): 503 does not abort polling early, and the first successful
    # tick's running pipeline state remains the last known state while 503 persists.
    assert "предел ожидания" in step["message"] and "исчерпан" in step["message"]
    assert "сбоев опроса подряд" not in step["message"]
    assert step["poll-failures"]["total"] == 0, "503 – не сетевой сбой, счёт сетевых сбоев нулевой"
    # Many more ticks than --poll-failures ran without being stopped by it.
    assert step["poll-failures"]["server-errors"] > taskclose.DEFAULT_POLL_FAILURES


def test_a_non_transport_error_is_not_retried_and_fails_at_once(tmp_path):
    """Error classification separates network failures from everything else: only TransportError
    (the same class httpjson.Transport uses for proxy hints) skips a tick. Any other error
    (e.g. a config error) fails immediately; this test guards the except TransportError
    boundary itself, not a realistic server error.
    """
    routes = FlakyRoute(
        [(200, MR_RUNNING_PIPELINE)],
        breaks={2: ConfigError("не тот класс исключения – сетевым сбоем не считается")},
    )
    transport = flaky_pipeline_routes(routes)
    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(transport), apply=True,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "failed", step
    assert "не тот класс исключения" in step["message"]
    assert "poll-failures" not in step


def test_a_real_outage_during_the_wait_keeps_the_report_instead_of_crashing(tmp_path):
    """Whole-host outage (Outage breaks every route): after exhausting poll failures, the step
    skips fetching jobs (which would fail the same way) and preserves the partial report
    instead of losing it to an uncaught exception (a bare {"status": "failed", ...} without
    poll-failures or a hint would be worse).
    """
    outage = Outage(flaky_pipeline_routes(FlakyRoute([(200, MR_RUNNING_PIPELINE)])))

    def sleep(_seconds):
        outage.down = True

    report = closing(
        tmp_path, gitlab_client=flaky_gitlab_api(outage), apply=True, sleep=sleep,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "timeout", step
    assert step["poll-failures"]["total"] >= taskclose.DEFAULT_POLL_FAILURES
    assert "сбоев опроса подряд" in step["message"]
    assert "--from-step pipeline" in step["message"]
    assert step["jobs"] == {}, "джобы не читались – сеть лежит, второй провал не нужен"
    assert report["ok"] is False and report["stopped-at"] == "pipeline"


def test_the_help_names_the_real_waiting_limit():
    """Help text must match the actual 45-minute default timeout: users decide whether to
    background a run based on this number, so stale help silently misleads.
    """
    minutes = taskclose.DEFAULT_PIPELINE_TIMEOUT // 60
    assert f"{minutes} минут" in commands.TASK_CLOSE_HELP


def test_task_close_answers_timeout_through_its_own_entry_point(tmp_path):
    """Verify the same verdict on the task-close path ("task-close --step pipeline"), not only on
    the runner class. Both close() and mr_create() build the same run, and this check locks
    that in.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    report = taskclose.close(
        "WEB-33",
        profile=CONTOUR,
        branch=BRANCH,
        repo=str(tmp_path),
        project="4242",
        apply=True,
        step="pipeline",
        pipeline_timeout=0,
        gitlab_client=gitlab_api(gitlab_routes(MR_RUNNING_PIPELINE, jobs=(JOB_RUNNING,))),
        jira_client=jira_api(jira_routes(ISSUE_TODO)),
        sleep=lambda seconds: None,
    )
    step = report["steps"][-1]
    assert step["step"] == "pipeline" and step["status"] == "timeout"
    assert "предел ожидания" in step["message"]


def test_mr_create_answers_timeout_on_a_live_pipeline_too(tmp_path):
    """A branch without a Jira issue analyzes the live pipeline identically: both commands share
    the same run.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(tmp_path),
        project="4242",
        title="Доки: архитектура очереди",
        apply=True,
        step="pipeline",
        pipeline_timeout=0,
        gitlab_client=gitlab_api(gitlab_routes(MR_RUNNING_PIPELINE, jobs=(JOB_RUNNING,))),
        sleep=lambda seconds: None,
    )
    step = report["steps"][-1]
    assert step["step"] == "pipeline" and step["status"] == "timeout"
    assert report["ok"] is False and report["stopped-at"] == "pipeline"


def test_a_running_job_is_a_timeout_even_when_the_pipeline_says_success(tmp_path):
    """A pipeline marked green while a job is still running is still in progress, not a failure.
    Previously this fell into failed with no failure log to inspect because no job actually
    failed.
    """
    transport = gitlab_routes(MR_OPEN, jobs=(JOB_RUNNING,))
    report = closing(tmp_path, gitlab_transport=transport, apply=True).run("pipeline")
    step = report["steps"][-1]
    assert step["status"] == "timeout"
    assert "джобы ещё идут" in step["message"]
    # The timeout did not expire: polling ended on the pipeline's status, and the message must
    # report that accurately.
    assert "предел ожидания" not in step["message"]


def test_failed_job_is_named_in_the_step_message(tmp_path):
    """Pipeline status is green while a job failed - trust the jobs."""
    transport = gitlab_routes(MR_OPEN, jobs=(JOB_FAILED,))
    report = closing(tmp_path, gitlab_transport=transport, apply=True).run("pipeline")
    step = report["steps"][-1]
    assert step["status"] == "failed"
    assert "code-lint" in step["message"]
    assert "runner_system_failure" in step["message"]


def test_failed_job_comes_with_the_tail_of_its_log(tmp_path):
    """To show why a job failed without manual /pipelines/<id>/jobs and /jobs/<id>/trace lookups,
    the step names the failed job and includes its ANSI-stripped log tail in both the report
    and progress output.
    """
    lines = []
    transport = gitlab_routes(MR_OPEN, jobs=(JOB_FAILED,))
    report = closing(
        tmp_path, gitlab_transport=transport, apply=True, log=lines.append
    ).run("pipeline")
    step = report["steps"][-1]
    assert step["status"] == "failed"
    failed = step["failed-jobs"]
    assert failed[0]["name"] == "code-lint" and failed[0]["id"] == JOB_FAILED["id"]
    assert failed[0]["log-tail"][-1] == "ERROR: Job failed: exit code 1"
    assert all("\x1b" not in line for line in failed[0]["log-tail"])
    assert any(f"/jobs/{JOB_FAILED['id']}/trace" in call["url"] for call in transport.calls)
    assert "failed-jobs" in step["message"]
    assert any("ERROR: Job failed" in line for line in lines)
    assert any("code-lint" in line for line in lines)


def test_the_log_tail_is_limited_and_can_be_switched_off(tmp_path):
    transport = gitlab_routes(MR_OPEN, jobs=(JOB_FAILED,))
    step = closing(
        tmp_path, gitlab_transport=transport, apply=True, log_lines=2
    ).run("pipeline")["steps"][-1]
    assert len(step["failed-jobs"][0]["log-tail"]) == 2
    quiet = gitlab_routes(MR_OPEN, jobs=(JOB_FAILED,))
    step = closing(
        tmp_path, gitlab_transport=quiet, apply=True, log_lines=0
    ).run("pipeline")["steps"][-1]
    assert step["failed-jobs"][0]["name"] == "code-lint"
    assert "log-tail" not in step["failed-jobs"][0]
    assert not quiet.made("GET", "/trace")


def test_a_dry_run_shows_the_failed_jobs_too(tmp_path):
    """A dry run still reads jobs, so the failed job log is visible there as well."""
    transport = gitlab_routes(MR_OPEN, jobs=(JOB_FAILED,))
    step = closing(tmp_path, gitlab_transport=transport).run("pipeline")["steps"][-1]
    assert step["failed-jobs"][0]["name"] == "code-lint"
    assert step["failed-jobs"][0]["log-tail"]


def test_an_unreadable_log_does_not_change_the_verdict(tmp_path):
    """The log is diagnostic only, not a check: a trace fetch failure stays as a note on the job.
    """
    transport = gitlab_routes(
        MR_OPEN, jobs=(JOB_FAILED,), trace={"message": "403 Forbidden"}, trace_status=403
    )
    step = closing(tmp_path, gitlab_transport=transport, apply=True).run("pipeline")["steps"][-1]
    assert step["status"] == "failed"
    assert step["failed-jobs"][0]["log-error"].startswith("лог не прочитан")
    assert "code-lint" in step["message"]


def test_a_green_pipeline_has_no_failed_jobs_section(tmp_path):
    step = closing(tmp_path, gitlab_transport=gitlab_routes(MR_OPEN), apply=True).run(
        "pipeline"
    )["steps"][-1]
    assert step["status"] == "ok" and "failed-jobs" not in step


def test_the_pipeline_of_the_previous_head_is_not_taken_for_the_new_one(tmp_path):
    """Immediately after pushing a commit, the MR card lags behind (both sha and head_pipeline
    still point to the previous commit), which previously caused the old green pipeline to
    be attributed to the new head. The head SHA is fetched from the branch, so a run for an
    older commit is not treated as current.
    """
    transport = gitlab_routes(MR_STALE_HEAD, head=HEAD_SHA, pipelines=())
    step = closing(tmp_path, gitlab_transport=transport).run("pipeline")["steps"][-1]

    assert step["expected-sha"] == HEAD_SHA
    assert step["head"]["source"] == "ветка GitLab"
    assert step["fresh"] is False
    assert step["status"] == "planned"
    assert step["pipeline"]["id"] == PIPELINE_STALE["id"]
    assert OLD_SHA[:8] in step["message"] and HEAD_SHA[:8] in step["message"]
    # Negative control: the run is not reported as green for this head.
    assert "зелёный у головы" not in step["message"]


def test_the_pipeline_of_the_new_head_is_found_by_the_commit(tmp_path):
    """When the MR card lags behind but a pipeline for the new head already exists (found via
    ?sha=...), it is evaluated and the report states the source and that the pipeline
    completed before the step rather than waiting on stale card state.
    """
    transport = gitlab_routes(MR_STALE_HEAD, head=HEAD_SHA, pipelines=(PIPELINE_SUCCESS,))
    step = closing(
        tmp_path, gitlab_transport=transport, apply=True
    ).run("pipeline")["steps"][-1]

    assert step["status"] == "ok"
    assert step["pipeline"]["id"] == PIPELINE_SUCCESS["id"]
    assert step["pipeline-found-by"] == "поиск по коммиту"
    assert step["new-run"] is False
    assert "прогон был готов до начала шага" in step["message"]
    assert HEAD_SHA[:8] in step["message"]


def test_the_head_falls_back_to_git_when_the_branch_is_gone(tmp_path, work):
    """When the branch has already been deleted from GitLab upon merge, git provides the head SHA,
    and the report honestly states the local source rather than presenting a guess as a
    server response.
    """
    sha = pushed_branch(work)
    step = taskclose.Closing(
        "WEB-33", BRANCH, profile=CONTOUR, repo=str(work),
        gitlab_client=gitlab_api(gitlab_routes(MR_OPEN, head=None)),
        jira_client=jira_api(jira_routes()),
    )
    step.load_branch_state()
    assert step._branch_head(MR_OPEN) == (sha, "локальный git")

    # With neither a remote branch nor a local repo branch, only the MR card remains, and the
    # report reflects that.
    foreign = closing(tmp_path, gitlab_transport=gitlab_routes(MR_STALE_HEAD, head=None))
    assert foreign._branch_head(MR_STALE_HEAD) == (OLD_SHA, "карточка MR")


def test_a_green_pipeline_names_the_head_it_belongs_to(tmp_path):
    """A pipeline ID cannot be verified without its commit SHA: the message includes both."""
    step = closing(
        tmp_path, gitlab_transport=gitlab_routes(MR_OPEN), apply=True
    ).run("pipeline")["steps"][-1]

    assert step["status"] == "ok"
    assert str(PIPELINE_SUCCESS["id"]) in step["message"]
    assert HEAD_SHA[:8] in step["message"]
    assert step["head"]["moved"] == []


# -- run progress report --------------------------------------------------------


class Killed(BaseException):
    """taskkill /F mid-run terminates the process immediately with no further lines printed (unlike
    KeyboardInterrupt/signals, which the runner catches to emit a resume report; elemctl
    self-update --stop-holders uses taskkill /F). Everything known about the run comes from
    what was already flushed to the report file and progress lines.
    """


def test_an_interrupted_run_leaves_in_the_file_what_it_already_did(tmp_path, monkeypatch):
    """Previously the report was written only at the end, so a killed mr-create left nothing behind
    (not even the created MR ID). Now the file is rewritten after each step with completed
    steps, the active step name, and an incomplete marker.
    """
    target = tmp_path / "report.json"

    def interrupted():
        raise Killed

    run = closing(
        tmp_path, gitlab_transport=gitlab_routes(MR_OPEN), report_path=str(target)
    )
    monkeypatch.setattr(run, "step_pipeline", interrupted)
    with pytest.raises(Killed):
        run.run()

    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["complete"] is False
    assert saved["running-step"] == "pipeline"
    assert [step["step"] for step in saved["steps"]] == ["issue", "mr"]
    # Most importantly, the key fact readers open the file for: the MR ID.
    assert saved["steps"][-1]["merge-request"]["iid"] == 62
    assert saved["started"] and saved["updated"]


def test_the_file_keeps_up_with_the_wait_for_a_pipeline(tmp_path):
    """Runs are most often killed while waiting on a pipeline, so the file must show what it was
    waiting for and until what deadline.
    """
    target = tmp_path / "report.json"

    def stop_on_sleep(seconds):
        raise Killed

    run = closing(
        tmp_path,
        gitlab_transport=gitlab_routes(MR_RUNNING_PIPELINE, jobs=(JOB_RUNNING,)),
        apply=True,
        report_path=str(target),
        sleep=stop_on_sleep,
    )
    with pytest.raises(Killed):
        run.run("pipeline")

    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["running-step"] == "pipeline"
    assert saved["complete"] is False
    assert saved["updated"] >= saved["started"]
    # The file captures what was being waited on in progress-line terms: a killed run leaves
    # "конвейер N running" and the job, not just a bare step name.
    assert saved["waiting"] == (
        f"конвейер {PIPELINE_RUNNING['id']} у головы {HEAD_SHA[:8]}: running (джоба code-lint), "
        "прошло 0 с из 45 мин"
    )


def test_a_finished_run_marks_the_file_complete(tmp_path):
    """Negative control: a completed run differs from an interrupted one."""
    target = tmp_path / "report.json"
    report = closing(tmp_path, report_path=str(target)).run()

    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["complete"] is True and saved["running-step"] is None
    assert "waiting" not in saved, "законченный прогон ничего не ждёт"
    assert saved["next"] == report["next"]
    assert saved["report-file"] == str(target.resolve())


def test_a_run_without_a_report_file_writes_nothing(tmp_path):
    """The report file is written only when requested; no stray files are left behind."""
    closing(tmp_path).run()
    assert list(tmp_path.glob("*.json")) == []


# -- progress: single narrative, not two ----------------------------------------


def test_progress_marks_the_steps_and_does_not_retell_the_summary(tmp_path):
    """Without --quiet, users previously saw two narratives per run: verbose summary lines on
    stderr from the handler and a compact summary on stdout from the CLI. Now there is one
    narrative: a short per-step progress marker during the run and the summary at the end.
    """
    lines = []
    report = closing(tmp_path, log=lines.append).run()

    marks = [line for line in lines if line.startswith("шаг ")]
    assert marks[0] == "шаг issue: ok"
    assert marks[1].startswith("шаг mr: done – MR !62 https://")
    assert ", голова " in marks[1]
    assert marks[2:] == [
        "шаг pipeline: done",
        "шаг merge: done",
        "шаг jira: skip",
    ]
    # No progress line repeats the full step message.
    messages = {step["message"] for step in report["steps"] if step.get("message")}
    assert not [line for line in lines if line in messages]


def test_the_machine_summary_stays_in_the_report(tmp_path):
    """Negative control: the duplicate lines left stderr, not the report. Skills parse the summary
    field, so removing it would lose data.
    """
    report = closing(tmp_path).run()
    assert report["summary"][0].startswith("issue: ok – ")
    assert len(report["summary"]) == len(report["steps"])


# -- head marked [skip ci] ------------------------------------------------------


def test_a_skip_ci_head_over_code_is_named_and_treated(tmp_path):
    """An empty (skipped) pipeline on a [skip ci] HEAD commit is not a CI failure.

    Previously, this returned the same generic skipped-pipeline error as a real failure
    without a hint. Because the commit still holds untested code, the step still stops, but
    reports the HEAD commit and remediation.
    """
    transport = gitlab_routes(MR_SKIPPED, commits=COMMITS_SKIP_CI_HEAD)
    report = closing(tmp_path, gitlab_transport=transport, apply=True).run("pipeline")
    step = report["steps"][-1]

    # Dedicated status: neither failed (nothing failed) nor timeout (nothing to wait for).
    assert step["status"] == "skip-ci"
    assert "конвейера не будет" in step["message"] or "другого не будет" in step["message"]
    assert "[skip ci]" in step["message"]
    assert "Хэндофф" in step["message"]
    assert "--from-step merge" in step["message"]
    assert step["skip-ci"]["marked"] == 1 and step["skip-ci"]["total"] == 2
    assert step["skip-ci"]["all-marked"] is False
    # Non-passing status: the workflow stops and does not merge.
    assert report["ok"] is False and report["stopped-at"] == "pipeline"


def test_a_skip_ci_head_names_the_last_green_run_of_the_branch(tmp_path):
    """The tagged commit has code and an earlier pipeline run, which is included in the report.

    This pipeline informs the decision to merge as-is without looking it up manually in
    GitLab.
    """
    # PIPELINE_STALE - green run of the commit beneath the tagged one (sha = OLD_SHA).
    transport = gitlab_routes(
        MR_SKIPPED, commits=COMMITS_SKIP_CI_HEAD, pipelines=(PIPELINE_STALE,)
    )
    step = closing(
        tmp_path, gitlab_transport=transport, apply=True
    ).run("pipeline")["steps"][-1]

    assert step["status"] == "skip-ci"
    assert step["last-green"]["green"] is True
    assert step["last-green"]["pipeline"]["id"] == PIPELINE_STALE["id"]
    assert step["last-green"]["commit"]["id"] == OLD_SHA
    assert str(PIPELINE_STALE["id"]) in step["message"]
    assert "Тёмная схема" in step["message"]


def test_a_skip_ci_head_says_so_when_the_code_below_was_never_green(tmp_path):
    """Negative control: explicitly reports when no green pipeline exists.

    Silence would look like a pass; a missing run on a code commit argues against merging
    as-is and must be stated explicitly.
    """
    transport = gitlab_routes(MR_SKIPPED, commits=COMMITS_SKIP_CI_HEAD, pipelines=())
    step = closing(
        tmp_path, gitlab_transport=transport, apply=True
    ).run("pipeline")["steps"][-1]

    assert step["status"] == "skip-ci"
    assert step["last-green"]["green"] is False
    assert step["last-green"]["pipeline"] is None
    assert "конвейера нет вовсе" in step["message"]


def test_an_mr_of_only_skip_ci_commits_is_ready_as_it_is(tmp_path):
    """Handoffs, skills, docs: nothing to test, so skipped means ready."""
    transport = gitlab_routes(MR_SKIPPED, commits=COMMITS_ALL_SKIP_CI)
    report = closing(tmp_path, gitlab_transport=transport, apply=True).run("pipeline")
    step = report["steps"][-1]

    assert report["ok"] is True
    assert step["status"] == "ok"
    assert "проверять нечего" in step["message"]
    assert step["skip-ci"]["all-marked"] is True


def test_a_skipped_pipeline_without_the_mark_is_still_a_failure(tmp_path):
    """Negative control: a skipped pipeline without [skip ci] on HEAD still fails.

    Workflow rules can also produce an empty pipeline, so treating it as [skip ci] without
    the commit tag would mask real failures.
    """
    plain = [{"id": HEAD_SHA, "title": "Тёмная схема: цвет бейджа", "message": "Тёмная схема"}]
    transport = gitlab_routes(MR_SKIPPED, jobs=(), commits=plain)
    step = closing(
        tmp_path, gitlab_transport=transport, apply=True, pipeline_timeout=0
    ).run("pipeline")["steps"][-1]

    assert step["status"] == "failed"
    assert "skipped" in step["message"]
    assert "skip-ci" not in step


def test_a_skip_ci_head_without_a_pipeline_does_not_burn_the_wait(tmp_path):
    """No pipeline at all: no need to wait 15 minutes for one that will never start.

    GitLab skips creating a pipeline for a tagged HEAD, so the tag is checked before waiting
    and the step responds immediately.
    """
    lines = []
    transport = gitlab_routes(
        {**MR_OPEN, "head_pipeline": None}, pipelines=(), commits=COMMITS_SKIP_CI_HEAD
    )
    step = closing(
        tmp_path, gitlab_transport=transport, apply=True, log=lines.append
    ).run("pipeline")["steps"][-1]

    assert step["status"] == "skip-ci"
    assert "конвейера не будет" in step["message"]
    assert "[skip ci]" in step["message"]
    # Zero wait iterations: no polling line was printed.
    assert not [line for line in lines if "опрос через" in line]


def test_pipeline_step_without_mr_is_blocked(tmp_path):
    empty = RouteTransport().add("GET", "/merge_requests?", 200, [])
    report = closing(tmp_path, gitlab_transport=empty).run("pipeline")
    assert report["steps"][-1]["status"] == "blocked"


def test_pipeline_step_notices_an_unpushed_local_commit(work):
    """Resuming with --step pipeline after fixing a red CI run.

    If the new fix commit stays local, GitLab still sees the old pushed HEAD pipeline. A
    mismatch between local and pushed HEAD stops the step with a hint rather than checking
    the wrong pipeline; pushing stays in the mr step while pipeline is read-only.
    """
    git(work, "checkout", "-qb", BRANCH)
    (work / "починка.txt").write_text("зелёный CI\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "починка CI")
    git(work, "push", "-q", "-u", "origin", BRANCH)
    (work / "ещё.txt").write_text("второй заход\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "вторая починка")  # stayed local

    step = taskclose.Closing(
        "WEB-33", BRANCH, profile=CONTOUR, repo=str(work),
        gitlab_client=gitlab_api(gitlab_routes(MR_OPEN)),
        jira_client=jira_api(jira_routes()),
        apply=True,
    ).step_pipeline()

    assert step["status"] == "blocked"
    assert "--step mr" in step["message"] and "не ту версию" in step["message"]
    # Both HEADs are in the report so the reader can see what diverged.
    assert step["branch"]["pushed"] is False


def test_pushed_branch_passes_the_local_check(work, tmp_path):
    """Comparison controls: an already-pushed branch or an unrelated directory does not count as
    divergence.
    """
    git(work, "checkout", "-qb", BRANCH)
    (work / "новое.txt").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    git(work, "push", "-q", "-u", "origin", BRANCH)

    pushed = taskclose.Closing(
        "WEB-33", BRANCH, profile=CONTOUR, repo=str(work),
        gitlab_client=gitlab_api(gitlab_routes(MR_OPEN)),
        jira_client=jira_api(jira_routes()),
    )
    assert pushed._local_branch_divergence() is None

    foreign = taskclose.Closing(
        "WEB-33", BRANCH, profile=CONTOUR, repo=str(tmp_path / "не-репозиторий"),
        gitlab_client=gitlab_api(gitlab_routes(MR_OPEN)),
        jira_client=jira_api(jira_routes()),
    )
    assert foreign._local_branch_divergence() is None


# -- MR already merged, remote branch deleted on merge ------------------------
#
# A task-close dry run after merging an MR used to fail at the pipeline step with a prompt to
# push via --step mr, because GitLab deletes the source branch in origin upon merge while the
# local worktree remains.


def _merged_and_removed(work, branch=BRANCH) -> str:
    """Branch merged into master and deleted in origin, as MR merge leaves it. Returns HEAD."""
    git(work, "checkout", "-qb", branch)
    (work / "задача.txt").write_text("сделано\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "задача")
    git(work, "push", "-q", "-u", "origin", branch)
    head = subprocess.run(
        ["git", "-C", str(work), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    , stdin=subprocess.DEVNULL, encoding="utf-8").stdout.strip()
    git(work, "checkout", "-q", "master")
    git(work, "merge", "-q", "--no-ff", "-m", "слияние задачи", branch)
    git(work, "push", "-q", "origin", "master")
    git(work, "push", "-q", "origin", "--delete", branch)
    git(work, "checkout", "-q", branch)
    return head


def test_a_merged_mr_counts_pipeline_and_merge_as_done_and_goes_on_to_jira(work):
    head = _merged_and_removed(work)
    merged = {**MR_MERGED, "sha": head}
    gitlab_transport = gitlab_routes(merged, head=None)
    report = taskclose.Closing(
        "WEB-33", BRANCH, profile=CONTOUR, repo=str(work),
        gitlab_client=gitlab_api(gitlab_transport),
        jira_client=jira_api(jira_routes(ISSUE_TODO)),
    ).run(from_step="pipeline")
    statuses = {step["step"]: step["status"] for step in report["steps"]}
    assert statuses == {"issue": "ok", "pipeline": "done", "merge": "done", "jira": "planned"}
    pipeline = report["steps"][1]
    assert "уже слит" in pipeline["message"] and "--step mr" not in pipeline["message"]
    assert pipeline["merge-request"]["iid"] == 62
    # The jira step is shown immediately, and the hint prompts to transition the issue rather
    # than push the branch.
    assert report["next"] == "повторить с --apply --force"
    assert {call["method"] for call in gitlab_transport.calls} == {"GET"}


def test_a_merged_mr_whose_branch_went_ahead_still_asks_for_a_new_mr(work):
    """Negative control: a new commit on the branch after merge starts a second phase that needs a
    new MR, so the mr step hint still triggers.
    """
    head = _merged_and_removed(work)
    (work / "второй-этап.txt").write_text("ещё правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "второй этап")
    report = taskclose.Closing(
        "WEB-33", BRANCH, profile=CONTOUR, repo=str(work),
        gitlab_client=gitlab_api(gitlab_routes({**MR_MERGED, "sha": head}, head=None)),
        jira_client=jira_api(jira_routes(ISSUE_TODO)),
    ).run(from_step="pipeline")
    assert report["stopped-at"] == "pipeline"
    assert "--step mr" in report["steps"][-1]["message"]


def test_a_merged_and_removed_mr_is_recognized_by_the_history_of_the_target(work):
    """No MR found for the branch (empty list) and the branch is an ancestor of origin/master: no
    pipeline check needed, same as a merged MR.
    """
    _merged_and_removed(work)
    empty = RouteTransport().add("GET", "/merge_requests?", 200, [])
    step = taskclose.Closing(
        "WEB-33", BRANCH, profile=CONTOUR, repo=str(work),
        gitlab_client=gitlab_api(empty),
        jira_client=jira_api(jira_routes(ISSUE_TODO)),
    ).step_pipeline()
    assert step["status"] == "done" and step["already-merged"] is True
    assert "конвейер и слияние позади" in step["message"]


# -- MR for a branch without a Jira issue --------------------------------------


CHORE_BRANCH = "chore/заметки-цели-центра-идей"


def test_mr_create_needs_a_branch(tmp_path):
    """Without --source, the branch comes from --repo; non-git directories fail mentioning that
    flag.
    """
    with pytest.raises(ConfigError) as error:
        taskclose.mr_create("", profile=CONTOUR, repo=str(tmp_path))
    assert "--source" in str(error.value) and str(tmp_path) in str(error.value)


def test_mr_create_takes_the_current_branch_of_the_repo(work):
    """Running from a branch directory is the primary use case, yet omitting --source used to fail
    CLI parsing immediately (and background runs took time to surface it).
    """
    git(work, "checkout", "-qb", CHORE_BRANCH)
    (work / "заметки.md").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка доков")
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])
    report = taskclose.mr_create(
        "",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        title="Доки: архитектура очереди",
        step="mr",
        gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )
    assert report["branch"] == CHORE_BRANCH
    assert report["branch-source"] == f"текущая ветка каталога {work}"
    mr_step = [step for step in report["steps"] if step["step"] == "mr"][0]
    assert mr_step["status"] == "planned", mr_step
    assert any("создать MR" in line for line in mr_step["plan"])


def test_an_explicit_source_is_named_as_such(work):
    """Report branch source references this command's flag, not the sibling command's --branch."""
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])
    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", title="Заметки",
        step="mr", gitlab_client=gitlab_api(transport), sleep=lambda seconds: None,
    )
    assert report["branch-source"] == "аргумент --source"


def test_mr_create_refuses_a_detached_head_instead_of_guessing(work):
    git(work, "checkout", "-q", "--detach")
    with pytest.raises(ConfigError) as error:
        taskclose.mr_create("", profile=CONTOUR, repo=str(work), project="4242")
    assert "--source" in str(error.value) and "отцеплен" in str(error.value)


def test_a_repo_standing_on_the_target_branch_gives_no_mr_into_itself(work):
    """Repository is on master: the current branch matches the target, so no self-MR is created.
    The step stops and asks to specify a branch explicitly without pushing or creating.
    """
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])
    report = taskclose.mr_create(
        "", profile=CONTOUR, repo=str(work), project="4242", target="master", title="Заметки",
        step="mr", apply=True, gitlab_client=gitlab_api(transport), sleep=lambda seconds: None,
    )
    mr_step = [step for step in report["steps"] if step["step"] == "mr"][0]
    assert report["ok"] is False and mr_step["status"] == "blocked"
    assert "master" in mr_step["message"] and "--source" in mr_step["message"]
    assert not transport.made("POST", "/merge_requests")


# -- Target branch: project profile section or GitLab project metadata ----------
#
# A profile may set a global default target branch (e.g., master) while individual repositories
# like devflowctl use their own default branch (e.g., main). Without --target, the mr step would
# target a non-existent branch.

DEVFLOW_PROJECT = "utilites/devflowctl"
DEVFLOW_CARD = {"id": 77, "path_with_namespace": DEVFLOW_PROJECT, "default_branch": "main"}
BARE_CONTOUR = profile.parse(BASE_CONTOUR, source="тест без секций проектов")


def _project_card_asked(transport, fragment: str) -> bool:
    """Checks whether project metadata was queried (URL ends at the project without a subpath)."""
    return any(call["url"].split("?")[0].endswith(fragment) for call in transport.calls)


def test_the_target_without_a_profile_section_is_the_default_branch_of_the_project(work):
    git(work, "push", "-q", "origin", "master:main")
    git(work, "checkout", "-qb", CHORE_BRANCH)
    (work / "заметки.md").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("GET", "/projects/utilites%2Fdevflowctl", 200, DEVFLOW_CARD)
    )
    report = taskclose.mr_create(
        CHORE_BRANCH, profile=BARE_CONTOUR, repo=str(work), project=DEVFLOW_PROJECT,
        title="Правка", step="mr", gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )
    assert report["target"] == "main", report
    assert DEVFLOW_PROJECT in report["target-source"]
    assert report["project"]["target"] == "main"
    listings = [call["url"] for call in transport.calls if "/merge_requests?" in call["url"]]
    assert listings and all("target_branch=main" in url for url in listings)


def test_a_branch_without_an_issue_takes_the_target_of_the_section_of_its_project(work):
    """Branches without an issue key resolve the profile section via gitlab-project, so querying
    GitLab project metadata is unnecessary.
    """
    contour = profile.parse(
        {**BASE_CONTOUR, "projects": {"STL": {"gitlab-project": "acme/lib", "target": "lib/master"}}},
        source="тест",
    )
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])
    report = taskclose.mr_create(
        CHORE_BRANCH, profile=contour, repo=str(work), project="acme/lib", title="Правка",
        step="mr", gitlab_client=gitlab_api(transport), sleep=lambda seconds: None,
    )
    assert report["target"] == "lib/master"
    assert "[projects.STL]" in report["target-source"]
    assert not _project_card_asked(transport, "/projects/acme%2Flib")


def test_an_issue_of_a_project_without_a_section_targets_the_default_branch(tmp_path):
    transport = RouteTransport().add("GET", "/projects/acme%2Fapp", 200, {"default_branch": "develop"})
    run = closing(
        tmp_path, issue="SRV-5", branch="feature/SRV-5", project="acme/app", gitlab_transport=transport
    )
    run.settle_target()
    assert (run.target, run.target_source) == (
        "develop", "ветка по умолчанию проекта GitLab acme/app"
    )


def test_the_note_of_the_issue_step_names_the_source_of_the_target(tmp_path):
    """Project without a profile section: the issue step notes that workspace defaults are used,
    while the target branch comes from GitLab's default branch and names that source.
    """
    transport = RouteTransport().add("GET", "/projects/acme%2Fapp", 200, {"default_branch": "develop"})
    run = closing(
        tmp_path, issue="SRV-5", branch="feature/SRV-5", project="acme/app",
        gitlab_transport=transport, jira_transport=jira_routes(ISSUE_TODO),
    )
    run.settle_target()
    checked = run.preflight()
    assert checked["status"] == "ok", checked
    assert "develop" in checked["warning"]
    assert "ветка по умолчанию проекта GitLab acme/app" in checked["warning"]
    assert checked["warning"] in checked["message"]


def test_a_described_project_and_an_explicit_target_ask_nothing(tmp_path):
    """When a project section exists ("WEB") the target comes from the profile; when --target is
    passed it comes from the flag. Neither queries project metadata.
    """
    transport = RouteTransport()
    described = closing(tmp_path, gitlab_transport=transport)
    described.settle_target()
    assert described.target == "master" and "умолчание контура" in described.target_source
    explicit = closing(
        tmp_path, issue="SRV-5", branch="feature/SRV-5", project="acme/app", target="release",
        gitlab_transport=transport,
    )
    explicit.settle_target()
    assert (explicit.target, explicit.target_source) == ("release", "аргумент --target")
    assert transport.calls == []


def test_an_unreadable_project_card_leaves_the_contour_target_and_says_why(tmp_path):
    transport = RouteTransport().add("GET", "/projects/acme%2Fapp", 403, {"message": "403 Forbidden"})
    run = closing(
        tmp_path, issue="SRV-5", branch="feature/SRV-5", project="acme/app", gitlab_transport=transport
    )
    run.settle_target()
    assert run.target == "master"
    assert "умолчание контура" in run.target_source and "403" in run.target_source


def test_waiting_for_a_free_target_looks_at_the_default_branch_of_the_project(tmp_path):
    # Project metadata route must be registered last since its path prefix matches all project
    # requests.
    transport = wait_routes().add("GET", "/projects/utilites%2Fdevflowctl", 200, DEVFLOW_CARD)
    report = waiting(
        tmp_path, "target-free", transport=transport, profile=BARE_CONTOUR, issue="",
        branch=CHORE_BRANCH, project=DEVFLOW_PROJECT, pipeline_timeout=0,
    )
    assert report["target"] == "main", report
    [call] = [call for call in transport.calls if call["url"].endswith("/api/graphql")]
    assert json.loads(call["data"])["variables"]["target"] == "main"


def test_mr_create_without_merge_stops_at_a_green_pipeline(tmp_path):
    """Merging is opt-in: without --merge, the merge step is omitted from the run."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(tmp_path),
        project="4242",
        title="Доки: архитектура очереди",
        gitlab_client=gitlab_api(gitlab_routes(MR_OPEN)),
        sleep=lambda seconds: None,
    )
    assert [step["step"] for step in report["steps"]] == ["issue", "mr", "pipeline"]
    # No Jira issue lookup occurs: this command receives no Jira client.
    assert report["steps"][0]["status"] == "skip"
    assert "без задачи Jira" in report["steps"][0]["message"]


def test_mr_create_takes_the_whole_title_from_the_human(tmp_path):
    """No issue key is expected in the MR title, so no validation is performed."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(tmp_path),
        project="4242",
        title="Доки: архитектура очереди",
        merge=True,
        gitlab_client=gitlab_api(gitlab_routes(MR_OPEN)),
        sleep=lambda seconds: None,
    )
    mr_step = [step for step in report["steps"] if step["step"] == "mr"][0]
    assert mr_step["status"] in ("done", "planned")
    assert "не начинается" not in mr_step.get("message", "")
    # With --merge, the merge step is included in the step list.
    assert "merge" in [step["step"] for step in report["steps"]]


def test_mr_create_without_a_title_says_where_the_title_comes_from(work):
    """With no source for the MR title, the run must report this clearly.

    The branch must exist and be pushed; otherwise an earlier check stops with nothing to
    close before reaching title resolution.
    """
    git(work, "checkout", "-qb", CHORE_BRANCH)
    (work / "заметки.md").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка доков")
    git(work, "push", "-q", "-u", "origin", CHORE_BRANCH)
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/merge_requests?", 200, [])
    )
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )
    mr_step = [step for step in report["steps"] if step["step"] == "mr"][0]
    assert "--title" in mr_step["message"]
    # No write requests were sent.
    assert not transport.made("POST", "/merge_requests")


def test_mr_create_makes_the_mr_and_merges_it_on_the_flag(work):
    """Full run for a branch without an issue: MR created, green pipeline, merged."""
    git(work, "checkout", "-qb", CHORE_BRANCH)
    (work / "заметки.md").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка доков")
    head = subprocess.run(
        ["git", "-C", str(work), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
     stdin=subprocess.DEVNULL, encoding="utf-8").stdout.strip()
    # Keep the description file outside the worktree so it does not dirty the repo and block the
    # mr step.
    description = work.parent / "описание.md"
    description.write_text("Крупные блоки правки.\n", encoding="utf-8")

    created = {
        "iid": 369,
        "title": "Доки: архитектура очереди",
        "state": "opened",
        "detailed_merge_status": "mergeable",
        "merge_status": "can_be_merged",
        "sha": head,
        "has_conflicts": False,
        "source_branch": CHORE_BRANCH,
        "target_branch": "master",
        "web_url": "https://git.example.com/acme/web/-/merge_requests/369",
        "head_pipeline": {**PIPELINE_SUCCESS, "sha": head},
    }
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/pipelines?", 200, [PIPELINE_SUCCESS])
        .add("GET", "/repository/branches", 200, branch_card(head, CHORE_BRANCH))
        .add("POST", "/merge_requests", 201, created)
        .add("PUT", "/merge", 200, {**created, "state": "merged", "merge_commit_sha": head})
        .add("GET", "/merge_requests/369", 200, created)
        # Branch MR lookup returns empty before creation and the new MR afterward, matching
        # GitLab.
        .sequence("GET", "/merge_requests?", [(200, []), (200, [created])])
    )
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        title="Доки: архитектура очереди",
        description_file=str(description),
        apply=True,
        force=True,
        merge=True,
        gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )

    assert report["ok"] is True, report["summary"]
    assert [step["step"] for step in report["steps"]] == ["issue", "mr", "pipeline", "merge"]
    assert transport.made("POST", "/merge_requests")
    assert transport.made("PUT", "/merge")
    # Branches without an issue have no project doc, so the summary does not link to Confluence.
    assert report["next"] == "процедура выполнена; остались записи для следующей сессии"


def test_mr_create_draft_prefixes_the_title_and_stops_at_the_mr(work):
    """Supports creating a draft MR for human review.

    Drafts skip waiting for a green pipeline, while Jira still links the issue key
    immediately following the draft prefix.
    """
    import json as jsonlib

    sha = pushed_branch(work)
    created = {**MR_OPEN, "title": "Draft: WEB-33 Тема", "sha": sha}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/merge_requests", 201, created)
        .add("GET", "/merge_requests/62", 200, created)
    )
    report = taskclose.mr_create(
        BRANCH,
        profile=CONTOUR,
        issue="WEB-33",
        draft=True,
        title="WEB-33 Тема",
        repo=str(work),
        project="4242",
        apply=True,
        gitlab_client=gitlab_api(transport),
        jira_client=jira_api(RouteTransport().add("GET", "/issue/", 200, ISSUE_DONE)),
        sleep=lambda seconds: None,
    )
    # The pipeline step is omitted completely: a draft run ends after MR creation.
    assert "pipeline" not in [step["step"] for step in report["steps"]]
    sent = jsonlib.loads([c for c in transport.calls if c["method"] == "POST"][0]["data"])
    assert sent["title"] == "Draft: WEB-33 Тема"


def test_a_draft_is_not_merged(work):
    """Drafts cannot be merged: combining draft and merge flags is rejected immediately."""
    with pytest.raises(ConfigError, match="черновик не сливают"):
        taskclose.mr_create(
            BRANCH, profile=CONTOUR, draft=True, merge=True, force=True,
            title="Проба", repo=str(work), project="4242",
        )


def test_the_key_after_the_draft_prefix_still_matches():
    assert gitlab.title_matches("Draft: WEB-33 Тема", "WEB-33")
    assert gitlab.title_matches("WEB-33 Тема", "WEB-33")
    assert not gitlab.title_matches("Draft: Тема без ключа", "WEB-33")
    # Do not duplicate the draft prefix if the title already starts with one.
    assert gitlab.draft_title("Draft: WEB-33 Тема") == "Draft: WEB-33 Тема"
    assert gitlab.draft_title("WEB-33 Тема") == "Draft: WEB-33 Тема"


def test_mr_create_does_not_merge_without_force(work):
    """Irreversible action guard: --merge without --force does not merge."""
    git(work, "checkout", "-qb", CHORE_BRANCH)
    (work / "заметки.md").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка доков")
    git(work, "push", "-q", "-u", "origin", CHORE_BRANCH)
    head = subprocess.run(
        ["git", "-C", str(work), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
     stdin=subprocess.DEVNULL, encoding="utf-8").stdout.strip()
    opened = {**MR_OPEN, "iid": 369, "sha": head, "source_branch": CHORE_BRANCH,
              "title": "Доки: архитектура очереди",
              "head_pipeline": {**PIPELINE_SUCCESS, "sha": head}}
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/repository/branches", 200, branch_card(head, CHORE_BRANCH))
        .add("GET", "/merge_requests/369", 200, opened)
        .add("GET", "/merge_requests?", 200, [opened])
    )
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        title="Доки: архитектура очереди",
        apply=True,
        merge=True,
        gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )

    assert not transport.made("PUT", "/merge")
    assert "--force" in report["steps"][-1]["message"]


def test_mr_create_hint_never_names_the_jira_step(tmp_path):
    """Remaining steps for a branch without an issue do not suggest Jira actions."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(tmp_path),
        project="4242",
        title="Доки: архитектура очереди",
        gitlab_client=gitlab_api(gitlab_routes(MR_OPEN)),
        sleep=lambda seconds: None,
    )
    assert "jira" not in report["next"]


# -- Dry run for a new MR and issue-less branch summary -------------------------
#
# Dry runs for a branch without an existing MR used to fail with ok: false and stopped-at:
# pipeline (blocked: MR not found), even though no MR exists before --apply. After merge, next
# also pointed to Confluence despite issue-less branches having no project doc.


def chore_branch(work, push: bool = True) -> str:
    """Branch without an issue, one commit ahead of master, no MR created yet."""
    git(work, "checkout", "-qb", CHORE_BRANCH)
    (work / "заметки.md").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка доков")
    if push:
        git(work, "push", "-q", "-u", "origin", CHORE_BRANCH)
    return vcs.local_sha(work, f"refs/heads/{CHORE_BRANCH}")


def test_a_dry_run_of_a_new_mr_plans_the_pipeline_instead_of_stopping(work):
    chore_branch(work)
    for merge, needs in ((False, "повторить с --apply"), (True, "повторить с --apply --merge --force")):
        transport = RouteTransport().add("GET", "/merge_requests?", 200, [])
        report = taskclose.mr_create(
            CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242",
            title="Доки: оригинальные шрифты", merge=merge,
            gitlab_client=gitlab_api(transport), sleep=lambda seconds: None,
        )
        statuses = {step["step"]: step["status"] for step in report["steps"]}
        assert report["ok"] is True, report["summary"]
        assert "stopped-at" not in report
        assert statuses == {
            "issue": "skip", "mr": "planned", "pipeline": "planned",
            **({"merge": "planned"} if merge else {}),
        }
        assert "создаст шаг mr" in report["steps"][2]["message"]
        assert report["next"] == needs
        assert not [call for call in transport.calls if call["method"] != "GET"]


def test_without_the_mr_step_a_missing_mr_is_still_a_stop(work):
    """Negative control: runs skipping the mr step will not create an MR and still fail in both
    mr-create and task-close.
    """
    chore_branch(work)
    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", step="pipeline",
        gitlab_client=gitlab_api(RouteTransport().add("GET", "/merge_requests?", 200, [])),
        sleep=lambda seconds: None,
    )
    assert report["ok"] is False and report["stopped-at"] == "pipeline"
    assert "MR не найден" in report["steps"][-1]["message"]
    git(work, "checkout", "-qb", BRANCH)
    closed = taskclose.close(
        "WEB-33", profile=CONTOUR, repo=str(work), project="4242", from_step="pipeline",
        gitlab_client=gitlab_api(RouteTransport().add("GET", "/merge_requests?", 200, [])),
        jira_client=jira_api(jira_routes(ISSUE_TODO)), sleep=lambda seconds: None,
    )
    assert closed["stopped-at"] == "pipeline", closed["summary"]
    assert "MR не найден" in closed["steps"][-1]["message"]


# -- Dry run of task-close for a new MR -----------------------------------------
#
# Dry runs without an MR used to stop at pipeline (MR not found) because the jira step lacked a
# URL for "Ссылка на merge request" ({mr}) before --apply. Now pipeline and merge are planned
# like in mr-create, and {mr} uses a placeholder in the transition plan since --apply populates
# the real URL after MR creation and merge.


def new_mr_close(work, jira_server, **kwargs):
    """Dry run of task-close for issue WEB-311 using the built-in profile before any MR exists."""
    git(work, "checkout", "-qb", "feature/WEB-311")
    (work / "правка.txt").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])
    report = taskclose.close(
        "WEB-311", profile=web_of_the_default_profile(), repo=str(work), project="4242",
        gitlab_client=gitlab_api(transport), jira_client=_login(jira_api(jira_server)),
        sleep=lambda seconds: None, **kwargs,
    )
    return report, transport


def test_a_dry_run_of_task_close_for_a_new_mr_plans_every_step(work):
    jira_server = ProcessJira(task("Разработка", **READY_TASK))

    report, transport = new_mr_close(work, jira_server, fields=f"Описание задачи={TASK_PAGE_URL}")

    statuses = {step["step"]: step["status"] for step in report["steps"]}
    assert report["ok"] is True, report["summary"]
    assert statuses == {
        "issue": "ok", "mr": "planned", "pipeline": "planned", "merge": "planned", "jira": "planned",
    }
    issue_step = report["steps"][0]
    assert report["project"]["workflows"]
    assert "project" not in issue_step
    assert issue_step["issue"]["key"] == report["issue"]
    assert "warning" in issue_step
    jira_step = report["steps"][-1]
    # No MR URL exists before --apply: the transition plan to "Аудит" shows a placeholder
    # instead of a prompt.
    assert jira_step["fields"]["Ссылка на merge request"] == taskclose.MR_URL_PENDING
    assert "missing-fields" not in jira_step
    assert report["next"] == "повторить с --apply --force"
    assert not [call for call in transport.calls if call["method"] != "GET"]
    assert not jira_server.made("POST", "/transitions")


def test_a_question_of_the_jira_step_is_continued_from_the_first_planned_step(work):
    """When the dry-run jira step prompts for a field before an MR is created and merged, the retry
    command starts at mr rather than jira so the issue is not transitioned without an MR.
    """
    jira_server = ProcessJira(task("Разработка", **READY_TASK))

    report, _ = new_mr_close(work, jira_server)

    assert report["stopped-at"] == "jira", report["summary"]
    asked = {item["name"] for item in report["steps"][-1]["missing-fields"]}
    assert asked == {"Описание задачи"}
    args = rerun_args(report["next"], "task-close")
    assert (args.from_step, args.step, args.apply, args.force) == ("mr", None, True, True)
    assert args.fields == ["Описание задачи=<значение>"]


def test_a_pending_mr_url_never_reaches_jira_under_apply(work):
    """Under --apply there is no placeholder: without an MR, the jira step prompts for the URL as
    before.
    """
    jira_server = ProcessJira(task("Разработка", **READY_TASK))
    no_mr = RouteTransport().add("GET", "/merge_requests?", 200, [])
    closing_run = taskclose.Closing(
        "WEB-311", "feature/WEB-311", profile=web_of_the_default_profile(), repo=str(work),
        project="4242", apply=True, force=True, gitlab_client=gitlab_api(no_mr),
        jira_client=_login(jira_api(jira_server)),
    )
    closing_run.report = {"steps": [{"step": "mr", "status": "planned", "merge-request": {}}]}
    assert closing_run._mr_url() == ("", "у ветки feature/WEB-311 нет MR")


def test_a_dry_run_of_a_new_mr_without_a_title_stops_at_the_mr_step(work):
    """Without a title, --apply cannot create an MR; the dry run stops at the mr step instead of
    planning pipeline and masking a doomed run.
    """
    chore_branch(work)
    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242",
        gitlab_client=gitlab_api(RouteTransport().add("GET", "/merge_requests?", 200, [])),
        sleep=lambda seconds: None,
    )
    assert report["ok"] is False and report["stopped-at"] == "mr", report["summary"]
    assert "--title" in report["steps"][-1]["message"]


def test_the_hint_after_a_merge_without_an_issue_does_not_send_to_confluence():
    steps = [
        {"step": "issue", "status": "skip"},
        {"step": "mr", "status": "ok"},
        {"step": "pipeline", "status": "ok"},
        {"step": "merge", "status": "ok"},
    ]
    given = dict(apply=True, force=True, available=taskclose.MR_STEPS, merge_key="--merge")
    bare = taskclose.next_hint({"issue": "", "steps": steps}, **given)
    assert bare == "процедура выполнена; остались записи для следующей сессии"
    # Negative control: an issue branch has a project doc, so the original hint remains.
    tasked = taskclose.next_hint({"issue": "WEB-33", "steps": steps}, **given)
    assert "документы Confluence" in tasked


# -- merge step in mr-create and resuming via CLI command ----------------------


def test_mr_create_knows_the_merge_step_even_without_the_merge_flag():
    """Without --merge, merge is not executed automatically, but --from-step merge is still
    accepted.

    Previously, resuming from --from-step merge failed because step validation checked
    against the active run list rather than all valid steps.
    """
    known, default = taskclose.MR_STEPS, taskclose.MR_STEPS[:2]
    assert "merge" in known
    assert taskclose.steps_to_run(available=known, wanted=default) == ("mr", "pipeline")
    assert taskclose.steps_to_run(from_step="merge", available=known, wanted=default) == ("merge",)
    assert taskclose.steps_to_run("merge", available=known, wanted=default) == ("merge",)
    # The named step always runs; subsequent steps come only from the planned run list.
    assert taskclose.steps_to_run(
        from_step="mr", available=known, wanted=default
    ) == ("mr", "pipeline")
    # Negative control: unknown step names are still rejected.
    with pytest.raises(ConfigError) as error:
        taskclose.steps_to_run(from_step="jira", available=known, wanted=default)
    assert "merge" in str(error.value)
    # CLI argument parsing accepts the same form.
    args = cli.build_parser().parse_args(
        ["mr-create", "--source", CHORE_BRANCH, "--from-step", "merge", "--apply", "--merge",
         "--force"]
    )
    assert (args.from_step, args.apply, args.merge, args.force) == ("merge", True, True, True)


def test_the_rerun_command_repeats_what_was_given_and_nothing_else():
    command = taskclose.rerun_command(
        "mr-create",
        source="chore/заметки",
        issue="",
        repo="C:\\Temp\\каталог ветки",
        project="4242",
        profile=None,
        verify_tls=False,
        insecure=True,
        pipeline_timeout=0,
    )
    # Empty strings, None, and False are omitted; 0 is a value; valueless flags are bare words.
    assert command == (
        'devflowctl mr-create --source chore/заметки --repo "C:\\Temp\\каталог ветки" '
        "--project 4242 --insecure --pipeline-timeout 0"
    )
    # Shell-quoted arguments preserve the full path including spaces and backslashes.
    words = shlex.split(command)
    assert words[words.index("--repo") + 1] == "C:\\Temp\\каталог ветки"


def rerun_args(hint: str, command: str):
    """The suggested command parsed through the real CLI parser."""
    prefix = "повторить командой: "
    assert hint.startswith(prefix), hint
    words = shlex.split(hint[len(prefix):])
    assert words[:2] == ["devflowctl", command], hint
    return cli.build_parser().parse_args(words[1:])


def chore_transport(head, pipeline_status="success", jobs=(JOB_OK,)):
    """GitLab stub for a branch without an issue: open MR, head pipeline, and merge acceptance."""
    pipeline = {**PIPELINE_SUCCESS, "status": pipeline_status, "sha": head}
    opened = {
        **MR_OPEN,
        "iid": 369,
        "sha": head,
        "source_branch": CHORE_BRANCH,
        "title": "Доки: архитектура очереди",
        "head_pipeline": pipeline,
    }
    return (
        RouteTransport()
        .add("GET", "/jobs", 200, list(jobs))
        .add("GET", "/pipelines?", 200, [pipeline])
        .add("GET", "/repository/branches", 200, branch_card(head, CHORE_BRANCH))
        .add("PUT", "/merge", 200, {**opened, "state": "merged", "merge_commit_sha": head})
        .add("GET", "/merge_requests/369", 200, opened)
        .add("GET", "/merge_requests?", 200, [opened])
    )


def test_a_merge_stopped_for_force_is_continued_by_the_printed_command(work):
    """Merge stop prints a WORKING command that merges without waiting again.

    Previously, the hint suggested retrying with --force, so adding --from-step merge
    without --merge failed with an unknown step error, forcing --from-step pipeline --merge
    --force and re-polling the pipeline.
    """
    head = pushed_branch(work, CHORE_BRANCH)
    stopped = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        title="Доки: архитектура очереди",
        apply=True,
        merge=True,
        gitlab_client=gitlab_api(chore_transport(head)),
        sleep=lambda seconds: None,
    )
    assert stopped["stopped-at"] == "merge"
    assert stopped["next"].endswith(" --from-step merge --apply --merge --force")
    args = rerun_args(stopped["next"], "mr-create")
    assert (args.source, args.repo, args.project) == (CHORE_BRANCH, str(work), "4242")
    assert (args.from_step, args.apply, args.merge, args.force) == ("merge", True, True, True)
    # MR title and description are not needed for merging and are omitted from the command.
    assert args.title is None and args.issue is None

    rerun = chore_transport(head)
    waits = []
    merged = taskclose.mr_create(
        args.source,
        profile=CONTOUR,
        repo=args.repo,
        project=args.project,
        from_step=args.from_step,
        apply=args.apply,
        merge=args.merge,
        force=args.force,
        gitlab_client=gitlab_api(rerun),
        sleep=waits.append,
    )
    assert merged["ok"] is True, merged["summary"]
    assert [step["step"] for step in merged["steps"]] == ["issue", "merge"]
    assert rerun.made("PUT", "/merge")
    check = merged["steps"][-1]["pipeline-check"]
    assert check["pipeline"]["status"] == "success" and check["head"]["sha"] == head
    # Pipeline was verified via API without entering any wait loop.
    assert waits == []
    sent = [call for call in rerun.calls if call["method"] == "PUT"][0]
    assert head.encode() in sent["data"]


def test_a_merge_without_the_pipeline_step_refuses_an_unfinished_pipeline(work):
    """--from-step merge verifies the branch head and its pipeline without waiting, directing to
    pipeline instead.

    A run starting at merge skipped the pipeline step; without verification, it would merge
    whatever is on the branch regardless of pipeline status.
    """
    head = pushed_branch(work, CHORE_BRANCH)
    transport = chore_transport(head, "running", jobs=(JOB_RUNNING,))
    waits = []
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        from_step="merge",
        apply=True,
        merge=True,
        force=True,
        gitlab_client=gitlab_api(transport),
        sleep=waits.append,
    )
    step = report["steps"][-1]
    assert step["step"] == "merge" and step["status"] == "blocked"
    assert "не закончен" in step["message"] and "--from-step pipeline" in step["message"]
    assert step["pipeline-check"]["head"]["sha"] == head
    assert not transport.made("PUT", "/merge")
    assert waits == []
    # Hint does not suggest retrying the merge: the pipeline, not flags, is blocking it.
    assert report["next"].startswith("разобраться с шагом merge")


def test_a_dry_run_of_the_merge_step_alone_names_all_three_flags(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    report = taskclose.mr_create(
        BRANCH,
        profile=CONTOUR,
        repo=str(tmp_path),
        project="4242",
        step="merge",
        gitlab_client=gitlab_api(gitlab_routes(MR_OPEN)),
        sleep=lambda seconds: None,
    )
    step = report["steps"][-1]
    assert step["status"] == "planned"
    assert "готов к слиянию" in step["message"] and "зелёный у головы" in step["message"]
    assert report["next"] == "повторить с --apply --merge --force"


def test_a_merge_without_the_merge_flag_stops_with_the_command_that_merges(tmp_path):
    """--from-step merge --apply --force without --merge does not merge, but is not rejected."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    transport = gitlab_routes(MR_OPEN)
    report = taskclose.mr_create(
        BRANCH,
        profile=CONTOUR,
        repo=str(tmp_path),
        project="4242",
        from_step="merge",
        apply=True,
        force=True,
        gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )
    assert report["steps"][-1]["status"] == "blocked"
    assert "--merge" in report["steps"][-1]["message"]
    assert not transport.made("PUT", "/merge")
    args = rerun_args(report["next"], "mr-create")
    assert (args.from_step, args.apply, args.merge, args.force) == ("merge", True, True, True)


def test_a_merge_as_is_of_a_skip_ci_head_is_what_from_step_merge_means(tmp_path):
    """A head commit with [skip ci] is accepted by --from-step merge, matching what the pipeline
    step stop hint suggests.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    report = taskclose.mr_create(
        BRANCH,
        profile=CONTOUR,
        repo=str(tmp_path),
        project="4242",
        from_step="merge",
        gitlab_client=gitlab_api(gitlab_routes(MR_SKIPPED, commits=COMMITS_SKIP_CI_HEAD)),
        sleep=lambda seconds: None,
    )
    step = report["steps"][-1]
    assert step["status"] == "planned", step
    assert "помечена [skip ci]" in step["message"] and "слияние как есть" in step["message"]
    assert step["pipeline-check"]["skip-ci"]["head-marked"] is True


# -- Merging an MR without a pipeline: --no-pipeline-ok -----------------------------
#
# When an MR only edits files outside CI changes rules (app/**, tools/**, .gitlab-ci.yml), the
# head has no pipeline, and --from-step merge with --pipeline-timeout 0 previously refused to
# merge.


#: Project payload matching GET /projects/<id> with no custom CI config path.
PROJECT_CARD = {"id": 4242, "default_branch": "master", "ci_config_path": None}


def with_project_card(transport, card=PROJECT_CARD, status=200):
    """Project route comes last because its URL prefixes all other routes.

    CI rule matching for --no-pipeline-ok reads ci_config_path and the default branch from
    it.
    """
    return transport.add("GET", "/projects/4242", status, card)


def headless_transport(head, *, pipelines=None, card=PROJECT_CARD, card_status=200):
    """GitLab stub for a branchless task: open MR !369 with no head pipeline, accepting merge.

    pipelines queues responses for commit pipeline lookups (empty by default); card and
    card_status configure the project response.
    """
    opened = {
        **MR_OPEN,
        "iid": 369,
        "sha": head,
        "source_branch": CHORE_BRANCH,
        "title": "Правило в CLAUDE.md",
        "head_pipeline": None,
    }
    return with_project_card(
        RouteTransport()
        .add("GET", "/commits", 200, [{"id": head, "title": "правило", "message": "правило"}])
        .add("GET", "/jobs", 200, [JOB_OK])
        .sequence("GET", "/pipelines?", pipelines or [(200, [])])
        .add("GET", "/repository/branches", 200, branch_card(head, CHORE_BRANCH))
        .add("PUT", "/merge", 200, {**opened, "state": "merged", "merge_commit_sha": head})
        .add("GET", "/merge_requests/369", 200, opened)
        .add("GET", "/merge_requests?", 200, [opened]),
        card,
        card_status,
    )


def test_a_head_without_a_pipeline_is_merged_only_with_the_key(work):
    head = pushed_branch(work, CHORE_BRANCH)
    given = dict(
        profile=CONTOUR, repo=str(work), project="4242", from_step="merge", apply=True,
        merge=True, force=True, pipeline_timeout=0,
    )
    refused_transport = headless_transport(head)
    refused = taskclose.mr_create(CHORE_BRANCH, gitlab_client=gitlab_api(refused_transport), **given)
    step = refused["steps"][-1]
    assert step["status"] == "blocked", step
    assert "конвейера у головы ветки" in step["message"]
    assert "--no-pipeline-ok" in step["message"]
    assert not refused_transport.made("PUT", "/merge")

    transport = headless_transport(head)
    waits = []
    merged = taskclose.mr_create(
        CHORE_BRANCH, no_pipeline_ok=True, gitlab_client=gitlab_api(transport),
        sleep=waits.append, **given,
    )
    step = merged["steps"][-1]
    assert merged["ok"] is True and step["status"] == "ok", merged["summary"]
    sent = [call for call in transport.calls if call["method"] == "PUT"][0]
    assert head.encode() in sent["data"]
    assert step["pipeline-check"]["no-pipeline"]["accepted"] is True
    assert "без конвейера по --no-pipeline-ok" in step["warning"]
    assert "не проверял" in step["warning"]
    assert waits == []
    # Summary reports the pipeline-less merge both on the completed step and in the compact MCP
    # response.
    assert "внимание: слияние без конвейера" in brief.text(merged, "mr-create")
    assert "без конвейера" in brief.procedure_answer(merged, "mr-create")["steps"][-1]["warning"]


def test_the_pipeline_step_accepts_a_head_without_a_pipeline_after_a_short_wait(work):
    """The pipeline step waits at most NO_PIPELINE_GRACE for GitLab to create a pipeline rather
    than the full --pipeline-timeout, since MR pipelines appear within seconds of a push.
    """
    head = pushed_branch(work, CHORE_BRANCH)
    transport = headless_transport(head)
    waits = []
    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", from_step="pipeline",
        apply=True, merge=True, force=True, no_pipeline_ok=True,
        gitlab_client=gitlab_api(transport), sleep=waits.append,
    )
    steps = {step["step"]: step for step in report["steps"]}
    assert report["ok"] is True, report["summary"]
    assert steps["pipeline"]["status"] == "ok"
    assert steps["pipeline"]["no-pipeline"]["head"] == head
    assert "без конвейера по --no-pipeline-ok" in steps["pipeline"]["warning"]
    assert taskclose.NO_PIPELINE_GRACE <= sum(waits) < taskclose.DEFAULT_PIPELINE_TIMEOUT
    assert transport.made("PUT", "/merge")


def test_a_pipeline_that_appears_is_waited_for_even_with_the_key(work):
    """Negative control: the flag only allows a missing pipeline; once one appears, it is awaited
    normally and merged only if green.
    """
    head = pushed_branch(work, CHORE_BRANCH)
    running = {**PIPELINE_RUNNING, "sha": head}
    green = {**PIPELINE_SUCCESS, "sha": head}
    transport = headless_transport(
        head, pipelines=[(200, []), (200, [running]), (200, [running]), (200, [green])]
    )
    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", from_step="pipeline",
        apply=True, merge=True, force=True, no_pipeline_ok=True,
        gitlab_client=gitlab_api(transport), sleep=lambda seconds: None,
    )
    step = [item for item in report["steps"] if item["step"] == "pipeline"][0]
    assert step["status"] == "ok", step["message"]
    assert "no-pipeline" not in step and "warning" not in step
    assert step["pipeline"]["id"] == green["id"]


def test_without_the_key_a_missing_pipeline_names_it_and_task_close_does_not(work, tmp_path):
    head = pushed_branch(work, CHORE_BRANCH)
    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", from_step="pipeline",
        apply=True, pipeline_timeout=0, gitlab_client=gitlab_api(headless_transport(head)),
    )
    step = report["steps"][-1]
    assert step["status"] == "timeout" and "--no-pipeline-ok" in step["message"], step
    # task-close does not support this flag, and its hints do not suggest it.
    closed = closing(
        tmp_path / "задача",
        gitlab_transport=gitlab_routes(
            {**MR_OPEN, "head_pipeline": None}, pipelines=(),
            commits=[{"id": HEAD_SHA, "title": "правка", "message": "правка"}],
        ),
        apply=True, pipeline_timeout=0,
    ).run(step="pipeline")
    closed_step = closed["steps"][-1]
    assert closed_step["status"] == "timeout", closed_step
    assert "--no-pipeline-ok" not in closed_step["message"]


def test_a_dry_run_with_the_key_says_what_the_pipeline_step_will_do(work):
    head = pushed_branch(work, CHORE_BRANCH)
    for timeout, words in ((None, "ждет появления конвейера до 60 с"), (0, "без конвейера сразу")):
        given = {} if timeout is None else {"pipeline_timeout": timeout}
        report = taskclose.mr_create(
            CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", step="pipeline",
            no_pipeline_ok=True, gitlab_client=gitlab_api(headless_transport(head)), **given,
        )
        step = report["steps"][-1]
        assert step["status"] == "planned" and words in step["message"], step["message"]


def test_a_merge_stopped_for_force_keeps_the_key_in_the_printed_command(work):
    head = pushed_branch(work, CHORE_BRANCH)
    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", from_step="merge",
        apply=True, merge=True, no_pipeline_ok=True,
        gitlab_client=gitlab_api(headless_transport(head)),
    )
    assert report["stopped-at"] == "merge"
    args = rerun_args(report["next"], "mr-create")
    assert (args.from_step, args.merge, args.force, args.no_pipeline_ok) == (
        "merge", True, True, True
    )


# -- CI rules for --no-pipeline-ok: MR files vs. changes patterns -------------------
#
# Previously the flag was trusted blindly and the summary noted CI rules were not checked. Now
# MR files are matched against changes patterns in the head .gitlab-ci.yml, and any matching
# file rejects the merge even with the flag.

SITE_CI = (
    "# CI как у сайта: задания MR идут по changes.\n"
    "stages:\n  - lint\n  - build\n"
    "include:\n  - project: utilites/ci-templates\n    file: python.yml\n"
    "code-lint:\n"
    "  stage: lint\n"
    "  rules:\n"
    "    - if: '$CI_PIPELINE_SOURCE == \"merge_request_event\"'\n"
    "      changes:\n"
    "        - \"app/**/*\"\n"
    "        - \".gitlab-ci.yml\"\n"
    "  script:\n"
    "    - >\n"
    "      code-lint app --baseline .lint-baseline\n"
    "publish-image:\n"
    "  stage: build\n"
    "  rules:\n"
    "    - if: '$CI_COMMIT_BRANCH == \"master\"'\n"
    "  script:\n"
    "    - echo сборка\n"
)


def ci_branch(work, path: str, ci: str = SITE_CI) -> str:
    """Branch without an issue on top of master containing .gitlab-ci.yml: modifies one path and is
    pushed.
    """
    (work / ".gitlab-ci.yml").write_text(ci, encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "CI по changes")
    git(work, "push", "-q", "origin", "master")
    git(work, "checkout", "-qb", CHORE_BRANCH)
    changed = work / path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    git(work, "push", "-q", "-u", "origin", CHORE_BRANCH)
    return vcs.local_sha(work, f"refs/heads/{CHORE_BRANCH}")


def headless_merge(work, head, **kwargs):
    """Merge head without a pipeline using --from-step merge --apply --merge --force."""
    transport = headless_transport(head)
    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", from_step="merge",
        apply=True, merge=True, force=True, no_pipeline_ok=True, pipeline_timeout=0,
        gitlab_client=gitlab_api(transport), **kwargs,
    )
    return report, transport


def test_a_file_under_changes_is_not_merged_without_a_pipeline_even_with_the_key(work):
    head = ci_branch(work, "app/webapp/module.py")

    report, transport = headless_merge(work, head)

    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    assert (
        "конвейер должен быть: файл app/webapp/module.py попадает под changes задания "
        "code-lint (шаблон \"app/**/*\")"
    ) in step["message"]
    assert "--no-pipeline-ok слияния без него не дает" in step["message"]
    # MR pipeline condition is unconditionally true, so it is not listed as a caveat.
    assert "не вычислял" not in step["message"]
    assert step["pipeline-check"]["ci-rules"]["matches"][0]["job"] == "code-lint"
    assert "no-pipeline" not in step["pipeline-check"]
    assert not transport.made("PUT", "/merge")


def test_files_outside_changes_are_merged_and_the_summary_names_what_was_checked(work):
    """MR modifies only CLAUDE.md while CI jobs are gated by changes."""
    head = ci_branch(work, "CLAUDE.md")

    report, transport = headless_merge(work, head)

    step = report["steps"][-1]
    assert report["ok"] is True and step["status"] == "ok", report["summary"]
    assert transport.made("PUT", "/merge")
    check = step["pipeline-check"]
    assert check["no-pipeline"]["ci-rules-checked"] is True
    assert check["ci-rules"]["files"] == ["CLAUDE.md"]
    assert "проверены шаблоны changes (заданий: 1, шаблонов: 2) – файлы MR (1) под них не попадают" in step["warning"]
    # Caveats also explicitly report what the check could not inspect.
    assert "не проверены: include project (utilites/ci-templates: python.yml)" in step["warning"]
    # Master build ($CI_COMMIT_BRANCH == "master") does not run in MR pipelines, so it is not a
    # caveat.
    assert "publish-image" not in step["warning"]
    assert "не проверял" not in step["warning"]
    assert "внимание: слияние без конвейера" in brief.text(report, "mr-create")


def test_a_rule_that_excludes_the_job_does_not_demand_a_pipeline(work):
    """when: never excludes a job rather than adding one, so a matching file produces no pipeline.
    """
    ci = (
        "docs:\n"
        "  rules:\n"
        "    - changes: [\"docs/**/*\"]\n"
        "      when: never\n"
        "    - changes: {paths: [\"src/**/*\"]}\n"
        "  script: [build]\n"
    )
    head = ci_branch(work, "docs/раздел.md", ci=ci)

    report, transport = headless_merge(work, head)

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert step["pipeline-check"]["no-pipeline"]["ci-rules-checked"] is True
    assert transport.made("PUT", "/merge")


def test_rules_the_tool_cannot_read_leave_the_old_answer_with_the_reason(work):
    """Parser does not expand !reference tags in rules: the flag still allows the merge and the
    summary explains why rules were skipped.
    """
    ci = "code-lint:\n  rules: !reference [.mr, rules]\n  script: [lint]\n"
    head = ci_branch(work, "app/module.py", ci=ci)

    report, transport = headless_merge(work, head)

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert step["pipeline-check"]["no-pipeline"]["ci-rules-checked"] is False
    assert (
        "правила CI для файлов MR инструмент не проверял (правила заданий не прочитаны: "
        "code-lint: rules заданы тегом !reference)"
    ) in step["warning"]
    assert transport.made("PUT", "/merge")


def test_the_pipeline_step_stops_after_the_grace_when_the_rules_demand_a_pipeline(work):
    """A file matches a changes pattern, so a pipeline is required and cannot be skipped. The step
    waits only NO_PIPELINE_GRACE (not the full --pipeline-timeout), then stops with timeout
    without merging and suggests re-running without the flag to wait longer.
    """
    head = ci_branch(work, "app/module.py")
    transport = headless_transport(head)
    waits = []

    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", from_step="pipeline",
        apply=True, merge=True, force=True, no_pipeline_ok=True,
        gitlab_client=gitlab_api(transport), sleep=waits.append,
    )

    step = [item for item in report["steps"] if item["step"] == "pipeline"][0]
    assert step["status"] == "timeout", step
    assert taskclose.NO_PIPELINE_GRACE <= sum(waits) < 2 * taskclose.NO_PIPELINE_GRACE
    assert f"ждали {sum(waits)} с из {taskclose.DEFAULT_PIPELINE_TIMEOUT}" in step["message"]
    assert "шаг ждет не дольше 60 с" in step["message"]
    assert "ждать до --pipeline-timeout – тот же шаг без --no-pipeline-ok" in step["message"]
    assert "конвейер должен быть: файл app/module.py" in step["message"]
    assert "no-pipeline" not in step and step["ci-rules"]["matches-total"] == 1
    assert not transport.made("PUT", "/merge")
    assert report["stopped-at"] == "pipeline"


def test_a_pipeline_the_rules_demand_that_appears_late_is_still_waited_for(work):
    """Negative control: a pipeline appearing within the grace window is awaited up to
    --pipeline-timeout and merged if green.
    """
    head = ci_branch(work, "app/module.py")
    running = {**PIPELINE_RUNNING, "sha": head}
    green = {**PIPELINE_SUCCESS, "sha": head}
    transport = headless_transport(
        head, pipelines=[(200, []), (200, [running])] + [(200, [running])] * 8 + [(200, [green])]
    )
    waits = []

    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", from_step="pipeline",
        apply=True, merge=True, force=True, no_pipeline_ok=True,
        gitlab_client=gitlab_api(transport), sleep=waits.append,
    )

    step = [item for item in report["steps"] if item["step"] == "pipeline"][0]
    assert step["status"] == "ok", step["message"]
    assert sum(waits) > taskclose.NO_PIPELINE_GRACE
    assert transport.made("PUT", "/merge")


def test_a_dry_run_with_the_key_names_the_rule_that_demands_a_pipeline(work):
    head = ci_branch(work, "app/module.py")

    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", step="pipeline",
        no_pipeline_ok=True, gitlab_client=gitlab_api(headless_transport(head)),
    )

    step = report["steps"][-1]
    assert step["status"] == "planned", step
    assert "конвейер должен быть: файл app/module.py" in step["message"]
    assert "--no-pipeline-ok здесь не действует" in step["message"]


def test_a_dry_run_of_a_new_mr_with_the_key_says_what_the_rules_allow(work):
    ci_branch(work, "CLAUDE.md")

    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", title="Правило в CLAUDE.md",
        merge=True, no_pipeline_ok=True,
        gitlab_client=gitlab_api(
            with_project_card(RouteTransport().add("GET", "/merge_requests?", 200, []))
        ),
    )

    steps = {step["step"]: step for step in report["steps"]}
    assert report["ok"] is True, report["summary"]
    assert "принимает голову без конвейера" in steps["pipeline"]["message"]
    assert "проверены шаблоны changes" in steps["pipeline"]["message"]
    assert steps["pipeline"]["ci-rules"]["checked"] is True


def test_a_master_only_rule_with_changes_does_not_refuse_the_merge(work):
    """if: $CI_COMMIT_BRANCH == "master" paired with changes used to falsely reject
    --no-pipeline-ok; in MR pipelines $CI_COMMIT_BRANCH is unset, so the rule does not match
    and the merge proceeds.
    """
    ci = (
        "Book to S3:\n"
        "  rules:\n"
        "    - if: '$CI_COMMIT_BRANCH == \"master\"'\n"
        "      changes: [\"tools/book/**/*\"]\n"
        "  script: [build]\n"
    )
    head = ci_branch(work, "tools/book/глава.md", ci=ci)

    report, transport = headless_merge(work, head)

    step = report["steps"][-1]
    assert report["ok"] is True and step["status"] == "ok", report["summary"]
    assert step["pipeline-check"]["ci-rules"]["matches"] == []
    assert transport.made("PUT", "/merge")


def test_the_rules_come_from_the_ci_config_path_of_the_project(work):
    """CI config comes from project ci_config_path: .gitlab-ci.yml exists on head, but GitLab uses
    ci/pipeline.yml which includes ci/lint.yml.
    """
    head = ci_branch(work, "app/module.py", ci="docs:\n  script: [docs]\n")
    git(work, "checkout", "-q", "master")
    (work / "ci").mkdir()
    (work / "ci" / "pipeline.yml").write_text("include: ci/lint.yml\n", encoding="utf-8")
    (work / "ci" / "lint.yml").write_text(
        "code-lint:\n  rules:\n    - if: $CI_MERGE_REQUEST_IID\n      changes: [\"app/**/*\"]\n",
        encoding="utf-8",
    )
    git(work, "add", ".")
    git(work, "commit", "-qm", "конфигурация CI по ci_config_path")
    git(work, "push", "-q", "origin", "master")
    git(work, "checkout", "-q", CHORE_BRANCH)
    git(work, "merge", "-q", "master")
    git(work, "push", "-q", "origin", CHORE_BRANCH)
    head = vcs.local_sha(work, f"refs/heads/{CHORE_BRANCH}")
    card = {**PROJECT_CARD, "ci_config_path": "ci/pipeline.yml"}
    transport = headless_transport(head, card=card)

    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", from_step="merge",
        apply=True, merge=True, force=True, no_pipeline_ok=True, pipeline_timeout=0,
        gitlab_client=gitlab_api(transport),
    )

    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    rules = step["pipeline-check"]["ci-rules"]
    assert rules["config"] == f"ci/pipeline.yml головы {head[:8]}"
    assert rules["includes"] == ["ci/lint.yml"]
    assert "попадает под changes задания code-lint" in step["message"]
    assert not transport.made("PUT", "/merge")


def test_an_unread_project_card_leaves_the_default_file_with_a_caveat(work):
    head = ci_branch(work, "CLAUDE.md")
    transport = headless_transport(head, card={"message": "403 Forbidden"}, card_status=403)

    report = taskclose.mr_create(
        CHORE_BRANCH, profile=CONTOUR, repo=str(work), project="4242", from_step="merge",
        apply=True, merge=True, force=True, no_pipeline_ok=True, pipeline_timeout=0,
        gitlab_client=gitlab_api(transport),
    )

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert "ci_config_path проекта (не прочитан: нет прав: карточка проекта (HTTP 403)" in step["warning"]
    assert step["pipeline-check"]["ci-rules"]["config"].startswith(".gitlab-ci.yml")


def test_a_green_mr_without_the_merge_flag_is_told_how_to_merge():
    report = {
        "steps": [
            {"step": "issue", "status": "skip"},
            {"step": "mr", "status": "ok"},
            {"step": "pipeline", "status": "ok"},
        ]
    }
    given = dict(
        apply=True,
        force=False,
        available=taskclose.MR_STEPS,
        wanted=taskclose.MR_STEPS[:2],
        command=f"devflowctl mr-create --source {CHORE_BRANCH}",
        merge_key="--merge",
    )
    assert taskclose.next_hint(report, **given) == (
        "MR не слит: слияние – по --merge вместе с --force; слить – "
        f"devflowctl mr-create --source {CHORE_BRANCH} --from-step merge --apply --merge --force"
    )
    # Negative control: an already merged MR has nothing left to merge.
    assert "слить" not in taskclose.next_hint(report, merged=True, **given)


def test_a_merged_mr_is_not_offered_for_merging(tmp_path):
    """Without --merge, the hint includes a merge command for an open MR, but not for a merged one.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    hints = {}
    for mr in (MR_OPEN, MR_MERGED):
        report = taskclose.mr_create(
            BRANCH,
            profile=CONTOUR,
            repo=str(tmp_path),
            project="4242",
            gitlab_client=gitlab_api(gitlab_routes(mr)),
            sleep=lambda seconds: None,
        )
        assert [step["status"] for step in report["steps"]] == ["skip", "done", "done"]
        hints[mr["state"]] = report["next"]
    assert hints["opened"].startswith("MR не слит"), hints
    assert hints["merged"] == "делать нечего: все шаги уже выполнены"


def test_a_stop_for_force_while_gitlab_counts_the_mr_status_names_the_command(tmp_path):
    """GitLab is still computing MR status (checking), while --apply is blocked by flags anyway.

    A flagged run waits for checking to finish, so the hint gives a working command; a dry
    run stops on readiness without suggesting a merge command.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    for apply in (True, False):
        report = taskclose.mr_create(
            BRANCH,
            profile=CONTOUR,
            repo=str(tmp_path),
            project="4242",
            from_step="merge",
            apply=apply,
            merge=True,
            gitlab_client=gitlab_api(gitlab_routes(MR_CHECKING)),
            sleep=lambda seconds: None,
        )
        assert report["stopped-at"] == "merge"
        if apply:
            args = rerun_args(report["next"], "mr-create")
            assert (args.from_step, args.apply, args.merge, args.force) == (
                "merge", True, True, True
            )
        else:
            assert report["next"].startswith("разобраться с шагом merge"), report["next"]


def test_mr_create_reads_the_issue_with_the_jira_keys_it_was_given(tmp_path, monkeypatch):
    """--jira-base, --user, and --password-env in mr-create reach the Jira client.

    With --issue, mr-create fetches the issue title using the same credentials as
    task-close, and the retry hint echoes env var names rather than passwords.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    seen = {}

    def api(profile, base="", **keys):
        seen.update(keys, base=base)
        return jira_api(jira_routes(ISSUE_DONE))

    monkeypatch.setattr(taskclose.jira, "api", api)
    report = taskclose.mr_create(
        BRANCH,
        profile=CONTOUR,
        issue="WEB-33",
        repo=str(tmp_path),
        project="4242",
        jira_base="https://issues-other.example.com",
        user="alice",
        password_env="OTHER_PWD",
        gitlab_client=gitlab_api(gitlab_routes(MR_OPEN)),
        sleep=lambda seconds: None,
    )
    assert report["steps"][0]["status"] == "ok", report["steps"][0]
    assert (seen["base"], seen["user"], seen["password_env"]) == (
        "https://issues-other.example.com", "alice", "OTHER_PWD"
    )
    words = shlex.split(report["next"].split("слить – ", 1)[1])
    args = cli.build_parser().parse_args(words[1:])
    assert (args.issue, args.jira_base, args.user, args.password_env) == (
        "WEB-33", "https://issues-other.example.com", "alice", "OTHER_PWD"
    )
    assert cli.ignored_keys(args, args.spec) == []


def test_task_close_names_the_working_command_after_a_stop_for_force(tmp_path):
    """Same hint in task-close for merge and issue transition stops without --force.

    The step flag matches the original run (--step stays --step so retrying merge does not
    also transition the issue), and --profile is echoed only if passed explicitly.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    named = dataclasses.replace(CONTOUR, argument="D:/контуры/свой.toml")
    for key, other, step, contour in (
        ("from_step", "step", "merge", CONTOUR),
        ("step", "from_step", "merge", CONTOUR),
        ("step", "from_step", "jira", named),
    ):
        report = taskclose.close(
            "WEB-33",
            profile=contour,
            repo=str(tmp_path),
            apply=True,
            gitlab_client=gitlab_api(gitlab_routes(MR_OPEN)),
            jira_client=jira_api(jira_routes(ISSUE_TODO)),
            sleep=lambda seconds: None,
            **{key: step},
        )
        assert report["stopped-at"] == step
        args = rerun_args(report["next"], "task-close")
        assert (args.issue, args.repo) == ("WEB-33", str(tmp_path))
        assert (getattr(args, key), args.apply, args.force) == (step, True, True)
        assert getattr(args, other) is None, report["next"]
        assert args.profile == (contour.argument or None)


# -- real local git --------------------------------------------------------------


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, stdin=subprocess.DEVNULL)


@pytest.fixture
def work(tmp_path):
    """Real repository with origin: clone, commit, and master branch."""
    origin = tmp_path / "origin.git"
    tree = tmp_path / "work"
    subprocess.run(
        ["git", "init", "--bare", "-b", "master", str(origin)], check=True, capture_output=True
    , stdin=subprocess.DEVNULL)
    subprocess.run(["git", "clone", "-q", str(origin), str(tree)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    git(tree, "config", "user.email", "test@example.test")
    git(tree, "config", "user.name", "Тест")
    (tree / "handoff.md").write_text("общий файл\n", encoding="utf-8")
    git(tree, "add", ".")
    git(tree, "commit", "-qm", "начало")
    git(tree, "push", "-q", "-u", "origin", "master")
    return tree


def test_branch_state_sees_a_pushed_branch(work):
    git(work, "checkout", "-qb", "feature/WEB-1")
    (work / "новое.txt").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    state = vcs.branch_state(work, "feature/WEB-1")
    assert state["pushed"] is False
    assert "не запушена" in vcs.branch_absence_reason(state)
    git(work, "push", "-q", "-u", "origin", "feature/WEB-1")
    state = vcs.branch_state(work, "feature/WEB-1")
    assert state["pushed"] is True
    assert vcs.branch_absence_reason(state) == ""


def test_conflict_stops_the_procedure_and_names_the_file(work):
    """Shared file conflict: must not be auto-resolved."""
    git(work, "checkout", "-qb", "feature/WEB-2")
    (work / "handoff.md").write_text("раздел задачи 2\n", encoding="utf-8")
    git(work, "commit", "-qam", "свой раздел")
    git(work, "checkout", "-q", "master")
    (work / "handoff.md").write_text("раздел соседней задачи\n", encoding="utf-8")
    git(work, "commit", "-qam", "чужой раздел")
    git(work, "push", "-q", "origin", "master")
    git(work, "checkout", "-q", "feature/WEB-2")
    vcs.fetch(work)

    merged, message, conflicts = vcs.merge(work, "origin/master")
    assert merged is False
    assert conflicts == ["handoff.md"]
    # Working tree left in conflict for manual resolution keeping both sections.
    assert vcs.unmerged_files(work) == ["handoff.md"]


def test_a_conflict_of_a_cyrillic_named_file_keeps_its_readable_name(work):
    """core.quotePath escapes non-ASCII filenames in octal by default, so unmerged_files disables
    it via QUOTE_PATH_OFF like merge-tree and diff to keep the mr conflict list readable.
    """
    git(work, "checkout", "-qb", "feature/WEB-4")
    (work / "общий.txt").write_text("раздел задачи 4\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "свой раздел")
    git(work, "checkout", "-q", "master")
    (work / "общий.txt").write_text("раздел соседней задачи\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "чужой раздел")
    git(work, "push", "-q", "origin", "master")
    git(work, "checkout", "-q", "feature/WEB-4")
    vcs.fetch(work)

    merged, _, conflicts = vcs.merge(work, "origin/master")
    assert merged is False
    assert conflicts == ["общий.txt"]
    assert vcs.unmerged_files(work) == ["общий.txt"]


def test_merge_without_conflict_succeeds(work):
    git(work, "checkout", "-qb", "feature/WEB-3")
    (work / "своё.txt").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    git(work, "checkout", "-q", "master")
    (work / "чужое.txt").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "чужая правка")
    git(work, "push", "-q", "origin", "master")
    git(work, "checkout", "-q", "feature/WEB-3")
    vcs.fetch(work)
    merged, _, conflicts = vcs.merge(work, "origin/master")
    assert merged is True and conflicts == []
    assert vcs.branch_state(work, "feature/WEB-3")["target-merged-in"] is True


def test_merge_is_confirmed_by_ancestry_not_by_a_report(work):
    """Merge confirmation uses merge-base --is-ancestor rather than the API response."""
    git(work, "checkout", "-qb", "feature/WEB-4")
    (work / "своё.txt").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    sha = vcs.local_sha(work, "refs/heads/feature/WEB-4")
    assert vcs.is_ancestor(work, sha, "refs/remotes/origin/master") is False
    git(work, "checkout", "-q", "master")
    git(work, "merge", "-q", "--no-ff", "-m", "слияние", "feature/WEB-4")
    git(work, "push", "-q", "origin", "master")
    vcs.fetch(work)
    assert vcs.is_ancestor(work, sha, "refs/remotes/origin/master") is True


def test_unknown_revision_is_neither_yes_nor_no(work):
    """"Branch not found" and "branch not merged" are distinct outcomes and must not be confused.
    """
    assert vcs.is_ancestor(work, "0" * 40, "refs/remotes/origin/master") is None


def test_dirty_tree_is_visible(work):
    (work / "handoff.md").write_text("правка без коммита\n", encoding="utf-8")
    clean, files = vcs.is_clean(work)
    assert clean is False and files == ["handoff.md"]


def test_a_dirty_cyrillic_named_file_keeps_its_readable_name(work):
    """`git status --porcelain` obeys core.quotePath just like diff: without QUOTE_PATH_OFF,
    non-ASCII paths return octal escapes in the dirty-worktree list printed by the mr step.
    """
    (work / "раздел.md").write_text("общий файл\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "раздел")
    (work / "раздел.md").write_text("правка без коммита\n", encoding="utf-8")

    clean, files = vcs.is_clean(work)
    assert clean is False and files == ["раздел.md"]


# -- irreversible step reporting and re-runs -------------------------------------


def merged_reply(sha):
    """GitLab merge response: MR is merged with a known merge commit."""
    return {**MR_OPEN, "state": "merged", "sha": sha, "merge_commit_sha": "f" * 40}


def merging_transport(sha, *, pipelines):
    """GitLab stub that accepts merges; pipelines controls the pipeline lookup response."""
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [{**MR_OPEN, "sha": sha}])
        .add("GET", "/merge_requests/62", 200, {**MR_OPEN, "sha": sha})
        .add("PUT", "/merge", 200, merged_reply(sha))
        .add("GET", "/jobs", 200, [JOB_OK])
    )
    transport.routes.append(["GET", "/pipelines?", pipelines])
    return transport


def merged_branch(work, branch="feature/WEB-33"):
    """Feature branch merged into master and pushed, matching post-MR-merge state."""
    git(work, "checkout", "-qb", branch)
    (work / "своё.txt").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    sha = vcs.local_sha(work, f"refs/heads/{branch}")
    git(work, "checkout", "-q", "master")
    git(work, "merge", "-q", "--no-ff", "-m", "слияние", branch)
    git(work, "push", "-q", "origin", "master")
    git(work, "checkout", "-q", branch)
    vcs.fetch(work)
    return sha


def verified(step, sha):
    """Run state where the pipeline step has already vouched for head sha.

    Post-check tests call step_merge directly to test post-merge behavior; without this
    marker, step_merge would re-verify the head pipeline like --from-step merge and trip on
    the post-check pipeline stub.
    """
    step.verified_sha = sha
    return step


class FlakyPipelines:
    """Pipeline lookup response that fails with a transient network error (DNS blip)."""

    def pop(self, _index=0):
        raise TransportError("сетевая ошибка GET /pipelines: [Errno 11001] getaddrinfo failed")

    def __len__(self):
        return 2  # so RouteTransport pops from the queue instead of repeating a single response


def test_merge_that_happened_is_not_called_failed_when_a_check_breaks(work):
    """Merge succeeded even if the post-check failed, so the merge step stays completed.

    Previously, a DNS blip on the master pipeline query marked the merge step as failed and
    caused the next run to attempt merging again.
    """
    sha = merged_branch(work)
    transport = merging_transport(sha, pipelines=FlakyPipelines())
    step = verified(
        closing(work, repo=str(work), gitlab_transport=transport, apply=True, force=True), sha
    )
    result = step.step_merge()
    assert result["status"] == "ok", result
    assert result["post-check"]["ok"] is False
    assert "getaddrinfo" in result["post-check"]["reason"]
    assert "слито в master" in result["message"]
    assert "проверка НЕ выполнена" in result["message"]


def test_merge_reports_the_check_result_when_it_passes(work):
    """Negative control: post-check passes and reports green."""
    sha = merged_branch(work)
    transport = merging_transport(sha, pipelines=[(200, [PIPELINE_SUCCESS])])
    result = verified(
        closing(work, repo=str(work), gitlab_transport=transport, apply=True, force=True), sha
    ).step_merge()
    assert result["status"] == "ok", result
    assert result["post-check"] == {"ok": True}
    assert result["ancestor-of-target"] is True


def test_the_post_merge_pipeline_wait_survives_one_network_blip(work):
    """Shares code with the pipeline step (not duplicated): waiting on the TARGET branch pipeline
    after merge survives a single poll failure the same way.
    """
    sha = merged_branch(work)
    pipelines = FlakyRoute([(200, []), (200, [PIPELINE_SUCCESS])], breaks={2: network_blip(2)})
    transport = merging_transport(sha, pipelines=pipelines)
    step = verified(
        closing(
            work, repo=str(work), gitlab_client=flaky_gitlab_api(transport),
            apply=True, force=True,
        ),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result
    assert result["post-check"] == {"ok": True}
    assert result["target-pipeline"]["status"] == "success"
    assert result["poll-failures"] == {"total": 1, "max-consecutive": 1}


def test_a_502_on_the_first_read_of_the_post_merge_wait_is_tolerated(work):
    """The INITIAL target-branch pipeline read runs before entering _poll, outside its retry loop.
    Bare strict=True would abort immediately on the first 502 without retrying, even though
    subsequent polls succeed once GitLab finishes restarting.
    """
    sha = merged_branch(work)
    pipelines = [(502, {"message": "502 Bad Gateway"}), (200, [PIPELINE_SUCCESS])]
    transport = merging_transport(sha, pipelines=pipelines)
    step = verified(
        closing(
            work, repo=str(work), gitlab_client=flaky_gitlab_api(transport),
            apply=True, force=True,
        ),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result
    assert result["post-check"] == {"ok": True}
    assert result["target-pipeline"]["status"] == "success"
    assert result["poll-failures"] == {"total": 0, "max-consecutive": 0, "server-errors": 1}


def test_a_real_outage_after_merge_marks_the_check_unchecked_not_silently_ok(work):
    """When the host is unreachable AFTER merge, the target pipeline usually does not exist yet
    (found is empty), so exhausting retries must not report post-check: {"ok": true}.
    Exhausted poll failures explicitly set post-check.ok = false with a dedicated reason,
    matching how other post-check errors are handled.
    """
    sha = merged_branch(work)
    outage = Outage(merging_transport(sha, pipelines=FlakyRoute([(200, [])])))
    step = verified(
        closing(
            work, repo=str(work), gitlab_client=flaky_gitlab_api(outage), apply=True,
            force=True, sleep=lambda seconds: setattr(outage, "down", True),
        ),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result  # merge succeeded - this is a fact
    assert result["post-check"]["ok"] is False
    assert "сеть недоступна" in result["post-check"]["reason"]
    assert result["poll-failures"]["total"] >= taskclose.DEFAULT_POLL_FAILURES
    assert "слито в master" in result["message"]
    assert "проверка НЕ выполнена" in result["message"]


def test_access_denied_after_merge_also_marks_the_check_unchecked_not_failed(work):
    """_master_pipeline reads the target-branch pipeline strictly (strict=True) so 401/403 during
    this optional check fails immediately instead of waiting until --pipeline-timeout as if
    no pipeline existed. Since the merge has already succeeded, this check must not fail the
    step: GitLabRefusal is caught by the same generic except Exception handler as any other
    post-check failure (see sibling permission and network-outage tests) and sets
    post-check.ok = false with its reason rather than status: failed.
    """
    sha = merged_branch(work)
    denied = Revoked(merging_transport(sha, pipelines=FlakyRoute([(200, [])])), status=403)
    step = verified(
        closing(
            work, repo=str(work), gitlab_client=flaky_gitlab_api(denied), apply=True,
            force=True, sleep=lambda seconds: setattr(denied, "revoked", True),
        ),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result  # merge already succeeded
    assert result["post-check"]["ok"] is False
    assert "403" in result["post-check"]["reason"]
    assert "poll-failures" not in result, "403 – не временный сбой, счёт устойчивости его не видит"
    assert "слито в master" in result["message"]
    assert "проверка НЕ выполнена" in result["message"]


def test_no_wait_after_merge_with_a_failed_read_marks_the_check_unchecked(work):
    """--no-wait-target disables polling for the target-branch pipeline, but if the single initial
    read fails, the check cannot recover: it must set post-check.ok = false with its reason
    via the same path as any other post-check failure, rather than silently returning "ok":
    true with an empty target-pipeline.
    """
    sha = merged_branch(work)
    transport = merging_transport(sha, pipelines=FlakyPipelines())
    step = verified(
        closing(
            work, repo=str(work), gitlab_client=flaky_gitlab_api(transport), apply=True,
            force=True, wait_target=False,
        ),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result  # merge already succeeded
    assert result["post-check"]["ok"] is False
    assert "getaddrinfo" in result["post-check"]["reason"]
    assert "target-wait-exhausted" not in result


def test_poll_failures_one_stops_the_post_merge_wait_at_the_first_failure(work):
    """--poll-failures 1 exhausts the retry budget on the very first target-pipeline read failure:
    polling stops immediately as exhausted instead of running an extra iteration that the
    limit no longer allows.
    """
    sha = merged_branch(work)
    transport = merging_transport(sha, pipelines=FlakyPipelines())
    step = verified(
        closing(
            work, repo=str(work), gitlab_client=flaky_gitlab_api(transport), apply=True,
            force=True, poll_failures=1,
        ),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result
    assert result["post-check"]["ok"] is False
    assert "сбоев опроса подряд: 1" in result["post-check"]["reason"]
    assert result["poll-failures"] == {"total": 1, "max-consecutive": 1}


def test_master_pipeline_says_jobs_unread_not_zero_when_the_jobs_read_answers_5xx(work):
    """Target-branch pipeline remains running until the deadline expires normally (not via failure
    exhaustion), and the single final jobs read returns 503. The report must not claim the
    pipeline has no jobs - jobs could not be read, so the post-check must fail.
    """
    sha = merged_branch(work)
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [{**MR_OPEN, "sha": sha}])
        .add("GET", "/merge_requests/62", 200, {**MR_OPEN, "sha": sha})
        .add("PUT", "/merge", 200, merged_reply(sha))
        .add("GET", "/jobs", 503, {"message": "503 Service Unavailable"})
    )
    transport.routes.append(["GET", "/pipelines?", [(200, [PIPELINE_RUNNING])]])
    step = verified(
        closing(
            work, repo=str(work), gitlab_client=flaky_gitlab_api(transport), apply=True,
            force=True, pipeline_timeout=1,
        ),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result
    assert result["post-check"]["ok"] is False
    assert result["post-check"]["reason"] == "джобы не прочитаны"
    assert result.get("target-jobs-error") == "джобы не прочитаны"
    assert result["target-pipeline"]["status"] == "running"
    assert "джобы не прочитаны" in result["message"]
    assert "нет джоб" not in result["message"]


def test_post_merge_wait_with_no_successful_read_at_all_marks_the_check_unchecked(work):
    """Target-pipeline polling alternates between network failures and 503 until the deadline
    without ever getting a meaningful response (503 does not count toward the
    network-failure limit and N4 resets the consecutive streak). The post-check did not
    succeed and must not report "ok" with an empty target-pipeline, unlike a successful
    empty read (200 []) which remains "ok" (see test_a_real_outage_after_merge... for
    consecutive-failure exhaustion).
    """
    sha = merged_branch(work)
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [{**MR_OPEN, "sha": sha}])
        .add("GET", "/merge_requests/62", 200, {**MR_OPEN, "sha": sha})
        .add("PUT", "/merge", 200, merged_reply(sha))
        .add("GET", "/jobs", 200, [JOB_OK])
    )
    pipelines_queue = FlakyRoute(
        [(503, {"message": "503"})], breaks={2: network_blip(2), 4: network_blip(4)},
    )
    transport.routes.append(["GET", "/pipelines?", pipelines_queue])
    step = verified(
        closing(
            work, repo=str(work), gitlab_client=flaky_gitlab_api(transport), apply=True,
            force=True, pipeline_timeout=1,
        ),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result
    assert result["post-check"] == {"ok": False, "reason": "ни одного удачного чтения"}
    assert result["target-pipeline"] is None


def test_post_merge_persistent_5xx_with_no_successful_read_marks_the_check_unchecked(work):
    """Same scenario as above, but with continuous 503 responses from start to deadline and no
    network errors: 503s never count toward or exhaust the network-failure limit, so without
    this guard polling would silently pass (P8).
    """
    sha = merged_branch(work)
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [{**MR_OPEN, "sha": sha}])
        .add("GET", "/merge_requests/62", 200, {**MR_OPEN, "sha": sha})
        .add("PUT", "/merge", 200, merged_reply(sha))
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/pipelines?", 503, {"message": "503 Bad Gateway"})
    )
    step = verified(
        closing(
            work, repo=str(work), gitlab_client=flaky_gitlab_api(transport), apply=True,
            force=True, pipeline_timeout=1,
        ),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result
    assert result["post-check"] == {"ok": False, "reason": "ни одного удачного чтения"}
    assert result["target-pipeline"] is None
    assert result["poll-failures"]["server-errors"] > 0


def test_poll_failures_of_both_post_merge_waits_are_combined_not_overwritten(work):
    """Waiting for merge status and waiting for the target-branch pipeline are two sequential,
    independent _poll loops, each with its own poll-failure counter; the final total must
    sum them rather than overwrite one with the other.
    """
    sha = merged_branch(work)
    checking = {**MR_OPEN, "sha": sha, "detailed_merge_status": "checking"}
    green = {**MR_OPEN, "sha": sha, "detailed_merge_status": "mergeable"}
    mr_queue = FlakyRoute([(200, checking), (200, green)], breaks={2: network_blip(2)})
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [{**MR_OPEN, "sha": sha}])
        .add("PUT", "/merge", 200, merged_reply(sha))
        .add("GET", "/jobs", 200, [JOB_OK])
    )
    transport.routes.append(["GET", "/merge_requests/62", mr_queue])
    pipelines_queue = FlakyRoute(
        [(200, [PIPELINE_SUCCESS])], breaks={1: network_blip(11), 2: network_blip(12)}
    )
    transport.routes.append(["GET", "/pipelines?", pipelines_queue])
    step = verified(
        closing(
            work, repo=str(work), gitlab_client=flaky_gitlab_api(transport), apply=True,
            force=True,
        ),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result
    assert result["post-check"]["ok"] is True
    assert result["poll-failures"] == {"total": 3, "max-consecutive": 2}


def test_merged_branch_without_an_mr_is_not_offered_a_new_one(work):
    """Branch is already merged and its MR was closed and deleted with the branch, so no second MR
    should be created. Looking up MRs by branch returns empty, which without checking
    history looks like no MR was ever opened and would plan a duplicate MR with the same
    title.
    """
    merged_branch(work)
    empty = RouteTransport().add("GET", "/merge_requests?", 200, [])
    step = closing(work, repo=str(work), gitlab_transport=empty)

    mr_step = step.step_mr()
    assert mr_step["status"] == "done"
    assert mr_step["already-merged"] is True
    assert "уже влита в master" in mr_step["message"]
    assert "plan" not in mr_step

    merge_step = step.step_merge()
    assert merge_step["status"] == "done"
    assert "уже влита в master" in merge_step["message"]


@pytest.mark.parametrize("has_mr", [False, True])
def test_already_merged_head_warns_about_uncommitted_tracked_files(tmp_path, has_mr):
    work = tmp_path
    git(work, "init", "-qb", BRANCH)
    (work / "handoff.md").write_text("base\n", encoding="utf-8")
    (work / "своё.txt").write_text("base\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "base")
    sha = vcs.local_sha(work, "HEAD")
    git(work, "update-ref", "refs/remotes/origin/master", sha)
    (work / "handoff.md").write_text("unstaged change\n", encoding="utf-8")
    (work / "своё.txt").write_text("staged change\n", encoding="utf-8")
    git(work, "add", "своё.txt")
    (work / "untracked.txt").write_text("new file\n", encoding="utf-8")
    transport = (
        gitlab_routes({**MR_MERGED, "sha": sha})
        if has_mr else RouteTransport().add("GET", "/merge_requests?", 200, [])
    )
    result = closing(work, gitlab_transport=transport).step_mr()

    if has_mr:
        assert result["status"] == "done"
        assert result["tracked-changes"] == 2
        assert "Незакоммиченных отслеживаемых файлов: 2" in result["warning"]
    else:
        assert result["status"] == "blocked"
        assert "already-merged" not in result
        assert result["tracked-changes"] == 2
        assert "Закоммитьте изменения перед созданием MR" in result["message"]
        assert "MR закрыт" not in result["message"]
    assert vcs.local_sha(work, "HEAD") == sha
    assert len(vcs.tracked_changes(work)) == 2


def test_a_second_stage_of_the_same_branch_gets_a_new_mr(work):
    """A second phase of work can happen on the same branch, so a previously merged MR must not
    block a new one. Previously the step reported the old MR as already merged and exited
    without creating a new MR; git history distinguishes the two cases when the branch head
    has advanced ahead of the merged MR and is not in master.
    """
    merged_branch(work)
    (work / "второй-этап.txt").write_text("продолжение\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "второй этап")
    head = vcs.local_sha(work, f"refs/heads/{BRANCH}")
    git(work, "push", "-q", "origin", BRANCH)
    vcs.fetch(work)

    old = {**MR_MERGED, "sha": "0" * 40}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [old])
        .add("GET", "/merge_requests/62", 200, old)
    )
    result = closing(work, repo=str(work), gitlab_transport=transport).step_mr()

    assert result["status"] == "planned"
    assert result["previous-merge-request"]["iid"] == 62
    assert result["merge-request"] is None
    assert any("создать MR" in line for line in result["plan"])
    assert head  # branch head advanced past the merged MR, requiring a new MR


def test_a_new_mr_without_a_title_names_the_merged_one(work):
    """Previous MR for the branch was merged, the branch moved ahead, and --title is missing: the
    failure message must state that a new MR is needed, instead of reading as if no open MR
    was found.
    """
    merged_branch(work)
    (work / "второй-этап.txt").write_text("продолжение\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "второй этап")
    git(work, "push", "-q", "origin", BRANCH)
    vcs.fetch(work)

    old = {**MR_MERGED, "sha": "0" * 40}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [old])
        .add("GET", "/merge_requests/62", 200, old)
    )
    result = closing(
        work, repo=str(work), gitlab_transport=transport, issue="", project="acme/web",
        apply=True,
    ).step_mr()

    assert result["status"] == "failed", result
    assert "MR !62 этой ветки уже слит" in result["message"]
    assert "нужен новый MR" in result["message"] and "--title" in result["message"]


def test_a_merged_branch_that_stayed_put_is_still_done(work):
    """Negative check: while the head matches what was already merged, no second MR is needed."""
    sha = merged_branch(work)
    merged = {**MR_MERGED, "sha": sha}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [merged])
        .add("GET", "/merge_requests/62", 200, merged)
    )
    result = closing(work, repo=str(work), gitlab_transport=transport).step_mr()
    assert result["status"] == "done"
    assert "уже слит" in result["message"]


def test_the_description_reaches_an_existing_mr(work):
    """`--description-file` previously did nothing silently on an open MR: the step saw the
    existing MR, reported ok, and left the description empty.
    """
    import json as jsonlib

    sha = pushed_branch(work)
    empty = {**MR_OPEN, "sha": sha, "description": ""}
    filled = {**empty, "description": "Текст описания\n"}
    note = work.parent / "описание.md"
    note.write_text("Текст описания\n", encoding="utf-8")
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [empty])
        .sequence("GET", "/merge_requests/62", [(200, empty), (200, filled)])
        .add("PUT", "/merge_requests/62", 200, filled)
    )
    result = closing(
        work, repo=str(work), gitlab_transport=transport, apply=True,
        description_file=str(note),
    ).step_mr()

    assert result["status"] == "ok", result
    assert result["description-written"] is True
    sent = [c for c in transport.calls if c["method"] == "PUT"]
    assert len(sent) == 1
    payload = jsonlib.loads(sent[0]["data"])
    assert payload["description"] == "Текст описания\n"
    assert "title" not in payload  # title is already valid - leave it untouched


def test_the_same_description_is_not_written_twice(work):
    """Re-running must not overwrite an existing MR description."""
    sha = pushed_branch(work)
    note = work.parent / "описание.md"
    note.write_text("Текст описания\n", encoding="utf-8")
    same = {**MR_OPEN, "sha": sha, "description": "Текст описания\n"}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [same])
        .add("GET", "/merge_requests/62", 200, same)
    )
    result = closing(
        work, repo=str(work), gitlab_transport=transport, apply=True,
        description_file=str(note),
    ).step_mr()
    assert result["status"] == "ok", result
    assert "description-written" not in result
    assert not transport.made("PUT", "/merge_requests/62")


# -- mr step merges the target branch and must report it -----------------------
#
# When the mr step merges master into the feature branch and pushes a merge commit, the output
# must not just say the MR is open - a pipeline watcher started on the previous sha would wait
# on a pipeline that never runs.


def moved_target(work, name="чужое.txt"):
    """Target branch moved ahead: an upstream commit in master pushed to origin."""
    branch = vcs.current_branch(work)
    git(work, "checkout", "-q", "master")
    (work / name).write_text("правка соседа\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка соседа")
    git(work, "push", "-q", "origin", "master")
    git(work, "checkout", "-q", branch)


def open_mr_routes(sha):
    card = {**MR_OPEN, "sha": sha}
    return (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [card])
        .add("GET", "/merge_requests/62", 200, card)
    )


def test_the_step_says_it_merged_the_target_and_names_the_new_head(work):
    """Summary line names the merged target branch and the new head sha, which callers use to watch
    the resulting pipeline since the previous sha is stale.
    """
    before = pushed_branch(work)
    moved_target(work)

    result = closing(
        work, repo=str(work), gitlab_transport=open_mr_routes(before), apply=True
    ).step_mr()

    head = vcs.local_sha(work, f"refs/heads/{BRANCH}")
    assert result["status"] == "ok", result
    assert result["merged-target"], "отчёт и раньше нёс факт слияния"
    assert result["branch"]["target-merged-in"] is True
    assert head != before, "слияние сдвинуло голову ветки"
    assert "master" in result["message"] and "влит" in result["message"]
    assert head[:8] in result["message"], result["message"]


def test_a_branch_that_already_has_the_target_says_nothing_about_merging(work):
    """Negative check: when nothing was merged, the summary line does not mention a merge."""
    sha = pushed_branch(work)

    result = closing(
        work, repo=str(work), gitlab_transport=open_mr_routes(sha), apply=True
    ).step_mr()

    assert result["status"] == "ok", result
    assert "merged-target" not in result
    assert "влит" not in result["message"]
    assert result["message"] == f"MR !62 открыт: {MR_OPEN['web_url']}"


def test_both_brief_forms_carry_the_merged_target():
    """The target-merge note must appear in both the CLI summary and the compact MCP response,
    since callers read the step line rather than full JSON.
    """
    step = {
        "step": "mr",
        "status": "ok",
        "merge-request": {"iid": 494, "state": "opened", "url": "https://git.example.com/mr/494"},
        "branch": {"local-sha": "60d9c1e8" + "0" * 32, "target-merged-in": True},
        "merged-target": "Merge branch 'master' into feature/заметки",
        "message": "MR !494 открыт: https://git.example.com/mr/494; в ветку влит master, "
        "новая голова 60d9c1e8",
    }
    report = {"ok": True, "mode": "apply", "target": "master", "steps": [step]}

    row = brief.lines(report, "mr-create")[1]
    assert "влит master" in row and "60d9c1e8" in row

    fact = brief.procedure_answer(report, "mr-create")["steps"][0]["fact"]
    assert "влит master" in fact and "60d9c1e8" in fact


def test_a_step_that_merged_nothing_keeps_the_brief_line_as_it_was():
    """Control check: without a merge, the step summary stays unchanged and does not mention the
    target branch.
    """
    step = {
        "step": "mr",
        "status": "ok",
        "merge-request": {"iid": 494, "state": "opened", "url": "https://git.example.com/mr/494"},
        "branch": {"local-sha": "60d9c1e8" + "0" * 32, "target-merged-in": True},
        "message": "MR !494 открыт: https://git.example.com/mr/494",
    }
    report = {"ok": True, "mode": "apply", "target": "master", "steps": [step]}

    assert "влит" not in brief.lines(report, "mr-create")[1]
    assert "влит" not in brief.procedure_answer(report, "mr-create")["steps"][0]["fact"]


def test_the_help_of_mr_create_describes_the_merge_of_the_target():
    """Help text must document that the step merges the target branch and advances the branch head.
    """
    assert "целевую ветку" in commands.MR_CREATE_HELP
    assert "голова" in commands.MR_CREATE_HELP and "sha" in commands.MR_CREATE_HELP


# -- existing MR title ----------------------------------------------------------


def pushed_branch(work, branch=BRANCH):
    """Feature branch already pushed to origin: state before re-running the mr step."""
    git(work, "checkout", "-qb", branch)
    (work / "своё.txt").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    git(work, "push", "-q", "-u", "origin", branch)
    return vcs.local_sha(work, f"refs/heads/{branch}")


def test_the_merge_sends_the_commit_the_pipeline_checked(work):
    """Merge must target the exact head sha verified by the pipeline step. The MR payload's sha
    field can lag after a push or advance before merge, risking merging an untested commit;
    passing the verified commit as the race-protection sha lets GitLab reject the merge if
    the head changed.
    """
    sha = pushed_branch(work)
    stale = {**MR_OPEN, "sha": OLD_SHA, "head_pipeline": PIPELINE_STALE}
    green = {**PIPELINE_SUCCESS, "sha": sha}
    transport = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/pipelines?", 200, [green])
        .add("GET", "/repository/branches", 200, branch_card(sha))
        .add("PUT", "/merge", 200, {**stale, "state": "merged", "merge_commit_sha": "f" * 40})
        .add("GET", "/merge_requests/62", 200, stale)
        .add("GET", "/merge_requests?", 200, [stale])
    )

    report = taskclose.Closing(
        "WEB-33", BRANCH, profile=CONTOUR, repo=str(work),
        gitlab_client=gitlab_api(transport), jira_client=jira_api(jira_routes()),
        apply=True, force=True, sleep=lambda seconds: None,
    ).run(from_step="pipeline")

    pipeline_step = [s for s in report["steps"] if s["step"] == "pipeline"][0]
    assert pipeline_step["status"] == "ok" and pipeline_step["expected-sha"] == sha
    sent = [call for call in transport.calls if call["method"] == "PUT"][0]
    assert sha.encode() in sent["data"]
    # Negative check: the stale sha from the MR payload is not used for race protection.
    assert OLD_SHA.encode() not in sent["data"]


def test_wrong_title_of_an_existing_mr_is_renamed(work):
    """Re-running with a corrected --title must rename the existing MR instead of failing again;
    previously the create path left the existing MR untouched and title validation failed
    identically on every retry.
    """
    import json as jsonlib

    sha = pushed_branch(work)
    wrong = {**MR_OPEN, "title": "Совсем не тот заголовок", "sha": sha}
    fixed = {**MR_OPEN, "title": "WEB-33 Правильный", "sha": sha}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [wrong])
        .sequence("GET", "/merge_requests/62", [(200, wrong), (200, fixed)])
        .add("PUT", "/merge_requests/62", 200, fixed)
    )
    result = closing(
        work,
        repo=str(work),
        gitlab_transport=transport,
        apply=True,
        title="WEB-33 Правильный",
    ).step_mr()
    assert result["status"] == "ok", result
    assert result["renamed-from"] == "Совсем не тот заголовок"
    assert result["merge-request"]["title"] == "WEB-33 Правильный"
    sent = [c for c in transport.calls if c["method"] == "PUT"]
    assert len(sent) == 1
    assert jsonlib.loads(sent[0]["data"])["title"] == "WEB-33 Правильный"


def test_a_title_without_the_key_is_refused_before_anything_is_written(work):
    """The --title value is validated before creating the MR; previously the MR was created first
    and only then rejected with a suggestion to pass --title.
    """
    pushed_branch(work)
    empty = RouteTransport().add("GET", "/merge_requests?", 200, [])
    result = closing(
        work, repo=str(work), gitlab_transport=empty, apply=True, title="Хвост ревизии без ключа"
    ).step_mr()
    assert result["status"] == "blocked"
    assert "--title" in result["message"] and "WEB-33" in result["message"]
    assert not empty.made("POST", "/merge_requests")
    # Dry run reports the same error before --apply is added.
    plan = closing(
        work, repo=str(work),
        gitlab_transport=RouteTransport().add("GET", "/merge_requests?", 200, []),
        title="Хвост ревизии без ключа",
    ).step_mr()
    assert plan["status"] == "blocked" and "plan" not in plan


def test_a_title_with_a_colon_after_the_key_creates_the_mr_and_passes(work):
    """Passing --title without the required space after the issue key previously created the MR,
    reported failed suggesting --title, and blocked until a retry with another --title
    renamed it.
    """
    import json as jsonlib

    sha = pushed_branch(work)
    created = {**MR_OPEN, "iid": 349, "title": "WEB-33: хвост ревизии", "sha": sha}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/merge_requests", 201, created)
        .add("GET", "/merge_requests/349", 200, created)
    )
    result = closing(
        work, repo=str(work), gitlab_transport=transport, apply=True,
        title="WEB-33: хвост ревизии",
    ).step_mr()
    assert result["status"] == "ok", result["message"]
    sent = [call for call in transport.calls if call["method"] == "POST"][0]["data"]
    assert jsonlib.loads(sent)["title"] == "WEB-33: хвост ревизии"


def test_a_title_changed_by_the_server_is_named_as_such(work):
    """When the re-read MR title differs from what was submitted, the error states that directly
    instead of telling the user to pass --title when it was already provided.
    """
    sha = pushed_branch(work)
    created = {**MR_OPEN, "iid": 349, "title": "WEB-33 другой заголовок", "sha": sha}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/merge_requests", 201, created)
        .add("GET", "/merge_requests/349", 200, created)
    )
    result = closing(
        work, repo=str(work), gitlab_transport=transport, apply=True, title="WEB-33 свой",
    ).step_mr()
    assert result["status"] == "failed"
    assert "сохранил MR с заголовком" in result["message"]
    assert "задайте --title" not in result["message"]


def test_dry_run_plans_the_rename_of_a_title_without_the_key(tmp_path):
    """Without --title, an MR title missing the issue key is auto-repaired using the expected title
    from Jira (and only planned during dry run).
    """
    wrong = {**MR_OPEN, "title": "Черновик без ключа"}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [wrong])
        .add("GET", "/merge_requests/62", 200, wrong)
    )
    report = closing(tmp_path, gitlab_transport=transport).run("mr")
    step = report["steps"][-1]
    assert step["status"] == "planned"
    assert any("переименовать MR" in item for item in step["plan"])
    assert not transport.made("PUT", "/merge_requests")


def test_title_that_starts_with_the_key_is_left_alone(tmp_path):
    """Negative check: a title that already contains the issue key is intentional and left
    untouched.
    """
    titled = {**MR_OPEN, "title": "WEB-33 Своя формулировка"}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [titled])
        .add("GET", "/merge_requests/62", 200, titled)
    )
    report = closing(tmp_path, gitlab_transport=transport).run("mr")
    step = report["steps"][-1]
    assert step["status"] == "done"
    assert not transport.made("PUT", "/merge_requests")


# -- run resilience -------------------------------------------------------------


class BrokenPipelines:
    """Pipeline query response that raises an unexpected (non-network) exception."""

    def pop(self, _index=0):
        raise ValueError("неожиданный сбой разбора")

    def __len__(self):
        return 2


def test_merge_survives_an_unexpected_check_crash(work):
    """Any post-check failure after a completed merge keeps the step successful and the run alive;
    previously the run aborted after merge and skipped the jira transition step.
    """
    sha = merged_branch(work)
    transport = merging_transport(sha, pipelines=BrokenPipelines())
    result = verified(
        closing(work, repo=str(work), gitlab_transport=transport, apply=True, force=True), sha
    ).step_merge()
    assert result["status"] == "ok", result
    assert result["post-check"]["ok"] is False
    assert "ValueError" in result["post-check"]["reason"]


def test_run_reports_an_unexpected_step_crash_instead_of_a_traceback(tmp_path):
    """An unexpected exception in a step records status failed in the report instead of losing the
    report.
    """
    step = closing(tmp_path)

    def boom():
        raise ValueError("сломалось")

    step.step_pipeline = boom
    report = step.run("pipeline")
    assert report["ok"] is False
    assert report["stopped-at"] == "pipeline"
    assert "ValueError" in report["steps"][-1]["message"]


def test_git_that_hangs_is_killed_with_its_children(monkeypatch):
    """A hung git subprocess is terminated on timeout together with its entire process tree and
    reports failure. Child processes (such as git-remote-https or a credential helper) hold
    stdout/stderr pipes open, so killing only git leaves pipe reads hanging indefinitely.
    """
    killed = []
    seen = {}

    class Hanging:
        pid = 4242

        def communicate(self, timeout=None):
            if not killed:
                raise subprocess.TimeoutExpired(cmd="git", timeout=timeout)
            return "", ""

    def fake_popen(command, **kwargs):
        seen.update(kwargs)
        return Hanging()

    monkeypatch.setattr(vcs.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(vcs, "_kill_tree", lambda proc: killed.append(proc.pid))
    code, out, err = vcs.run(".", "fetch", "origin", timeout=1)
    assert code == vcs.TIMEOUT_CODE
    assert killed == [4242]
    assert "не уложился" in err
    # Interactive prompts are disabled since no user is present during background runs.
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_unmerged_branch_without_an_mr_still_plans_one(work):
    """Negative check: when the branch is not merged, creating an MR is still proposed."""
    git(work, "checkout", "-qb", "feature/WEB-33")
    (work / "своё.txt").write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    empty = RouteTransport().add("GET", "/merge_requests?", 200, [])
    result = closing(work, repo=str(work), gitlab_transport=empty, title="WEB-33 Проба").step_mr()
    assert result["status"] == "planned"
    assert any("создать MR" in item for item in result["plan"])


def test_the_branch_is_taken_from_the_repository_when_not_given(tmp_path):
    """Branch templates are project-scoped while issue types vary: a bug fix may use a fix branch
    rather than the default template, which previously halted the run on a missing branch.
    """
    import subprocess

    repo = tmp_path / "репо"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "bugfix/WEB-133", str(repo)], check=True, stdin=subprocess.DEVNULL, capture_output=True)

    closing = taskclose.Closing("WEB-133", "", profile=CONTOUR, repo=str(repo))

    assert closing.branch == "bugfix/WEB-133"
    assert closing.branch_source == "текущая ветка репозитория"


def test_the_named_branch_wins_over_the_repository(tmp_path):
    import subprocess

    repo = tmp_path / "репо"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "bugfix/WEB-133", str(repo)], check=True, stdin=subprocess.DEVNULL, capture_output=True)

    closing = taskclose.Closing(
        "WEB-133", "feature/WEB-133", profile=CONTOUR, repo=str(repo),
    )

    assert closing.branch == "feature/WEB-133"
    assert closing.branch_source == "аргумент --branch"


def test_a_foreign_current_branch_leaves_the_template(tmp_path):
    """Negative check: master or another issue's branch does not override the branch template."""
    import subprocess

    repo = tmp_path / "репо"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True, stdin=subprocess.DEVNULL, capture_output=True)

    closing = taskclose.Closing("WEB-133", "", profile=CONTOUR, repo=str(repo))

    assert closing.branch == "feature/WEB-133"
    assert closing.branch_source == "шаблон проекта"


def test_a_bug_defaults_to_bugfix_when_the_repository_is_on_master(tmp_path):
    jira_server = ProcessJira(bug("Закрыт"))
    report = closing(
        tmp_path, branch="", issue="WEB-310", profile=web_of_the_default_profile(),
        jira_transport=jira_server,
    ).run("jira")
    assert report["ok"] is True
    assert report["branch"] == "bugfix/WEB-310"


@pytest.mark.parametrize(
    ("current_branch", "issue_key", "expected_use_head"),
    [
        ("bugfix/WEB-519-WEB-520-WEB-521", "WEB-519", True),
        ("bugfix/WEB-519-WEB-520-WEB-521", "WEB-520", True),
        ("bugfix/WEB-519-WEB-520-WEB-521", "WEB-521", True),
        ("feature/WEB-519-fix-cache", "WEB-519", True),
        ("WEB-519-hotfix", "WEB-519", True),
        ("feature/WEB-519_refactor", "WEB-519", True),
        ("bugfix/web-519-web-520", "WEB-519", True),
        # Partial key prefixes and foreign project prefixes must not match.
        ("bugfix/WEB-519-WEB-520-WEB-521", "WEB-51", False),
        ("bugfix/WEB-519-WEB-520-WEB-521", "WEB-52", False),
        ("bugfix/WEB-5190", "WEB-519", False),
        ("bugfix/WEB-519a", "WEB-519", False),
        ("bugfix/MYWEB-519", "WEB-519", False),
        ("bugfix/MY_WEB-519", "WEB-519", False),
        ("bugfix/WEB-999", "WEB-519", False),
    ],
)
def test_compound_branch_matching_respects_issue_key_boundaries(
    tmp_path, current_branch, issue_key, expected_use_head
):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", current_branch, str(repo)],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )

    run = taskclose.Closing(issue_key, "", profile=CONTOUR, repo=str(repo))

    if expected_use_head:
        assert run.branch == current_branch
        assert run.branch_source == "текущая ветка репозитория"
    else:
        assert run.branch == f"feature/{issue_key}"
        assert run.branch_source == "шаблон проекта"


def test_detached_head_falls_back_to_branch_template(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "bugfix/WEB-519-WEB-520", str(repo)],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test"],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    (repo / "note.txt").write_text("init\n", encoding="utf-8", newline="\n")
    subprocess.run(
        ["git", "-C", str(repo), "add", "."],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "init"],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "checkout", "-q", "--detach"],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )

    run = taskclose.Closing("WEB-519", "", profile=CONTOUR, repo=str(repo))

    assert run.branch == "feature/WEB-519"
    assert run.branch_source == "шаблон проекта"


def test_explicit_branch_overrides_compound_current_branch(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "bugfix/WEB-519-WEB-520-WEB-521", str(repo)],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )

    run = taskclose.Closing("WEB-519", "hotfix/WEB-519", profile=CONTOUR, repo=str(repo))

    assert run.branch == "hotfix/WEB-519"
    assert run.branch_source == "аргумент --branch"


def test_bug_issue_keeps_compound_current_branch_without_overwriting(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "bugfix/WEB-519-WEB-520-WEB-521", str(repo)],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    jira_server = ProcessJira(bug("Закрыт", key="WEB-519"))
    report = closing(
        repo,
        branch="",
        issue="WEB-519",
        repo=str(repo),
        profile=web_of_the_default_profile(),
        jira_transport=jira_server,
    ).run("jira")

    assert report["ok"] is True, report
    assert report["branch"] == "bugfix/WEB-519-WEB-520-WEB-521"
    assert report["branch-source"] == "текущая ветка репозитория"


# -- draft MRs: --ready flag ----------------------------------------------------
#
# Previously, MRs opened with mr-create --draft could not be un-drafted by the merge flow. The
# GitLab REST API has no writable draft field on MR updates: the draft flag is controlled via
# the title prefix, while the GitLab 19 MR payload exposes it as draft.


def draft_card(card: dict) -> dict:
    """Draft MR payload as returned by GitLab 19: draft prefix in title and draft=true."""
    return {
        **card,
        "title": "Draft: " + card["title"],
        "draft": True,
        "detailed_merge_status": "draft_status",
    }


def ready_card(card: dict) -> dict:
    """Same MR payload after removing draft status: clean title and draft=false."""
    return {**card, "draft": False, "detailed_merge_status": "mergeable"}


def draft_transport(head, *, after=None):
    """Issueless branch with a draft MR (ID 369): green head pipeline, title edit, and merge.
    `after` is the payload returned after the title update (non-draft by default); the merge
    route must be registered first because the stub matches the first substring hit and
    "/merge_requests/369" is also a prefix of the merge URL.
    """
    pipeline = {**PIPELINE_SUCCESS, "sha": head}
    opened = {
        **MR_OPEN,
        "iid": 369,
        "sha": head,
        "source_branch": CHORE_BRANCH,
        "title": "Доки: архитектура очереди",
        "head_pipeline": pipeline,
    }
    draft = draft_card(opened)
    return (
        RouteTransport()
        .add("PUT", "/369/merge", 200, {**opened, "state": "merged", "merge_commit_sha": head})
        .add("PUT", "/merge_requests/369", 200, after or ready_card(opened))
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/pipelines?", 200, [pipeline])
        .add("GET", "/repository/branches", 200, branch_card(head, CHORE_BRANCH))
        .sequence("GET", "/merge_requests/369", [(200, draft), (200, after or ready_card(opened))])
        .add("GET", "/merge_requests?", 200, [draft])
    )


def test_a_draft_stops_the_merge_and_names_the_command_with_ready(tmp_path):
    """Without --ready, merging a draft MR stops and suggests the exact command with --ready."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    for apply in (False, True):
        transport = draft_transport(HEAD_SHA)
        report = taskclose.mr_create(
            CHORE_BRANCH,
            profile=CONTOUR,
            repo=str(tmp_path),
            project="4242",
            from_step="merge",
            apply=apply,
            merge=True,
            force=True,
            gitlab_client=gitlab_api(transport),
            sleep=lambda seconds: None,
        )
        step = report["steps"][-1]
        assert step["status"] == "blocked", step
        assert "черновиком" in step["message"] and "--ready" in step["message"]
        assert step["needs"] == "--apply --merge --force --ready"
        args = rerun_args(report["next"], "mr-create")
        assert (args.from_step, args.apply, args.merge, args.force, args.ready) == (
            "merge", True, True, True, True
        )
        # Neither title update nor merge runs: draft status is only cleared when --ready is
        # given.
        assert not [call for call in transport.calls if call["method"] == "PUT"]


def test_ready_removes_the_mark_and_then_merges(work):
    head = pushed_branch(work, CHORE_BRANCH)
    transport = draft_transport(head)
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        from_step="merge",
        apply=True,
        merge=True,
        force=True,
        ready=True,
        gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )
    step = report["steps"][-1]
    assert report["ok"] is True, report["summary"]
    assert step["draft-change"] == {"from": True, "to": False}
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    # Update the title without the draft prefix first, then merge - sending only title in the
    # update payload.
    assert [call["url"].rsplit("/", 1)[-1] for call in puts] == ["369", "merge"]
    assert json.loads(puts[0]["data"]) == {"title": "Доки: архитектура очереди"}
    assert head.encode() in puts[1]["data"]


def test_a_dry_run_with_ready_plans_the_removal_and_writes_nothing(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    transport = draft_transport(HEAD_SHA)
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(tmp_path),
        project="4242",
        from_step="merge",
        merge=True,
        ready=True,
        gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )
    step = report["steps"][-1]
    assert step["status"] == "planned", step
    assert "снять пометку" in step["message"]
    assert "\"Draft: Доки: архитектура очереди\" -> \"Доки: архитектура очереди\"" in step["message"]
    assert report["next"] == "повторить с --apply --merge --force --ready"
    assert not [call for call in transport.calls if call["method"] == "PUT"]


def test_a_server_that_keeps_the_mark_fails_the_step_before_merging(work):
    """If the server still reports the MR as draft after the title update, abort without merging.
    """
    head = pushed_branch(work, CHORE_BRANCH)
    stubborn = {
        **draft_card({**MR_OPEN, "iid": 369, "sha": head, "title": "Доки: архитектура очереди"}),
        "title": "Доки: архитектура очереди",
    }
    transport = draft_transport(head, after=stubborn)
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        from_step="merge",
        apply=True,
        merge=True,
        force=True,
        ready=True,
        gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )
    step = report["steps"][-1]
    assert step["status"] == "failed" and "оставил MR !369 черновиком" in step["message"]
    assert not transport.made("PUT", "/369/merge")


def test_the_mr_step_with_ready_only_removes_the_mark(work):
    """--step mr --ready --apply clears the draft status and does nothing else."""
    head = pushed_branch(work, CHORE_BRANCH)
    transport = draft_transport(head)
    report = taskclose.mr_create(
        CHORE_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        step="mr",
        apply=True,
        ready=True,
        gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )
    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert step["draft-change"] == {"from": True, "to": False}
    assert "пометка черновика снята" in step["message"]
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    assert len(puts) == 1 and json.loads(puts[0]["data"]) == {"title": "Доки: архитектура очереди"}


def test_the_plan_of_ready_over_a_moved_target_names_the_way_without_merging(work):
    """When master advances while a draft pipeline is running, the mr step with --ready will first
    merge master and re-trigger the pipeline; the dry-run plan states this upfront and
    mentions how to skip the merge before applying any changes.
    """
    head = pushed_branch(work)
    moved_target(work)
    vcs.fetch(work)
    card = draft_card({**MR_OPEN, "sha": head})
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [card])
        .add("GET", "/merge_requests/62", 200, card)
    )
    report = taskclose.mr_create(
        BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        step="mr",
        ready=True,
        gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )
    step = report["steps"][-1]
    assert step["status"] == "planned", step
    assert step["plan"][0] == "влить master в ветку задачи"
    assert "mr-update 62 --ready --apply" in step["message"]
    assert not [call for call in transport.calls if call["method"] != "GET"]


def test_a_title_without_the_mark_no_longer_removes_it_silently(tmp_path):
    """Explicit --title without a prefix used to strip the draft marker silently, making the MR
    ready to merge.

    Titles are now compared without prefixes, and the draft status changes only via --ready.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    plans = {}
    for ready in (False, True):
        report = taskclose.mr_create(
            BRANCH,
            profile=CONTOUR,
            repo=str(tmp_path),
            project="4242",
            title=MR_OPEN["title"],
            step="mr",
            ready=ready,
            gitlab_client=gitlab_api(gitlab_routes(draft_card(MR_OPEN))),
            sleep=lambda seconds: None,
        )
        plans[ready] = report["steps"][-1]
    assert plans[False]["status"] == "done", plans[False]
    assert "черновик: снять пометку – ключ --ready" in plans[False]["message"]
    assert plans[True]["status"] == "planned"
    assert plans[True]["plan"] == [
        f"снять пометку черновика с MR !62: \"Draft: {MR_OPEN['title']}\" -> \"{MR_OPEN['title']}\""
    ]


def test_ready_and_a_mark_asked_for_at_once_are_refused():
    with pytest.raises(ConfigError, match="--draft"):
        taskclose.mr_create(BRANCH, profile=CONTOUR, draft=True, ready=True)
    with pytest.raises(ConfigError, match="--title"):
        taskclose.mr_create(BRANCH, profile=CONTOUR, ready=True, title="[Draft] Тема")
    with pytest.raises(ConfigError, match="--title"):
        taskclose.close("WEB-33", profile=CONTOUR, ready=True, title="Draft: WEB-33 Тема")
    # Draft still cannot be combined with merge, and the error names the alternative.
    with pytest.raises(ConfigError, match="--ready"):
        taskclose.mr_create(BRANCH, profile=CONTOUR, draft=True, merge=True, force=True)


def test_the_merge_hint_of_a_green_draft_carries_ready():
    report = {
        "steps": [
            {"step": "issue", "status": "skip"},
            {"step": "mr", "status": "done"},
            {"step": "pipeline", "status": "done"},
        ]
    }
    given = dict(
        apply=False,
        force=False,
        available=taskclose.MR_STEPS,
        wanted=taskclose.MR_STEPS[:2],
        command=f"devflowctl mr-create --source {CHORE_BRANCH}",
        merge_key="--merge",
    )
    hint = taskclose.next_hint(report, draft=True, **given)
    assert "черновик" in hint
    assert hint.endswith(f"{CHORE_BRANCH} --from-step merge --apply --merge --force --ready")
    words = shlex.split(hint.split("слить – ", 1)[1])
    assert cli.build_parser().parse_args(words[1:]).ready is True
    # Negative control: a regular MR has no draft flag in the command.
    assert "--ready" not in taskclose.next_hint(report, **given)


def test_task_close_takes_ready_too(tmp_path):
    """An MR opened with mr-create --draft --issue is closed by task-close, so it needs the flag
    too.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    report = taskclose.close(
        "WEB-33",
        profile=CONTOUR,
        repo=str(tmp_path),
        step="merge",
        ready=True,
        gitlab_client=gitlab_api(gitlab_routes(draft_card(MR_OPEN))),
        jira_client=jira_api(jira_routes(ISSUE_TODO)),
        sleep=lambda seconds: None,
    )
    step = report["steps"][-1]
    assert step["status"] == "planned" and "снять пометку" in step["message"]
    assert step["needs"] == "--apply --force --ready"


# -- waiting on peers: "MR merged" and "target branch idle" ------------------
#
# Concurrent work: only one session merges into master at a time. Wait for a peer to merge our
# MR before closing the issue, or wait for the target branch to become idle after a peer's merge
# before starting ours. Both waits reuse _poll like pipeline polling: a single transient network
# error does not abort, while auth failure fails immediately.

ME = {"id": 7, "username": "alice", "name": "Иванов Алексей"}
OTHER = {"id": 9, "username": "sidorov", "name": "Сидоров Пётр"}
MERGED_AT = "2026-09-17T21:15:42.000+03:00"
MR_MERGED_BY_OTHER = {**MR_MERGED, "merge_user": OTHER, "merged_at": MERGED_AT}
# A peer's open MR targeting the same branch blocks the merge.
MR_OF_NEIGHBOUR = {
    **MR_OPEN,
    "iid": 70,
    "title": "WEB-40 тема соседа",
    "source_branch": "feature/WEB-40",
    "web_url": "https://git.example.com/acme/web/-/merge_requests/70",
}
# Target-branch pipeline: ref is the branch name, not refs/merge-requests/<iid>/head.
TARGET_PIPELINE_RUNNING = {**PIPELINE_RUNNING, "id": 165950, "ref": "master"}
TARGET_PIPELINE_SUCCESS = {**PIPELINE_SUCCESS, "id": 165950, "ref": "master"}


def wait_replies(given, default):
    """Route response queue: a list of pairs or a FlakyRoute, which list() cannot consume."""
    if given is None:
        return default
    return given if isinstance(given, FlakyRoute) else list(given) or default


def merge_request_connection(items, cursor=None):
    return {
        "pageInfo": {"hasNextPage": bool(cursor), "endCursor": cursor},
        "nodes": [
            {
                "iid": str(item["iid"]), "title": item["title"], "webUrl": item["web_url"],
                "sourceBranch": item["source_branch"],
                "sourceProject": {"fullPath": item.get("source_project_path", "acme/web")},
                "draft": item.get("draft", False),
                "mergeOngoing": item.get("merge_ongoing", False),
                "autoMergeEnabled": item.get("auto_merge_enabled", False),
            }
            for item in items
        ],
    }


def wait_routes(*, mr_replies=None, opened=(), locked=(), pipelines=None, active=None,
                child=(), graphql=None, user=ME):
    """Wait routes with dedicated responses for running pipelines."""
    transport = RouteTransport()
    for status, rows in (active or {}).items():
        transport.add("GET", f"status={status}", 200, rows)
    transport.add("GET", "status=", 200, [])
    transport.add("GET", "source=parent_pipeline", 200, list(child))
    transport.routes.append(["GET", "/pipelines?", wait_replies(pipelines, [(200, [])])])
    transport.sequence("POST", "/api/graphql", graphql or [(200, {"data": {"project": {
        "opened": merge_request_connection(opened),
        "locked": merge_request_connection(locked),
    }}})])
    transport.add("GET", "source_branch=", 200, [MR_OPEN])
    if user is not None:
        transport.add("GET", "/user", 200, user)
    transport.routes.append(
        ["GET", "/merge_requests/62", wait_replies(mr_replies, [(200, MR_OPEN)])]
    )
    transport.add("GET", "/projects/4242", 200, {"path_with_namespace": "acme/web"})
    return transport


def waiting(tmp_path, until, *, transport=None, client=None, **kwargs):
    """Run wait through the shared CLI/MCP entry point taskclose.wait().

    Sleep and clock are stubbed together (FakeClock) so sleep advances virtual time. A no-op
    sleep alone leaves real time frozen, causing unmet waits to spin for the full 45-minute
    default timeout. Pass clock (e.g. NappingClock) to override.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    clock = kwargs.pop("clock", None) or FakeClock()
    return taskclose.wait(
        until,
        profile=kwargs.pop("profile", CONTOUR),
        issue=kwargs.pop("issue", "WEB-33"),
        branch=kwargs.pop("branch", BRANCH),
        repo=str(tmp_path),
        gitlab_client=client or gitlab_api(transport if transport is not None else wait_routes()),
        sleep=clock.sleep,
        clock=clock,
        **kwargs,
    )


def wait_step(report: dict) -> dict:
    return report["steps"][-1]


def test_an_unknown_wait_is_refused_with_the_list(tmp_path):
    with pytest.raises(ConfigError) as error:
        waiting(tmp_path, "пайплайн")
    assert "merged" in str(error.value) and "target-free" in str(error.value)


# -- "MR влит" -------------------------------------------------------------------


def test_waiting_for_the_merge_ends_when_someone_else_merges_it(tmp_path):
    """Primary case: a peer merges the MR and wait reports the completion."""
    transport = wait_routes(mr_replies=[(200, MR_OPEN), (200, MR_MERGED_BY_OTHER)])
    report = waiting(tmp_path, "merged", transport=transport, pipeline_timeout=60)

    step = wait_step(report)
    assert report["ok"] is True
    assert step["status"] == "ok"
    assert step["merged-by"] == {"username": "sidorov", "name": "Сидоров Пётр"}
    assert step["merged-at"] == MERGED_AT
    assert step["mine"] is False
    assert step["already"] is False
    assert "Сидоров Пётр" in step["message"] and "sidorov" in step["message"]


@pytest.mark.parametrize("brief_report", [False, True], ids=["full", "brief"])
def test_waiting_for_the_merge_names_the_project_bot_matching_the_token(tmp_path, brief_report):
    project_bot = {
        "id": 18,
        "username": "project_99_bot_a9b2c0e14d7f8305",
        "name": "Бот слияния",
        "bot": True,
    }
    merged = {**MR_MERGED, "merge_user": project_bot, "merged_at": MERGED_AT}
    transport = wait_routes(mr_replies=[(200, MR_OPEN), (200, merged)], user=project_bot)
    report = waiting(tmp_path, "merged", transport=transport, pipeline_timeout=60)

    step = wait_step(report)
    assert step["status"] == "ok"
    assert step["mine"] is True
    message = brief.text(report, "wait") if brief_report else step["message"]
    assert project_bot["username"] in message


def test_waiting_for_the_merge_is_done_at_once_when_it_is_already_merged(tmp_path):
    """MR merged before waiting starts counts as already done, not waited for."""
    transport = wait_routes(mr_replies=[(200, MR_MERGED_BY_OTHER)])
    report = waiting(tmp_path, "merged", transport=transport)

    step = wait_step(report)
    assert step["status"] == "done"
    assert step["already"] is True
    assert step["waited"] == 0


def test_waiting_for_the_merge_says_so_when_gitlab_does_not_name_the_merger(tmp_path):
    """Older GitLab omits merge_user; still succeeds without fabricating a user."""
    transport = wait_routes(mr_replies=[(200, MR_MERGED)])
    report = waiting(tmp_path, "merged", transport=transport)

    step = wait_step(report)
    assert step["status"] == "done"
    assert step.get("merged-by") is None
    assert step["mine"] is None
    assert "не назвал" in step["message"]


def test_waiting_for_the_merge_times_out_and_names_the_state(tmp_path):
    """Timeout reached while MR is still open: report states current status and elapsed time."""
    transport = wait_routes(mr_replies=[(200, MR_OPEN)])
    report = waiting(tmp_path, "merged", transport=transport, pipeline_timeout=0)

    step = wait_step(report)
    assert report["ok"] is False
    assert step["status"] == "timeout"
    assert "opened" in step["message"]
    assert "MR !62" in step["message"]


def test_waiting_for_the_merge_is_blocked_without_an_mr(tmp_path):
    """No MR exists for the branch: nothing to wait for, and not a timeout."""
    transport = RouteTransport().add("GET", "source_branch=", 200, [])
    report = waiting(tmp_path, "merged", transport=transport)

    step = wait_step(report)
    assert step["status"] == "blocked"
    assert BRANCH in step["message"]


def test_waiting_for_the_merge_refuses_at_once_when_access_is_denied(tmp_path):
    """401 is not retried: wait fails immediately without waiting for timeout."""
    transport = RouteTransport().add("GET", "source_branch=", 401, {"message": "401 Unauthorized"})
    report = waiting(tmp_path, "merged", transport=transport, pipeline_timeout=600)

    step = wait_step(report)
    assert report["ok"] is False
    assert step["status"] == "failed"
    assert "401" in step["message"]


def test_waiting_for_the_merge_stops_when_poll_failures_run_out(tmp_path):
    """Persistent network outage: wait aborts before timeout and reports the failure."""
    routes = FlakyRoute(
        [(200, MR_OPEN)],
        breaks={2: network_blip(2), 3: network_blip(3), 4: network_blip(4)},
    )
    transport = wait_routes(mr_replies=routes)
    report = waiting(
        tmp_path, "merged", client=flaky_gitlab_api(transport),
        pipeline_timeout=600, poll_failures=3,
    )

    step = wait_step(report)
    assert step["status"] == "timeout"
    assert "сбоев опроса подряд" in step["message"]
    assert step["poll-failures"]["total"] == 3


# -- "целевая ветка свободна" -----------------------------------------------------


def test_the_target_is_free_when_nothing_holds_it(tmp_path):
    transport = wait_routes(pipelines=[(200, [TARGET_PIPELINE_SUCCESS])], opened=[])
    report = waiting(tmp_path, "target-free", transport=transport)

    step = wait_step(report)
    assert report["ok"] is True
    assert step["status"] == "ok"
    assert step["open-merge-requests"] == []
    assert "master" in step["message"] and "свободна" in step["message"]


def test_the_target_wait_ends_when_the_running_pipeline_finishes(tmp_path):
    """Target-branch pipeline is running: wait for it rather than timing out."""
    transport = wait_routes(
        pipelines=[(200, [TARGET_PIPELINE_RUNNING]), (200, [TARGET_PIPELINE_SUCCESS])],
        opened=[],
    )
    report = waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=60)

    step = wait_step(report)
    assert step["status"] == "ok"
    assert step["ticks"] >= 1


def test_the_target_wait_does_not_count_our_own_merge_request(tmp_path):
    """Own MR targeting master is not a blocker; treating it as busy would always time out."""
    own = {**MR_OPEN, "merge_ongoing": True}
    transport = wait_routes(pipelines=[(200, [])], opened=[own])
    report = waiting(tmp_path, "target-free", transport=transport)

    step = wait_step(report)
    assert step["status"] == "ok"
    assert step["own-merge-request"] == 62
    assert step["open-merge-requests"] == []


def test_a_draft_merge_request_does_not_hold_the_target(tmp_path):
    """GitLab will not merge a draft MR, so it does not occupy the merge queue. Drafts meant for
    review can stay open for days and must not block the wait, though they remain visible in
    the report via drafts.
    """
    draft = {
        **MR_OF_NEIGHBOUR,
        "iid": 71,
        "title": "Draft: WEB-41 тема на чтение",
        "draft": True,
        "source_branch": "feature/WEB-41",
    }
    transport = wait_routes(pipelines=[(200, [])], opened=[draft, MR_OPEN])
    # Zero timeout performs a single check: any blocker times out immediately instead of waiting
    # 45 minutes.
    report = waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=0)

    step = wait_step(report)
    assert step["status"] == "ok", step
    assert step["open-merge-requests"] == []
    assert [item["iid"] for item in step["drafts"]] == [71]
    # A peer's MR holds the wait while its merge is already in progress.
    merging = {**MR_OF_NEIGHBOUR, "merge_ongoing": True}
    transport = wait_routes(pipelines=[(200, [])], opened=[draft, merging, MR_OPEN])
    step = wait_step(waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=0))
    assert step["status"] == "timeout"
    assert "!70" in step["message"] and "!71" not in step["message"]


def test_the_target_wait_times_out_and_names_what_holds_the_branch(tmp_path):
    merging = {**MR_OF_NEIGHBOUR, "merge_ongoing": True}
    transport = wait_routes(
        pipelines=[(200, [TARGET_PIPELINE_RUNNING])], opened=[merging, MR_OPEN],
    )
    report = waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=0)

    step = wait_step(report)
    assert report["ok"] is False
    assert step["status"] == "timeout"
    assert "165950" in step["message"]
    assert "!70" in step["message"]
    assert [item["iid"] for item in step["open-merge-requests"]] == [70]
    assert step["target-pipeline"]["id"] == 165950


def test_target_free_ignores_a_green_idle_merge_request(tmp_path):
    idle = {
        **MR_OF_NEIGHBOUR, "detailed_merge_status": "mergeable",
        "head_pipeline": {"status": "success"}, "auto_merge_enabled": False,
    }
    transport = wait_routes(pipelines=[(200, [TARGET_PIPELINE_SUCCESS])], opened=[idle])
    step = wait_step(waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=0))
    assert step["status"] == "ok"
    assert [mr["iid"] for mr in step["open-merge-requests"]] == [70]
    assert step["active-merge-requests"] == []


@pytest.mark.parametrize("mode", ["merge_ongoing", "auto_merge_enabled", "locked"])
def test_target_free_waits_for_active_merge_request(tmp_path, mode):
    mr = {**MR_OF_NEIGHBOUR, mode: True}
    transport = wait_routes(**({"locked": [mr]} if mode == "locked" else {"opened": [mr]}))
    step = wait_step(waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=0))
    assert step["status"] == "timeout"
    assert [mr["iid"] for mr in step["active-merge-requests"]] == [70]


@pytest.mark.parametrize("status", [
    "running", "pending", "waiting_for_resource", "canceling", "created",
    "scheduled", "preparing", "waiting_for_callback",
])
def test_target_free_waits_for_an_older_active_pipeline(tmp_path, status):
    older = {**TARGET_PIPELINE_RUNNING, "id": 165944, "status": status}
    transport = wait_routes(
        pipelines=[(200, [TARGET_PIPELINE_SUCCESS])], active={status: [older]},
    )
    step = wait_step(waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=0))
    assert step["status"] == "timeout"
    assert step["target-pipeline"]["id"] == 165944


def test_target_free_waits_for_an_active_child_pipeline(tmp_path):
    child = {**TARGET_PIPELINE_RUNNING, "id": 165944, "source": "parent_pipeline"}
    transport = wait_routes(pipelines=[(200, [TARGET_PIPELINE_SUCCESS])], child=[child])
    step = wait_step(waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=0))
    assert step["status"] == "timeout"
    assert step["target-pipeline"]["id"] == 165944


def test_target_free_waits_for_a_fork_with_the_same_source_branch(tmp_path):
    mr = {**MR_OPEN, "merge_ongoing": True, "source_project_path": "other/web-portal"}
    transport = wait_routes(opened=[mr])
    step = wait_step(waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=0))
    assert step["status"] == "timeout"
    assert step["own-merge-request"] is None
    assert [item["iid"] for item in step["active-merge-requests"]] == [62]


def test_target_free_does_not_hide_a_graphql_error(tmp_path):
    transport = wait_routes(graphql=[(200, {
        "data": {"project": None}, "errors": [{"message": "Merge request list unavailable"}],
    })])
    step = wait_step(waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=0))
    assert step["status"] == "failed"
    assert "GraphQL" in step["message"]


def test_target_free_polls_until_the_merge_finishes(tmp_path):
    mr = {**MR_OF_NEIGHBOUR, "merge_ongoing": True}
    transport = wait_routes(graphql=[
        (200, {"data": {"project": {
            "opened": merge_request_connection([mr]),
            "locked": merge_request_connection([]),
        }}}),
        (503, {"message": "Service unavailable"}),
        (200, {"data": {"project": {
            "opened": merge_request_connection([]),
            "locked": merge_request_connection([]),
        }}}),
    ])
    step = wait_step(waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=60))
    assert step["status"] == "ok"
    assert step["ticks"] == 2
    assert step["active-merge-requests"] == []


def test_target_free_reads_the_second_page_of_merge_requests(tmp_path):
    idle = MR_OF_NEIGHBOUR
    busy = {**idle, "iid": 71, "merge_ongoing": True}
    transport = wait_routes(graphql=[
        (200, {"data": {"project": {
            "opened": merge_request_connection([idle], "next"),
            "locked": merge_request_connection([]),
        }}}),
        (200, {"data": {"project": {"opened": merge_request_connection([busy])}}}),
    ])
    step = wait_step(waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=0))
    assert step["status"] == "timeout"
    assert [mr["iid"] for mr in step["active-merge-requests"]] == [71]
    calls = [call for call in transport.calls if call["url"].endswith("/api/graphql")]
    assert json.loads(calls[1]["data"])["variables"]["openedAfter"] == "next"


def test_the_target_wait_refuses_at_once_when_access_is_denied(tmp_path):
    transport = wait_routes(pipelines=[(403, {"message": "403 Forbidden"})])
    report = waiting(tmp_path, "target-free", transport=transport, pipeline_timeout=600)

    step = wait_step(report)
    assert step["status"] == "failed"
    assert "403" in step["message"]


def test_the_target_wait_stops_when_poll_failures_run_out(tmp_path):
    routes = FlakyRoute(
        [(200, [TARGET_PIPELINE_RUNNING])],
        breaks={2: network_blip(2), 3: network_blip(3), 4: network_blip(4)},
    )
    transport = wait_routes(pipelines=routes, opened=[])
    report = waiting(
        tmp_path, "target-free", client=flaky_gitlab_api(transport),
        pipeline_timeout=600, poll_failures=3,
    )

    step = wait_step(report)
    assert step["status"] == "timeout"
    assert "сбоев опроса подряд" in step["message"]
    assert step["poll-failures"]["total"] == 3


def test_an_unmet_wait_without_a_limit_fails_at_once(tmp_path):
    """waiting() stubs sleep together with the clock. With a real clock, a no-op sleep would spin
    for the full 45-minute default timeout on unmet conditions; with a fake clock, the same
    limit finishes in 180 poll ticks.
    """
    transport = wait_routes(pipelines=[(200, [TARGET_PIPELINE_RUNNING])], opened=[])
    step = wait_step(waiting(tmp_path, "target-free", transport=transport))

    assert step["status"] == "timeout"
    assert step["waited"] == taskclose.DEFAULT_PIPELINE_TIMEOUT
    assert step["ticks"] == taskclose.DEFAULT_PIPELINE_TIMEOUT // taskclose.DEFAULT_POLL


# -- both surfaces ----------------------------------------------------------------


def test_the_wait_command_is_declared_for_both_surfaces():
    """The command is declared once and exposed to both CLI and MCP (not filtered out by mcp_only),
    and the wait option lists all target types plus --pipeline.
    """
    spec = next(item for item in commands.SPECS if item.name == "wait")
    assert spec in commands.specs(mcp_only=True)
    until = next(option for option in spec.arguments if option.dest == "until")
    assert until.required is False
    assert set(until.choices) == set(taskclose.WAIT_KINDS)
    pipeline = next(option for option in spec.arguments if option.dest == "pipeline")
    assert pipeline.type is int and pipeline.required is False


def test_the_wait_command_parses_its_keys():
    parsed = cli.build_parser().parse_args(
        ["wait", "--until", "target-free", "--target", "master", "--pipeline-timeout", "30"]
    )
    assert parsed.until == "target-free"
    assert parsed.pipeline_timeout == 30


# -- actual wait duration of the pipeline step ------------------------------------
#
# Previously, the pipeline step judged whether it waited by checking if the pipeline ID changed,
# so waiting on an already-started pipeline reported "already ready" even after a long wait.
# Track actual elapsed wait time instead.


class FakeClock:
    """Pair the run's clock and sleep so sleeping advances virtual time.

    Wait duration uses Closing.clock, so both must be stubbed together; otherwise a stubbed
    sleep would measure zero elapsed real time.
    """

    def __init__(self, start: float = 1000.0):
        self.now = float(start)
        self.slept = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def fake_direct_procedure_clocks(monkeypatch):
    """All direct close and mr_create helpers pair clock and sleep just like waiting."""

    def paired(call):
        def wrapped(*args, **kwargs):
            if "clock" in kwargs:
                return call(*args, **kwargs)
            clock = FakeClock()
            given_sleep = kwargs.pop("sleep", lambda seconds: None)

            def sleep(seconds):
                given_sleep(seconds)
                clock.sleep(seconds)

            return call(*args, sleep=sleep, clock=clock, **kwargs)

        return wrapped

    monkeypatch.setattr(taskclose, "close", paired(taskclose.close))
    monkeypatch.setattr(taskclose, "mr_create", paired(taskclose.mr_create))


# Same pipeline that was running on entry now passed; ID did not change, which ID-only checks
# mistook for already ready.
PIPELINE_SAME_RUN_GREEN = {**PIPELINE_RUNNING, "status": "success"}
MR_SAME_RUN_GREEN = {**MR_OPEN, "head_pipeline": PIPELINE_SAME_RUN_GREEN}


def pipeline_step(tmp_path, mr_replies, *, pipelines=(), clock=None, **kwargs):
    """Run the pipeline step under --apply against queued MR responses and a stub clock.

    Commit pipeline lookup handles stale head_pipeline: an empty list means no pipeline for
    HEAD is visible yet. Pass clock (e.g. NappingClock); defaults to FakeClock.
    """
    clock = clock or FakeClock()
    transport = flaky_pipeline_routes(list(mr_replies))
    transport.add("GET", "/pipelines?", 200, list(pipelines))
    report = closing(
        tmp_path,
        gitlab_transport=transport,
        apply=True,
        sleep=clock.sleep,
        clock=clock,
        **kwargs,
    ).run("pipeline")
    return report["steps"][-1], clock


def test_a_run_that_was_ready_before_the_step_says_so_and_counts_no_waiting(tmp_path):
    """Zero wait: a passing pipeline for HEAD was already ready."""
    green = {**MR_OPEN, "head_pipeline": {**PIPELINE_SUCCESS, "sha": HEAD_SHA}}
    step, clock = pipeline_step(tmp_path, [(200, green)])

    assert step["status"] == "ok"
    assert step["wait-outcome"] == "ready"
    assert (step["waited"], step["ticks"]) == (0, 0)
    assert "ожидание не потребовалось" in step["message"]
    assert clock.slept == [], "ждать было нечего – сна не было"


def test_the_step_tells_the_waiting_from_the_readiness_of_the_same_run(tmp_path):
    """Same pipeline waited to completion, and the step reports how long it waited."""
    step, clock = pipeline_step(
        tmp_path, [(200, MR_RUNNING_PIPELINE), (200, MR_SAME_RUN_GREEN)], poll=15,
    )

    assert step["status"] == "ok"
    # Pipeline ID stayed the same, which previously caused zero-wait misreporting.
    assert step["new-run"] is False
    assert step["wait-outcome"] == "waited"
    assert (step["waited"], step["ticks"]) == (15, 1)
    assert "дождались за 15 с (тактов опроса: 1)" in step["message"]
    assert "был готов до начала шага" not in step["message"]


def test_the_step_counts_a_long_wait_over_the_same_run(tmp_path):
    """Long wait on a single existing pipeline run without an ID change."""
    replies = [(200, MR_RUNNING_PIPELINE)] * 92 + [(200, MR_SAME_RUN_GREEN)]
    step, clock = pipeline_step(tmp_path, replies, poll=15, pipeline_timeout=2700)

    assert step["status"] == "ok"
    assert step["wait-outcome"] == "waited"
    assert (step["waited"], step["ticks"]) == (92 * 15, 92)
    assert "дождались за 1380 с (тактов опроса: 92)" in step["message"]


def test_a_new_run_is_waiting_too_and_names_the_run_that_lay_before_it(tmp_path):
    """A newly started pipeline also counts as waiting, keeping the previous ID in the message."""
    step, clock = pipeline_step(
        tmp_path,
        [(200, MR_STALE_PIPELINE), (200, {**MR_OPEN, "head_pipeline": PIPELINE_SUCCESS})],
        poll=15,
    )

    assert step["status"] == "ok"
    assert step["new-run"] is True
    assert step["wait-outcome"] == "waited"
    assert step["ticks"] == 1
    assert "дождались за 15 с" in step["message"]
    assert f"на старте шага у головы был {PIPELINE_STALE['id']}" in step["message"]


def test_an_expired_wait_names_the_time_it_actually_spent(tmp_path):
    """Timeout reached: message reports actual elapsed time, not just the limit."""
    step, clock = pipeline_step(
        tmp_path, [(200, MR_RUNNING_PIPELINE)], poll=15, pipeline_timeout=45,
    )

    assert step["status"] == "timeout"
    assert step["wait-outcome"] == "expired"
    assert (step["waited"], step["ticks"]) == (45, 3)
    assert "предел ожидания 45 с исчерпан" in step["message"]
    assert "ждали 45 с из 45 (тактов опроса: 3)" in step["message"]


def test_pipeline_uses_one_clock_read_for_its_deadline_and_wait_measure(tmp_path):
    """Ensure initial clock reads do not skew by 1s (e.g. printing 2699 of 2700)."""

    class StartDriftClock:
        def __init__(self):
            self.calls = 0
            self.now = 1000

        def __call__(self):
            self.calls += 1
            if self.calls == 2:
                self.now = 1001
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    clock = StartDriftClock()
    transport = flaky_pipeline_routes([(200, MR_RUNNING_PIPELINE)])
    transport.add("GET", "/pipelines?", 200, [])
    step = closing(
        tmp_path, gitlab_transport=transport, apply=True, poll=1, pipeline_timeout=3,
        sleep=clock.sleep, clock=clock,
    ).run("pipeline")["steps"][-1]

    assert step["status"] == "timeout"
    assert (step["waited"], step["ticks"]) == (3, 2)


def test_a_wait_switched_off_by_a_zero_limit_is_expired_without_a_single_tick(tmp_path):
    """Zero timeout means no waiting happened, distinct from already ready."""
    step, clock = pipeline_step(
        tmp_path, [(200, MR_RUNNING_PIPELINE)], pipeline_timeout=0,
    )

    assert step["status"] == "timeout"
    assert step["wait-outcome"] == "expired"
    assert (step["waited"], step["ticks"]) == (0, 0)
    assert "ожидание выключено: --pipeline-timeout 0" in step["message"]


def test_an_exhausted_wait_names_the_time_it_spent_too(tmp_path):
    """Retry exhaustion still reports the elapsed wait time before failing."""
    clock = FakeClock()
    routes = FlakyRoute(
        [(200, MR_RUNNING_PIPELINE)],
        breaks={2: network_blip(2), 3: network_blip(3), 4: network_blip(4)},
    )
    report = closing(
        tmp_path,
        gitlab_client=flaky_gitlab_api(flaky_pipeline_routes(routes)),
        apply=True,
        sleep=clock.sleep,
        clock=clock,
        poll=15,
        pipeline_timeout=2700,
    ).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "timeout"
    assert step["wait-outcome"] == "expired"
    assert step["ticks"] == 3 and step["waited"] == 45
    assert "ждали 45 с из 2700 (тактов опроса: 3)" in step["message"]


# -- same distinction in one-line compact summaries -------------------------------


def wait_brief(kind: str, waited: int, ticks: int) -> str:
    """Compact pipeline step line for a given wait outcome."""
    report = {
        "ok": True,
        "mode": "apply",
        "steps": [{
            "step": "pipeline",
            "status": "ok" if kind != "expired" else "timeout",
            "pipeline": {"id": 165766, "status": "success"},
            "jobs": {"total": 3},
            "wait-outcome": kind,
            "waited": waited,
            "ticks": ticks,
            "message": "сообщение шага",
        }],
    }
    return brief.text(report, "task-close")


def test_the_brief_line_shows_the_same_three_cases():
    """Zero-wait summary uses the same unambiguous phrasing."""
    assert "конвейер 165766 success, джоб 3, ждали 0 с" in wait_brief("ready", 0, 0)
    assert "без ожидания" not in wait_brief("ready", 0, 0)
    assert "ждали 1380 с (тактов: 92)" in wait_brief("waited", 1380, 92)
    expired = wait_brief("expired", 2700, 180)
    assert "предел исчерпан" in expired and "2700 с" in expired


def test_the_brief_answer_of_the_mcp_surface_carries_the_same_line():
    """Compact elemctl output uses the same formatter, so the line must match."""
    report = {
        "ok": True,
        "steps": [{
            "step": "pipeline",
            "status": "ok",
            "pipeline": {"id": 165766, "status": "success"},
            "jobs": {"total": 3},
            "wait-outcome": "waited",
            "waited": 1380,
            "ticks": 92,
            "message": "сообщение шага",
        }],
    }
    answer = brief.procedure_answer(report, "task-close")
    assert "ждали 1380 с (тактов: 92)" in answer["steps"][0]["fact"]


# -- same wait metric for the merge step ------------------------------------------
#
# PollOutcome tracks elapsed time and poll ticks; unlike pipeline, step_merge polled
# detailed_merge_status silently, hiding whether GitLab's mergeability check took minutes or
# passed immediately.


def merge_step(work, mr_replies, *, sha, **kwargs):
    """Run the merge step under --apply --force against queued MR responses and a stub clock.

    HEAD is already verified by the pipeline step (verified); these cases isolate waiting on
    mergeability status rather than pipeline checks.
    """
    clock = FakeClock()
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [{**MR_OPEN, "sha": sha}])
        .add("PUT", "/merge", 200, merged_reply(sha))
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/pipelines?", 200, [PIPELINE_SUCCESS])
    )
    transport.routes.append(["GET", "/merge_requests/62", list(mr_replies)])
    step = verified(
        closing(
            work, repo=str(work), gitlab_transport=transport, apply=True, force=True,
            sleep=clock.sleep, clock=clock, **kwargs,
        ),
        sha,
    )
    return step.step_merge(), clock


def test_a_merge_possible_at_once_counts_no_waiting(work):
    """Zero wait: GitLab had already computed merge status before the step started."""
    sha = merged_branch(work)
    result, clock = merge_step(work, [(200, {**MR_OPEN, "sha": sha})], sha=sha)

    assert result["status"] == "ok", result
    assert result["wait-outcome"] == "ready"
    assert (result["waited"], result["ticks"]) == (0, 0)
    assert clock.slept == [], "ждать было нечего – сна не было"
    assert "слияние было возможно сразу" in result["message"]


def test_the_merge_step_counts_the_wait_for_the_merge_status(work):
    """Waited two poll ticks while GitLab computed merge status, reflected in the count."""
    sha = merged_branch(work)
    checking = {**MR_CHECKING, "sha": sha}
    result, clock = merge_step(
        work, [(200, checking), (200, checking), (200, {**MR_OPEN, "sha": sha})],
        sha=sha, poll=15,
    )

    assert result["status"] == "ok", result
    assert result["wait-outcome"] == "waited"
    assert (result["waited"], result["ticks"]) == (30, 2)
    assert "дождались за 30 с (тактов опроса: 2)" in result["message"]
    assert "возможно сразу" not in result["message"]


def test_the_wait_for_the_merge_status_counts_its_time_in_the_line_too(work):
    """Merge-status progress line also reports elapsed time so terminal output is not static, then
    reports the final result once ready.
    """
    sha = merged_branch(work)
    checking = {**MR_CHECKING, "sha": sha}
    replies = [(200, checking), (200, checking), (200, {**MR_OPEN, "sha": sha})]
    lines = []
    result, _ = merge_step(work, list(replies), sha=sha, poll=15, log=lines.append)
    assert result["status"] == "ok", result
    assert "GitLab считает статус MR !62 (checking), прошло 0 с из 45 мин, опрос через 15 с" in lines
    assert "GitLab досчитал статус MR !62: mergeable, прошло 30 с из 45 мин" in lines

    live = []
    merge_step(
        work, list(replies), sha=sha, poll=15,
        live=lambda text, changed: live.append((text, changed)),
    )
    in_place = [text for text, changed in live if not changed]
    assert in_place == ["GitLab считает статус MR !62 (checking), прошло 15 с из 45 мин, опрос через 15 с"]
    assert live[-1] == ("GitLab досчитал статус MR !62: mergeable, прошло 30 с из 45 мин", True)


def test_an_expired_wait_for_the_merge_status_is_measured_too(work):
    """Timeout reached without merging: elapsed wait time is still reported."""
    sha = merged_branch(work)
    result, clock = merge_step(
        work, [(200, {**MR_CHECKING, "sha": sha})], sha=sha, poll=15, pipeline_timeout=45,
    )

    assert result["status"] == "blocked", result
    assert result["wait-outcome"] == "expired"
    assert (result["waited"], result["ticks"]) == (45, 3)
    assert "ждали 45 с из 45 (тактов опроса: 3)" in result["message"]


def merge_wait_brief(kind: str, waited: int, ticks: int) -> dict:
    """Merged-step report for a given wait outcome across both compact formats."""
    return {
        "ok": True,
        "mode": "apply",
        "target": "master",
        "steps": [{
            "step": "merge",
            "status": "ok",
            "merge-commit": "0533a11e9c1d4b7a",
            "wait-outcome": kind,
            "waited": waited,
            "ticks": ticks,
            "message": "сообщение шага",
        }],
    }


def test_the_brief_line_of_the_merge_step_shows_the_waiting():
    """Same wording as the pipeline step to show whether merge waited or passed at once.

    For a completed step, the summary only prints the merge commit, so appending this suffix
    keeps wait duration visible.
    """
    assert "слияния ждали 0 с" in brief.text(merge_wait_brief("ready", 0, 0), "task-close")
    assert "ждали 30 с (тактов: 2)" in brief.text(merge_wait_brief("waited", 30, 2), "task-close")


def test_the_merge_line_names_what_each_wait_was_for():
    """Keep merge-status wait and target-branch pipeline wait phrasing distinct in task-close
    --step merge output, including zero waits, so callers do not confuse an instant
    mergeability check with skipping the target-branch pipeline.
    """
    report = merge_wait_brief("ready", 0, 0)
    report["steps"][0].update(
        {"target-pipeline": {"id": 175660, "status": "success"}, "target-waited": 0}
    )
    line = brief.text(report, "task-close").splitlines()[1]
    assert line.endswith(
        "merge-коммит 0533a11e в master, слияния ждали 0 с; конвейер master 175660 success, "
        "ждали 0 с"
    ), line
    report["steps"][0].update({"wait-outcome": "waited", "waited": 15, "ticks": 1, "target-waited": 312})
    line = brief.text(report, "task-close").splitlines()[1]
    assert "слияния ждали 15 с (тактов: 1); конвейер master 175660 success, ждали 312 с" in line
    answer = brief.procedure_answer(report, "task-close")
    assert answer["steps"][0]["fact"].endswith("конвейер master 175660 success, ждали 312 с")


def test_the_merge_step_measures_the_wait_for_the_target_pipeline(work):
    """Post-merge master pipeline ran for two ticks: its metrics populate the pipeline wait fields
    and message, while merge-status wait remains zero.
    """
    sha = merged_branch(work)
    clock = FakeClock()
    transport = merging_transport(
        sha,
        pipelines=[
            (200, [TARGET_PIPELINE_RUNNING]),
            (200, [TARGET_PIPELINE_RUNNING]),
            (200, [TARGET_PIPELINE_RUNNING]),
            (200, [TARGET_PIPELINE_SUCCESS]),
        ],
    )
    step = verified(
        closing(
            work, repo=str(work), gitlab_transport=transport, apply=True, force=True,
            sleep=clock.sleep, clock=clock, poll=15,
        ),
        sha,
    )
    result = step.step_merge()
    assert result["status"] == "ok", result
    assert (result["waited"], result["ticks"]) == (0, 0)
    assert (result["target-waited"], result["target-ticks"]) == (45, 3)
    assert "конвейер master 165950 success, ждали 45 с" in result["message"]
    report = {"ok": True, "mode": "apply", "target": "master", "steps": [result]}
    assert "конвейер master 165950 success, ждали 45 с" in brief.text(report, "task-close")


def test_an_expired_merge_wait_shows_its_time_through_the_message(work):
    """Failed merge without a merge commit: summary prints the error message, which must include
    the elapsed wait time.
    """
    sha = merged_branch(work)
    result, _ = merge_step(
        work, [(200, {**MR_CHECKING, "sha": sha})], sha=sha, poll=15, pipeline_timeout=45,
    )
    report = {"ok": False, "mode": "apply", "target": "master", "steps": [result]}

    assert "merge-commit" not in result
    assert "ждали 45 с из 45 (тактов опроса: 3)" in brief.text(report, "task-close")


def test_the_mcp_answer_of_the_merge_step_carries_the_same_line():
    answer = brief.procedure_answer(merge_wait_brief("waited", 30, 2), "task-close")
    assert "ждали 30 с (тактов: 2)" in answer["steps"][0]["fact"]


# -- host sleep during polling ----------------------------------------------------
#
# On Windows, time.monotonic (QueryPerformanceCounter) continues advancing across host suspend,
# inflating elapsed wait times past the deadline. Count only awake time toward the timeout: a
# poll gap exceeding both 2x the interval and SLEEP_GAP seconds is treated as host sleep and
# excluded from the deadline.


class NappingClock(FakeClock):
    """Stub clock that simulates host suspend during specific poll sleeps.

    naps maps 1-based sleep index to extra suspend seconds added on top of the requested
    interval.
    """

    def __init__(self, naps, start: float = 1000.0):
        super().__init__(start)
        self.naps = dict(naps)

    def sleep(self, seconds):
        super().sleep(seconds)
        self.now += self.naps.get(len(self.slept), 0)


def test_a_nap_in_the_middle_of_the_wait_does_not_use_up_the_limit(tmp_path):
    """Two hours of host sleep during a 45-minute timeout: previously expired immediately on wake;
    now completes after 12 minutes of awake time and reports sleep separately.
    """
    lines = []
    clock = NappingClock({3: 7200})
    replies = [(200, MR_RUNNING_PIPELINE)] * 48 + [(200, MR_SAME_RUN_GREEN)]
    step, _ = pipeline_step(
        tmp_path, replies, poll=15, pipeline_timeout=2700, clock=clock, log=lines.append,
    )

    assert step["status"] == "ok", step["message"]
    assert (step["waited"], step["ticks"], step["slept"]) == (720, 48, 7200)
    assert clock.now - 1000 == 720 + 7200, "по часам прогона прошло больше предела"
    assert (
        "дождались за 720 с (тактов опроса: 48; сон машины 7200 с не считается)"
        in step["message"]
    )
    assert "опрос прерывался на 2 ч – машина спала; в предел ожидания это время не входит" in lines
    # Mid-wait progress line (every PROGRESS_HEARTBEAT) and final summary line.
    assert any(
        line.endswith(
            ": running, прошло 5 мин из 45 мин (сон машины 2 ч не считается), опрос через 15 с"
        )
        for line in lines
    ), lines
    assert any(
        line.endswith(": success, прошло 12 мин из 45 мин (сон машины 2 ч не считается)")
        for line in lines
    ), lines


def test_a_long_wait_without_a_nap_still_uses_up_the_limit(tmp_path):
    """Conversely, 45 minutes of awake waiting still exhausts the timeout as before, with no sleep
    mentioned in progress lines or the report.
    """
    lines = []
    step, _ = pipeline_step(
        tmp_path, [(200, MR_RUNNING_PIPELINE)], poll=15, pipeline_timeout=2700,
        log=lines.append,
    )

    assert step["status"] == "timeout"
    assert step["wait-outcome"] == "expired"
    assert (step["waited"], step["ticks"]) == (2700, 180)
    assert "slept" not in step
    assert (
        "предел ожидания 2700 с исчерпан (ждали 2700 с из 2700 (тактов опроса: 180))"
        in step["message"]
    )
    assert not any("сон машины" in line or "прерывался" in line for line in lines), lines


def test_after_a_nap_the_wait_spends_the_rest_of_its_limit_awake(tmp_path):
    """Host sleep does not extend the deadline indefinitely: after wake, polling uses only the
    remaining awake budget and reports both awake wait and sleep duration.
    """
    clock = NappingClock({3: 7200})
    step, _ = pipeline_step(
        tmp_path, [(200, MR_RUNNING_PIPELINE)], poll=15, pipeline_timeout=2700, clock=clock,
    )

    assert step["status"] == "timeout"
    assert (step["waited"], step["ticks"], step["slept"]) == (2700, 180, 7200)
    assert (
        "ждали 2700 с из 2700 (тактов опроса: 180; сон машины 7200 с не считается)"
        in step["message"]
    )


def test_a_pause_late_by_less_than_the_gap_is_not_taken_for_a_nap(tmp_path):
    """A 20s overrun on a 15s poll interval is not treated as sleep: full elapsed time counts
    toward the timeout and progress lines omit sleep.
    """
    lines = []
    step, _ = pipeline_step(
        tmp_path, [(200, MR_RUNNING_PIPELINE)], poll=15, pipeline_timeout=60,
        clock=NappingClock({1: 20}), log=lines.append,
    )

    assert step["status"] == "timeout"
    assert (step["waited"], step["ticks"]) == (65, 3)
    assert "slept" not in step
    assert not any("сон машины" in line or "прерывался" in line for line in lines), lines


def test_waiting_for_the_merge_does_not_count_a_nap_either(tmp_path):
    """The wait command uses the same polling loop: a one-hour sleep with a one-minute limit does
    not interrupt waiting.
    """
    lines = []
    transport = wait_routes(mr_replies=[(200, MR_OPEN)] * 4 + [(200, MR_MERGED_BY_OTHER)])
    report = waiting(
        tmp_path, "merged", transport=transport, poll=15, pipeline_timeout=60,
        clock=NappingClock({2: 3600}), log=lines.append,
    )

    step = wait_step(report)
    assert step["status"] == "ok", step["message"]
    assert (step["waited"], step["ticks"], step["slept"]) == (60, 4, 3600)
    assert "дождались за 60 с (тактов: 4; сон машины 3600 с не считается)" in step["message"]
    assert any(
        line.endswith("прошло 1 мин из 1 мин (сон машины 1 ч не считается)") for line in lines
    ), lines


def test_the_target_pipeline_wait_keeps_its_nap_in_its_own_field(work):
    """Post-merge master pipeline: sleep time is stored in target-slept, and both the step message
    and brief summary report it alongside this wait's metric.
    """
    sha = merged_branch(work)
    clock = NappingClock({2: 5400})
    transport = merging_transport(
        sha,
        pipelines=[
            (200, [TARGET_PIPELINE_RUNNING]),
            (200, [TARGET_PIPELINE_RUNNING]),
            (200, [TARGET_PIPELINE_RUNNING]),
            (200, [TARGET_PIPELINE_SUCCESS]),
        ],
    )
    step = verified(
        closing(
            work, repo=str(work), gitlab_transport=transport, apply=True, force=True,
            sleep=clock.sleep, clock=clock, poll=15,
        ),
        sha,
    )
    result = step.step_merge()

    assert result["status"] == "ok", result
    assert (result["target-waited"], result["target-ticks"]) == (45, 3)
    assert result["target-slept"] == 5400
    assert "slept" not in result, "статус слияния ждать не пришлось, сна у него нет"
    words = "конвейер master 165950 success, ждали 45 с (сон машины 5400 с не считается)"
    assert words in result["message"]
    report = {"ok": True, "mode": "apply", "target": "master", "steps": [result]}
    assert words in brief.text(report, "task-close")


def test_the_brief_line_names_the_nap_next_to_the_measure():
    """Brief CLI output and elemctl response: sleep time appears in the same parentheses as the
    tick count.
    """
    report = {
        "ok": True,
        "mode": "apply",
        "steps": [{
            "step": "pipeline",
            "status": "ok",
            "pipeline": {"id": 176383, "status": "success"},
            "jobs": {"total": 3},
            "wait-outcome": "waited",
            "waited": 720,
            "ticks": 48,
            "slept": 7200,
            "message": "сообщение шага",
        }],
    }
    words = "ждали 720 с (тактов: 48; сон машины 7200 с не считается)"
    assert words in brief.text(report, "mr-create")
    assert words in brief.procedure_answer(report, "mr-create")["steps"][0]["fact"]


# -- MR pipeline canceled by a push to the target branch --------------------------
#
# When a pipeline is canceled shortly after new commits are pushed to the target branch
# (detected via project push events with timestamps after the pipeline started), the pipeline
# step must explain the cause instead of reporting a bare canceled failure. Remediation is to
# merge the target branch and restart from the mr step.

JOB_CANCELED = {**JOB_OK, "id": 902800, "status": "canceled"}
MR_CANCELED = {**MR_OPEN, "head_pipeline": PIPELINE_CANCELED}


def canceled_routes(events=(), *, events_status=200, mr=MR_CANCELED):
    """GitLab stub with a head pipeline canceled at 13:53:56 and a list of push events."""
    body = list(events) if events_status == 200 else events
    return gitlab_routes(mr, jobs=(JOB_CANCELED,), pipelines=(PIPELINE_CANCELED,)).add(
        "GET", "/events", events_status, body
    )


def test_a_pipeline_canceled_by_a_push_into_the_target_names_it_and_the_restart(tmp_path):
    transport = canceled_routes([EVENT_BRANCH_AFTER, EVENT_TARGET_AFTER, EVENT_TARGET_BEFORE])
    report = closing(tmp_path, gitlab_transport=transport, apply=True).run("pipeline")

    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    message = step["message"]
    assert "master ушёл вперёд" in message and "конвейер 175489 снят" in message
    # The push is identified by timestamp and commit SHA to show which change canceled the
    # pipeline.
    assert "13:53:13" in message and TARGET_PUSH_SHA[:8] in message
    assert "влить master и перезапустить --from-step mr" in message
    moved = step["target-moved"]
    assert moved["checked"] is True and moved["moved"] is True
    # Pushes to the MR branch itself or to master before the pipeline started do not count as
    # target-branch drift.
    assert [push["sha"] for push in moved["pushes"]] == [TARGET_PUSH_SHA]
    assert step["restart-from"] == "mr" and step["needs"] == "--apply"
    assert report["stopped-at"] == "pipeline"
    # Push timestamps come from project events; the API date filter is padded by one day.
    asked = [call["url"] for call in transport.calls if "/events" in call["url"]]
    assert asked and "action=pushed" in asked[0] and "after=2026-09-23" in asked[0]


def test_a_cancel_without_a_push_into_the_target_is_still_a_failure(tmp_path):
    """Negative control: nothing was pushed to master after the pipeline started, so the
    cancellation was not caused by a push and the step keeps its original response.
    """
    transport = canceled_routes([EVENT_BRANCH_AFTER, EVENT_TARGET_BEFORE])
    step = closing(tmp_path, gitlab_transport=transport, apply=True).run("pipeline")["steps"][-1]

    assert step["status"] == "failed", step
    assert "в состоянии \"canceled\"" in step["message"]
    assert "--from-step mr" not in step["message"]
    assert step["target-moved"] == {
        "checked": True, "moved": False, "since": PIPELINE_CANCELED["created_at"], "pushes": [],
    }
    assert "restart-from" not in step


def test_unreadable_push_events_leave_the_old_answer_and_say_why(tmp_path):
    transport = canceled_routes({"message": "403 Forbidden"}, events_status=403)
    step = closing(tmp_path, gitlab_transport=transport, apply=True).run("pipeline")["steps"][-1]

    assert step["status"] == "failed"
    assert step["target-moved"]["checked"] is False
    assert "403" in step["target-moved"]["reason"]


def test_a_dry_run_names_the_same_cause_and_the_same_action(tmp_path):
    transport = canceled_routes([EVENT_TARGET_AFTER])
    step = closing(tmp_path, gitlab_transport=transport).run("pipeline")["steps"][-1]

    assert step["status"] == "blocked", step
    assert "master ушёл вперёд" in step["message"] and "--from-step mr" in step["message"]
    assert step["needs"] == "--apply"
    assert not [call for call in transport.calls if call["method"] != "GET"]


def test_the_hint_after_a_canceled_pipeline_restarts_from_the_mr_step(tmp_path):
    """The hint provides a runnable command with --from-step mr and the current run's flags:
    rerunning the pipeline step would only see the same canceled pipeline again.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    report = taskclose.close(
        "WEB-33",
        profile=CONTOUR,
        repo=str(tmp_path),
        from_step="pipeline",
        apply=True,
        force=True,
        gitlab_client=gitlab_api(canceled_routes([EVENT_TARGET_AFTER])),
        jira_client=jira_api(jira_routes(ISSUE_TODO)),
        sleep=lambda seconds: None,
    )
    assert report["stopped-at"] == "pipeline"
    args = rerun_args(report["next"], "task-close")
    assert (args.from_step, args.step, args.apply, args.force) == ("mr", None, True, True)
    assert (args.issue, args.repo) == ("WEB-33", str(tmp_path))


def test_mr_create_restarts_with_the_merge_flags_it_was_given(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    report = taskclose.mr_create(
        BRANCH,
        profile=CONTOUR,
        repo=str(tmp_path),
        project="4242",
        from_step="pipeline",
        apply=True,
        merge=True,
        force=True,
        gitlab_client=gitlab_api(canceled_routes([EVENT_TARGET_AFTER])),
        sleep=lambda seconds: None,
    )
    assert report["steps"][-1]["status"] == "blocked"
    args = rerun_args(report["next"], "mr-create")
    assert (args.from_step, args.apply, args.merge, args.force) == ("mr", True, True, True)
    # Without --merge, the restart command omits merge flags: irreversible actions require
    # explicit opt-in.
    plain = taskclose.mr_create(
        BRANCH,
        profile=CONTOUR,
        repo=str(tmp_path),
        project="4242",
        from_step="pipeline",
        apply=True,
        gitlab_client=gitlab_api(canceled_routes([EVENT_TARGET_AFTER])),
        sleep=lambda seconds: None,
    )
    assert plain["next"].endswith("--from-step mr --apply"), plain["next"]


def test_the_merge_step_alone_names_the_restart_too(tmp_path):
    """--from-step merge checks the head pipeline itself and reports target-push cancellations the
    same way.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    transport = canceled_routes([EVENT_TARGET_AFTER])
    report = taskclose.mr_create(
        BRANCH,
        profile=CONTOUR,
        repo=str(tmp_path),
        project="4242",
        from_step="merge",
        apply=True,
        merge=True,
        force=True,
        gitlab_client=gitlab_api(transport),
        sleep=lambda seconds: None,
    )
    step = report["steps"][-1]
    assert step["step"] == "merge" and step["status"] == "blocked", step
    assert step["message"].startswith("слить нельзя: master ушёл вперёд")
    assert step["pipeline-check"]["target-moved"]["moved"] is True
    assert not transport.made("PUT", "/merge")
    args = rerun_args(report["next"], "mr-create")
    assert (args.from_step, args.merge, args.force) == ("mr", True, True)


def test_push_times_are_read_with_their_zone_and_filtered_by_the_target():
    since = gitlab.parse_time(PIPELINE_CANCELED["created_at"])
    # GitLab responses vary across formats: trailing "Z", arbitrary fractional seconds, and
    # timezone offsets without colons.
    assert gitlab.parse_time("2026-09-24T10:53:13.534Z") == gitlab.parse_time(
        "2026-09-24T13:53:13.534+03:00"
    )
    assert gitlab.parse_time("2026-09-24T10:53:13.534123456Z").microsecond == 534123
    assert gitlab.parse_time("2026-09-24T13:53:13+0300") == gitlab.parse_time(
        "2026-09-24T10:53:13Z"
    )
    assert gitlab.parse_time("") is None and gitlab.parse_time("вчера") is None
    removed = push_event("master", "2026-09-24T13:54:00.000+03:00", "", "", action="removed")
    pushes = gitlab.target_pushes(
        [EVENT_TARGET_AFTER, EVENT_TARGET_BEFORE, EVENT_BRANCH_AFTER, removed], "master", since
    )
    assert [push["sha"] for push in pushes] == [TARGET_PUSH_SHA]
    assert pushes[0]["title"] == "Хэндофф: запись сессии [skip ci]"


# -- interrupted run: cause and resume -------------------------------------------
#
# A process killed forcefully (e.g., via taskkill /F) cannot emit a final report, so the resume
# command must be recorded up front - printed as a progress line before the first poll and saved
# in the report file's resume field, with the merge step marked done as soon as the merge
# succeeds. Rerunning the same command on an already-merged MR waits for the master pipeline
# rather than stopping with "already merged". Ctrl+C and termination signals (SIGTERM, SIGBREAK)
# are caught by the runner itself and produce a structured report.

MR_CREATE = "devflowctl mr-create --source feature/WEB-33"
MERGE_RESUME = f"{MR_CREATE} --from-step merge --apply --merge --force"


def merging_run(work, sha, transport, **kwargs):
    """Run mr-create --from-step merge --apply --merge --force on the branch sha."""
    return verified(
        closing(
            work, repo=str(work), gitlab_transport=transport, issue="", project="4242",
            apply=True, force=True, merge=True, merge_key="--merge", command=MR_CREATE, **kwargs,
        ),
        sha,
    )


def test_a_run_killed_on_the_target_wait_leaves_the_merge_and_its_continuation(work):
    """Force-killed run while waiting for the post-merge master pipeline.

    Because a killed process cannot write anything on exit, everything needed is persisted
    beforehand: a progress line with the resume command appears before the first poll, and
    the report file already records the completed merge step and the same command in its
    resume field.
    """
    sha = merged_branch(work)
    target = work.parent / "report.json"
    lines = []

    def killed(seconds):
        raise Killed

    run = merging_run(
        work, sha, merging_transport(sha, pipelines=[(200, [TARGET_PIPELINE_RUNNING])]),
        report_path=str(target), log=lines.append, sleep=killed,
    )
    with pytest.raises(Killed):
        run.run(from_step="merge", available=taskclose.MR_STEPS, wanted=taskclose.MR_STEPS)

    merged = "слито в master, merge-коммит ffffffff; слияние было возможно сразу"
    resume = (
        f"если прогон снимут, продолжить – {MERGE_RESUME} (MR !62 уже слит: второй раз шаг "
        "его не сольет, а дождется конвейера master)"
    )
    assert merged in lines and resume in lines, lines
    wait = next(index for index, line in enumerate(lines) if line.startswith("конвейер master 165950"))
    assert lines.index(merged) < lines.index(resume) < wait, lines

    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["complete"] is False and saved["running-step"] == "merge"
    assert saved["resume"] == MERGE_RESUME
    assert saved["waiting"].startswith("конвейер master 165950: running")
    step = saved["steps"][-1]
    assert (step["step"], step["status"], step["merge-commit"]) == ("merge", "ok", "f" * 40)
    assert step["post-check"] == {
        "ok": False, "reason": "не закончена: шаг ждет конвейер master после слияния",
    }
    # The resume command is valid and accepted by the real CLI parser.
    args = rerun_args(f"повторить командой: {saved['resume']}", "mr-create")
    assert (args.from_step, args.apply, args.merge, args.force) == ("merge", True, True, True)


def test_the_same_command_on_the_merged_mr_waits_for_the_verdict(work):
    """Resuming an interrupted run: the MR is already merged, so under --apply the merge step does
    not merge again, but waits for its merge commit's master pipeline and reports the
    verdict.
    """
    sha = merged_branch(work)
    merged = {**MR_MERGED, "sha": sha}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [merged])
        .add("GET", "/merge_requests/62", 200, merged)
        .add("GET", "/jobs", 200, [JOB_OK])
    )
    transport.routes.append([
        "GET", "/pipelines?",
        [(200, [TARGET_PIPELINE_RUNNING]), (200, [TARGET_PIPELINE_RUNNING]),
         (200, [TARGET_PIPELINE_SUCCESS])],
    ])
    clock = FakeClock()
    lines = []
    report = merging_run(
        work, sha, transport, log=lines.append, clock=clock, sleep=clock.sleep, poll=15,
    ).run(from_step="merge", available=taskclose.MR_STEPS, wanted=taskclose.MR_STEPS)

    step = report["steps"][-1]
    assert report["ok"] is True, report
    assert step["status"] == "done" and step["post-check"] == {"ok": True}, step
    assert step["merge-commit"] == MERGE_COMMIT
    assert step["message"] == "MR !62 уже слит; конвейер master 165950 success, ждали 30 с"
    assert (step["target-waited"], step["target-ticks"]) == (30, 2)
    assert not transport.made("PUT", "/merge")
    assert any(line.startswith(f"если прогон снимут, продолжить – {MERGE_RESUME}") for line in lines)
    assert (
        "merge    done     merge-коммит 7f72bdcf в master; конвейер master 165950 success, "
        "ждали 30 с"
    ) in brief.text(report, "mr-create")


def test_a_dry_run_of_the_merged_mr_does_not_wait(work):
    """Dry runs do not wait: an already-merged MR still reports "already merged" without polling
    pipelines.
    """
    sha = merged_branch(work)
    merged = {**MR_MERGED, "sha": sha}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [merged])
        .add("GET", "/merge_requests/62", 200, merged)
    )
    result = closing(
        work, repo=str(work), gitlab_transport=transport, issue="", project="4242"
    ).step_merge()

    assert (result["status"], result["message"]) == ("done", "MR !62 уже слит")
    assert not transport.made("GET", "/pipelines")


def test_ctrl_c_on_the_target_wait_answers_with_the_merge_and_the_continuation(work):
    """Ctrl+C while waiting for the master pipeline outputs a report instead of a traceback. The
    merge is recorded as ok, the post-merge check as failed with a reason, and next gives
    the interruption reason and resume command.
    """
    sha = merged_branch(work)
    target = work.parent / "report.json"

    def ctrl_c(seconds):
        raise KeyboardInterrupt

    report = merging_run(
        work, sha, merging_transport(sha, pipelines=[(200, [TARGET_PIPELINE_RUNNING])]),
        report_path=str(target), sleep=ctrl_c,
    ).run(from_step="merge", available=taskclose.MR_STEPS, wanted=taskclose.MR_STEPS)

    assert (report["ok"], report["stopped-at"], report["interrupted"]) == (False, "merge", "Ctrl+C")
    step = report["steps"][-1]
    assert step["status"] == "ok" and step["merge-commit"] == "f" * 40, step
    assert step["post-check"] == {
        "ok": False, "reason": "ожидание конвейера master прервано (Ctrl+C)",
    }
    assert report["next"] == f"прогон снят (Ctrl+C) на шаге merge; продолжить – {MERGE_RESUME}"
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["complete"] is True and saved["interrupted"] == "Ctrl+C"
    assert "resume" not in saved
    printed = brief.text(report, "mr-create")
    assert "итог: прогон снят (Ctrl+C) на шаге merge" in printed
    assert "проверка после слияния: ожидание конвейера master прервано (Ctrl+C)" in printed
    assert brief.procedure_answer(report, "mr-create")["interrupted"] == "Ctrl+C"


def test_a_signal_on_the_pipeline_wait_names_itself_and_the_continuation(tmp_path):
    """Termination signal (errors.Interrupted) while waiting for the MR pipeline: the pipeline step
    did not finish, and the resume command preserves its step flag and run options.
    """
    lines = []

    def terminated(seconds):
        raise Interrupted("SIGTERM")

    report = closing(
        tmp_path,
        gitlab_transport=gitlab_routes(MR_RUNNING_PIPELINE, jobs=(JOB_RUNNING,)),
        issue="", project="4242", apply=True, command=MR_CREATE, log=lines.append,
        sleep=terminated,
    ).run(from_step="pipeline", available=taskclose.MR_STEPS, wanted=taskclose.MR_STEPS[:2])

    step = report["steps"][-1]
    assert (step["step"], step["status"]) == ("pipeline", taskclose.INTERRUPTED)
    assert step["message"] == "шаг снят (сигнал SIGTERM) до своего итога"
    resume = f"{MR_CREATE} --from-step pipeline --apply"
    assert report["next"] == f"прогон снят (сигнал SIGTERM) на шаге pipeline; продолжить – {resume}"
    assert f"если прогон снимут, продолжить – {resume}" in lines, lines


def test_a_run_of_one_step_is_continued_by_the_same_step_only(tmp_path):
    """A --step pipeline run resumes with --step rather than --from-step, which would advance to an
    unrequested merge. For the mr step, the resume command keeps title and description in
    case the MR was never created.
    """
    run = closing(tmp_path, issue="", apply=True, command=MR_CREATE, merge=True, merge_key="--merge")
    run._stepwise, run._single = True, True
    assert run._resume("pipeline") == f"{MR_CREATE} --step pipeline --apply --merge"
    run._single = False
    assert run._resume("mr") == f"{MR_CREATE} --from-step mr --apply --merge"
    titled = closing(
        tmp_path, issue="", apply=True, command=MR_CREATE, title="Доки: глава",
        description_file="D:\\Temp\\описание.md", draft=True,
    )
    titled._stepwise = True
    assert titled._resume("mr") == (
        f"{MR_CREATE} --from-step mr --apply --draft --title \"Доки: глава\" "
        "--description-file \"D:\\Temp\\описание.md\""
    )
    # Without a command, no resume instruction can be generated.
    assert closing(tmp_path, issue="")._resume("pipeline") == ""


def test_the_continuation_carries_the_allowed_keys(tmp_path, monkeypatch):
    """The resume command for mr-create and task-close must preserve --allow-keys so repeating the
    mr step does not stop on the same keys again.
    """
    seen = []

    def remember(self, *args, **kwargs):
        seen.append(self.command)
        return {"ok": True, "steps": []}

    monkeypatch.setattr(taskclose.Closing, "run", remember)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    taskclose.mr_create(
        BRANCH, profile=CONTOUR, repo=str(tmp_path), project="4242",
        gitlab_client=gitlab_api(gitlab_routes(MR_OPEN)), allow_keys="web-292; APP-17995",
    )
    taskclose.close(
        "WEB-33", profile=CONTOUR, repo=str(tmp_path), gitlab_client=gitlab_api(gitlab_routes()),
        jira_client=jira_api(jira_routes()), allow_keys="WEB-292",
    )
    assert "--allow-keys WEB-292,APP-17995" in seen[0], seen
    assert "--allow-keys WEB-292" in seen[1], seen
    args = rerun_args(f"повторить командой: {seen[0]} --from-step mr --apply", "mr-create")
    assert args.allow_keys == ["WEB-292,APP-17995"]


# -- workflow rules for --no-pipeline-ok -----------------------------------------


def test_workflow_that_starts_no_mr_pipeline_lets_the_key_merge_the_headless_mr(work):
    """An unconditional job requires a pipeline only if an MR pipeline is actually triggered.
    Workflow rules that prevent pipeline creation waive this requirement instead of causing
    a failure even with the flag.
    """
    ci = (
        "workflow:\n"
        "  rules:\n"
        "    - if: $CI_PIPELINE_SOURCE == \"merge_request_event\"\n"
        "      when: never\n"
        "    - when: always\n"
        "build:\n"
        "  rules:\n"
        "    - when: always\n"
        "  script: [build]\n"
    )
    head = ci_branch(work, "src/модуль.py", ci=ci)

    report, transport = headless_merge(work, head)

    step = report["steps"][-1]
    assert step["status"] == "ok", step
    assert transport.made("PUT", "/merge")
    assert step["pipeline-check"]["ci-rules"]["workflow"]["creates"] is False
    assert step["pipeline-check"]["no-pipeline"]["accepted"] is True
    assert (
        "правила workflow конвейер MR не заводят (if: $CI_PIPELINE_SOURCE == "
        "\"merge_request_event\", when: never)"
    ) in step["warning"]


@pytest.mark.parametrize("apply", [False, True])
def test_new_web_bug_without_versions_asks_before_optional_screen_hop(tmp_path, apply):
    """Validator 211 requires versions even when the screen metadata marks the field as optional.
    """
    jira_server = ProcessJira(bug("Новый", versions=[]))
    assert jira_server.screen("WEB-310")[0]["fields"]["versions"]["required"] is False
    report = closing(
        tmp_path, issue="WEB-310", profile=web_of_the_default_profile(),
        jira_transport=jira_server, apply=apply, force=True,
    ).run("jira")
    step = report["steps"][-1]
    assert step["status"] == "blocked", step
    assert [field["id"] for field in step["missing-fields"]] == ["versions"]
    assert not jira_server.moves()
    assert jira_server.status("WEB-310") == "Новый"


def test_new_web_bug_with_existing_versions_continues_the_workflow(tmp_path):
    jira_server = ProcessJira(bug("Новый", versions=[{"id": "10531", "name": "2026.2"}]))
    report = closing(
        tmp_path, issue="WEB-310", profile=web_of_the_default_profile(),
        jira_transport=jira_server, apply=True, force=True,
    ).run("jira")
    assert report["ok"] is True, report
    assert jira_server.moves()[0] == ("WEB-310", "211", {})
    assert jira_server.status("WEB-310") == "Закрыт"


def test_dry_run_blocks_uncommitted_branch_at_master_ancestor_in_brief(tmp_path):
    """Before the first commit, a task-close dry run reports the blocker in the summary."""
    work = tmp_path
    git(work, "init", "-qb", "bugfix/WEB-484")
    (work / "app.py").write_text("base\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "base")
    sha = vcs.local_sha(work, "HEAD")
    git(work, "update-ref", "refs/remotes/origin/master", sha)
    (work / "app.py").write_text("fix\n", encoding="utf-8")
    gl = RouteTransport().add("GET", "/merge_requests?", 200, [])
    report = closing(work, branch="bugfix/WEB-484", gitlab_transport=gl).run()

    assert report["ok"] is False
    assert report["stopped-at"] == "mr"
    mr_step = report["steps"][1]
    assert mr_step["status"] == "blocked"
    assert "Закоммитьте изменения перед созданием MR" in mr_step["message"]
    rendered = brief.text(report)
    assert "mr       blocked" in rendered
    assert "Закоммитьте изменения перед созданием MR" in rendered


@pytest.mark.parametrize(
    ("status_name", "expects_jira_continuation"),
    [("Закрыт", False), ("В работе", True)],
)
def test_next_hint_respects_final_issue_status_after_merge(
    work, status_name, expects_jira_continuation,
):
    """After merge, if the Jira issue is already in a terminal status, the hint confirms
    completion.
    """
    git(work, "checkout", "-qb", BRANCH)
    head = vcs.local_sha(work, "HEAD")
    merged_mr = {**MR_MERGED, "sha": head, "merge_commit_sha": head}
    git(work, "update-ref", "refs/remotes/origin/master", head)
    gl = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [merged_mr])
        .add("GET", f"/merge_requests/{merged_mr['iid']}", 200, merged_mr)
        .add("GET", "/pipelines?", 200, [{**PIPELINE_SUCCESS, "sha": head, "ref": "master"}])
        .add("GET", f"/pipelines/{PIPELINE_SUCCESS['id']}/jobs", 200, [JOB_OK])
    )
    jira_server = ProcessJira(bug(status_name))
    report = closing(
        work,
        issue="WEB-310",
        branch=BRANCH,
        profile=web_of_the_default_profile(),
        jira_transport=jira_server,
        gitlab_transport=gl,
        apply=True,
        force=True,
    ).run(step="merge")

    assert report["ok"] is True, report
    if expects_jira_continuation:
        assert "--from-step jira" in report["next"]
    else:
        assert "--from-step jira" not in report["next"]
        assert "процедура выполнена" in report["next"]


def test_jira_step_updates_report_and_brief_after_external_transition_during_subtask_wait(tmp_path):
    """An external status transition while waiting for auto-subtasks is reflected in both the
    report and the summary.
    """
    jira_server = ProcessJira(
        task("Развертывание", **READY_TASK),
        process_issue("WEB-312", FAST, "Новый", kind=("5", "Подзадача"),
                      summary="Запуск задачи:Тестовый запуск", parent="WEB-311"),
    )
    reads = {"n": 0}
    original_request = jira_server.request

    def advancing_request(method, url, *, headers=None, data=None, timeout=60.0):
        # Once the jira step starts waiting for subtasks (4th issue read), simulate subtask
        # deletion and an external parent transition to the terminal status "На закрытие".
        if method == "GET" and "/issue/WEB-311" in url and "transitions" not in url:
            reads["n"] += 1
            if reads["n"] >= 4:
                jira_server.issues.pop("WEB-312", None)
                jira_server.issues["WEB-311"]["fields"]["status"] = {
                    "name": "На закрытие",
                    "id": "10400",
                    "statusCategory": {"key": "done"},
                }
        return original_request(method, url, headers=headers, data=data, timeout=timeout)

    jira_server.request = advancing_request
    logs = []
    report = closing(
        tmp_path,
        issue="WEB-311",
        profile=web_of_the_default_profile(),
        jira_transport=jira_server,
        apply=True,
        force=True,
        log=logs.append,
    ).run(step="jira")

    assert report["ok"] is True, report
    assert not jira_server.moves()
    step = report["steps"][-1]
    assert step["step"] == "jira" and step["status"] == "ok"
    assert step["issue"]["status"] == "На закрытие"
    assert "На закрытие" in step["message"]
    assert any('-> "На закрытие"' in line for line in logs)
    rendered = brief.text(report)
    assert 'статус "На закрытие"' in rendered
    assert 'статус "Развертывание"' not in rendered


def test_step_mr_preserves_diagnostic_on_missing_source_branch_failure(work):
    """When failing with source_branch does not exist, the report preserves the URL and verdict."""
    git(work, "checkout", "-qb", BRANCH)
    (work / "change.txt").write_text("fix\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "fix")
    head = vcs.local_sha(work, "HEAD")
    gl = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/merge_requests", 400, {"message": {"source_branch": ["does not exist"]}})
        .add("GET", f"/projects/4242/repository/branches/{BRANCH.replace('/', '%2F')}", 200, {
            "name": BRANCH,
            "commit": {"id": head},
        })
        .add("GET", "/projects/4242", 200, {
            "id": 4242,
            "path_with_namespace": "acme/web",
            "web_url": "https://git.example.com/acme/web",
        })
    )
    step = closing(work, gitlab_transport=gl, apply=True).step_mr()

    assert step["status"] == "failed", step
    diag = step["mr-create-diagnostic"]
    assert diag["verdict"] == "confirmed-mismatch"
    assert diag["api-branch-sha"] == head
    assert diag["request-url"] == "https://git.example.com/api/v4/projects/4242/merge_requests"
    assert "confirmed-mismatch" in step["message"]
    assert diag["request-url"] in step["message"]


def test_steps_to_run_supports_to_step_and_validates_conflicts():
    """--to-step bounds the end of the step range and rejects incompatible step pairs."""
    assert taskclose.steps_to_run(to_step="merge") == ("mr", "pipeline", "merge")
    assert taskclose.steps_to_run(from_step="pipeline", to_step="merge") == ("pipeline", "merge")
    assert taskclose.steps_to_run(from_step="merge", to_step="merge") == ("merge",)
    assert taskclose.steps_to_run(to_step="all") == taskclose.STEPS

    with pytest.raises(ConfigError, match="--step и --to-step"):
        taskclose.steps_to_run(step="pipeline", to_step="merge")
    with pytest.raises(ConfigError, match="идёт после --to-step"):
        taskclose.steps_to_run(from_step="jira", to_step="merge")


def test_task_close_to_step_stops_before_jira_and_preserves_range_in_hints(work):
    """--from-step pipeline --to-step merge stops before the jira step."""
    git(work, "checkout", "-qb", BRANCH)
    (work / "change.txt").write_text("ok\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "ok")
    git(work, "push", "-qu", "origin", BRANCH)
    head = vcs.local_sha(work, "HEAD")
    open_mr = {**MR_OPEN, "sha": head, "head_pipeline": {**PIPELINE_SUCCESS, "sha": head}}
    merged_mr = {**MR_MERGED, "sha": head, "merge_commit_sha": head}
    encoded_branch = BRANCH.replace("/", "%2F")

    # 1. Without --force, stops at merge and preserves --to-step merge in the next hint.
    gl_no_force = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [open_mr])
        .add("GET", f"/merge_requests/{open_mr['iid']}", 200, open_mr)
        .add("GET", f"/repository/branches/{encoded_branch}", 200, {
            "name": BRANCH, "commit": {"id": head},
        })
        .add("GET", f"/pipelines/{PIPELINE_SUCCESS['id']}/jobs", 200, [JOB_OK])
    )
    jira_server = ProcessJira(bug("В работе"))
    blocked_report = taskclose.close(
        "WEB-310",
        branch=BRANCH,
        repo=str(work),
        profile=web_of_the_default_profile(),
        gitlab_client=gitlab_api(gl_no_force),
        jira_client=_login(jira_api(jira_server)),
        from_step="pipeline",
        to_step="merge",
        apply=True,
        force=False,
        sleep=lambda _: None,
    )
    assert blocked_report["ok"] is False
    assert blocked_report["stopped-at"] == "merge", blocked_report
    assert [s["step"] for s in blocked_report["steps"]] == ["issue", "pipeline", "merge"]
    assert "--to-step merge" in blocked_report["next"]

    # 2. With --apply --force, runs pipeline and merge and stops before jira.
    git(work, "update-ref", "refs/remotes/origin/master", head)
    gl_apply = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [open_mr])
        .add("GET", f"/merge_requests/{open_mr['iid']}", 200, open_mr)
        .sequence("GET", f"/repository/branches/{encoded_branch}", [
            (200, {"name": BRANCH, "commit": {"id": head}}),
            (404, {"message": "404 Branch Not Found"}),
        ])
        .add("PUT", f"/merge_requests/{open_mr['iid']}/merge", 200, merged_mr)
        .add("GET", "/pipelines?", 200, [{**PIPELINE_SUCCESS, "sha": head, "ref": "master"}])
        .add("GET", f"/pipelines/{PIPELINE_SUCCESS['id']}/jobs", 200, [JOB_OK])
    )
    ok_report = taskclose.close(
        "WEB-310",
        branch=BRANCH,
        repo=str(work),
        profile=web_of_the_default_profile(),
        gitlab_client=gitlab_api(gl_apply),
        jira_client=_login(jira_api(jira_server)),
        from_step="pipeline",
        to_step="merge",
        apply=True,
        force=True,
        sleep=lambda _: None,
    )
    assert ok_report["ok"] is True, ok_report
    assert [s["step"] for s in ok_report["steps"]] == ["issue", "pipeline", "merge"]
    assert not jira_server.moves()
    assert "--from-step jira" in ok_report["next"]


def test_pipeline_wait_reports_failed_parallel_job_early_and_keeps_waiting(work):
    """When a parallel job fails, its name and link are printed immediately while waiting
    continues.
    """
    git(work, "checkout", "-qb", BRANCH)
    (work / "book.md").write_text("change\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "book")
    git(work, "push", "-qu", "origin", BRANCH)
    head = vcs.local_sha(work, "HEAD")

    running_pl = {**PIPELINE_RUNNING, "id": 184100, "sha": head}
    failed_pl = {**PIPELINE_SUCCESS, "id": 184100, "status": "failed", "sha": head}
    mr_running = {**MR_OPEN, "sha": head, "head_pipeline": running_pl}
    mr_failed = {**MR_OPEN, "sha": head, "head_pipeline": failed_pl}
    book_failed = {
        **JOB_FAILED,
        "id": 9901,
        "name": "book-check",
        "failure_reason": "script_failure",
        "web_url": "https://git.example.com/acme/web/-/jobs/9901",
    }
    compile_running = {**JOB_RUNNING, "id": 9902, "name": "build-app"}
    compile_ok = {**JOB_OK, "id": 9902, "name": "build-app"}
    job_allowed = {**JOB_FAILED, "id": 9903, "name": "typo-check", "allow_failure": True}

    encoded_branch = BRANCH.replace("/", "%2F")
    gl = (
        RouteTransport()
        .add("GET", f"/repository/branches/{encoded_branch}", 200, {
            "name": BRANCH, "commit": {"id": head},
        })
        .sequence("GET", "/merge_requests?", [
            (200, [mr_running]),
            (200, [mr_running]),
            (200, [mr_failed]),
        ])
        .sequence("GET", "/merge_requests/62", [
            (200, mr_running),
            (200, mr_running),
            (200, mr_failed),
        ])
        .sequence("GET", "/pipelines/184100/jobs", [
            (200, [book_failed, compile_running, job_allowed]),
            (200, [book_failed, compile_running, job_allowed]),
            (200, [book_failed, compile_ok, job_allowed]),
        ])
        .add("GET", "/jobs/9901/trace", 200, "error in book")
    )
    events = []
    step = closing(
        work, branch=BRANCH, gitlab_transport=gl, apply=True, events=events.append,
    ).step_pipeline()

    assert step["status"] == "failed", step
    assert step["expected-sha"] == head
    assert step["pipeline"]["id"] == 184100 and step["pipeline"]["status"] == "failed"
    early_lines = [line for line in events if "book-check" in line and "уже упало задание" in line]
    assert len(early_lines) == 1, events
    assert "https://git.example.com/acme/web/-/jobs/9901" in early_lines[0]
    assert not any("typo-check" in line and "уже упало" in line for line in events)


def test_step_merge_deletes_leftover_source_branch_when_safe(work):
    """If the source branch still points to the merged commit and has no open MRs, the step deletes
    it.
    """
    git(work, "checkout", "-qb", BRANCH)
    (work / "fix.txt").write_text("fix\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "fix")
    git(work, "push", "-qu", "origin", BRANCH)
    head = vcs.local_sha(work, "HEAD")
    git(work, "push", "-q", "origin", f"{head}:refs/heads/master")

    open_mr = {**MR_OPEN, "sha": head, "head_pipeline": {**PIPELINE_SUCCESS, "sha": head}}
    merged_mr = {**MR_MERGED, "sha": head, "merge_commit_sha": head}
    encoded_branch = BRANCH.replace("/", "%2F")
    gl = (
        RouteTransport()
        .add("GET", f"/merge_requests?source_branch={encoded_branch}", 200, [open_mr])
        .add("GET", f"/merge_requests?target_branch={encoded_branch}&state=opened", 200, [])
        .add("GET", f"/merge_requests/{open_mr['iid']}", 200, open_mr)
        .add("PUT", f"/merge_requests/{open_mr['iid']}/merge", 200, merged_mr)
        .sequence("GET", f"/repository/branches/{encoded_branch}", [
            (200, {"name": BRANCH, "protected": False, "commit": {"id": head}}),
            (200, {"name": BRANCH, "protected": False, "commit": {"id": head}}),
            (404, {"message": "404 Branch Not Found"}),
        ])
        .add("DELETE", f"/repository/branches/{encoded_branch}", 204, "")
        .add("GET", "/pipelines?", 200, [{**PIPELINE_SUCCESS, "sha": head, "ref": "master"}])
        .add("GET", f"/pipelines/{PIPELINE_SUCCESS['id']}/jobs", 200, [JOB_OK])
    )
    events = []
    step = closing(
        work, branch=BRANCH, gitlab_transport=gl, apply=True, force=True, events=events.append,
    ).step_merge()

    assert step["status"] == "ok", step
    assert gl.made("DELETE", f"/repository/branches/{encoded_branch}")
    assert step["source-branch"]["removed"] is True
    assert step["source-branch"]["deleted-by-devflow"] is True
    assert any("удалена" in line and BRANCH in line for line in events)


def test_step_merge_keeps_source_branch_with_new_commits_or_open_target_mr(work):
    """A branch with newer commits or an open MR targeting it is not deleted."""
    git(work, "checkout", "-qb", BRANCH)
    (work / "fix.txt").write_text("fix\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "fix")
    git(work, "push", "-qu", "origin", BRANCH)
    head = vcs.local_sha(work, "HEAD")
    git(work, "push", "-q", "origin", f"{head}:refs/heads/master")

    open_mr = {**MR_OPEN, "sha": head, "head_pipeline": {**PIPELINE_SUCCESS, "sha": head}}
    merged_mr = {**MR_MERGED, "sha": head, "merge_commit_sha": head}
    encoded_branch = BRANCH.replace("/", "%2F")

    # Case 1: the branch has a new commit.
    gl_new_commit = (
        RouteTransport()
        .add("GET", f"/merge_requests?source_branch={encoded_branch}", 200, [open_mr])
        .add("GET", f"/merge_requests/{open_mr['iid']}", 200, open_mr)
        .add("PUT", f"/merge_requests/{open_mr['iid']}/merge", 200, merged_mr)
        .sequence("GET", f"/repository/branches/{encoded_branch}", [
            (200, {"name": BRANCH, "protected": False, "commit": {"id": head}}),
            (200, {"name": BRANCH, "protected": False, "commit": {"id": "f" * 40}}),
        ])
        .add("GET", "/pipelines?", 200, [{**PIPELINE_SUCCESS, "sha": head, "ref": "master"}])
        .add("GET", f"/pipelines/{PIPELINE_SUCCESS['id']}/jobs", 200, [JOB_OK])
    )
    step1 = closing(
        work, branch=BRANCH, gitlab_transport=gl_new_commit, apply=True, force=True,
    ).step_merge()
    assert step1["status"] == "ok", step1
    assert not gl_new_commit.made("DELETE", f"/repository/branches/{encoded_branch}")
    assert step1["source-branch"]["removed"] is False
    assert step1["source-branch"]["kept-reason"] == "new-commits"
    assert "не удалялась" in step1["warning"]

    # Case 2: same commit, but open MR !700 targets the branch.
    gl_targeted = (
        RouteTransport()
        .add("GET", f"/merge_requests?source_branch={encoded_branch}", 200, [open_mr])
        .add("GET", f"/merge_requests?target_branch={encoded_branch}&state=opened", 200, [
            {"iid": 700, "state": "opened", "target_branch": BRANCH},
        ])
        .add("GET", f"/merge_requests/{open_mr['iid']}", 200, open_mr)
        .add("PUT", f"/merge_requests/{open_mr['iid']}/merge", 200, merged_mr)
        .add("GET", f"/repository/branches/{encoded_branch}", 200, {
            "name": BRANCH, "protected": False, "commit": {"id": head},
        })
        .add("GET", "/pipelines?", 200, [{**PIPELINE_SUCCESS, "sha": head, "ref": "master"}])
        .add("GET", f"/pipelines/{PIPELINE_SUCCESS['id']}/jobs", 200, [JOB_OK])
    )
    step2 = closing(
        work, branch=BRANCH, gitlab_transport=gl_targeted, apply=True, force=True,
    ).step_merge()
    assert step2["status"] == "ok"
    assert not gl_targeted.made("DELETE", f"/repository/branches/{encoded_branch}")
    assert step2["source-branch"]["removed"] is False
    assert step2["source-branch"]["kept-reason"] == "targeted-by-open-mr"
    assert step2["source-branch"]["open-mrs"] == [700]
    assert "!700" in step2["warning"]


def test_mr_create_inline_description_and_conflict_before_network(work, tmp_path):
    """--description sets an inline description, and combining it with --description-file fails
    before any network call.
    """
    desc_file = tmp_path / "desc.md"
    desc_file.write_text("Из файла\n", encoding="utf-8")

    # The conflicting options are rejected before calling GitLab or reading token environment
    # variables.
    with pytest.raises(ConfigError, match="--description-file"):
        taskclose.mr_create(
            "feat/inline-desc",
            profile=CONTOUR,
            repo=str(work),
            title="Тест",
            description="Инлайн текст",
            description_file=str(desc_file),
            gitlab_client=None,
        )

    git(work, "checkout", "-qb", "feat/inline-desc")
    (work / "a.txt").write_text("hello\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "init")
    head = vcs.local_sha(work, "HEAD")
    created_mr = {
        **MR_OPEN,
        "iid": 81,
        "source_branch": "feat/inline-desc",
        "title": "Удален лишний файл",
        "description": "Удален устаревший шаблон",
        "sha": head,
        "web_url": "https://git.example.com/group/proj/-/merge_requests/81",
    }
    gl = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/merge_requests", 201, created_mr)
        .add("GET", "/merge_requests/81", 200, created_mr)
    )
    report = taskclose.mr_create(
        "feat/inline-desc",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        target="master",
        title="Удален лишний файл",
        description="Удален устаревший шаблон",
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(gl),
    )

    assert report["ok"] is True, report
    post_call = next(c for c in gl.calls if c["method"] == "POST" and "/merge_requests" in c["url"])
    payload = json.loads(post_call["data"].decode("utf-8"))
    assert payload["description"] == "Удален устаревший шаблон"
    assert "note" not in report["steps"][-1]


def test_mr_create_mcp_budget_caps_wait_and_returns_continuation_hint(work):
    """mcp_budget caps wait duration in MCP mode and returns the MR, pipeline, and next hint."""
    git(work, "checkout", "-qb", "feat/mcp-cap")
    (work / "a.txt").write_text("hello\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "init")
    head = vcs.local_sha(work, "HEAD")
    running_pipeline = {
        **PIPELINE_RUNNING,
        "id": 7771,
        "sha": head,
        "ref": "feat/mcp-cap",
        "web_url": "https://git.example.com/group/proj/-/pipelines/7771",
    }
    open_mr = {
        **MR_OPEN,
        "iid": 92,
        "source_branch": "feat/mcp-cap",
        "title": "Тест лимита MCP",
        "sha": head,
        "head_pipeline": running_pipeline,
        "web_url": "https://git.example.com/group/proj/-/merge_requests/92",
    }
    gl = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [open_mr])
        .add("GET", "/merge_requests/92/pipelines", 200, [running_pipeline])
        .add("GET", "/merge_requests/92", 200, open_mr)
        .add("GET", "/repository/branches/feat%2Fmcp-cap", 200, {"name": "feat/mcp-cap", "commit": {"id": head}})
        .add("GET", "/pipelines?", 200, [running_pipeline])
        .add("GET", "/pipelines/7771/jobs", 200, [JOB_RUNNING])
    )
    now = {"t": 0.0}
    sleeps = []

    def fake_sleep(sec):
        sleeps.append(sec)
        now["t"] += sec

    report = taskclose.mr_create(
        "feat/mcp-cap",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        target="master",
        title="Тест лимита MCP",
        apply=True,
        poll=25,
        pipeline_timeout=2700,
        mcp_budget=120,
        gitlab_client=gitlab_api(gl),
        sleep=fake_sleep,
        clock=lambda: now["t"],
    )

    assert report["ok"] is True
    assert report["pending"] is True
    assert report["mcp-wait-capped"] is True
    assert report["mcp-wait-budget"] == 120
    assert report["stopped-at"] == "pipeline"
    # Total wait time stays within the 120s MCP budget (the final sleep is capped to the
    # remaining time).
    assert now["t"] == 120.0
    assert sleeps == [25, 25, 25, 25, 20.0]
    pipe_step = report["steps"][-1]
    assert pipe_step["step"] == "pipeline"
    assert pipe_step["status"] == "timeout"
    assert pipe_step["mcp-wait-capped"] is True
    assert pipe_step["mcp-wait-budget"] == 120
    assert pipe_step["merge-request"]["url"] == open_mr["web_url"]
    assert pipe_step["pipeline"]["id"] == 7771
    assert "120" in pipe_step["message"]
    assert "--from-step pipeline" in report["next"]
    assert "devflowctl wait" in report["next"]
    assert open_mr["web_url"] in report["next"]
    # The CLI resume command keeps the standard timeout rather than the capped 120s budget.
    assert "--pipeline-timeout 120" not in report["next"]
    compact = brief.procedure_answer(report, "mr-create")
    assert compact["ok"] is True
    assert compact["pending"] is True
    assert compact["mcp-wait-capped"] is True
    assert compact["mcp-wait-budget"] == 120

    # A regular user timeout without mcp_budget still fails with ok=False and no pending flag.
    now_regular = {"t": 0.0}
    regular = taskclose.mr_create(
        "feat/mcp-cap",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        target="master",
        title="Тест лимита MCP",
        apply=True,
        poll=25,
        pipeline_timeout=50,
        gitlab_client=gitlab_api(gl),
        sleep=lambda sec: now_regular.__setitem__("t", now_regular["t"] + sec),
        clock=lambda: now_regular["t"],
    )
    assert regular["ok"] is False
    assert "pending" not in regular
    assert "mcp-wait-capped" not in regular
    assert regular["stopped-at"] == "pipeline"

    # An explicit --pipeline-timeout smaller than mcp_budget also expires naturally (ok=False).
    now_short = {"t": 0.0}
    short_timeout = taskclose.mr_create(
        "feat/mcp-cap",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        target="master",
        title="Тест лимита MCP",
        apply=True,
        poll=25,
        pipeline_timeout=50,
        mcp_budget=120,
        gitlab_client=gitlab_api(gl),
        sleep=lambda sec: now_short.__setitem__("t", now_short["t"] + sec),
        clock=lambda: now_short["t"],
    )
    assert short_timeout["ok"] is False
    assert "pending" not in short_timeout
    assert "mcp-wait-capped" not in short_timeout


def test_mr_create_wrong_branch_refuses_with_worktree_hint_in_error_and_next(work):
    """Running mr-create --apply from a checkout on another branch (master) still refuses without
    switching branches, and suggests a ready git worktree add command and retrying with
    --repo.
    """
    git(work, "checkout", "-qb", "feat/other-branch")
    (work / "other.txt").write_text("work\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "other")
    git(work, "checkout", "-q", "master")
    gl = RouteTransport().add("GET", "/merge_requests?", 200, [])

    report = taskclose.mr_create(
        "feat/other-branch",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        target="master",
        title="Доработка в отдельной ветке",
        apply=True,
        gitlab_client=gitlab_api(gl),
    )

    assert report["ok"] is False
    assert report["stopped-at"] == "mr"
    # Working tree branch was not switched.
    assert vcs.current_branch(work) == "master"
    mr_step = report["steps"][-1]
    assert mr_step["status"] == "failed"
    assert "Переключение веток инструмент не делает" in mr_step["message"]
    wt = mr_step["worktree-hint"]
    assert wt["worktree"].startswith("git -C ")
    assert " worktree add " in wt["worktree"]
    assert str(work) in wt["worktree"]
    assert "feat/other-branch" in wt["worktree"]
    assert "devflowctl mr-create" in wt["repeat"]
    assert "--repo " in wt["repeat"]
    assert wt["worktree"] in mr_step["message"]
    assert wt["repeat"] in mr_step["message"]
    assert wt["worktree"] in report["next"]
    assert wt["repeat"] in report["next"]


def test_mr_step_progress_event_names_mr_iid_url_and_head_sha_before_pipeline(work):
    """mr step progress line immediately prints MR number, URL, and short head SHA before waiting
    for the pipeline.
    """
    git(work, "checkout", "-qb", "feat/mr-progress")
    (work / "progress.txt").write_text("ok\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "progress")
    git(work, "push", "-q", "-u", "origin", "feat/mr-progress")
    head = vcs.local_sha(work, "HEAD")
    created_mr = {
        **MR_OPEN,
        "iid": 612,
        "source_branch": "feat/mr-progress",
        "target_branch": "master",
        "title": "Прогресс шага mr",
        "sha": head,
        "web_url": "https://git.example.com/group/proj/-/merge_requests/612",
    }
    green_pipeline = {
        **PIPELINE_RUNNING,
        "id": 8801,
        "status": "success",
        "sha": head,
        "ref": "refs/merge-requests/612/head",
        "web_url": "https://git.example.com/group/proj/-/pipelines/8801",
    }
    created_with_pipe = {**created_mr, "head_pipeline": green_pipeline}
    gl = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/merge_requests", 201, created_mr)
        .add("GET", "/merge_requests/612", 200, created_with_pipe)
        .add("GET", "/repository/branches/feat%2Fmr-progress", 200, {"name": "feat/mr-progress", "commit": {"id": head}})
        .add("GET", "/pipelines/8801/jobs", 200, [JOB_OK])
    )
    events = []

    report = taskclose.mr_create(
        "feat/mr-progress",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        target="master",
        title="Прогресс шага mr",
        apply=True,
        gitlab_client=gitlab_api(gl),
        events=events.append,
    )

    assert report["ok"] is True, report
    expected_mark = f"шаг mr: ok – MR !612 {created_mr['web_url']}, голова {head[:8]}"
    assert expected_mark in events
    pipe_idx = next(i for i, line in enumerate(events) if line.startswith("шаг pipeline:"))
    mr_idx = events.index(expected_mark)
    assert mr_idx < pipe_idx


def test_post_merge_wait_pins_target_pipeline_and_ignores_manual_run(work):
    """After merging an MR, a manual pipeline launched on the same branch/SHA must not hijack
    the target-pipeline wait from the original post-merge pipeline.
    """
    sha = merged_branch(work)
    merge_sha = "f" * 40
    push_running = {
        **PIPELINE_RUNNING,
        "id": 188683,
        "status": "running",
        "ref": "master",
        "sha": merge_sha,
        "source": "push",
    }
    push_success = {**push_running, "status": "success"}
    manual_running = {
        **PIPELINE_RUNNING,
        "id": 188684,
        "status": "running",
        "ref": "master",
        "sha": merge_sha,
        "source": "web",
    }
    transport = merging_transport(
        sha,
        pipelines=[
            (200, [push_running]),
            (200, [manual_running, push_success]),
        ],
    )
    step = verified(
        closing(work, repo=str(work), gitlab_transport=transport, apply=True, force=True),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result
    assert result["post-check"] == {"ok": True}
    assert result["target-pipeline"]["id"] == 188683
    assert result["target-pipeline"]["status"] == "success"
    pipe_calls = [
        call["url"]
        for call in transport.calls
        if call["method"] == "GET" and "/pipelines?" in call["url"]
    ]
    assert pipe_calls
    assert all(f"sha={merge_sha}" in url and "ref=master" in url for url in pipe_calls)


def test_post_merge_wait_prefers_push_pipeline_over_manual_on_first_read(work):
    """If both a manual pipeline and the post-merge push pipeline already exist on merge_commit_sha,
    pick the push pipeline instead of the newer manual one.
    """
    sha = merged_branch(work)
    merge_sha = "f" * 40
    push_success = {
        **PIPELINE_SUCCESS,
        "id": 188683,
        "ref": "master",
        "sha": merge_sha,
        "source": "push",
    }
    manual_running = {
        **PIPELINE_RUNNING,
        "id": 188684,
        "ref": "master",
        "sha": merge_sha,
        "source": "web",
    }
    transport = merging_transport(sha, pipelines=[(200, [manual_running, push_success])])
    step = verified(
        closing(work, repo=str(work), gitlab_transport=transport, apply=True, force=True),
        sha,
    )

    result = step.step_merge()

    assert result["status"] == "ok", result
    assert result["target-pipeline"]["id"] == 188683
    assert result["target-pipeline"]["status"] == "success"


def test_mr_create_rejects_gitlab_slug_in_repo_with_hint():
    """Passing a GitLab project slug in --repo fails fast before network calls with a clear hint."""
    with pytest.raises(ConfigError) as err1:
        taskclose.mr_create("", profile=CONTOUR, repo="acme/web-portal")
    text1 = str(err1.value)
    assert "--project acme/web-portal" in text1
    assert "--repo" in text1

    with pytest.raises(ConfigError) as err2:
        taskclose.mr_create(
            "feat/x", profile=CONTOUR, repo="acme/web-portal", project="acme/web-portal", target="main"
        )
    text2 = str(err2.value)
    assert "--repo" in text2
    assert "--project" in text2


def test_mr_create_cloneless_dry_run_apply_and_guardrails(tmp_path):
    """mr-create supports creating an MR without a local git repo when project, source, and target
    are explicit and the remote branch exists, while keeping foreign-key guardrails active.
    """
    remote_sha = "b" * 40
    created_mr = {
        **MR_OPEN,
        "iid": 701,
        "source_branch": "feat/remote-only",
        "target_branch": "main",
        "title": "Remote MR",
        "sha": remote_sha,
        "web_url": "https://git.example.com/acme/web-portal/-/merge_requests/701",
    }

    # Missing remote branch -> blocked.
    gl_missing = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Fremote-only", 404, {"message": "404 Branch Not Found"})
        .add("GET", "/merge_requests?", 200, [])
    )
    blocked = taskclose.mr_create(
        "feat/remote-only",
        profile=CONTOUR,
        repo=str(tmp_path),
        project="acme/web-portal",
        target="main",
        title="Remote MR",
        step="mr",
        gitlab_client=gitlab_api(gl_missing),
    )
    assert blocked["ok"] is False
    mr_blocked = next(s for s in blocked["steps"] if s["step"] == "mr")
    assert mr_blocked["status"] == "blocked"
    assert "удалённом GitLab" in mr_blocked["message"]

    # Dry-run with existing remote branch -> planned without local merge/push.
    gl_dry = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Fremote-only", 200, {"name": "feat/remote-only", "commit": {"id": remote_sha}})
        .add("GET", "/merge_requests?", 200, [])
    )
    planned = taskclose.mr_create(
        "feat/remote-only",
        profile=CONTOUR,
        repo=str(tmp_path),
        project="acme/web-portal",
        target="main",
        title="Remote MR",
        step="mr",
        gitlab_client=gitlab_api(gl_dry),
    )
    assert planned["ok"] is True, planned
    mr_step = next(s for s in planned["steps"] if s["step"] == "mr")
    assert mr_step["status"] == "planned"
    assert mr_step["branch"]["cloneless"] is True
    assert mr_step["branch"]["remote-sha"] == remote_sha
    assert all("запушить" not in item and "влить" not in item for item in mr_step["plan"])

    # Foreign issue key in description is still blocked under --apply in cloneless mode.
    gl_guard = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Fremote-only", 200, {"name": "feat/remote-only", "commit": {"id": remote_sha}})
        .add("GET", "/merge_requests?", 200, [])
    )
    guarded = taskclose.mr_create(
        "feat/remote-only",
        profile=CONTOUR,
        repo=str(tmp_path),
        project="acme/web-portal",
        target="main",
        title="Remote MR",
        description="Связано с WEB-999",
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(gl_guard),
    )
    assert guarded["ok"] is False
    mr_guarded = next(s for s in guarded["steps"] if s["step"] == "mr")
    assert mr_guarded["status"] == "blocked"
    assert "WEB-999" in mr_guarded["message"]

    # Apply creates and verifies the MR without calling local git.
    gl_apply = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Fremote-only", 200, {"name": "feat/remote-only", "commit": {"id": remote_sha}})
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/merge_requests", 201, created_mr)
        .add("GET", "/merge_requests/701", 200, created_mr)
    )
    applied = taskclose.mr_create(
        "feat/remote-only",
        profile=CONTOUR,
        repo=str(tmp_path),
        project="acme/web-portal",
        target="main",
        title="Remote MR",
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(gl_apply),
    )
    assert applied["ok"] is True, applied
    mr_applied = next(s for s in applied["steps"] if s["step"] == "mr")
    assert mr_applied["status"] == "ok"
    assert mr_applied["merge-request"]["iid"] == 701

    # Without explicit target (or project), non-git directory still fails the mr step.
    gl_no_target = RouteTransport().add("GET", "/projects/acme%2Fweb-portal", 200, {"default_branch": "main"})
    no_target = taskclose.mr_create(
        "feat/remote-only",
        profile=CONTOUR,
        repo=str(tmp_path),
        project="acme/web-portal",
        title="Remote MR",
        step="mr",
        gitlab_client=gitlab_api(gl_no_target),
    )
    assert no_target["ok"] is False
    mr_no_target = next(s for s in no_target["steps"] if s["step"] == "mr")
    assert mr_no_target["status"] == "failed"
    assert "не является рабочим деревом git" in mr_no_target["message"]


def test_mr_create_keeps_local_safety_checks_when_repo_is_git(work):
    """When --repo is a real git tree, explicit project/source/target do not bypass clean-tree checks."""
    git(work, "checkout", "-qb", "feat/local-dirty")
    (work / "clean.txt").write_text("committed\n", encoding="utf-8")
    git(work, "add", "clean.txt")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "work")
    (work / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    gl = RouteTransport().add("GET", "/merge_requests?", 200, [])

    report = taskclose.mr_create(
        "feat/local-dirty",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        target="master",
        title="Dirty tree MR",
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(gl),
    )

    assert report["ok"] is False
    mr_dirty = next(s for s in report["steps"] if s["step"] == "mr")
    assert mr_dirty["status"] == "failed"
    assert "рабочее дерево не чисто" in mr_dirty["message"]


def test_mr_create_auto_cloneless_from_foreign_git_cwd_and_explicit_repo_hint(tmp_path, monkeypatch):
    """When cwd is a git checkout of another project and --repo is not passed explicitly,
    mr-create with explicit project/source/target automatically switches to cloneless mode.
    When --repo is passed explicitly and points to a mismatched project without the branch,
    the refusal explains the project mismatch.
    """
    foreign = tmp_path / "foreign-repo"
    git(tmp_path, "init", "-q", "-b", "main", str(foreign))
    git(foreign, "remote", "add", "origin", "https://git.example.com/acme/other-project.git")
    (foreign / "readme.txt").write_text("other\n", encoding="utf-8")
    git(foreign, "add", "readme.txt")
    git(foreign, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "init")

    remote_sha = "c" * 40
    created_mr = {
        **MR_OPEN,
        "iid": 702,
        "source_branch": "feat/remote-only",
        "target_branch": "main",
        "title": "Remote MR",
        "sha": remote_sha,
        "web_url": "https://git.example.com/acme/web-portal/-/merge_requests/702",
    }

    monkeypatch.chdir(foreign)

    # 1. Default repo (not explicit) in a foreign git repo -> automatic cloneless dry-run & apply.
    logs = []
    gl_dry = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Fremote-only", 200, {"name": "feat/remote-only", "commit": {"id": remote_sha}})
        .add("GET", "/merge_requests?", 200, [])
    )
    planned = taskclose.mr_create(
        "feat/remote-only",
        profile=CONTOUR,
        project="acme/web-portal",
        target="main",
        title="Remote MR",
        step="mr",
        gitlab_client=gitlab_api(gl_dry),
        log=logs.append,
    )
    assert planned["ok"] is True, planned
    mr_step = next(s for s in planned["steps"] if s["step"] == "mr")
    assert mr_step["status"] == "planned"
    assert mr_step["branch"]["cloneless"] is True
    assert "acme/other-project" in mr_step["branch"]["cloneless-reason"]
    assert any("режим без локального клона" in line and "acme/other-project" in line for line in logs)

    gl_apply = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Fremote-only", 200, {"name": "feat/remote-only", "commit": {"id": remote_sha}})
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/merge_requests", 201, created_mr)
        .add("GET", "/merge_requests/702", 200, created_mr)
    )
    applied = taskclose.mr_create(
        "feat/remote-only",
        profile=CONTOUR,
        project="acme/web-portal",
        target="main",
        title="Remote MR",
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(gl_apply),
    )
    assert applied["ok"] is True, applied
    mr_applied = next(s for s in applied["steps"] if s["step"] == "mr")
    assert mr_applied["status"] == "ok"
    assert mr_applied["branch"]["cloneless"] is True
    assert mr_applied["merge-request"]["iid"] == 702

    # 2. Foreign host origin (e.g. github.com) triggers auto-cloneless even for numeric --project.
    gh_repo = tmp_path / "github-repo"
    git(tmp_path, "init", "-q", "-b", "main", str(gh_repo))
    git(gh_repo, "remote", "add", "origin", "https://github.com/example/tooling.git")
    monkeypatch.chdir(gh_repo)
    gl_num = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Fremote-only", 200, {"name": "feat/remote-only", "commit": {"id": remote_sha}})
        .add("GET", "/merge_requests?", 200, [])
    )
    planned_num = taskclose.mr_create(
        "feat/remote-only",
        profile=CONTOUR,
        project="4242",
        target="main",
        title="Remote MR",
        step="mr",
        gitlab_client=gitlab_api(gl_num),
    )
    assert planned_num["ok"] is True, planned_num
    mr_num = next(s for s in planned_num["steps"] if s["step"] == "mr")
    assert mr_num["branch"]["cloneless"] is True
    assert "github.com" in mr_num["branch"]["cloneless-reason"]

    # 3. Explicit --repo pointing to a foreign git checkout without the branch stays local and
    #    reports a clear project-mismatch hint.
    gl_explicit = RouteTransport().add("GET", "/merge_requests?", 200, [])
    blocked = taskclose.mr_create(
        "feat/remote-only",
        profile=CONTOUR,
        repo=str(foreign),
        project="acme/web-portal",
        target="main",
        title="Remote MR",
        step="mr",
        gitlab_client=gitlab_api(gl_explicit),
    )
    assert blocked["ok"] is False
    mr_blocked = next(s for s in blocked["steps"] if s["step"] == "mr")
    assert mr_blocked["status"] == "blocked"
    assert "acme/other-project" in mr_blocked["message"]
    assert "acme/web-portal" in mr_blocked["message"]
    assert "--repo" in mr_blocked["message"]

    # 4. Default repo matching --project stays in local mode and keeps dirty-tree checks.
    matching = tmp_path / "matching-repo"
    git(tmp_path, "init", "-q", "-b", "feat/local-dirty", str(matching))
    git(matching, "remote", "add", "origin", "https://git.example.com/acme/web-portal.git")
    (matching / "a.txt").write_text("base\n", encoding="utf-8")
    git(matching, "add", "a.txt")
    git(matching, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "init")
    (matching / "dirty.txt").write_text("wip\n", encoding="utf-8")
    monkeypatch.chdir(matching)
    gl_match = RouteTransport().add("GET", "/merge_requests?", 200, [])
    dirty = taskclose.mr_create(
        "feat/local-dirty",
        profile=CONTOUR,
        project="acme/web-portal",
        target="main",
        title="Local MR",
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(gl_match),
    )
    assert dirty["ok"] is False
    mr_dirty_match = next(s for s in dirty["steps"] if s["step"] == "mr")
    assert mr_dirty_match["status"] == "failed"
    assert "рабочее дерево не чисто" in mr_dirty_match["message"]


def test_mr_create_branch_alias_and_auto_cloneless_without_target_and_blocked_event(tmp_path, monkeypatch):
    """mr-create accepts branch as an alias for source, rejects conflicts before I/O, switches
    to cloneless automatically from a foreign git cwd even without explicit --target (using
    GitLab default_branch), and prints the stop reason in blocked step events.
    """
    foreign = tmp_path / "foreign-no-target"
    git(tmp_path, "init", "-q", "-b", "main", str(foreign))
    git(foreign, "remote", "add", "origin", "https://git.example.com/acme/other-project.git")
    monkeypatch.chdir(foreign)

    untouched = RouteTransport()
    with pytest.raises(ConfigError) as conflict:
        taskclose.mr_create(
            "feat/a",
            branch="feat/b",
            profile=CONTOUR,
            project="acme/web-portal",
            gitlab_client=gitlab_api(untouched),
        )
    assert "source=feat/a" in str(conflict.value) and "branch=feat/b" in str(conflict.value)
    assert untouched.calls == []

    remote_sha = "d" * 40
    gl = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Falias", 200, {"name": "feat/alias", "commit": {"id": remote_sha}})
        .add("GET", "/merge_requests?", 200, [])
        .add("GET", "/projects/acme%2Fweb-portal", 200, {"default_branch": "develop"})
    )
    planned = taskclose.mr_create(
        branch="feat/alias",
        profile=CONTOUR,
        project="acme/web-portal",
        title="Alias MR",
        step="mr",
        gitlab_client=gitlab_api(gl),
    )
    assert planned["ok"] is True, planned
    assert planned["target"] == "develop"
    assert planned["branch-source"] == "аргумент --branch"
    mr_step = next(s for s in planned["steps"] if s["step"] == "mr")
    assert mr_step["status"] == "planned"
    assert mr_step["branch"]["cloneless"] is True

    # Blocked cloneless step (missing --title) emits the reason right on the step event line.
    events = []
    gl_no_title = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Falias", 200, {"name": "feat/alias", "commit": {"id": remote_sha}})
        .add("GET", "/merge_requests?", 200, [])
    )
    blocked = taskclose.mr_create(
        branch="feat/alias",
        profile=CONTOUR,
        project="acme/web-portal",
        target="master",
        step="mr",
        gitlab_client=gitlab_api(gl_no_title),
        events=events.append,
    )
    assert blocked["ok"] is False
    assert any("шаг mr: blocked –" in line and "--title" in line for line in events)


def test_confluence_get_save_alias_and_conflict(tmp_path):
    """confluence-get (page_export) accepts save as an alias for out and rejects conflicts before I/O."""
    dest = tmp_path / "page.xhtml"
    page_body = {
        "id": "200156",
        "title": "Документ",
        "space": {"key": "DOC"},
        "version": {"number": 3},
        "body": {"storage": {"value": "<h1>Заголовок</h1><p>Текст</p>"}},
        "_links": {"base": "https://wiki.example.com", "webui": "/pages/200156"},
    }
    transport = RouteTransport().add("GET", "/rest/api/content/200156", 200, page_body)
    wiki = JsonApi("https://wiki.example.com/rest/api", transport=transport)
    report = taskclose.page_export(
        "200156", profile=CONTOUR, save=str(dest), client=wiki
    )
    assert report["ok"] is True
    assert dest.read_text(encoding="utf-8") == "<h1>Заголовок</h1><p>Текст</p>"

    untouched = RouteTransport()
    for bad_kw in (
        {"out": str(tmp_path / "a.xhtml"), "save": str(tmp_path / "b.xhtml")},
        {"out": str(tmp_path / "a.xhtml"), "output": str(tmp_path / "b.xhtml")},
        {"save": str(tmp_path / "a.xhtml"), "output": str(tmp_path / "b.xhtml")},
        {
            "out": str(tmp_path / "a.xhtml"),
            "save": str(tmp_path / "a.xhtml"),
            "output": str(tmp_path / "b.xhtml"),
        },
    ):
        with pytest.raises(ConfigError) as err:
            taskclose.page_export(
                "200156",
                profile=CONTOUR,
                client=JsonApi("https://wiki.example.com/rest/api", transport=untouched),
                **bad_kw,
            )
        assert "пути сохранения" in str(err.value)
    assert untouched.calls == []

    dest_output = tmp_path / "page-output.xhtml"
    out_transport = RouteTransport().add("GET", "/rest/api/content/200156", 200, page_body)
    out_report = taskclose.page_export(
        "200156",
        profile=CONTOUR,
        output=str(dest_output),
        client=JsonApi("https://wiki.example.com/rest/api", transport=out_transport),
    )
    assert out_report["ok"] is True
    assert dest_output.read_text(encoding="utf-8") == "<h1>Заголовок</h1><p>Текст</p>"


def test_mr_create_remove_and_keep_source_branch_flags(work):
    """mr-create accepts --remove-source-branch / --keep-source-branch, rejects conflicts, and
    propagates the choice to both MR creation and merge payloads.
    """
    git(work, "checkout", "-qb", "feat/branch-removal")
    (work / "flag.txt").write_text("ok\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "flag")
    git(work, "push", "-q", "-u", "origin", "feat/branch-removal")
    head = vcs.local_sha(work, "HEAD")

    # Conflicting flags fail immediately before any network call.
    untouched = RouteTransport()
    with pytest.raises(ConfigError) as conflict:
        taskclose.mr_create(
            "feat/branch-removal",
            profile=CONTOUR,
            repo=str(work),
            project="4242",
            target="master",
            title="Conflicting branch flags",
            remove_source_branch=True,
            keep_source_branch=True,
            gitlab_client=gitlab_api(untouched),
        )
    assert "--remove-source-branch" in str(conflict.value)
    assert "--keep-source-branch" in str(conflict.value)
    assert untouched.calls == []

    # Explicit --remove-source-branch confirms the default (remove_source_branch=True).
    created_remove = {
        **MR_OPEN,
        "iid": 701,
        "source_branch": "feat/branch-removal",
        "target_branch": "master",
        "title": "Delete branch explicitly",
        "sha": head,
    }
    gl_remove = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/projects/4242/merge_requests", 201, created_remove)
        .add("GET", "/projects/4242/merge_requests/701", 200, created_remove)
    )
    rep_remove = taskclose.mr_create(
        "feat/branch-removal",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        target="master",
        title="Delete branch explicitly",
        remove_source_branch=True,
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(gl_remove),
    )
    assert rep_remove["ok"] is True, rep_remove
    post_remove = next(c for c in gl_remove.calls if c["method"] == "POST")
    assert json.loads(post_remove["data"])["remove_source_branch"] is True

    # CLI accepts both flags on mr-create and task-close without unrecognized-argument errors.
    parser = cli.build_parser()
    parsed_rm = parser.parse_args(["mr-create", "--source", "feat/x", "--remove-source-branch"])
    assert parsed_rm.remove_source_branch is True and parsed_rm.keep_source_branch is False
    parsed_keep = parser.parse_args(["task-close", "--issue", "WEB-1", "--keep-source-branch"])
    assert parsed_keep.keep_source_branch is True and parsed_keep.remove_source_branch is False

    # --keep-source-branch sends remove_source_branch=False on create and
    # should_remove_source_branch=False on merge without deleting the branch.
    created_keep = {**created_remove, "iid": 702, "title": "Keep source branch"}
    gl_keep = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/projects/4242/merge_requests", 201, created_keep)
        .add("GET", "/projects/4242/merge_requests/702", 200, created_keep)
    )
    rep_keep = taskclose.mr_create(
        "feat/branch-removal",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        target="master",
        title="Keep source branch",
        keep_source_branch=True,
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(gl_keep),
    )
    assert rep_keep["ok"] is True, rep_keep
    post_keep = next(c for c in gl_keep.calls if c["method"] == "POST")
    assert json.loads(post_keep["data"])["remove_source_branch"] is False

    # Merge step with --keep-source-branch passes should_remove_source_branch=False and skips
    # post-merge branch deletion.
    merged_mr = {
        **created_keep,
        "state": "merged",
        "merge_commit_sha": head,
    }
    green_pipe = {
        **PIPELINE_SUCCESS,
        "id": 9101,
        "sha": head,
        "ref": "refs/merge-requests/702/head",
    }
    mergeable_mr = {
        **created_keep,
        "merge_status": "can_be_merged",
        "detailed_merge_status": "mergeable",
        "head_pipeline": green_pipe,
        "blocking_discussions_resolved": True,
        "has_conflicts": False,
    }
    gl_merge = (
        RouteTransport()
        .add("GET", "/jobs", 200, [JOB_OK])
        .add("GET", "/repository/branches", 200, branch_card(head))
        .add("GET", "/projects/4242/merge_requests/702/pipelines", 200, [green_pipe])
        .add("GET", "/projects/4242/pipelines/9101", 200, green_pipe)
        .add("GET", "/projects/4242/merge_requests/702", 200, mergeable_mr)
        .add("GET", "/merge_requests?", 200, [mergeable_mr])
        .add("PUT", "/projects/4242/merge_requests/702/merge", 200, merged_mr)
        .add("GET", "/projects/4242/pipelines?", 200, [green_pipe])
    )
    # Fast-forward remote master in origin so local ancestor check passes cleanly.
    git(work, "push", "-q", "origin", f"{head}:refs/heads/master")
    rep_merge = taskclose.mr_create(
        "feat/branch-removal",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        target="master",
        keep_source_branch=True,
        merge=True,
        force=True,
        skip_ci=True,
        from_step="merge",
        apply=True,
        gitlab_client=gitlab_api(gl_merge),
    )
    assert rep_merge["ok"] is True, rep_merge["steps"]
    put_merge = next(c for c in gl_merge.calls if c["method"] == "PUT")
    assert json.loads(put_merge["data"])["should_remove_source_branch"] is False
    assert not any(c["method"] == "DELETE" for c in gl_merge.calls)
    merge_step = next(s for s in rep_merge["steps"] if s["step"] == "merge")
    assert merge_step["source-branch"] == {
        "name": "feat/branch-removal",
        "removed": False,
        "kept": True,
    }


def test_mr_create_auto_resolves_existing_worktree_and_hints_when_repo_explicit(work, tmp_path, monkeypatch):
    """When the source branch is already checked out in a linked worktree:
    - omitting --repo automatically switches to that worktree without touching the main checkout;
    - explicitly pinning --repo on another branch fails with a direct --repo hint to the existing
      worktree rather than a broken `git worktree add` command.
    """
    wt_dir = tmp_path / "wt-linked-branch"
    git(work, "worktree", "add", "-q", "-b", "feat/linked-wt", str(wt_dir), "master")
    (wt_dir / "linked.txt").write_text("from worktree\n", encoding="utf-8")
    git(wt_dir, "add", ".")
    git(wt_dir, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "wt commit")
    head = vcs.local_sha(wt_dir, "HEAD")

    assert vcs.current_branch(work) == "master"
    assert Path(vcs.find_branch_worktree(work, "feat/linked-wt")).resolve() == wt_dir.resolve()

    # 1. Implicit --repo from main checkout (`master`) auto-resolves to the existing worktree.
    monkeypatch.chdir(work)
    created_mr = {
        **MR_OPEN,
        "iid": 705,
        "source_branch": "feat/linked-wt",
        "target_branch": "master",
        "title": "Auto worktree MR",
        "sha": head,
    }
    gl_auto = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/projects/4242/merge_requests", 201, created_mr)
        .add("GET", "/projects/4242/merge_requests/705", 200, created_mr)
    )
    events = []
    rep_auto = taskclose.mr_create(
        "feat/linked-wt",
        profile=CONTOUR,
        repo=".",
        repo_explicit=False,
        project="4242",
        target="master",
        title="Auto worktree MR",
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(gl_auto),
        events=events.append,
    )
    assert rep_auto["ok"] is True, rep_auto
    assert vcs.current_branch(work) == "master"
    assert any("найден worktree ветки feat/linked-wt" in e for e in events)
    assert vcs.remote_sha(work, "feat/linked-wt") == head

    # 2. Explicit --repo pinned to `work` (on master) refuses and points directly to wt_dir.
    gl_explicit = RouteTransport().add("GET", "/merge_requests?", 200, [])
    rep_explicit = taskclose.mr_create(
        "feat/linked-wt",
        profile=CONTOUR,
        repo=str(work),
        repo_explicit=True,
        project="4242",
        target="master",
        title="Explicit wrong checkout",
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(gl_explicit),
    )
    assert rep_explicit["ok"] is False
    mr_step = rep_explicit["steps"][-1]
    assert mr_step["status"] == "failed"
    wt_hint = mr_step["worktree-hint"]
    assert Path(wt_hint["existing-worktree"]).resolve() == wt_dir.resolve()
    assert "worktree" not in wt_hint
    assert "worktree add" not in mr_step["message"]
    assert str(wt_dir.resolve()) in wt_hint["repeat"]
    assert str(wt_dir.resolve()) in rep_explicit["next"]


def test_ux32_mr_create_pycache_only_dirty_hint_ru_and_en(work):
    """When mr-create refuses on a dirty working tree containing only __pycache__/ or *.pyc,
    it keeps the safety refusal and adds a localized RU/EN hint recommending cleanup or
    .gitignore. Mixed or non-pycache changes omit that hint.
    """
    from devflowctl import brief, i18n

    git(work, "checkout", "-qb", "feat/pycache-dirty")
    (work / "app.py").write_text("x = 1\n", encoding="utf-8")
    git(work, "add", "app.py")
    git(work, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "work")

    # Dirty ONLY because of untracked __pycache__/ and *.pyc.
    pycache_dir = work / "pkg" / "__pycache__"
    pycache_dir.mkdir(parents=True)
    (pycache_dir / "app.cpython-314.pyc").write_bytes(b"\x00\x00")
    (work / "stray.pyc").write_bytes(b"\x00\x00")

    try:
        # RU apply refusal includes pycache hint on step, report, compact MCP answer, and brief text.
        i18n.set_lang("ru")
        gl_ru = RouteTransport().add("GET", "/merge_requests?", 200, [])
        rep_ru = taskclose.mr_create(
            "feat/pycache-dirty",
            profile=CONTOUR,
            repo=str(work),
            project="4242",
            target="master",
            title="Pycache dirty MR",
            step="mr",
            apply=True,
            gitlab_client=gitlab_api(gl_ru),
        )
        assert rep_ru["ok"] is False
        mr_ru = next(s for s in rep_ru["steps"] if s["step"] == "mr")
        assert mr_ru["status"] == "failed"
        assert "рабочее дерево не чисто" in mr_ru["message"]
        assert "__pycache__/" in mr_ru["hint"] and ".gitignore" in mr_ru["hint"]
        assert "удалите" in mr_ru["hint"]
        assert rep_ru["hint"] == mr_ru["hint"]
        compact_ru = brief.procedure_answer(rep_ru, "mr-create")
        assert compact_ru["hint"] == rep_ru["hint"]
        assert compact_ru["steps"][-1]["hint"] == mr_ru["hint"]
        text_ru = brief.text(rep_ru, "mr-create")
        assert "подсказка:" in text_ru and "__pycache__/" in text_ru

        # EN apply refusal localizes the hint and brief label.
        i18n.set_lang("en")
        gl_en = RouteTransport().add("GET", "/merge_requests?", 200, [])
        rep_en = taskclose.mr_create(
            "feat/pycache-dirty",
            profile=CONTOUR,
            repo=str(work),
            project="4242",
            target="master",
            title="Pycache dirty MR",
            step="mr",
            apply=True,
            gitlab_client=gitlab_api(gl_en),
        )
        assert rep_en["ok"] is False
        mr_en = next(s for s in rep_en["steps"] if s["step"] == "mr")
        assert mr_en["status"] == "failed"
        assert "рабочее дерево не чисто" in mr_en["message"]
        assert "__pycache__/" in mr_en["hint"] and ".gitignore" in mr_en["hint"]
        assert "remove" in mr_en["hint"]
        assert rep_en["hint"] == mr_en["hint"]
        text_en = brief.text(rep_en, "mr-create")
        assert "hint:" in text_en and "__pycache__/" in text_en

        # Mixed dirty tree (__pycache__/ + real file) must NOT emit the pycache-only hint.
        (work / "real.txt").write_text("uncommitted edit\n", encoding="utf-8")
        gl_mixed = RouteTransport().add("GET", "/merge_requests?", 200, [])
        rep_mixed = taskclose.mr_create(
            "feat/pycache-dirty",
            profile=CONTOUR,
            repo=str(work),
            project="4242",
            target="master",
            title="Mixed dirty MR",
            step="mr",
            apply=True,
            gitlab_client=gitlab_api(gl_mixed),
        )
        assert rep_mixed["ok"] is False
        mr_mixed = next(s for s in rep_mixed["steps"] if s["step"] == "mr")
        assert mr_mixed["status"] == "failed"
        assert "hint" not in mr_mixed
        assert "hint" not in rep_mixed
    finally:
        i18n.set_lang(None)


def test_ux32_mr_create_uncommitted_before_mr_pycache_hint_ru_and_en(work):
    """Fresh branch at target HEAD dirty only with __pycache__/ also attaches the localized hint."""
    from devflowctl import i18n

    git(work, "checkout", "-qb", "feat/fresh-pycache")
    pycache_dir = work / "__pycache__"
    pycache_dir.mkdir()
    (pycache_dir / "mod.cpython-314.pyc").write_bytes(b"\x00\x00")

    try:
        for lang, word in (("ru", "удалите"), ("en", "remove")):
            i18n.set_lang(lang)
            gl = RouteTransport().add("GET", "/merge_requests?", 200, [])
            rep = taskclose.mr_create(
                "feat/fresh-pycache",
                profile=CONTOUR,
                repo=str(work),
                project="4242",
                target="master",
                title="Fresh pycache MR",
                step="mr",
                apply=False,
                gitlab_client=gitlab_api(gl),
            )
            assert rep["ok"] is False
            mr_step = next(s for s in rep["steps"] if s["step"] == "mr")
            assert mr_step["status"] == "blocked"
            assert "__pycache__/" in mr_step["hint"] and ".gitignore" in mr_step["hint"]
            assert word in mr_step["hint"]
            assert rep["hint"] == mr_step["hint"]
    finally:
        i18n.set_lang(None)


def _setup_stale_foreign_refspec(work: Path, tmp_path: Path) -> str:
    """Configure `work` with a deleted foreign branch in `remote.origin.fetch` and advance
    `origin/master` from a peer clone, returning the new `origin/master` SHA.
    """
    origin_url = vcs.remote_url(work)
    peer = tmp_path / "peer_stale_refspec"
    subprocess.run(
        ["git", "clone", "-q", origin_url, str(peer)],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    git(peer, "config", "user.email", "peer@example.com")
    git(peer, "config", "user.name", "Peer")
    git(peer, "checkout", "-qb", "feature/stale-deleted")
    (peer / "stale.txt").write_text("stale\n", encoding="utf-8")
    git(peer, "add", "stale.txt")
    git(peer, "commit", "-qm", "stale commit")
    git(peer, "push", "-q", "origin", "feature/stale-deleted")

    # Narrow remote.origin.fetch to explicit branch refspecs (master + stale-deleted), then
    # delete the foreign branch on origin and advance master.
    git(work, "config", "--unset-all", "remote.origin.fetch")
    git(
        work,
        "config",
        "--add",
        "remote.origin.fetch",
        "+refs/heads/feature/stale-deleted:refs/remotes/origin/feature/stale-deleted",
    )
    git(
        work,
        "config",
        "--add",
        "remote.origin.fetch",
        "+refs/heads/master:refs/remotes/origin/master",
    )
    git(peer, "checkout", "-q", "master")
    (peer / "peer_update.txt").write_text("fresh master\n", encoding="utf-8")
    git(peer, "add", "peer_update.txt")
    git(peer, "commit", "-qm", "peer advance master")
    git(peer, "push", "-q", "origin", "master")
    git(peer, "push", "-q", "origin", "--delete", "feature/stale-deleted")
    return vcs.local_sha(peer, "HEAD")


def test_fetch_falls_back_to_target_when_stale_foreign_refspec_breaks_general_fetch(work, tmp_path):
    """A stale deleted branch in `remote.origin.fetch` breaks `git fetch origin --prune`,
    while `vcs.fetch(..., target='master')` falls back to fetching only the target branch.
    """
    new_master = _setup_stale_foreign_refspec(work, tmp_path)

    ok_plain, msg_plain = vcs.fetch(work)
    assert ok_plain is False
    assert "couldn't find remote ref" in msg_plain.lower()

    ok_target, _ = vcs.fetch(work, target="master")
    assert ok_target is True
    assert vcs.local_sha(work, "refs/remotes/origin/master") == new_master

    ok_missing, msg_missing = vcs.fetch(work, target="no-such-target")
    assert ok_missing is False
    assert "no-such-target" in msg_missing


def test_fetch_does_not_fall_back_on_non_ref_errors(monkeypatch):
    """Network, auth, or timeout errors must fail immediately without a targeted retry."""
    calls = []

    def fake_run(repo, *args, **kwargs):
        calls.append(args)
        return 128, "", "fatal: Could not read from remote repository."

    monkeypatch.setattr(vcs, "run", fake_run)
    ok, msg = vcs.fetch(".", target="master")
    assert ok is False
    assert "Could not read from remote repository" in msg
    assert calls == [("fetch", "origin", "--prune")]


def test_fetch_fallback_recognizes_localized_russian_missing_ref(monkeypatch):
    """Localized missing-ref messages also trigger the targeted fallback and strip refs/heads/."""
    calls = []

    def fake_run(repo, *args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return 128, "", "fatal: не удалось найти внешнюю ссылку refs/heads/stale"
        return 0, "", ""

    monkeypatch.setattr(vcs, "run", fake_run)
    ok, _ = vcs.fetch(".", target="refs/heads/master")
    assert ok is True
    assert calls == [
        ("fetch", "origin", "--prune"),
        ("fetch", "origin", "+refs/heads/master:refs/remotes/origin/master"),
    ]


def test_mr_step_fetches_target_past_stale_foreign_refspec(work, tmp_path):
    """`step_mr` with `apply=True` passes `target=self.target` to `vcs.fetch`, so a stale
    foreign refspec in `.git/config` does not block merging `origin/master` and pushing.
    """
    git(work, "checkout", "-qb", "feature/WEB-808")
    (work / "own.txt").write_text("own change\n", encoding="utf-8")
    git(work, "add", "own.txt")
    git(work, "commit", "-qm", "own change")
    new_master = _setup_stale_foreign_refspec(work, tmp_path)

    mr_card = {
        **MR_OPEN,
        "iid": 77,
        "title": "WEB-808 Fetch past stale refspec",
        "source_branch": "feature/WEB-808",
        "target_branch": "master",
    }
    gl = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/merge_requests", 201, mr_card)
        .add("GET", "/merge_requests/77", 200, mr_card)
    )
    rep = taskclose.mr_create(
        "feature/WEB-808",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        target="master",
        title="WEB-808 Fetch past stale refspec",
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(gl),
    )
    assert rep["ok"] is True, rep["steps"]
    assert vcs.local_sha(work, "refs/remotes/origin/master") == new_master
    assert vcs.is_ancestor(work, new_master, "HEAD") is True


def test_wait_out_saves_utf8_json_and_rejects_conflicting_report_path(tmp_path):
    """Direct `taskclose.wait` writes UTF-8 JSON to `out`, accepts matching `report_path` and
    `out`, and rejects conflicting paths before any network call.
    """
    pipeline_ok = {
        "id": 910,
        "status": "success",
        "sha": "a" * 40,
        "ref": "main",
        "web_url": "https://git.example.com/p/-/pipelines/910",
    }
    target = tmp_path / "wait-out" / "report.json"
    transport = RouteTransport().add("GET", "/pipelines/910", 200, pipeline_ok)
    rep = taskclose.wait(
        pipeline=910,
        profile=CONTOUR,
        project="4242",
        out=str(target),
        gitlab_client=gitlab_api(transport),
    )
    assert rep["ok"] is True
    assert rep["out"] == str(target.resolve())
    assert rep["report-file"] == str(target.resolve())
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["ok"] is True and saved["pipeline-id"] == 910

    same = tmp_path / "same.json"
    rep_same = taskclose.wait(
        pipeline=910,
        profile=CONTOUR,
        project="4242",
        out=str(same),
        report_path=str(same),
        gitlab_client=gitlab_api(RouteTransport().add("GET", "/pipelines/910", 200, pipeline_ok)),
    )
    assert rep_same["ok"] is True and same.exists()

    no_calls = RouteTransport()
    with pytest.raises(ConfigError, match="два разных пути отчёта"):
        taskclose.wait(
            pipeline=910,
            profile=CONTOUR,
            project="4242",
            out=str(tmp_path / "one.json"),
            report_path=str(tmp_path / "two.json"),
            gitlab_client=gitlab_api(no_calls),
        )
    assert no_calls.calls == []

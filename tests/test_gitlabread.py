"""Read-only GitLab commands without a local clone: jobs, logs, artifacts, files, and branch trees.

Verifies core behavior using recorded responses (no network): branch pipelines resolve by branch
name or via MR; log tails are cleaned unless --raw is set; artifacts and branch files transfer
byte-for-byte (preserving BOM and CRLF); tree listings paginate completely; errors report
readable messages rather than tracebacks.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from devflowctl import gitlabread, profile
from devflowctl.errors import ConfigError
from devflowctl.httpjson import JsonApi

from fixtures import (
    ARTIFACT_ARCHIVE,
    ARTIFACT_HEAVY,
    ARTIFACT_JUNIT,
    ARTIFACT_MANY,
    ARTIFACT_MANY_PATHS,
    ARTIFACT_PATHS,
    BASE_CONTOUR,
    BRANCH,
    CONTOUR,
    FILE_BOM_CRLF,
    FILE_PLAIN,
    JOB_ALLOWED,
    JOB_FAILED,
    JOB_OK,
    JOB_RUNNING,
    JOB_TRACE,
    JOB_TRACE_MIDDLE,
    JOB_TRACE_TIMESTAMPED,
    JOB_WITH_ARTIFACTS,
    MR_OPEN,
    PIPELINE_BRANCH,
    PIPELINE_FAILED,
    PIPELINE_RUNNING,
    PIPELINE_SUCCESS,
    TRACE_RELEASE_TAIL,
    TRACE_STAMPED,
    TRACE_UNSTAMPED,
    TREE_PAGE_1,
    TREE_PAGE_2,
    RouteTransport,
    artifact_storage,
)

PROJECT = "acme/web"


def client(transport):
    return JsonApi(base="https://git.example.com/api/v4", transport=transport)


def call(command, transport, **kwargs):
    """Read command with stub transport: explicit project name, working directory is not a git
    repo.
    """
    kwargs.setdefault("project", PROJECT)
    kwargs.setdefault("repo", "нет-такого-каталога")
    return command(profile=CONTOUR, client=client(transport), **kwargs)


def clone(tmp_path, remote="git@git.example.com:acme/web.git", branch=BRANCH):
    """Directory resembling a project clone: configured remote origin and current branch."""
    tree = tmp_path / "клон"
    subprocess.run(["git", "init", "-q", "-b", branch, str(tree)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    subprocess.run(
        ["git", "-C", str(tree), "remote", "add", "origin", remote], check=True, capture_output=True
    , stdin=subprocess.DEVNULL)
    return tree


def pipeline_routes(jobs=(JOB_OK, JOB_FAILED, JOB_ALLOWED), pipeline=PIPELINE_FAILED):
    return (
        RouteTransport()
        .add("GET", f"/pipelines/{pipeline['id']}/jobs", 200, list(jobs))
        .add("GET", f"/pipelines/{pipeline['id']}", 200, pipeline)
    )


# -- ci-jobs -------------------------------------------------------------------------


def test_ci_jobs_by_pipeline_lists_the_jobs_with_a_summary_and_a_verdict():
    transport = pipeline_routes()
    report = call(gitlabread.ci_jobs, transport, pipeline=PIPELINE_FAILED["id"])
    assert report["ok"] is True
    assert report["pipeline"]["id"] == PIPELINE_FAILED["id"] and report["pipeline"]["url"]
    assert report["count"] == 3 and [job["name"] for job in report["jobs"]][:2] == ["code-lint", "code-lint"]
    # Job ID is included in the card for downstream ci-trace and ci-artifact calls.
    assert report["jobs"][1]["id"] == JOB_FAILED["id"] and report["jobs"][1]["status"] == "failed"
    assert report["jobs"][2]["allow-failure"] is True
    assert report["summary"]["failed"][0]["name"] == "code-lint"
    assert "runner_system_failure" in report["verdict"] and "failed" in report["message"]
    assert report["project"] == PROJECT and "--project" in report["project-source"]
    # Jobs are fetched across all pages, not just the first twenty.
    assert "per_page=100" in next(c["url"] for c in transport.calls if "/jobs" in c["url"])


def test_ci_jobs_failed_keeps_only_the_failed_ones():
    report = call(gitlabread.ci_jobs, pipeline_routes(), pipeline=PIPELINE_FAILED["id"], failed=True)
    assert report["ok"] is True and report["failed-only"] is True
    assert [job["id"] for job in report["jobs"]] == [JOB_FAILED["id"], JOB_ALLOWED["id"]]
    # The summary aggregates all jobs, keeping allow_failure separate.
    assert report["summary"]["total"] == 3 and report["summary"]["failed-allowed"]


def test_ci_jobs_full_json_keeps_summary_whole_even_without_failed():
    """Full JSON (CLI without --brief, MCP with full) is parsed by scripts and skills, so the
    summary schema must not change unexpectedly. Concise output is handled by ci_jobs_answer
    (brief.py), which omits summary altogether - see test_brief.py.
    """
    report = call(
        gitlabread.ci_jobs,
        pipeline_routes(jobs=(JOB_OK, JOB_RUNNING), pipeline=PIPELINE_RUNNING),
        pipeline=PIPELINE_RUNNING["id"],
    )
    assert report["ok"] is True
    assert [job["id"] for job in report["jobs"]] == [JOB_OK["id"], JOB_RUNNING["id"]]
    assert report["summary"]["running"] and report["summary"]["running"][0]["id"] == JOB_RUNNING["id"]


def test_ci_jobs_failed_keeps_summary_running_because_jobs_omits_it():
    """--failed filters jobs to failed ones only, making summary.running the sole indicator of
    in-progress jobs, so leave summary intact.
    """
    report = call(
        gitlabread.ci_jobs,
        pipeline_routes(jobs=(JOB_OK, JOB_RUNNING, JOB_FAILED), pipeline=PIPELINE_RUNNING),
        pipeline=PIPELINE_RUNNING["id"],
        failed=True,
    )
    assert report["ok"] is True
    assert [job["id"] for job in report["jobs"]] == [JOB_FAILED["id"]]
    assert report["summary"]["running"] and report["summary"]["running"][0]["id"] == JOB_RUNNING["id"]


def test_ci_jobs_progress_does_not_repeat_the_final_message():
    """log previously duplicated message verbatim; progress now names the pipeline once before
    fetching jobs instead of repeating the final message.
    """
    lines = []
    report = call(
        gitlabread.ci_jobs, pipeline_routes(), pipeline=PIPELINE_FAILED["id"], log=lines.append
    )
    assert report["message"] not in lines
    assert any(str(PIPELINE_FAILED["id"]) in line for line in lines)


def test_ci_jobs_by_mr_takes_the_pipeline_of_its_head():
    transport = (
        RouteTransport()
        .add("GET", f"/pipelines/{PIPELINE_SUCCESS['id']}/jobs", 200, [JOB_OK])
        .add("GET", "/merge_requests/62", 200, MR_OPEN)
    )
    report = call(gitlabread.ci_jobs, transport, mr=62)
    assert report["ok"] is True
    assert report["pipeline"]["id"] == PIPELINE_SUCCESS["id"]
    assert "MR !62" in report["pipeline-source"]
    assert report["merge-request"]["iid"] == 62 and report["branch"] == BRANCH
    assert report["verdict"] == "" and report["summary"]["ok"] is True


def test_ci_jobs_by_branch_takes_the_newer_of_the_branch_and_mr_pipelines():
    """In some projects, pipelines trigger on MR events: ?ref=feature/... returns an older push
    run (or nothing) while the latest run lives on the MR head, so pick the newer one.
    """
    transport = (
        RouteTransport()
        .add("GET", f"/pipelines/{PIPELINE_SUCCESS['id']}/jobs", 200, [JOB_OK])
        .add("GET", "/pipelines?", 200, [PIPELINE_BRANCH])
        .add("GET", "/merge_requests/62", 200, MR_OPEN)
        .add("GET", "/merge_requests?", 200, [MR_OPEN])
    )
    report = call(gitlabread.ci_jobs, transport, branch=BRANCH)
    assert report["ok"] is True
    assert report["pipeline"]["id"] == PIPELINE_SUCCESS["id"] > PIPELINE_BRANCH["id"]
    assert "MR !62" in report["pipeline-source"] and report["branch-source"] == "аргумент --branch"
    listing = next(c["url"] for c in transport.calls if "/pipelines?" in c["url"])
    assert "ref=feature%2FWEB-33" in listing and "per_page=1" in listing
    # Look up the MR by source branch without filtering by target branch, since external
    # projects may target any branch.
    search = next(c["url"] for c in transport.calls if "/merge_requests?" in c["url"])
    assert "source_branch=feature%2FWEB-33" in search and "target_branch" not in search


def test_ci_jobs_by_branch_takes_the_branch_pipeline_when_it_is_newer():
    newer = {**PIPELINE_BRANCH, "id": 170000}
    transport = (
        RouteTransport()
        .add("GET", "/pipelines/170000/jobs", 200, [JOB_OK])
        .add("GET", "/pipelines?", 200, [newer])
        .add("GET", "/merge_requests/62", 200, MR_OPEN)
        .add("GET", "/merge_requests?", 200, [MR_OPEN])
    )
    report = call(gitlabread.ci_jobs, transport, branch=BRANCH)
    assert report["pipeline"]["id"] == 170000
    assert report["pipeline-source"] == f"последний пайплайн ветки {BRANCH}"
    assert report["merge-request"]["iid"] == 62, "MR всё равно назван – по нему видно, что ещё есть"


def test_ci_jobs_takes_the_branch_and_the_project_from_the_working_copy(tmp_path):
    """Default invocation from a branch worktree: neither project nor branch needs to be specified.
    """
    tree = clone(tmp_path)
    transport = (
        RouteTransport()
        .add("GET", f"/pipelines/{PIPELINE_SUCCESS['id']}/jobs", 200, [JOB_OK])
        .add("GET", "/pipelines?", 200, [])
        .add("GET", "/merge_requests/62", 200, MR_OPEN)
        .add("GET", "/merge_requests?", 200, [MR_OPEN])
    )
    report = gitlabread.ci_jobs(profile=profile.parse(BASE_CONTOUR, source="тест"), client=client(transport), repo=str(tree))
    assert report["ok"] is True
    assert report["project"] == "acme/web" and "remote origin" in report["project-source"]
    assert report["branch"] == BRANCH and "текущая ветка" in report["branch-source"]
    assert "acme%2Fweb" in transport.calls[0]["url"]


def test_the_current_branch_is_not_borrowed_for_a_foreign_project(tmp_path):
    """Explicit project is unrelated to the current directory whose branch belongs to another repo:
    fail instead of querying feature/WEB-33 on acme/app.
    """
    tree = clone(tmp_path)
    report = gitlabread.ci_jobs(
        profile=CONTOUR, client=client(RouteTransport()), repo=str(tree), project="acme/app"
    )
    assert report["ok"] is False
    assert "--pipeline" in report["error"] and "--mr" in report["error"] and "--branch" in report["error"]


def test_ci_jobs_without_a_clone_and_without_keys_is_a_worded_refusal():
    transport = RouteTransport()
    report = call(gitlabread.ci_jobs, transport)
    assert report["ok"] is False and "--branch" in report["error"]
    assert transport.calls == [], "отказ до единого запроса"


def test_two_pipeline_keys_at_once_are_refused():
    report = call(gitlabread.ci_jobs, RouteTransport(), pipeline=1, mr=62)
    assert report["ok"] is False and "что-то одно" in report["error"]
    assert "--pipeline" in report["error"] and "--mr" in report["error"]


def test_a_missing_pipeline_is_explained_not_raised():
    transport = RouteTransport().add("GET", "/pipelines/999", 404, {"message": "404 Pipeline Not Found"})
    report = call(gitlabread.ci_jobs, transport, pipeline=999)
    assert report["ok"] is False
    assert "нет такого пайплайна" in report["error"] and "999" in report["error"]
    assert report["status"] == 404


def test_a_branch_without_pipelines_says_so_and_a_missing_branch_says_otherwise():
    with_branch = (
        RouteTransport()
        .add("GET", "/pipelines?", 200, [])
        .add("GET", "/merge_requests?", 200, [])
        .add("GET", "/repository/branches/", 200, {"name": BRANCH})
    )
    report = call(gitlabread.ci_jobs, with_branch, branch=BRANCH)
    assert report["ok"] is False and "нет пайплайнов" in report["error"] and "MR у ветки нет" in report["error"]
    without = (
        RouteTransport()
        .add("GET", "/pipelines?", 200, [])
        .add("GET", "/merge_requests?", 200, [])
        .add("GET", "/repository/branches/", 404, {"message": "404 Branch Not Found"})
    )
    report = call(gitlabread.ci_jobs, without, branch="feature/нет-такой")
    assert report["ok"] is False and "ветки feature/нет-такой" in report["error"] and "нет" in report["error"]


def test_a_foreign_remote_is_refused_before_any_request(tmp_path):
    tree = clone(tmp_path, remote="git@github.com:кто-то/репо.git")
    with pytest.raises(ConfigError) as error:
        gitlabread.ci_jobs(profile=profile.parse(BASE_CONTOUR, source="тест"), client=client(RouteTransport()), repo=str(tree))
    assert "github.com" in str(error.value) and "git.example.com" in str(error.value)


# -- ci-trace --------------------------------------------------------------------------


def trace_routes(trace=JOB_TRACE, job=JOB_FAILED):
    # Register the trace route before the job card route: "/jobs/<id>" also matches
    # ".../jobs/<id>/trace".
    return (
        RouteTransport()
        .add("GET", f"/jobs/{job['id']}/trace", 200, trace)
        .add("GET", f"/jobs/{job['id']}", 200, job)
    )


def test_ci_trace_by_job_shows_the_cleaned_tail():
    transport = trace_routes()
    report = call(gitlabread.ci_trace, transport, job=JOB_FAILED["id"], tail=2)
    assert report["ok"] is True
    assert report["job"]["id"] == JOB_FAILED["id"] and report["job"]["name"] == "code-lint"
    assert report["job"]["status"] == "failed" and report["job"]["url"]
    assert report["length"] == 5 and report["tail"] == 2 and report["truncated"] is True
    assert report["lines"] == [
        'src/tasks/Раздел/Главная.py:12:5 E001 неизвестный тип "Строкa"',
        "ERROR: Job failed: exit code 1",
    ]
    assert transport.calls[-1]["headers"]["Accept"] == "text/plain"


def test_ci_trace_tail_zero_is_the_whole_log_in_the_answer():
    """Without --out, returning the full log in the response still requires --tail 0."""
    report = call(gitlabread.ci_trace, trace_routes(), job=JOB_FAILED["id"], tail=0)
    assert report["ok"] is True and report["tail"] == 0 and report["truncated"] is False
    assert len(report["lines"]) == report["length"] == 5
    assert report["lines"][0] == "Running with gitlab-runner 17.2.0"


def test_ci_trace_raw_keeps_the_stamps_and_codes_that_the_default_strips():
    raw = call(gitlabread.ci_trace, trace_routes(JOB_TRACE_TIMESTAMPED), job=JOB_FAILED["id"], raw=True)
    assert raw["ok"] is True and raw["raw"] is True
    assert raw["lines"][0].startswith("2026-09-01T14:35:42.352225Z 01O ")
    assert any("\x1b" in line for line in raw["lines"])
    assert raw["length"] == 5, "пустые строки в сыром виде остаются"
    clean = call(gitlabread.ci_trace, trace_routes(JOB_TRACE_TIMESTAMPED), job=JOB_FAILED["id"])
    assert clean["lines"] == [
        "записано файлов: 1090 -> build-out/site-en/acme/tasks",
        "Cleaning up project directory and file based variables",
        "ERROR: Job failed: exit code 1",
    ]


def test_ci_trace_tail_has_no_pieces_of_a_sequence_the_runner_cut_in_half():
    """Runner 19.x can split ANSI sequences across chunks (e.g. "\\x1b[0", "K", "KCleaning up
    project directory..."), so strip escape codes after reassembling chunks; --raw still
    returns the raw lines.
    """
    report = call(
        gitlabread.ci_trace, trace_routes(TRACE_RELEASE_TAIL, job=JOB_OK), job=JOB_OK["id"], tail=2
    )
    assert report["ok"] is True
    assert report["lines"] == ["Cleaning up project directory and file based variables", "Job succeeded"]
    assert report["length"] == 3
    whole = call(
        gitlabread.ci_trace, trace_routes(TRACE_RELEASE_TAIL, job=JOB_OK), job=JOB_OK["id"], tail=0
    )
    assert all("\x1b" not in line and not line.startswith("K") for line in whole["lines"])
    raw = call(
        gitlabread.ci_trace, trace_routes(TRACE_RELEASE_TAIL, job=JOB_OK), job=JOB_OK["id"],
        tail=0, raw=True,
    )
    assert any(line.endswith("\r\x1b[0") for line in raw["lines"])
    assert any(line.startswith("2026-09-25T14:10:02.200200Z 00O+K") for line in raw["lines"])


def test_ci_trace_errors_search_the_glued_lines_too():
    """Extract mode searches the same reassembled lines as tail mode, otherwise markers split
    across runner chunks would be missed.
    """
    report = call(
        gitlabread.ci_trace, trace_routes(TRACE_RELEASE_TAIL, job=JOB_OK), job=JOB_OK["id"],
        grep="Cleaning up", context=0,
    )
    assert report["matches"] == 1
    assert report["lines"] == ["Cleaning up project directory and file based variables"]


def test_ci_trace_default_tail_is_the_one_of_task_close():
    report = call(gitlabread.ci_trace, trace_routes(), job=JOB_FAILED["id"])
    assert report["tail"] == 30 == gitlabread.DEFAULT_TAIL


def test_ci_trace_head_shows_the_first_cleaned_lines():
    report = call(gitlabread.ci_trace, trace_routes(), job=JOB_FAILED["id"], head=2)
    assert report["ok"] is True
    assert report["mode"] == "head"
    assert report["head"] == 2 and report["tail"] == 0
    assert report["length"] == 5 and report["truncated"] is True
    assert report["lines"] == [
        "Running with gitlab-runner 17.2.0",
        'Executing "step_script" stage of the job script',
    ]


def test_ci_trace_head_at_or_above_length_is_not_truncated():
    exact = call(gitlabread.ci_trace, trace_routes(), job=JOB_FAILED["id"], head=5)
    assert exact["mode"] == "head" and exact["truncated"] is False
    assert len(exact["lines"]) == exact["length"] == 5
    larger = call(gitlabread.ci_trace, trace_routes(), job=JOB_FAILED["id"], head=60)
    assert larger["mode"] == "head" and larger["head"] == 60 and larger["truncated"] is False
    assert len(larger["lines"]) == 5


def test_ci_trace_head_raw_keeps_stamps_and_codes():
    report = call(
        gitlabread.ci_trace, trace_routes(JOB_TRACE_TIMESTAMPED), job=JOB_FAILED["id"],
        head=2, raw=True,
    )
    assert report["ok"] is True and report["mode"] == "head" and report["raw"] is True
    assert report["head"] == 2 and report["length"] == 5 and report["truncated"] is True
    assert len(report["lines"]) == 2
    assert report["lines"][0].startswith("2026-09-01T14:35:42.352225Z 01O ")


def test_ci_trace_head_zero_falls_back_to_tail():
    default_tail = call(gitlabread.ci_trace, trace_routes(), job=JOB_FAILED["id"], head=0)
    assert default_tail["mode"] == "tail" and default_tail["tail"] == gitlabread.DEFAULT_TAIL
    explicit_tail = call(gitlabread.ci_trace, trace_routes(), job=JOB_FAILED["id"], head=0, tail=2)
    assert explicit_tail["mode"] == "tail" and explicit_tail["tail"] == 2
    assert len(explicit_tail["lines"]) == 2


def test_ci_trace_head_on_empty_log_reports_empty_note():
    report = call(gitlabread.ci_trace, trace_routes(trace=b""), job=JOB_FAILED["id"], head=10)
    assert report["ok"] is True and report["mode"] == "head"
    assert report["length"] == 0 and report["lines"] == [] and report["truncated"] is False
    assert "пуст" in report["note"]


def test_ci_trace_head_with_out_writes_whole_log_and_keeps_head_lines(tmp_path):
    target = tmp_path / "head.log"
    report = call(
        gitlabread.ci_trace, trace_routes(), job=JOB_FAILED["id"], head=2, out=str(target),
    )
    assert report["ok"] is True and report["mode"] == "head"
    assert report["head"] == 2 and report["tail"] == 0 and report["truncated"] is True
    assert report["lines"] == [
        "Running with gitlab-runner 17.2.0",
        'Executing "step_script" stage of the job script',
    ]
    assert report["out"] == str(target.resolve()) and report["bytes"] == target.stat().st_size
    assert len(target.read_text(encoding="utf-8").splitlines()) == 5


def test_ci_trace_negative_head_is_refused_before_any_request():
    transport = RouteTransport()
    with pytest.raises(ConfigError, match="--head"):
        call(gitlabread.ci_trace, transport, job=JOB_FAILED["id"], head=-1)
    assert transport.calls == []


@pytest.mark.parametrize("keys, expected", [
    ({"job": 1, "head": 10, "tail": 0}, "--tail"),
    ({"job": 1, "head": 10, "tail": 5}, "--tail"),
    ({"job": 1, "head": 10, "tail": 50}, "--tail"),
    ({"job": 1, "head": 10, "grep": "ERROR"}, "--grep"),
    ({"job": 1, "head": 10, "grep": ["ERROR", "WARN"]}, "--grep"),
    ({"job": 1, "head": 10, "errors": True}, "--errors"),
    ({"job": 1, "head": 10, "sections": True}, "--head"),
])
def test_ci_trace_head_conflicts_are_refused_before_any_request(keys, expected):
    transport = RouteTransport()
    with pytest.raises(ConfigError, match=expected):
        call(gitlabread.ci_trace, transport, **keys)
    assert transport.calls == []


def test_an_empty_log_is_reported_as_such():
    report = call(gitlabread.ci_trace, trace_routes(trace=b""), job=JOB_FAILED["id"])
    assert report["ok"] is True and report["length"] == 0 and report["lines"] == []
    assert "пуст" in report["note"]


def test_ci_trace_finds_the_job_by_name_in_the_pipeline():
    transport = (
        pipeline_routes(jobs=(JOB_OK, JOB_ALLOWED))
        .add("GET", f"/jobs/{JOB_ALLOWED['id']}/trace", 200, JOB_TRACE)
    )
    report = call(gitlabread.ci_trace, transport, name="typo", pipeline=PIPELINE_FAILED["id"], tail=1)
    assert report["ok"] is True
    assert report["job"]["id"] == JOB_ALLOWED["id"] and report["job"]["name"] == "typo-check"
    assert report["pipeline"]["id"] == PIPELINE_FAILED["id"]
    assert report["lines"] == ["ERROR: Job failed: exit code 1"]
    assert any(f"/jobs/{JOB_ALLOWED['id']}/trace" in c["url"] for c in transport.calls)


def test_an_ambiguous_name_is_refused_with_the_candidates():
    """Two "code-lint" jobs in one pipeline - fail on ambiguity instead of guessing."""
    report = call(gitlabread.ci_trace, pipeline_routes(), name="code-lint", pipeline=PIPELINE_FAILED["id"])
    assert report["ok"] is False
    assert "2 джобам" in report["error"] and f"#{JOB_OK['id']}" in report["error"] and f"#{JOB_FAILED['id']}" in report["error"]
    assert [job["id"] for job in report["jobs"]] == [JOB_OK["id"], JOB_FAILED["id"]]


def test_an_unknown_name_lists_what_the_pipeline_has():
    report = call(gitlabread.ci_trace, pipeline_routes(), name="deploy", pipeline=PIPELINE_FAILED["id"])
    assert report["ok"] is False
    assert "\"deploy\"" in report["error"] and "code-lint" in report["error"] and "typo-check" in report["error"]


def test_ci_trace_without_a_job_and_a_name_is_refused():
    transport = RouteTransport()
    report = call(gitlabread.ci_trace, transport)
    assert report["ok"] is False and "--job" in report["error"] and "--name" in report["error"]
    assert transport.calls == []


def test_a_missing_job_is_explained_not_raised():
    transport = RouteTransport().add("GET", "/jobs/1", 404, {"message": "404 Job Not Found"})
    report = call(gitlabread.ci_trace, transport, job=1)
    assert report["ok"] is False and "нет такой джобы" in report["error"] and report["status"] == 404


# -- ci-trace: extract mode instead of tail -----------------------------------------


def test_ci_trace_grep_shows_the_middle_of_the_log_the_tail_never_reaches():
    """When the failure reason sits in the middle of the log and the tail is filled with runner
    cleanup, tailing cannot reach it without dumping thousands of upload progress lines.
    """
    report = call(
        gitlabread.ci_trace,
        trace_routes(JOB_TRACE_MIDDLE),
        job=JOB_FAILED["id"],
        grep="произошла ошибка",
        context=1,
    )
    assert report["ok"] is True and report["mode"] == "grep"
    assert report["matches"] == 1 and report["pattern"] == "произошла ошибка"
    assert report["lines"] == [
        "  Оформление заказа",
        'В фиче "Оформление заказа" произошла ошибка: Не найдено поле "Сумма"',
        "  дальше идёт следующий сценарий",
    ]
    # Starting line number of each chunk so the user can locate it in the full log (--out).
    assert report["blocks"] == [{"line": 7, "lines": report["lines"]}]
    # Tail slicing is bypassed in this mode because the entire log is searched.
    assert report["tail"] == 0 and report["length"] == 13


def test_ci_trace_errors_needs_no_pattern_at_all():
    """--errors extracts around known failure markers: summary, feature, and GitLab verdict."""
    report = call(
        gitlabread.ci_trace,
        trace_routes(JOB_TRACE_MIDDLE),
        job=JOB_FAILED["id"],
        errors=True,
        context=0,
    )
    assert report["mode"] == "errors" and report["matches"] == 3
    assert report["lines"] == [
        "Список сценариев с ошибками:",
        'В фиче "Оформление заказа" произошла ошибка: Не найдено поле "Сумма"',
        "ERROR: Job failed: exit code 1",
    ]
    assert report["pattern"] == list(gitlabread.ERROR_MARKERS)


def test_the_excerpt_says_where_the_full_text_of_a_failure_lives():
    """The run log only prints the first failure line while full details live in the artifact; the
    hint now surfaces the exact command to fetch that artifact.
    """
    report = call(
        gitlabread.ci_trace, trace_routes(JOB_TRACE_MIDDLE), job=JOB_FAILED["id"], errors=True
    )
    assert "первая строка" in report["note"]
    assert gitlabread.VANESSA_REPORT_PATH in report["note"]
    assert f"ci-artifact --job {JOB_FAILED['id']}" in report["note"]


def test_a_log_without_those_markers_gets_no_note_about_a_foreign_artifact():
    """Multiple CI stages exist, so print the run-report artifact hint only when the run-specific
    markers actually match in the log.
    """
    report = call(
        gitlabread.ci_trace, trace_routes(), job=JOB_FAILED["id"], grep="code-lint", context=0
    )
    assert report["matches"] == 1 and "note" not in report


def test_grep_without_a_single_match_says_so_instead_of_answering_with_the_tail():
    report = call(
        gitlabread.ci_trace, trace_routes(JOB_TRACE_MIDDLE), job=JOB_FAILED["id"], grep="ничего"
    )
    assert report["ok"] is True and report["lines"] == [] and report["matches"] == 0
    assert "совпадений нет" in report["note"]


def test_neighbouring_matches_are_merged_into_one_block():
    """Adjacent match contexts are merged so overlapping lines are not printed repeatedly."""
    lines = ["раз", "ошибка А", "два", "ошибка Б", "три"]
    found = gitlabread.excerpt(lines, ["ошибка"], context=1)
    assert found["matches"] == 2
    assert found["blocks"] == [{"line": 1, "lines": lines}]
    assert found["truncated"] is False


def test_the_excerpt_is_capped_and_says_that_it_was_cut():
    lines = [f"ошибка {number}" for number in range(50)]
    found = gitlabread.excerpt(lines, ["ошибка"], context=0, limit=10)
    assert len(found["lines"]) == 10 and found["matches"] == 50
    assert found["truncated"] is True


def test_an_empty_pattern_is_not_a_reason_to_print_the_whole_log():
    assert gitlabread.excerpt(["раз", "два"], ["", "   "]) == {
        "blocks": [], "lines": [], "matches": 0, "truncated": False,
    }

# -- ci-artifact -------------------------------------------------------------------------


def artifact_routes(body=ARTIFACT_JUNIT, status=200, job=JOB_WITH_ARTIFACTS):
    """The artifacts route accepts any HTTP method because archive headers are queried via HEAD."""
    return (
        RouteTransport()
        .add("*", f"/jobs/{job['id']}/artifacts", status, body, {"Content-Type": "application/xml"})
        .add("GET", f"/jobs/{job['id']}", 200, job)
    )


def test_ci_artifact_writes_the_file_byte_for_byte(tmp_path):
    """junit artifact with BOM and CRLF must transfer verbatim without re-encoding or line-ending
    normalization.
    """
    target = tmp_path / "out" / "junit.xml"
    transport = artifact_routes()
    report = call(
        gitlabread.ci_artifact, transport, job=JOB_WITH_ARTIFACTS["id"], path="reports/junit.xml",
        out=str(target),
    )
    assert report["ok"] is True
    assert target.read_bytes() == ARTIFACT_JUNIT
    assert report["bytes"] == len(ARTIFACT_JUNIT) and report["out"] == str(target.resolve())
    assert report["content-type"] == "application/xml"
    assert report["job"]["id"] == JOB_WITH_ARTIFACTS["id"] and report["path"] == "reports/junit.xml"
    assert [item["type"] for item in report["artifacts"]] == ["archive", "junit"]
    url = transport.calls[-1]["url"]
    assert url.endswith(f"/jobs/{JOB_WITH_ARTIFACTS['id']}/artifacts/reports/junit.xml")
    assert transport.calls[-1]["headers"]["Accept"] == "*/*"


def test_the_artifact_path_is_encoded_by_segments(tmp_path):
    """Forward slashes remain path separators (*artifact_path) while other characters are
    percent-encoded.
    """
    transport = artifact_routes()
    call(
        gitlabread.ci_artifact, transport, job=JOB_WITH_ARTIFACTS["id"],
        path="отчёты/junit report.xml", out=str(tmp_path / "junit.xml"),
    )
    assert transport.calls[-1]["url"].endswith("/artifacts/%D0%BE%D1%82%D1%87%D1%91%D1%82%D1%8B/junit%20report.xml")


def test_ci_artifact_archive_is_the_whole_zip(tmp_path):
    archive = b"PK\x03\x04\x00\x00" + bytes(range(256))
    target = tmp_path / "artifacts.zip"
    transport = artifact_routes(body=archive)
    report = call(gitlabread.ci_artifact, transport, job=JOB_WITH_ARTIFACTS["id"], archive=True, out=str(target))
    assert report["ok"] is True and report["archive"] is True and report["path"] is None
    assert target.read_bytes() == archive
    assert transport.calls[-1]["url"].endswith(f"/jobs/{JOB_WITH_ARTIFACTS['id']}/artifacts")


def test_ci_artifact_without_out_is_refused_before_any_request(tmp_path):
    transport = artifact_routes()
    report = call(gitlabread.ci_artifact, transport, job=JOB_WITH_ARTIFACTS["id"], path="reports/junit.xml")
    assert report["ok"] is False and "--out" in report["error"] and "stdout" in report["error"]
    assert transport.calls == []
    both = call(gitlabread.ci_artifact, transport, job=1, path="a", archive=True, out="x")
    assert both["ok"] is False and "--archive" in both["error"]
    path_and_list = call(gitlabread.ci_artifact, transport, job=1, path="a", list_paths=True)
    assert path_and_list["ok"] is False and "--list-paths" in path_and_list["error"]
    archive_and_list = call(gitlabread.ci_artifact, transport, job=1, archive=True, list_paths=True)
    assert archive_and_list["ok"] is False and "--list-paths" in archive_and_list["error"]
    neither = call(gitlabread.ci_artifact, transport, job=1, out="x")
    assert neither["ok"] is False and "--path" in neither["error"]
    assert transport.calls == []


def test_a_missing_artifact_is_explained_with_what_the_job_has():
    transport = artifact_routes(body={"message": "404 Not Found"}, status=404)
    report = call(gitlabread.ci_artifact, transport, job=JOB_WITH_ARTIFACTS["id"], path="nope.xml", out="x")
    assert report["ok"] is False and report["status"] == 404
    assert "nope.xml" in report["error"] and "archive artifacts.zip" in report["error"]
    # The junit report is stored separately from the archive - suggest checking artifacts:paths.
    assert "artifacts:paths" in report["error"] and "2026-10-06" in report["error"]
    # The job log also appears in the card's artifacts list (file_type trace); ignore it since
    # it is not downloadable by path and must be read via ci-trace.
    only_log = {**JOB_FAILED, "artifacts": [{"file_type": "trace", "filename": "job.log", "size": 5477}]}
    bare = artifact_routes(body={"message": "404 Not Found"}, status=404, job=only_log)
    report = call(gitlabread.ci_artifact, bare, job=JOB_FAILED["id"], path="nope.xml", out="x")
    assert "артефактов нет" in report["error"] and report["artifacts"] == []


def listing_routes(job=JOB_WITH_ARTIFACTS, missing: str = "nope.xml",
                   archive=ARTIFACT_ARCHIVE, ranges: bool = True, promises=None):
    """Invalid paths return 404 alongside the artifact archive store.

    Register the invalid-path route first because the stub matches the first pattern and
    "/jobs/<id>/artifacts" is a prefix of nested artifact paths. The store answers HEAD with
    headers and serves byte ranges via Range like live GitLab; ranges=False disables range
    support.
    """
    return (
        RouteTransport()
        .add("GET", f"/jobs/{job['id']}/artifacts/{missing}", 404, {"message": "404 Not Found"})
        .serve(f"/jobs/{job['id']}/artifacts",
               artifact_storage(archive, ranges=ranges, promises=promises))
        .add("GET", f"/jobs/{job['id']}", 200, job)
    )


def ranges_asked(transport) -> list:
    """Requested byte ranges: values of the Range header across all requests."""
    return [call["headers"]["Range"] for call in transport.calls if "Range" in call["headers"]]


def whole_archive_asked(transport, job=JOB_WITH_ARTIFACTS) -> bool:
    """Whether the full archive was requested: GET on the artifacts endpoint without a Range
    header.
    """
    return any(
        call["method"] == "GET"
        and call["url"].endswith(f"/jobs/{job['id']}/artifacts")
        and "Range" not in call["headers"]
        for call in transport.calls
    )


def test_ci_artifact_lists_the_paths_inside_the_artifacts():
    """The GitLab API does not expose artifact archive paths directly.

    The job object only lists the archive name, and browsing artifacts in the UI has no API
    equivalent. `--list-paths` reads the archive and returns its file paths as text, so
    `--out` is not required.
    """
    transport = listing_routes()
    report = call(gitlabread.ci_artifact, transport, job=JOB_WITH_ARTIFACTS["id"], list_paths=True)

    assert report["ok"] is True
    assert report["paths-total"] == len(ARTIFACT_PATHS)
    assert report["total-paths"] == len(ARTIFACT_PATHS)
    assert report["path-prefix"] is None
    assert "testing/all_reports/data/test-cases/8a1f4c2e.json" in report["paths"]
    assert report["paths-truncated"] is False
    assert report["paths-source"]["how"] == "range"


def test_ci_artifact_list_paths_filters_by_path_prefix_and_normalizes_slashes(tmp_path):
    """--path-prefix normalizes slashes and filters case-sensitively before truncation while
    reporting total-paths from the unfiltered archive.
    """
    transport = listing_routes()
    report = call(
        gitlabread.ci_artifact,
        transport,
        job_id=JOB_WITH_ARTIFACTS["id"],
        list_paths=True,
        path_prefix="\\testing\\all_reports\\data\\test-cases\\",
    )
    assert report["ok"] is True
    assert report["path-prefix"] == "testing/all_reports/data/test-cases/"
    assert report["total-paths"] == len(ARTIFACT_PATHS)
    assert report["paths-total"] == 2
    assert report["paths-truncated"] is False
    assert report["paths"] == [
        "testing/all_reports/data/test-cases/8a1f4c2e.json",
        "testing/all_reports/data/test-cases/91bd07aa.json",
    ]

    # Leading slash is also stripped and matching is case-sensitive like ZIP entries.
    lead_slash = call(
        gitlabread.ci_artifact,
        listing_routes(),
        job=JOB_WITH_ARTIFACTS["id"],
        list_paths=True,
        path_prefix="/reports/",
    )
    assert lead_slash["ok"] is True
    assert lead_slash["path-prefix"] == "reports/"
    assert lead_slash["paths"] == ["reports/junit.xml"]
    assert lead_slash["total-paths"] == len(ARTIFACT_PATHS)

    wrong_case = call(
        gitlabread.ci_artifact,
        listing_routes(),
        job=JOB_WITH_ARTIFACTS["id"],
        list_paths=True,
        path_prefix="Testing/all_reports/",
    )
    assert wrong_case["ok"] is True
    assert wrong_case["paths"] == []
    assert wrong_case["paths-total"] == 0
    assert wrong_case["total-paths"] == len(ARTIFACT_PATHS)
    assert wrong_case["path-prefix"] == "Testing/all_reports/"
    assert wrong_case["paths-truncated"] is False

    # Prefix filter applies before PATHS_SHOWN truncation on large archives.
    large_report = call(
        gitlabread.ci_artifact,
        listing_routes(archive=ARTIFACT_MANY),
        job=JOB_WITH_ARTIFACTS["id"],
        list_paths=True,
        path_prefix="testing/all_reports/data/test-cases/089",
    )
    assert large_report["ok"] is True
    assert large_report["total-paths"] == len(ARTIFACT_MANY_PATHS)
    assert large_report["paths-total"] == 10
    assert large_report["paths-truncated"] is False
    assert len(large_report["paths"]) == 10
    assert all(p.startswith("testing/all_reports/data/test-cases/089") for p in large_report["paths"])

    # Using --path-prefix without --list-paths is refused before any network request.
    no_calls = RouteTransport()
    refused = call(
        gitlabread.ci_artifact,
        no_calls,
        job=JOB_WITH_ARTIFACTS["id"],
        path="reports/junit.xml",
        path_prefix="reports/",
        out=str(tmp_path / "junit.xml"),
    )
    assert refused["ok"] is False and "--list-paths" in refused["error"]
    assert no_calls.calls == []


def test_the_paths_are_read_from_the_tail_of_the_archive():
    """Fetch only the tail of the zip archive when listing paths.

    Zip file entries live in the central directory at the end of the archive, and artifact
    storage supports HTTP Range requests. Reading only the tail avoids downloading the
    entire archive (e.g. 64 KB instead of 131 MB).
    """
    transport = listing_routes(archive=ARTIFACT_HEAVY)
    report = call(gitlabread.ci_artifact, transport, job=JOB_WITH_ARTIFACTS["id"], list_paths=True)

    assert report["ok"] is True and report["paths-total"] == len(ARTIFACT_PATHS)
    # Only a single tail Range request is issued; the full archive is never requested.
    assert ranges_asked(transport) == [f"bytes=-{gitlabread.ARCHIVE_TAIL}"]
    assert not whole_archive_asked(transport)
    source = report["paths-source"]
    assert source["how"] == "range" and source["bytes"] == gitlabread.ARCHIVE_TAIL
    assert source["bytes"] < source["archive-bytes"] == len(ARTIFACT_HEAVY)


def test_a_central_directory_longer_than_the_tail_is_read_up():
    """When the central directory exceeds the initial tail chunk, fetch a second Range covering the
    central directory rather than the whole archive.
    """
    transport = listing_routes(archive=ARTIFACT_MANY)
    report = call(gitlabread.ci_artifact, transport, job=JOB_WITH_ARTIFACTS["id"], list_paths=True)

    assert report["ok"] is True and report["paths-total"] == len(ARTIFACT_MANY_PATHS)
    assert report["paths-truncated"] is True
    asked = ranges_asked(transport)
    assert len(asked) == 2 and asked[0] == f"bytes=-{gitlabread.ARCHIVE_TAIL}"
    assert not whole_archive_asked(transport)
    source = report["paths-source"]
    assert source["how"] == "range" and source["bytes"] < source["archive-bytes"]


def test_a_store_without_ranges_is_read_by_the_whole_archive_and_says_so():
    """Fall back to downloading the full archive when Range requests are unsupported.

    The read method is recorded in the output so fallback traffic differences are visible
    rather than silent.
    """
    transport = listing_routes(archive=ARTIFACT_HEAVY, ranges=False, promises=False)
    report = call(gitlabread.ci_artifact, transport, job=JOB_WITH_ARTIFACTS["id"], list_paths=True)

    assert report["ok"] is True and report["paths-total"] == len(ARTIFACT_PATHS)
    source = report["paths-source"]
    assert source["how"] == "archive" and source["bytes"] == len(ARTIFACT_HEAVY)
    assert "Accept-Ranges" in source["why"]
    # No Range request was made because response headers indicated it is unsupported.
    assert ranges_asked(transport) == [] and whole_archive_asked(transport)


def test_a_store_that_promises_ranges_and_sends_everything_is_not_believed():
    """Server advertises Accept-Ranges but replies with 200 and the full file instead of 206; parse
    the list from the full response and record the fallback.
    """
    transport = listing_routes(archive=ARTIFACT_HEAVY, ranges=False, promises=True)
    report = call(gitlabread.ci_artifact, transport, job=JOB_WITH_ARTIFACTS["id"], list_paths=True)

    assert report["ok"] is True and report["paths-total"] == len(ARTIFACT_PATHS)
    source = report["paths-source"]
    assert source["how"] == "archive" and "весь архив" in source["why"]
    assert ranges_asked(transport) == [f"bytes=-{gitlabread.ARCHIVE_TAIL}"]


def test_a_wrong_path_is_answered_with_the_neighbours_not_a_bare_404(tmp_path):
    """Attach archive paths to 404 errors, prioritizing sibling entries in the same directory so
    typos are immediately obvious.
    """
    missing = "testing/all_reports/data/test-cases/deadbeef.json"
    transport = listing_routes(missing=missing)
    # Write target files under a temp directory so stub routing bugs cannot leak artifacts into
    # the repo root.
    report = call(
        gitlabread.ci_artifact,
        transport,
        job=JOB_WITH_ARTIFACTS["id"],
        path=missing,
        out=str(tmp_path / "artifact.bin"),
    )

    assert report["ok"] is False and report["status"] == 404
    assert report["paths-total"] == len(ARTIFACT_PATHS)
    # Same-directory siblings come first, followed by entries from other directories.
    assert report["paths"][:2] == [
        "testing/all_reports/data/test-cases/8a1f4c2e.json",
        "testing/all_reports/data/test-cases/91bd07aa.json",
    ]
    assert "--list-paths" in report["error"]


def test_the_listing_is_not_fetched_when_there_is_no_archive(tmp_path):
    """Negative control: when there is no archive, keep the original failure.

    JUnit reports are separate from the archive, and jobs without an archive have no paths
    to fetch.
    """
    only_junit = {
        **JOB_WITH_ARTIFACTS,
        "artifacts": [{"file_type": "junit", "filename": "junit.xml.gz", "size": 512}],
    }
    transport = listing_routes(job=only_junit)
    report = call(
        gitlabread.ci_artifact,
        transport,
        job=only_junit["id"],
        path="nope.xml",
        out=str(tmp_path / "artifact.bin"),
    )

    assert report["ok"] is False and "paths" not in report
    assert not whole_archive_asked(transport, only_junit) and ranges_asked(transport) == []
    listing = call(gitlabread.ci_artifact, transport, job=only_junit["id"], list_paths=True)
    assert listing["ok"] is False and "artifacts:paths" in listing["error"]


def heavy_job(size: int = 131215147) -> dict:
    """Job with a ~100 MB artifact archive."""
    return {
        **JOB_WITH_ARTIFACTS,
        "artifacts": [{"file_type": "archive", "filename": "artifacts.zip", "size": size}],
    }


def test_a_huge_archive_no_longer_hides_the_paths_from_a_wrong_path(tmp_path):
    """Suggest matching paths on 404 even for huge archives, since tail Range reads cost ~64 KB
    instead of downloading the entire archive.
    """
    heavy = heavy_job()
    transport = listing_routes(job=heavy, archive=ARTIFACT_HEAVY)
    report = call(
        gitlabread.ci_artifact,
        transport,
        job=heavy["id"],
        # Write target files under a temp directory so stub routing bugs cannot leak artifacts
        # into the repo root.
        path="nope.xml",
        out=str(tmp_path / "artifact.bin"),
    )

    assert report["ok"] is False and report["status"] == 404
    assert report["paths-total"] == len(ARTIFACT_PATHS)
    assert report["paths-source"]["how"] == "range"
    assert not whole_archive_asked(transport, heavy)


def test_a_huge_archive_without_ranges_is_still_not_downloaded_for_a_typo(tmp_path):
    """Negative control: without Range support, the download size limit still applies. Oversized
    archives are not fetched just for 404 hints; the error reports both size and reason
    while keeping --list-paths available on demand.
    """
    heavy = heavy_job()
    transport = listing_routes(job=heavy, archive=ARTIFACT_HEAVY, ranges=False, promises=False)
    report = call(
        gitlabread.ci_artifact,
        transport,
        job=heavy["id"],
        path="nope.xml",
        out=str(tmp_path / "artifact.bin"),
    )

    assert report["ok"] is False and "paths" not in report
    assert "131215147" in report["error"] and "--list-paths" in report["error"]
    assert "Accept-Ranges" in report["error"]
    assert not whole_archive_asked(transport, heavy)
    # Explicit --list-paths ignores the size limit as an intentional user request.
    asked = call(gitlabread.ci_artifact, transport, job=heavy["id"], list_paths=True)
    assert asked["ok"] is True and asked["paths-total"] == len(ARTIFACT_PATHS)
    assert asked["paths-source"]["how"] == "archive"


def test_the_listing_needs_neither_path_nor_out():
    """Missing-target error now mentions all three options including --list-paths."""
    transport = listing_routes()
    report = call(gitlabread.ci_artifact, transport, job=1)
    assert report["ok"] is False and "--list-paths" in report["error"]


def test_archive_paths_and_neighbours_are_pure_functions():
    """Archive parsing and path-suggestion logic are offline and tested separately."""
    assert gitlabread.archive_paths(ARTIFACT_ARCHIVE) == list(ARTIFACT_PATHS)
    # Non-zip payloads return an empty path list instead of raising a traceback.
    assert gitlabread.archive_paths(b"<html>403</html>") == []
    ranked = gitlabread.nearby(ARTIFACT_PATHS, "reports/junit.xml")
    assert ranked[0] == "reports/junit.xml"
    # Same filename in another directory ranks ahead of unrelated paths.
    same_name = gitlabread.nearby(ARTIFACT_PATHS, "другой/каталог/junit.xml")
    assert same_name[0] == "reports/junit.xml"


# -- repo-file ----------------------------------------------------------------------------


def file_routes(body=FILE_BOM_CRLF, status=200, headers=None):
    return RouteTransport().add("GET", "/repository/files/", status, body, headers)


def test_repo_file_writes_the_bytes_as_they_are(tmp_path):
    """Write the source bytes verbatim with BOM and CRLF preserved."""
    target = tmp_path / "Главная.py"
    transport = file_routes()
    report = call(
        gitlabread.repo_file, transport, ref="feature/WEB-33", path="src/tasks/Раздел/Главная.py",
        out=str(target),
    )
    assert report["ok"] is True
    assert target.read_bytes() == FILE_BOM_CRLF
    assert report["bom"] is True and report["eol"] == "crlf" and report["utf8"] is True
    assert report["bytes"] == len(FILE_BOM_CRLF) and report["lines"] == 3
    assert report["out"] == str(target.resolve()) and "text" not in report
    url = transport.calls[-1]["url"]
    # URL-encode the entire path including slashes as a single API path segment.
    assert "/repository/files/src%2Ftasks%2F%D0%A0%D0%B0%D0%B7%D0%B4%D0%B5%D0%BB%2F" in url
    assert url.endswith("/raw?ref=feature%2FWEB-33")
    assert transport.calls[-1]["headers"]["Accept"] == "*/*"


def test_repo_file_without_out_puts_the_text_in_the_report():
    headers = {"X-Gitlab-Blob-Id": "b" * 40, "X-Gitlab-Last-Commit-Id": "c" * 40}
    report = call(gitlabread.repo_file, file_routes(FILE_PLAIN, headers=headers), ref="master", path="README.md")
    assert report["ok"] is True
    assert report["text"] == "первая строка\nвторая строка\n"
    assert report["bom"] is False and report["eol"] == "lf" and report["lines"] == 2
    assert report["blob-id"] == "b" * 40 and report["last-commit-id"] == "c" * 40
    # BOM is stripped from the reported text, while its presence is recorded.
    with_bom = call(gitlabread.repo_file, file_routes(), ref="master", path="a.py")
    assert with_bom["text"].startswith("def main():") and with_bom["bom"] is True and with_bom["eol"] == "crlf"


def test_a_file_longer_than_the_limit_is_a_refusal_that_names_out():
    report = call(gitlabread.repo_file, file_routes(FILE_PLAIN), ref="master", path="README.md", max_chars=5)
    assert report["ok"] is False and "--out" in report["error"] and "> 5" in report["error"]
    assert report["bytes"] == len(FILE_PLAIN), "сведения о файле в отказе остаются"


def test_a_binary_file_is_refused_without_out_and_written_with_it(tmp_path):
    body = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    report = call(gitlabread.repo_file, file_routes(body), ref="master", path="icon.png")
    assert report["ok"] is False and "--out" in report["error"] and report["utf8"] is False
    target = tmp_path / "icon.png"
    report = call(gitlabread.repo_file, file_routes(body), ref="master", path="icon.png", out=str(target))
    assert report["ok"] is True and target.read_bytes() == body and report["eol"] == "mixed"


def test_a_missing_file_and_a_missing_ref_sound_different():
    no_file = file_routes({"message": "404 File Not Found"}, status=404)
    report = call(gitlabread.repo_file, no_file, ref="master", path="нет.txt")
    assert report["ok"] is False and "нет такого файла" in report["error"] and "нет.txt" in report["error"]
    no_ref = file_routes({"message": "404 Commit Not Found"}, status=404)
    report = call(gitlabread.repo_file, no_ref, ref="feature/нет", path="README.md")
    assert report["ok"] is False and "нет такой ветки или коммита" in report["error"]


def test_repo_file_default_ref_is_the_contour_target_for_an_explicit_project():
    report = call(gitlabread.repo_file, file_routes(FILE_PLAIN), path="README.md")
    assert report["ok"] is True and report["ref"] == "master" and report["ref-source"] == "целевая ветка контура"


def test_repo_file_default_ref_is_the_current_branch_of_the_clone(tmp_path):
    tree = clone(tmp_path)
    transport = file_routes(FILE_PLAIN)
    report = gitlabread.repo_file(
        profile=profile.parse(BASE_CONTOUR, source="тест"), client=client(transport),
        repo=str(tree), path="README.md",
    )
    assert report["ref"] == BRANCH and "текущая ветка" in report["ref-source"]
    assert "ref=feature%2FWEB-33" in transport.calls[-1]["url"]


def test_text_facts_recognizes_bom_and_line_endings():
    facts = gitlabread.text_facts(FILE_BOM_CRLF)
    assert (facts["bom"], facts["eol"], facts["lines"], facts["utf8"]) == (True, "crlf", 3, True)
    assert facts["text"].startswith("def main():")
    assert gitlabread.text_facts(b"a\nb")["eol"] == "lf" and gitlabread.text_facts(b"a\nb")["lines"] == 2
    assert gitlabread.text_facts(b"a\r\nb\n")["eol"] == "mixed"
    assert gitlabread.text_facts("без перевода".encode("utf-8"))["eol"] == "none"
    assert gitlabread.text_facts(b"")["lines"] == 0 and gitlabread.text_facts(b"")["text"] == ""
    assert gitlabread.text_facts(b"\xff\xfe")["utf8"] is False
    assert gitlabread.text_facts(b"a\x00b")["text"] is None


# -- repo-tree ----------------------------------------------------------------------------


def test_repo_tree_walks_the_pages_to_the_end():
    transport = RouteTransport().sequence(
        "GET", "/repository/tree",
        [(200, TREE_PAGE_1, {"X-Next-Page": "2"}), (200, TREE_PAGE_2, {"X-Next-Page": ""})],
    )
    report = call(gitlabread.repo_tree, transport, ref="master", recursive=True)
    assert report["ok"] is True and report["complete"] is True
    assert report["count"] == 3
    assert report["entries"][0] == {"path": "app", "type": "tree", "name": "app"}
    assert report["entries"][-1]["path"] == "tools"
    urls = [c["url"] for c in transport.calls]
    assert len(urls) == 2 and "page=1" in urls[0] and "page=2" in urls[1]
    assert all("per_page=100" in url and "recursive=true" in url and "ref=master" in url for url in urls)


def test_repo_tree_without_the_header_stops_at_a_short_page():
    transport = RouteTransport().add("GET", "/repository/tree", 200, TREE_PAGE_1)
    report = call(gitlabread.repo_tree, transport, ref="master", path="/acme/tasks/")
    assert report["ok"] is True and report["count"] == 2 and len(transport.calls) == 1
    assert report["path"] == "acme/tasks" and "path=acme%2Ftasks" in transport.calls[0]["url"]
    assert "recursive" not in transport.calls[0]["url"]


def test_an_empty_tree_is_noted_and_a_missing_ref_is_a_refusal():
    empty = RouteTransport().add("GET", "/repository/tree", 200, [])
    report = call(gitlabread.repo_tree, empty, ref="master", path="нет")
    assert report["ok"] is True and report["count"] == 0 and "пуст" in report["note"]
    missing = RouteTransport().add("GET", "/repository/tree", 404, {"message": "404 Tree Not Found"})
    report = call(gitlabread.repo_tree, missing, ref="feature/нет")
    assert report["ok"] is False and "нет такой ветки или каталога" in report["error"]


# -- log to file: return a summary instead of the log body ---------------------
#
# --out avoids flooding the response and MCP agent context with tens of thousands
# of log lines, writing the log to a file and returning only a summary.

BIG_TRACE = "\n".join(
    [f"строка прогресса {number}" for number in range(50000)]
    + ["ERROR: Job failed: exit code 1"]
).encode("utf-8")


def test_a_log_asked_into_a_file_comes_back_as_a_summary(tmp_path):
    target = tmp_path / "logs" / "job.log"
    report = call(
        gitlabread.ci_trace, trace_routes(), job=JOB_FAILED["id"], tail=0, out=str(target),
    )

    assert report["ok"] is True
    assert report["mode"] == "file"
    assert "lines" not in report, "сам лог – только в файле"
    assert report["out"] == str(target.resolve())
    assert report["length"] == 5
    assert report["bytes"] == target.stat().st_size
    # Write the full stripped log to the file as UTF-8 without BOM, preserving lines.
    assert target.read_text(encoding="utf-8").splitlines() == [
        "Running with gitlab-runner 17.2.0",
        'Executing "step_script" stage of the job script',
        "$ code-lint acme/tasks",
        'src/tasks/Раздел/Главная.py:12:5 E001 неизвестный тип "Строкa"',
        "ERROR: Job failed: exit code 1",
    ]


def test_the_summary_names_the_errors_it_found_in_the_log(tmp_path):
    report = call(
        gitlabread.ci_trace, trace_routes(), job=JOB_FAILED["id"], out=str(tmp_path / "job.log"),
    )

    assert report["errors"] == [{"line": 5, "text": "ERROR: Job failed: exit code 1"}]
    assert report["errors-total"] == 1


def test_a_summary_stays_small_no_matter_how_long_the_log_is(tmp_path):
    report = call(
        gitlabread.ci_trace,
        trace_routes(BIG_TRACE),
        job=JOB_FAILED["id"],
        tail=0,
        out=str(tmp_path / "job.log"),
    )

    assert report["length"] == 50001
    assert "lines" not in report
    assert len(json.dumps(report, ensure_ascii=False)) < 2000, "ответ не растёт вместе с логом"


def test_a_pattern_asked_together_with_a_file_keeps_the_excerpt_only(tmp_path):
    """Explicitly requested summary remains in the response without the full log."""
    report = call(
        gitlabread.ci_trace,
        trace_routes(BIG_TRACE),
        job=JOB_FAILED["id"],
        grep="Job failed",
        context=1,
        out=str(tmp_path / "job.log"),
    )

    assert report["mode"] == "grep" and report["matches"] == 1
    assert report["lines"] == ["строка прогресса 49999", "ERROR: Job failed: exit code 1"]
    assert report["out"] and report["bytes"] > 0
    assert report["length"] == 50001


# -- --grep as regex ---------------------------------------------------------------


def test_grep_is_a_regular_expression():
    report = call(
        gitlabread.ci_trace,
        trace_routes(JOB_TRACE_MIDDLE),
        job=JOB_FAILED["id"],
        grep=r"Не найдено поле \"[А-Яа-я]+\"",
        context=0,
    )

    assert report["matches"] == 1
    assert report["lines"] == [
        'В фиче "Оформление заказа" произошла ошибка: Не найдено поле "Сумма"'
    ]


def test_a_regular_expression_still_ignores_the_case():
    report = call(
        gitlabread.ci_trace, trace_routes(JOB_TRACE_MIDDLE), job=JOB_FAILED["id"],
        grep="СПИСОК СЦЕНАРИЕВ", context=0,
    )
    assert report["matches"] == 1


def test_a_broken_expression_is_refused_before_a_single_request():
    transport = trace_routes()
    with pytest.raises(ConfigError) as error:
        call(gitlabread.ci_trace, transport, job=JOB_FAILED["id"], grep="[Ошибка")

    assert "[Ошибка" in str(error.value)
    assert transport.calls == [], "негодный образец не стоит ни одного запроса"


def test_the_error_markers_are_matched_as_text_and_not_as_expressions():
    """Failure markers contain parentheses ("(most recent call last)") and are matched as literal
    strings rather than regexes.
    """
    trace = "\n".join([
        "Traceback (most recent call last):",
        "  File \"run.py\", line 1",
        "Traceback most recent call last",
    ]).encode("utf-8")
    report = call(gitlabread.ci_trace, trace_routes(trace), job=JOB_FAILED["id"], errors=True,
                  context=0)

    assert report["matches"] == 1
    assert report["lines"] == ["Traceback (most recent call last):"]


def test_the_context_key_shows_the_lines_around_a_match():
    report = call(
        gitlabread.ci_trace, trace_routes(JOB_TRACE_MIDDLE), job=JOB_FAILED["id"],
        grep=r"^Список сценариев", context=2,
    )

    assert report["matches"] == 1
    assert report["context"] == 2
    assert len(report["lines"]) == 5
    assert report["blocks"][0]["line"] == 4


# -- ci-trace --sections: job time breakdown ---------------------------------------
#
# --sections aggregates trace sections and command durations for a single job,
# the last N jobs by name, or a time period.

COMPILE = "build-app"


def compile_job(number: int, created: str, *, name: str = COMPILE, duration: float = 1300.0) -> dict:
    """Job summary object from GET /projects/<id>/jobs: name, timestamps, pipeline, duration."""
    return {
        **JOB_OK,
        "id": number,
        "name": name,
        "stage": "test",
        "duration": duration,
        "created_at": created,
        "pipeline": {"id": number - 1_418_000, "source": "merge_request_event"},
    }


def jobs_routes(pages, traces, *, trace_status=200):
    """Paginated project job list and per-job trace routes.

    Trace routes must precede the job list route since both match "/jobs". Pagination uses
    the requested page number and sets X-Next-Page like GitLab.
    """
    transport = RouteTransport()
    for number, body in traces.items():
        transport.add("GET", f"/jobs/{number}/trace", trace_status, body)

    def listing(method, url, headers):
        page = int(url.split("page=")[-1].split("&")[0])
        following = str(page + 1) if page < len(pages) else ""
        body = json.dumps(pages[page - 1], ensure_ascii=False).encode("utf-8")
        return 200, body, {"X-Next-Page": following}

    return transport.serve("/jobs?", listing)


def test_ci_trace_sections_answers_the_time_and_not_the_log():
    report = call(gitlabread.ci_trace, trace_routes(TRACE_STAMPED, job=JOB_OK), job=JOB_OK["id"],
                  sections=True)

    assert report["ok"] is True and report["mode"] == "sections"
    assert report["runner"] == {"version": "19.2.1", "name": "runner-01.example.com"}
    assert report["stamped"] is True
    assert {item["name"]: item["seconds"] for item in report["sections"]}["restore_cache"] == 80
    assert report["commands"][-1] == {
        "section": "e2e", "command": "npx playwright test specs/smoke.spec.ts", "seconds": 397.5,
    }
    # Do not include raw log lines or tail in the response.
    assert "lines" not in report and "tail" not in report
    assert "s3cr3t" not in json.dumps(report, ensure_ascii=False)
    assert report["message"].startswith(f"джоба {JOB_OK['id']} \"code-lint\"")


def test_ci_trace_sections_says_why_commands_are_missing():
    report = call(gitlabread.ci_trace, trace_routes(TRACE_UNSTAMPED, job=JOB_OK), job=JOB_OK["id"],
                  sections=True)

    assert report["ok"] is True and report["stamped"] is False and report["commands"] == []
    assert "er236-dr18" in report["commands-note"] and "19.x" in report["commands-note"]


def test_the_last_successful_jobs_of_a_name_are_timed_one_by_one_and_summed_up():
    """Scan project jobs newest-first matching exact job name, reading pages until the requested
    sample size is collected.
    """
    pages = [
        [
            compile_job(903829, "2026-09-25T03:09:02.000+03:00"),
            compile_job(903828, "2026-09-25T03:09:01.000+03:00", name="code-lint"),
            compile_job(903785, "2026-09-25T02:47:36.000+03:00", duration=1209.4),
        ],
        [
            compile_job(903709, "2026-09-24T23:46:15.000+03:00", duration=1275.8),
            compile_job(903704, "2026-09-24T23:27:43.000+03:00"),
        ],
    ]
    traces = {903829: TRACE_STAMPED, 903785: TRACE_STAMPED, 903709: TRACE_UNSTAMPED}
    transport = jobs_routes(pages, traces)
    report = call(gitlabread.ci_trace, transport, name="BUILD-APP", last=3, sections=True)

    assert report["ok"] is True, report
    assert report["selection"] == {"last": 3} and report["count"] == 3
    assert report["name"] == COMPILE, "имя - как его зовёт GitLab, а не как набрано"
    assert [row["id"] for row in report["jobs"]] == [903829, 903785, 903709]
    first = report["jobs"][0]
    assert first["runner"] == "runner-01.example.com (gitlab-runner 19.2.1)" and first["stamped"] is True
    assert first["sections"]["archive_cache"] == 130
    summary = report["summary"]
    assert (summary["stamped-jobs"], summary["unstamped-jobs"]) == (2, 1)
    assert summary["duration"]["median"] == 1275.8
    assert "джоб в выборке: 3" in report["message"]
    # Second page is fetched to complete the sample; third page is not needed.
    listed = [call["url"] for call in transport.calls if "/jobs?" in call["url"]]
    assert len(listed) == 2 and "scope=success" in listed[0]
    assert not any("/jobs/903704/trace" in call["url"] for call in transport.calls)


def test_the_period_summary_stops_at_its_start_and_names_only_the_jobs():
    """Date-range filter: skip jobs newer than end, stop at the first job older than start, and
    return only job IDs without per-job text lines.
    """
    pages = [[
        compile_job(903829, "2026-09-25T03:09:02.000+03:00"),
        compile_job(903709, "2026-09-24T23:46:15.000+03:00"),
        compile_job(902690, "2026-09-24T12:39:12.000+03:00"),
        compile_job(901354, "2026-09-23T21:00:00.000+03:00"),
    ], [compile_job(901000, "2026-09-23T10:00:00.000+03:00")]]
    traces = {903709: TRACE_UNSTAMPED, 902690: TRACE_STAMPED}
    transport = jobs_routes(pages, traces)
    report = call(
        gitlabread.ci_trace, transport, name=COMPILE, sections=True,
        since="2026-09-24T00:00+03:00", until="2026-09-25T00:00+03:00",
    )

    assert report["ok"] is True, report
    assert report["jobs"] == [903709, 902690] and report["count"] == 2
    assert "--last" in report["jobs-note"]
    assert report["selection"] == {
        "since": "2026-09-24T00:00:00+03:00", "until": "2026-09-25T00:00:00+03:00",
    }
    assert len([call for call in transport.calls if "/jobs?" in call["url"]]) == 1


def test_an_unread_trace_is_named_and_the_rest_is_still_summed_up():
    pages = [[
        compile_job(903829, "2026-09-25T03:09:02.000+03:00"),
        compile_job(903785, "2026-09-25T02:47:36.000+03:00"),
    ]]
    transport = jobs_routes(pages, {903785: TRACE_STAMPED})
    transport.routes.insert(0, ["GET", "/jobs/903829/trace", [(404, {"message": "404 Not found"})]])
    report = call(gitlabread.ci_trace, transport, name=COMPILE, last=2, sections=True)

    assert report["ok"] is True and report["count"] == 1
    assert report["unread"][0]["id"] == 903829 and "404" in report["unread"][0]["error"]


def test_an_unknown_name_names_what_the_project_runs():
    pages = [[compile_job(903828, "2026-09-25T03:09:01.000+03:00", name="code-lint")]]
    report = call(gitlabread.ci_trace, jobs_routes(pages, {}), name="Compile", last=5, sections=True)

    assert report["ok"] is False
    assert "\"Compile\"" in report["error"] and "code-lint" in report["error"]


def test_key_mixtures_of_sections_are_refused_before_any_request():
    for keys in (
        {"job": 1, "last": 3},
        {"name": COMPILE, "sections": True, "grep": "ERROR"},
        {"name": COMPILE, "sections": True, "out": "job.log"},
        {"name": COMPILE, "sections": True, "last": 3, "since": "2026-09-24"},
        {"name": COMPILE, "sections": True, "until": "2026-09-24"},
        {"sections": True, "last": 3},
        {"job": 1, "sections": True, "last": 3},
        {"name": COMPILE, "sections": True, "last": 3, "mr": 62},
        {"name": COMPILE, "sections": True, "since": "вчера"},
        {"name": COMPILE, "sections": True, "since": "2026-09-25", "until": "2026-09-24"},
    ):
        transport = RouteTransport()
        with pytest.raises(ConfigError):
            call(gitlabread.ci_trace, transport, **keys)
        assert transport.calls == [], keys


def test_repo_file_and_tree_auto_detect_default_branch_from_project(tmp_path):
    """When --ref is omitted, use the project's default_branch instead of the profile default."""
    transport = (
        RouteTransport()
        .add("GET", "/projects/ai-dev%2Fnew-tool?", 200, {
            "id": 999, "path_with_namespace": "ai-dev/new-tool", "default_branch": "main",
        })
        .add("GET", "/projects/ai-dev%2Fnew-tool/repository/files/README.md/raw?ref=main", 200, b"# Hello\n")
        .add("GET", "/projects/ai-dev%2Fnew-tool/repository/tree", 200, [
            {"path": "README.md", "type": "blob", "name": "README.md"},
        ])
        .add("GET", "/projects/ai-dev%2Fnew-tool", 200, {
            "id": 999, "path_with_namespace": "ai-dev/new-tool", "default_branch": "main",
        })
    )
    file_report = gitlabread.repo_file(
        profile=CONTOUR, project="ai-dev/new-tool", repo=str(tmp_path), path="README.md",
        client=client(transport),
    )
    assert file_report["ok"] is True, file_report
    assert file_report["ref"] == "main"
    assert file_report["ref-source"] == "основная ветка проекта в GitLab"
    assert file_report["text"] == "# Hello\n"

    tree_report = gitlabread.repo_tree(
        profile=CONTOUR, project="ai-dev/new-tool", repo=str(tmp_path),
        client=client(transport),
    )
    assert tree_report["ok"] is True, tree_report
    assert tree_report["ref"] == "main"
    assert tree_report["count"] == 1


def test_repo_tree_recursive_enforces_entries_pages_and_timeout_limits(tmp_path):
    """Recursive repo-tree stops when entry count, page count, or time limit is reached."""
    page_items = [{"path": f"dir/f{i}.py", "type": "blob", "name": f"f{i}.py"} for i in range(100)]

    # 1. Entry limit.
    t_entries = RouteTransport().add("GET", "/repository/tree", 200, page_items, headers={"X-Next-Page": "2"})
    rep_entries = gitlabread.repo_tree(
        profile=CONTOUR, project=4242, repo=str(tmp_path), ref="main",
        recursive=True, max_entries=120, max_pages=10, client=client(t_entries),
    )
    assert rep_entries["ok"] is True
    assert rep_entries["complete"] is False
    assert rep_entries["truncated-reason"] == "entries"
    assert rep_entries["count"] == 120
    assert "пределе записей" in rep_entries["note"]

    # 2. Page limit.
    t_pages = RouteTransport().add("GET", "/repository/tree", 200, page_items[:10], headers={"X-Next-Page": "2"})
    rep_pages = gitlabread.repo_tree(
        profile=CONTOUR, project=4242, repo=str(tmp_path), ref="main",
        recursive=True, max_pages=2, max_entries=1000, client=client(t_pages),
    )
    assert rep_pages["ok"] is True
    assert rep_pages["complete"] is False
    assert rep_pages["truncated-reason"] == "pages"
    assert rep_pages["count"] == 20

    # 3. Time limit (inter-page timeout).
    ticks = iter([0.0, 5.0, 35.0])
    t_time = RouteTransport().add("GET", "/repository/tree", 200, page_items[:10], headers={"X-Next-Page": "2"})
    rep_time = gitlabread.repo_tree(
        profile=CONTOUR, project=4242, repo=str(tmp_path), ref="main",
        recursive=True, max_seconds=30.0, max_pages=10, client=client(t_time),
        clock=lambda: next(ticks),
    )
    assert rep_time["ok"] is True
    assert rep_time["complete"] is False
    assert rep_time["truncated-reason"] == "timeout"
    assert rep_time["count"] == 20
    assert "таймауту" in rep_time["note"]


def test_ci_pipelines_packages_and_triggers_without_secret_tokens(tmp_path):
    """ci-pipelines, ci-packages, and ci-triggers read GitLab API and never print tokens."""
    secret_trigger_token = "glptt-super-secret-trigger-value-999"
    transport = (
        RouteTransport()
        .add("GET", "/projects/4242/pipelines", 200, [
            {
                "id": 185831, "iid": 42, "status": "success", "ref": "main",
                "sha": "fb55248", "source": "push",
                "created_at": "2026-11-29T10:00:00Z", "updated_at": "2026-11-29T10:05:00Z",
                "web_url": "https://git.example.com/utilites/devflowctl/-/pipelines/185831",
            },
        ])
        .add("GET", "/projects/4242/packages", 200, [
            {
                "id": 304, "name": "devflowctl", "version": "0.30.0.post121",
                "package_type": "pypi", "status": "default",
                "created_at": "2026-11-29T10:05:00Z",
                "_links": {"web_path": "/utilites/devflowctl/-/packages/304"},
            },
        ])
        .add("GET", "/projects/4242/triggers", 200, [
            {
                "id": 77, "description": "Ночной триггер",
                "token": secret_trigger_token,
                "created_at": "2026-10-01T08:00:00Z", "updated_at": "2026-11-01T08:00:00Z",
                "last_used": "2026-11-29T01:00:00Z",
                "owner": {"username": "alice", "name": "Owner", "email": "hidden@example.test"},
            },
        ])
    )
    api_client = client(transport)

    pl = gitlabread.ci_pipelines(profile=CONTOUR, project=4242, repo=str(tmp_path), ref="main", status="success", client=api_client)
    assert pl["ok"] is True and pl["count"] == 1
    assert pl["pipelines"][0]["id"] == 185831 and pl["filters"] == {"ref": "main", "status": "success"}

    pkg = gitlabread.ci_packages(profile=CONTOUR, project=4242, repo=str(tmp_path), package_type="pypi", client=api_client)
    assert pkg["ok"] is True and pkg["count"] == 1
    assert pkg["packages"][0]["version"] == "0.30.0.post121"
    assert pkg["packages"][0]["type"] == "pypi"

    trg = gitlabread.ci_triggers(profile=CONTOUR, project=4242, repo=str(tmp_path), client=api_client)
    assert trg["ok"] is True and trg["count"] == 1
    card = trg["triggers"][0]
    assert card["id"] == 77 and card["description"] == "Ночной триггер"
    assert card["owner"] == "alice" and card["has-token"] is True
    assert "token" not in card
    assert secret_trigger_token not in str(trg)
    assert "hidden@example.test" not in str(trg)


def test_ci_pipelines_by_mr_and_iid_filters_locally_before_limit(tmp_path):
    """ci-pipelines with mr/iid reads merge_requests/:iid/pipelines and applies limit locally."""
    mr_pipelines = [
        {
            "id": 205, "iid": 5, "status": "success", "ref": "refs/merge-requests/12/head",
            "sha": "aaaa111122223333444455556666777788889999", "source": "merge_request_event",
            "created_at": "2026-12-06T12:00:00Z", "updated_at": "2026-12-06T12:05:00Z",
            "web_url": "https://git.example.com/p/-/pipelines/205",
        },
        {
            "id": 204, "iid": 4, "status": "failed", "ref": "refs/merge-requests/12/head",
            "sha": "bbbb111122223333444455556666777788889999", "source": "merge_request_event",
            "created_at": "2026-12-06T11:00:00Z", "updated_at": "2026-12-06T11:05:00Z",
            "web_url": "https://git.example.com/p/-/pipelines/204",
        },
        {
            "id": 203, "iid": 3, "status": "failed", "ref": "feat/demo",
            "sha": "bbbb111199990000111122223333444455556666", "source": "push",
            "created_at": "2026-12-06T10:00:00Z", "updated_at": "2026-12-06T10:05:00Z",
            "web_url": "https://git.example.com/p/-/pipelines/203",
        },
        {
            "id": 202, "iid": 2, "status": "failed", "ref": "refs/merge-requests/12/head",
            "sha": "cccc111122223333444455556666777788889999", "source": "merge_request_event",
            "created_at": "2026-12-06T09:00:00Z", "updated_at": "2026-12-06T09:05:00Z",
            "web_url": "https://git.example.com/p/-/pipelines/202",
        },
    ]
    transport = RouteTransport().add("GET", "/projects/4242/merge_requests/12/pipelines", 200, mr_pipelines)
    api_client = client(transport)

    by_mr = gitlabread.ci_pipelines(profile=CONTOUR, project=4242, repo=str(tmp_path), mr=12, limit=2, client=api_client)
    assert by_mr["ok"] is True and by_mr["count"] == 2
    assert [p["id"] for p in by_mr["pipelines"]] == [205, 204]
    assert by_mr["filters"] == {"mr": 12}

    by_iid = gitlabread.ci_pipelines(profile=CONTOUR, project=4242, repo=str(tmp_path), iid=12, limit=3, client=api_client)
    assert by_iid["ok"] is True and by_iid["count"] == 3
    assert by_iid["filters"] == {"mr": 12}

    same = gitlabread.ci_pipelines(profile=CONTOUR, project=4242, repo=str(tmp_path), mr=12, iid=12, client=api_client)
    assert same["ok"] is True and same["count"] == 4 and same["filters"] == {"mr": 12}

    # Local status, source, and sha prefix filters followed by limit.
    filtered = gitlabread.ci_pipelines(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        mr=12, status="failed", source="merge_request_event", limit=1, client=api_client,
    )
    assert filtered["ok"] is True and filtered["count"] == 1
    assert filtered["pipelines"][0]["id"] == 204
    assert filtered["filters"] == {"mr": 12, "status": "failed", "source": "merge_request_event"}

    by_sha = gitlabread.ci_pipelines(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        iid=12, status="failed", sha="bbbb11119999", client=api_client,
    )
    assert by_sha["ok"] is True and by_sha["count"] == 1
    assert by_sha["pipelines"][0]["id"] == 203
    assert by_sha["filters"] == {"mr": 12, "status": "failed", "sha": "bbbb11119999"}


def test_ci_pipelines_mr_validation_fails_before_http_requests(tmp_path):
    """Conflicting mr/iid, non-positive IDs, and combining with ref fail before any network call.
    """
    no_calls = RouteTransport()
    api_client = client(no_calls)

    with pytest.raises(ConfigError, match="два разных номера MR"):
        gitlabread.ci_pipelines(profile=CONTOUR, project=4242, repo=str(tmp_path), mr=12, iid=13, client=api_client)

    for bad_kwargs in (
        {"mr": 0},
        {"mr": -5},
        {"iid": 0},
        {"iid": -1},
        {"mr": "abc"},
        {"mr": True},
        {"mr": 12, "iid": 0},
    ):
        with pytest.raises(ConfigError, match="номер MR"):
            gitlabread.ci_pipelines(profile=CONTOUR, project=4242, repo=str(tmp_path), client=api_client, **bad_kwargs)

    with pytest.raises(ConfigError, match="не сочетается с --ref"):
        gitlabread.ci_pipelines(profile=CONTOUR, project=4242, repo=str(tmp_path), mr=12, ref="main", client=api_client)

    with pytest.raises(ConfigError, match="не сочетается с --ref"):
        gitlabread.ci_pipelines(profile=CONTOUR, project=4242, repo=str(tmp_path), iid=12, ref="main", client=api_client)

    assert no_calls.calls == []

    missing = RouteTransport().add("GET", "/projects/4242/merge_requests/999/pipelines", 404, {"message": "404 Not Found"})
    rep = gitlabread.ci_pipelines(profile=CONTOUR, project=4242, repo=str(tmp_path), mr=999, client=client(missing))
    assert rep["ok"] is False and "MR !999" in rep["error"]


def test_ci_pipelines_cli_mr_iid_brief_and_json(monkeypatch, capsys):
    """ci-pipelines CLI accepts --mr and --iid, rejects conflicts, and supports --brief/--json."""
    from devflowctl import cli, commands

    parser = cli.build_parser()
    assert parser.parse_args(["ci-pipelines", "--mr", "12"]).mr == 12
    assert parser.parse_args(["ci-pipelines", "--iid", "12"]).mr == 12
    with pytest.raises(SystemExit):
        parser.parse_args(["ci-pipelines", "--mr", "12", "--iid", "13"])

    seen = []

    def fake_ci_pipelines(**kwargs):
        seen.append((kwargs.get("mr"), kwargs.get("iid"), kwargs.get("status")))
        return {
            "ok": True,
            "project": "ai-dev/adaptation-pipeline",
            "filters": {"mr": kwargs["mr"], "status": "failed"},
            "count": 1,
            "pipelines": [
                {
                    "id": 501, "iid": 7, "status": "failed",
                    "ref": "refs/merge-requests/12/head", "sha": "abcdef1234567890",
                    "source": "merge_request_event",
                    "url": "https://git.example.com/p/-/pipelines/501",
                }
            ],
        }

    monkeypatch.setattr(commands.gitlabread, "ci_pipelines", fake_ci_pipelines)
    assert cli.main(["--quiet", "--brief", "ci-pipelines", "--iid", "12", "--status", "failed"]) == 0
    brief_out = capsys.readouterr().out
    assert "ci-pipelines · ok · MR !12, status=failed · всего: 1" in brief_out
    assert "#501 – failed – refs/merge-requests/12/head – merge_request_event – abcdef12" in brief_out

    assert cli.main(["--quiet", "--json", "ci-pipelines", "--mr", "12", "--status", "failed"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["filters"] == {"mr": 12, "status": "failed"}
    assert seen == [(12, None, "failed"), (12, None, "failed")]

    monkeypatch.undo()
    assert cli.main(["--quiet", "--json", "ci-pipelines", "--mr", "0"]) == 1
    bad_payload = json.loads(capsys.readouterr().err)
    assert bad_payload["ok"] is False and "номер MR" in bad_payload["error"]

    assert cli.main(["--quiet", "--json", "ci-pipelines", "--mr", "12", "--ref", "main"]) == 1
    clash_payload = json.loads(capsys.readouterr().err)
    assert clash_payload["ok"] is False and "--ref" in clash_payload["error"]


def test_ci_registry_lists_repositories_filters_and_tags(tmp_path):
    """ci-registry reads Container Registry repositories with --name/--tag, --tags, and
    repo=group/project.
    """
    repos = [
        {
            "id": 10,
            "name": "",
            "path": "docker/images",
            "location": "registry.test/docker/images",
            "created_at": "2026-10-01T10:00:00Z",
            "tags_count": 2,
            "tags": [
                {"name": "latest", "path": "docker/images:latest", "location": "registry.test/docker/images:latest"},
                {"name": "1.1.59", "path": "docker/images:1.1.59", "location": "registry.test/docker/images:1.1.59"},
            ],
        },
        {
            "id": 11,
            "name": "playwright",
            "path": "docker/images/playwright",
            "location": "registry.test/docker/images/playwright",
            "created_at": "2026-11-01T10:00:00Z",
            "tags_count": 2,
            "tags": [
                {"name": "1.1.60", "path": "docker/images/playwright:1.1.60", "location": "registry.test/docker/images/playwright:1.1.60"},
                {"name": "1.1.60-slim", "path": "docker/images/playwright:1.1.60-slim", "location": "registry.test/docker/images/playwright:1.1.60-slim"},
            ],
        },
    ]
    repo_tags = [
        {"name": "1.1.59", "path": "docker/images/playwright:1.1.59", "location": "registry.test/docker/images/playwright:1.1.59"},
        {"name": "1.1.60", "path": "docker/images/playwright:1.1.60", "location": "registry.test/docker/images/playwright:1.1.60"},
        {"name": "1.1.60-slim", "path": "docker/images/playwright:1.1.60-slim", "location": "registry.test/docker/images/playwright:1.1.60-slim"},
    ]
    transport = (
        RouteTransport()
        .add("GET", "/projects/docker%2Fimages/registry/repositories/11/tags", 200, repo_tags)
        .add("GET", "/projects/docker%2Fimages/registry/repositories", 200, repos)
    )
    api_client = client(transport)

    # List repositories for a project path via repo="docker/images".
    listing = gitlabread.ci_registry(profile=CONTOUR, repo="docker/images", client=api_client)
    assert listing["ok"] is True and listing["project"] == "docker/images"
    assert listing["count"] == 2
    assert listing["repositories"][0]["tags-count"] == 2
    assert "tags" not in listing["repositories"][0]
    assert "tags_count=true" in transport.calls[-1]["url"]

    # Filter with --name and --tags.
    by_name = gitlabread.ci_registry(
        profile=CONTOUR, project="docker/images", repo=str(tmp_path),
        name="PLAYWRIGHT", tags=True, client=api_client,
    )
    assert by_name["ok"] is True and by_name["count"] == 1
    assert by_name["repositories"][0]["id"] == 11
    assert [t["name"] for t in by_name["repositories"][0]["tags"]] == ["1.1.60", "1.1.60-slim"]
    assert by_name["filters"] == {"name": "PLAYWRIGHT"}
    assert "tags=true" in transport.calls[-1]["url"]

    # Using --tag on repository listing enables tags=true automatically and keeps matching
    # repositories.
    by_tag = gitlabread.ci_registry(
        profile=CONTOUR, project="docker/images", repo=str(tmp_path),
        tag="1.1.60", client=api_client,
    )
    assert by_tag["ok"] is True and by_tag["count"] == 1
    assert by_tag["repositories"][0]["id"] == 11
    assert [t["name"] for t in by_tag["repositories"][0]["tags"]] == ["1.1.60", "1.1.60-slim"]
    assert by_tag["filters"] == {"tag": "1.1.60"}

    # With --repository-id, list tags of the selected repository with --tag and --limit.
    tags_rep = gitlabread.ci_registry(
        profile=CONTOUR, project="docker/images", repo=str(tmp_path),
        repository_id=11, tag="1.1.60", limit=1, client=api_client,
    )
    assert tags_rep["ok"] is True and tags_rep["repository-id"] == 11
    assert tags_rep["count"] == 1
    assert tags_rep["tags"][0]["name"] == "1.1.60"
    assert tags_rep["filters"] == {"repository-id": 11, "tag": "1.1.60"}


def test_ci_registry_validation_and_http_errors(tmp_path):
    """Invalid repository_id and --repository-id/--name conflict fail before network; 403/404
    return refusal.
    """
    no_calls = RouteTransport()
    api_client = client(no_calls)

    for bad in (0, -3, "abc", True):
        with pytest.raises(ConfigError, match="номер репозитория"):
            gitlabread.ci_registry(
                profile=CONTOUR, project=4242, repo=str(tmp_path), repository_id=bad, client=api_client
            )

    with pytest.raises(ConfigError, match="не сочетается с --name"):
        gitlabread.ci_registry(
            profile=CONTOUR, project=4242, repo=str(tmp_path),
            repository_id=11, name="app", client=api_client,
        )

    assert no_calls.calls == []

    denied = RouteTransport().add("GET", "/projects/4242/registry/repositories", 403, {"message": "403 Forbidden"})
    rep = gitlabread.ci_registry(profile=CONTOUR, project=4242, repo=str(tmp_path), client=client(denied))
    assert rep["ok"] is False and "403" in rep["error"]

    missing = RouteTransport().add("GET", "/projects/4242/registry/repositories/99/tags", 404, {"message": "404 Not Found"})
    rep_tags = gitlabread.ci_registry(
        profile=CONTOUR, project=4242, repo=str(tmp_path), repository_id=99, client=client(missing)
    )
    assert rep_tags["ok"] is False and rep_tags["repository-id"] == 99 and "404" in rep_tags["error"]


def test_ci_registry_cli_brief_and_json(monkeypatch, capsys):
    """ci-registry CLI formats --brief/--json output and validates conflicting flags."""
    from devflowctl import cli, commands

    seen = []

    def fake_registry(**kwargs):
        seen.append((kwargs.get("repository_id"), kwargs.get("name"), kwargs.get("tags"), kwargs.get("tag")))
        if kwargs.get("repository_id"):
            return {
                "ok": True,
                "project": "docker/images",
                "repository-id": kwargs["repository_id"],
                "filters": {"repository-id": kwargs["repository_id"], "tag": "1.1"},
                "count": 1,
                "tags": [{"name": "1.1.60", "path": "docker/images:1.1.60", "location": "reg/docker/images:1.1.60"}],
            }
        return {
            "ok": True,
            "project": "docker/images",
            "filters": {"name": "play"},
            "count": 1,
            "repositories": [
                {
                    "id": 11, "name": "playwright", "path": "docker/images/playwright",
                    "location": "reg/docker/images/playwright", "tags-count": 2,
                    "tags": [{"name": "latest"}, {"name": "1.1.60"}],
                }
            ],
        }

    monkeypatch.setattr(commands.gitlabread, "ci_registry", fake_registry)
    assert cli.main(["--quiet", "--brief", "ci-registry", "--name", "play", "--tags"]) == 0
    out_repos = capsys.readouterr().out
    assert "ci-registry · ok · name=play · всего: 1" in out_repos
    assert "#11 – docker/images/playwright – тегов: 2 – reg/docker/images/playwright" in out_repos
    assert "теги: latest, 1.1.60" in out_repos

    assert cli.main(["--quiet", "--brief", "ci-registry", "--repository-id", "11", "--tag", "1.1"]) == 0
    out_tags = capsys.readouterr().out
    assert "ci-registry · ok · репозиторий #11 · tag=1.1 · тегов: 1" in out_tags
    assert "1.1.60 – reg/docker/images:1.1.60" in out_tags

    assert cli.main(["--quiet", "--json", "ci-registry", "--name", "play"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["repositories"][0]["id"] == 11
    assert seen == [(None, "play", True, ""), (11, "", False, "1.1"), (None, "play", False, "")]

    monkeypatch.undo()
    assert cli.main(["--quiet", "--json", "ci-registry", "--repository-id", "11", "--name", "play"]) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["ok"] is False and "--name" in err["error"]


def test_repo_file_and_tree_branch_alias_and_conflict_before_network():
    """repo-file and repo-tree accept branch as an alias for ref and reject conflicts before I/O."""
    file_transport = RouteTransport().add("GET", "/repository/files/readme.md/raw", 200, b"hello\n")
    rep_file = call(gitlabread.repo_file, file_transport, path="readme.md", branch="dev")
    assert rep_file["ok"] is True and rep_file["ref"] == "dev"
    assert "ref=dev" in file_transport.calls[0]["url"]

    tree_transport = RouteTransport().add("GET", "/repository/tree", 200, TREE_PAGE_1)
    rep_tree = call(gitlabread.repo_tree, tree_transport, branch="dev")
    assert rep_tree["ok"] is True and rep_tree["ref"] == "dev"
    assert "ref=dev" in tree_transport.calls[0]["url"]

    untouched = RouteTransport()
    with pytest.raises(ConfigError) as err_file:
        call(gitlabread.repo_file, untouched, path="readme.md", ref="main", branch="dev")
    assert "ref=main" in str(err_file.value) and "branch=dev" in str(err_file.value)
    assert untouched.calls == []

    with pytest.raises(ConfigError) as err_tree:
        call(gitlabread.repo_tree, untouched, ref="main", branch="dev")
    assert "ref=main" in str(err_tree.value) and "branch=dev" in str(err_tree.value)
    assert untouched.calls == []


def test_repo_tree_grep_filters_before_truncation_and_validates_before_network():
    """repo-tree --grep / --match filters entries case-insensitively by path/name before
    max_entries truncation, returning total-entries, and rejects conflicts or bad regex upfront.
    """
    page1 = [
        {"path": f"src/mod{i}.py", "type": "blob", "name": f"mod{i}.py"} for i in range(10)
    ] + [{"path": "docs/Guide.MD", "type": "blob", "name": "Guide.MD"}]
    page2 = [
        {"path": "src/services/AuthHandler.py", "type": "blob", "name": "AuthHandler.py"},
        {"path": "tests/test_auth.py", "type": "blob", "name": "test_auth.py"},
    ]
    transport = RouteTransport().sequence(
        "GET", "/repository/tree",
        [(200, page1, {"X-Next-Page": "2"}), (200, page2, {"X-Next-Page": ""})],
    )
    report = call(
        gitlabread.repo_tree,
        transport,
        ref="main",
        recursive=True,
        grep="auth",
        max_entries=2,
    )
    assert report["ok"] is True and report["complete"] is True
    assert report["total-entries"] == 13
    assert report["count"] == 2
    assert report["grep"] == "auth"
    assert [e["path"] for e in report["entries"]] == [
        "src/services/AuthHandler.py",
        "tests/test_auth.py",
    ]

    # Truncation applies to filtered entries when filtered count exceeds max_entries.
    transport_cap = RouteTransport().sequence(
        "GET", "/repository/tree",
        [(200, page1, {"X-Next-Page": "2"}), (200, page2, {"X-Next-Page": ""})],
    )
    capped = call(
        gitlabread.repo_tree,
        transport_cap,
        ref="main",
        recursive=True,
        match=r"\.py$",
        max_entries=3,
    )
    assert capped["ok"] is True and capped["complete"] is False
    assert capped["truncated-reason"] == "entries"
    assert capped["total-entries"] == 13
    assert capped["count"] == 3

    # Zero matches against non-empty tree produces a filter-specific note.
    transport_none = RouteTransport().add("GET", "/repository/tree", 200, page1)
    none_found = call(gitlabread.repo_tree, transport_none, ref="main", grep="zzz_missing")
    assert none_found["ok"] is True and none_found["count"] == 0 and none_found["total-entries"] == 11
    assert "--grep" in none_found["note"]

    # Conflict between grep and match or invalid regex fails before any network call.
    untouched = RouteTransport()
    with pytest.raises(ConfigError):
        call(gitlabread.repo_tree, untouched, ref="main", grep="foo", match="bar")
    with pytest.raises(ConfigError):
        call(gitlabread.repo_tree, untouched, ref="main", grep="[unclosed")
    assert untouched.calls == []


def test_repo_file_accepts_file_and_output_aliases_and_rejects_conflicts(tmp_path):
    """repo-file accepts file (alias of path) and output (alias of out), rejects conflicts
    before network calls, and refuses cleanly when neither path nor file is supplied.
    """
    dest = tmp_path / "saved.txt"
    transport = RouteTransport().add("GET", "/repository/files/docs%2Freadme.md/raw", 200, b"hi\n")
    report = call(
        gitlabread.repo_file,
        transport,
        ref="main",
        file="docs/readme.md",
        output=str(dest),
    )
    assert report["ok"] is True and report["path"] == "docs/readme.md"
    assert dest.read_bytes() == b"hi\n"

    missing_path = call(gitlabread.repo_file, RouteTransport(), ref="main")
    assert missing_path["ok"] is False and "--path" in missing_path["error"]

    untouched = RouteTransport()
    with pytest.raises(ConfigError) as err_path:
        call(gitlabread.repo_file, untouched, path="a.py", file="b.py")
    assert "path=a.py" in str(err_path.value) and "file=b.py" in str(err_path.value)

    with pytest.raises(ConfigError) as err_out:
        call(gitlabread.repo_file, untouched, path="a.py", out="a.txt", output="b.txt")
    assert "out=a.txt" in str(err_out.value) and "output=b.txt" in str(err_out.value)
    assert untouched.calls == []


def test_ci_pipelines_per_page_alias_and_conflict_before_network(tmp_path):
    """ci-pipelines accepts per_page as an alias for limit, detects explicit limit=20 vs
    per_page!=20 conflicts before any HTTP request, and rejects invalid limits.
    """
    transport = RouteTransport().add("GET", "/projects/4242/pipelines", 200, [])
    rep = gitlabread.ci_pipelines(
        profile=CONTOUR, project=4242, repo=str(tmp_path), per_page=7, client=client(transport)
    )
    assert rep["ok"] is True
    assert "per_page=7" in transport.calls[0]["url"]

    same_transport = RouteTransport().add("GET", "/projects/4242/pipelines", 200, [])
    rep_same = gitlabread.ci_pipelines(
        profile=CONTOUR, project=4242, repo=str(tmp_path), limit=5, per_page=5, client=client(same_transport)
    )
    assert rep_same["ok"] is True
    assert "per_page=5" in same_transport.calls[0]["url"]

    untouched = RouteTransport()
    for bad_kw in (
        {"limit": 20, "per_page": 5},
        {"limit": 10, "per_page": 5},
        {"limit": 0},
        {"per_page": 0},
        {"per_page": -3},
        {"per_page": True},
        {"per_page": "abc"},
    ):
        with pytest.raises(ConfigError):
            gitlabread.ci_pipelines(
                profile=CONTOUR, project=4242, repo=str(tmp_path), client=client(untouched), **bad_kw
            )
    assert untouched.calls == []

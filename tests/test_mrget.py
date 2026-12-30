"""Reading an MR by IID: mr-get command.

mr-get fetches the MR card and its head pipeline in read-only mode without modifying the MR.

Offline tests using recorded fixtures shaped like live GitLab responses.
"""

from __future__ import annotations

import pytest

from devflowctl import cli, commands, mrget
from devflowctl.errors import ConfigError
from devflowctl.httpjson import JsonApi

from fixtures import (
    BRANCH,
    CONTOUR,
    HEAD_SHA,
    JOB_FAILED,
    JOB_OK,
    JOB_RUNNING,
    MERGE_COMMIT,
    MR_CONFLICT,
    MR_MERGED,
    MR_OPEN,
    MR_RUNNING_PIPELINE,
    MR_STALE_HEAD,
    OLD_SHA,
    PIPELINE_FAILED,
    PIPELINE_RUNNING,
    RouteTransport,
    branch_card,
)

PROJECT = "acme/web"
BRANCH_URL = "/repository/branches/feature%2FWEB-33"
MERGED = {
    **MR_MERGED,
    "author": {"username": "author", "name": "Авторов Автор"},
    "merge_user": {"username": "tester", "name": "Тестов Тест"},
    "merged_at": "2026-09-25T14:10:02.100+03:00",
    "created_at": "2026-09-25T11:00:00.000+03:00",
    "description": "Что сделано.\r\n\r\nПроверено конвейером.",
}


def reading(transport, tmp_path, **kwargs):
    kwargs.setdefault("project", PROJECT)
    kwargs.setdefault("repo", str(tmp_path / "нет-такого-каталога"))
    return mrget.mr_get(
        profile=CONTOUR,
        client=JsonApi(base="https://git.example.com/api/v4", transport=transport),
        **kwargs,
    )


def test_a_merged_mr_names_who_when_and_the_merge_commit(tmp_path):
    """Merged MR check: do not query a merged MR's source branch, since it no longer exists."""
    transport = RouteTransport().add("GET", "/merge_requests/62", 200, MERGED)

    report = reading(transport, tmp_path, mr="!62")

    assert report["ok"] is True, report
    card = report["merge-request"]
    assert card["state"] == "merged" and card["merge-commit"] == MERGE_COMMIT
    assert card["merged-by"] == {"username": "tester", "name": "Тестов Тест", "at": MERGED["merged_at"]}
    assert card["author"] == "author" and card["source-branch"] == BRANCH
    assert report["head"] == {"sha": HEAD_SHA, "source": "карточка MR"}
    assert report["pipeline"]["id"] == 165766 and report["pipeline"]["found-by"] == "карточка MR"
    assert "слит 2026-09-25T14:10:02.100+03:00 (tester), merge-коммит 7f72bdcf" in report["message"]
    assert "конвейер 165766 у головы 0a49e587: success" in report["message"]
    assert report["description-length"] == len(MERGED["description"])
    assert "description" not in report
    # Read-only and minimal: a passing pipeline does not fetch jobs.
    assert [call["method"] for call in transport.calls] == ["GET"]
    assert not transport.made("GET", "/repository/branches/")


def test_an_open_mr_with_a_running_pipeline_names_its_jobs(tmp_path):
    job = {**JOB_RUNNING, "name": "build-app", "duration": 125.4}
    transport = (
        RouteTransport()
        .add("GET", "/pipelines/165900/jobs", 200, [JOB_OK, job])
        .add("GET", BRANCH_URL, 200, branch_card())
        .add("GET", "/merge_requests/62", 200, MR_RUNNING_PIPELINE)
    )

    report = reading(transport, tmp_path, mr="62")

    assert report["merge-request"]["readiness"] == "ready"
    assert report["head"] == {"sha": HEAD_SHA, "source": f"ветка {BRANCH}"}
    assert report["pipeline"]["status"] == "running"
    assert report["jobs"]["running"][0]["name"] == "build-app"
    assert "открыт, mergeable – GitLab слиянию не препятствует, конфликтов нет" in report["message"]
    assert "конвейер 165900 у головы 0a49e587: running (идёт build-app 2 мин 5 с)" in (
        report["message"]
    )


def test_a_card_that_lags_behind_the_branch_finds_the_pipeline_by_the_head_commit(tmp_path):
    """Right after a push, the MR card may still hold stale sha and head_pipeline. Current head
    comes from the branch and its pipeline is looked up by commit.
    """
    transport = (
        RouteTransport()
        .add("GET", f"pipelines?sha={HEAD_SHA}", 200, [PIPELINE_RUNNING])
        .add("GET", "/pipelines/165900/jobs", 200, [JOB_RUNNING])
        .add("GET", BRANCH_URL, 200, branch_card(HEAD_SHA))
        .add("GET", "/merge_requests/62", 200, MR_STALE_HEAD)
    )

    report = reading(transport, tmp_path, mr="62")

    assert report["head"] == {"sha": HEAD_SHA, "source": f"ветка {BRANCH}", "card-sha": OLD_SHA}
    assert report["pipeline"]["id"] == 165900
    assert report["pipeline"]["found-by"] == "поиск по коммиту головы"
    assert report["stale-pipeline"] == {"id": 165700, "sha": OLD_SHA}


def test_a_head_without_a_pipeline_says_so_and_names_the_stale_one(tmp_path):
    transport = (
        RouteTransport()
        .add("GET", f"pipelines?sha={HEAD_SHA}", 200, [])
        .add("GET", BRANCH_URL, 200, branch_card(HEAD_SHA))
        .add("GET", "/merge_requests/62", 200, MR_STALE_HEAD)
    )

    report = reading(transport, tmp_path, mr="62")

    assert "pipeline" not in report
    assert "конвейера у головы нет (карточка ещё держит конвейер 165700 прежнего коммита 11111111)" in (
        report["message"]
    )


def test_a_failed_pipeline_names_the_failed_job_for_ci_trace(tmp_path):
    mr = {**MR_OPEN, "detailed_merge_status": "ci_must_pass", "head_pipeline": PIPELINE_FAILED}
    transport = (
        RouteTransport()
        .add("GET", "/pipelines/165901/jobs", 200, [JOB_OK, JOB_FAILED])
        .add("GET", BRANCH_URL, 200, branch_card())
        .add("GET", "/merge_requests/62", 200, mr)
    )

    report = reading(transport, tmp_path, mr="62")

    assert report["jobs"]["failed"] == [
        {"id": 900910, "name": "code-lint", "reason": "runner_system_failure"}
    ]
    assert "ci_must_pass – пайплайн обязан пройти, а он не зелёный" in report["message"]
    assert "упала code-lint (ci-trace --job 900910)" in report["message"]


def test_a_conflict_is_named_in_words(tmp_path):
    transport = (
        RouteTransport()
        .add("GET", BRANCH_URL, 200, branch_card())
        .add("GET", "/merge_requests/62", 200, MR_CONFLICT)
    )

    report = reading(transport, tmp_path, mr="62")

    card = report["merge-request"]
    assert card["has-conflicts"] is True and card["readiness"] == "blocked"
    assert "открыт, conflict – конфликт с целевой веткой" in report["message"]


def test_the_mr_of_a_branch_is_found_by_the_branch(tmp_path):
    transport = (
        RouteTransport()
        .add("GET", "merge_requests?source_branch=", 200, [MR_MERGED])
        .add("GET", "/merge_requests/62", 200, MERGED)
    )

    report = reading(transport, tmp_path, source=BRANCH)

    assert report["ok"] is True and report["mr-source"] == f"MR ветки {BRANCH}"
    assert report["merge-request"]["iid"] == 62


def test_the_description_comes_whole_by_body_and_to_a_file_by_out(tmp_path):
    transport = RouteTransport().add("GET", "/merge_requests/62", 200, MERGED)
    target = tmp_path / "описание.md"

    report = reading(transport, tmp_path, mr="62", body=True, out=str(target))

    assert report["description"] == MERGED["description"]
    assert report["out"] == str(target)
    assert target.read_bytes() == MERGED["description"].encode("utf-8")


def test_an_mr_that_is_not_there_is_a_refusal_in_words(tmp_path):
    transport = RouteTransport().add("GET", "/merge_requests/999", 404, {"message": "404 Not found"})

    report = reading(transport, tmp_path, mr="999")

    assert report["ok"] is False and "MR !999" in report["error"]


def test_two_numbers_are_refused_with_a_pointer_to_mr_ready(tmp_path):
    report = reading(RouteTransport(), tmp_path, mr="62,63")

    assert report["ok"] is False and "mr-ready" in report["error"]


def test_the_command_is_declared_for_both_surfaces_and_reads_only():
    names = [spec.name for spec in commands.specs(mcp_only=True)]
    assert names[names.index("mr-update") + 1] == "mr-get"
    parser = cli.build_parser()
    assert parser.parse_args(["mr-get", "581"]).mr == "581"
    assert parser.parse_args(["mr-get", "--mr", "!581"]).mr == "!581"
    assert parser.parse_args(["mr-get", "--iid", "581"]).mr == "581"
    assert parser.parse_args(["mr-get", "--iid", "!581"]).mr == "!581"
    assert parser.parse_args(["mr-get", "--mr-iid", "581"]).mr == "581"
    assert parser.parse_args(["mr-get", "--mr-iid", "!581"]).mr == "!581"
    parsed = parser.parse_args(["mr-get", "--source", "feature/x", "--body"])
    assert parsed.source == "feature/x" and parsed.body is True
    assert "--apply" not in {option.name for option in commands.MR_GET.arguments}
    for conflict in (
        ["mr-get", "581", "--mr", "582"],
        ["mr-get", "581", "--iid", "582"],
        ["mr-get", "581", "--mr-iid", "582"],
        ["mr-get", "--mr", "581", "--iid", "582"],
        ["mr-get", "--mr", "581", "--mr-iid", "582"],
        ["mr-get", "--iid", "581", "--mr-iid", "582"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(conflict)


def test_iid_alias_reads_the_mr_and_rejects_conflicting_or_invalid_numbers(tmp_path):
    transport = RouteTransport().add("GET", "/merge_requests/62", 200, MERGED)
    by_iid = reading(transport, tmp_path, iid="62")
    assert by_iid["ok"] is True and by_iid["merge-request"]["iid"] == 62

    by_int_iid = reading(RouteTransport().add("GET", "/merge_requests/62", 200, MERGED), tmp_path, iid=62)
    assert by_int_iid["ok"] is True and by_int_iid["merge-request"]["iid"] == 62

    by_mr_iid = reading(RouteTransport().add("GET", "/merge_requests/62", 200, MERGED), tmp_path, mr_iid="62")
    assert by_mr_iid["ok"] is True and by_mr_iid["merge-request"]["iid"] == 62

    by_int_mr_iid = reading(RouteTransport().add("GET", "/merge_requests/62", 200, MERGED), tmp_path, mr_iid=62)
    assert by_int_mr_iid["ok"] is True and by_int_mr_iid["merge-request"]["iid"] == 62

    same = reading(
        RouteTransport().add("GET", "/merge_requests/62", 200, MERGED), tmp_path, mr="!62", iid="62"
    )
    assert same["ok"] is True and same["merge-request"]["iid"] == 62

    same_mr_iid = reading(
        RouteTransport().add("GET", "/merge_requests/62", 200, MERGED),
        tmp_path,
        mr="!62",
        iid="62",
        mr_iid="!62",
    )
    assert same_mr_iid["ok"] is True and same_mr_iid["merge-request"]["iid"] == 62

    no_calls = RouteTransport()
    with pytest.raises(ConfigError, match="два разных номера MR"):
        reading(no_calls, tmp_path, mr="62", iid="63")
    with pytest.raises(ConfigError, match="mr=62 и mr_iid=63"):
        reading(no_calls, tmp_path, mr="62", mr_iid="63")
    with pytest.raises(ConfigError, match="iid=62 и mr_iid=63"):
        reading(no_calls, tmp_path, iid="62", mr_iid="63")
    with pytest.raises(ConfigError, match="указаны разные номера MR: mr=62, iid=62, mr_iid=63"):
        reading(no_calls, tmp_path, mr="62", iid="62", mr_iid="63")
    assert no_calls.calls == []

    bad = reading(RouteTransport(), tmp_path, iid="abc")
    assert bad["ok"] is False and "abc" in bad["error"]

    bad_mr_iid = reading(RouteTransport(), tmp_path, mr_iid="abc")
    assert bad_mr_iid["ok"] is False and "abc" in bad_mr_iid["error"]

    many = reading(RouteTransport(), tmp_path, iid="62,63")
    assert many["ok"] is False and "mr-ready" in many["error"]

    many_mr_iid = reading(RouteTransport(), tmp_path, mr_iid="62,63")
    assert many_mr_iid["ok"] is False and "mr-ready" in many_mr_iid["error"]

    mixed_bad = reading(RouteTransport(), tmp_path, mr="62", iid="abc")
    assert mixed_bad["ok"] is False and "abc" in mixed_bad["error"]

    mixed_bad_mr_iid = reading(RouteTransport(), tmp_path, mr="62", mr_iid="abc")
    assert mixed_bad_mr_iid["ok"] is False and "abc" in mixed_bad_mr_iid["error"]


def test_repo_as_gitlab_project_slug_works_in_mr_get_and_sibling_readers(tmp_path, monkeypatch):
    """mr_get(mr=5241, repo='acme/app') without --project accepts a GitLab project path when no
    local directory 'acme/app' exists.
    """
    from devflowctl import gitlab, gitlabread, profile as profiles

    monkeypatch.chdir(tmp_path)
    no_default_project = profiles.parse(
        {"gitlab": {"base": "https://git.example.com"}}, source="тест"
    )
    transport = RouteTransport().add("GET", "/projects/acme%2Fapp/merge_requests/5241", 200, {
        **MERGED, "iid": 5241,
    })
    report = mrget.mr_get(
        mr="5241",
        repo="acme/app",
        profile=no_default_project,
        client=JsonApi(base="https://git.example.com/api/v4", transport=transport),
    )
    assert report["ok"] is True, report
    assert report["project"] == "acme/app"
    assert "--project" in report["project-source"]
    assert report["merge-request"]["iid"] == 5241

    # Sibling Reader commands (e.g. ci_pipelines) inherit the same support.
    pipe_transport = RouteTransport().add("GET", "/projects/acme%2Fapp/pipelines", 200, [])
    pipe_report = gitlabread.ci_pipelines(
        repo="acme/app",
        profile=no_default_project,
        client=JsonApi(base="https://git.example.com/api/v4", transport=pipe_transport),
    )
    assert pipe_report["ok"] is True and pipe_report["project"] == "acme/app"

    # Explicit --project always takes precedence over --repo.
    explicit_transport = RouteTransport().add(
        "GET", "/projects/acme%2Fweb/merge_requests/62", 200, MERGED
    )
    explicit = mrget.mr_get(
        mr="62",
        project="acme/web",
        repo="acme/app",
        profile=no_default_project,
        client=JsonApi(base="https://git.example.com/api/v4", transport=explicit_transport),
    )
    assert explicit["ok"] is True and explicit["project"] == "acme/web"
    assert explicit["project-source"] == "аргумент --project"

    # An existing local directory 'acme/app' is NOT treated as a GitLab project path.
    local_dir = tmp_path / "acme" / "app"
    local_dir.mkdir(parents=True)
    assert gitlab.project_path_from_repo("acme/app") == ""
    with pytest.raises(ConfigError, match="нет remote"):
        mrget.mr_get(
            mr="5241",
            repo="acme/app",
            profile=no_default_project,
            client=JsonApi(base="https://git.example.com/api/v4", transport=RouteTransport()),
        )

    # Absolute paths, Windows paths, dot paths, and single-segment names are not treated as
    # project paths.
    for not_a_slug in (".", "..", "./acme/app", "../acme/app", "/acme/app", "C:/Users/me/work/app", "C:\\Users\\me\\work\\app", "acme\\app", "sm", "acme/app.git"):
        assert gitlab.project_path_from_repo(not_a_slug) == ""

    # In project_from_remote (task-close/target-push/wait), a nonexistent path gives an explicit
    # --project hint.
    with pytest.raises(ConfigError) as remote_err:
        gitlab.project_from_remote(no_default_project, "other/repo")
    assert "--project other/repo" in str(remote_err.value)
    assert "--repo" in str(remote_err.value)


def test_mr_get_folds_created_and_pending_jobs_into_counter_without_duplication(tmp_path):
    """Regression: with 1 running + 21 created jobs, message and brief response do not list 21
    names twice - the running job is named and pending ones are collapsed into a count.
    """
    running_job = {**JOB_RUNNING, "id": 100, "name": "lint", "duration": 45.0}
    waiting_jobs = [
        {"id": 200 + i, "name": f"job-waiting-{i:02d}", "stage": "test", "status": "created"}
        for i in range(1, 22)
    ]
    transport = (
        RouteTransport()
        .add("GET", "/pipelines/165900/jobs", 200, [running_job, *waiting_jobs])
        .add("GET", BRANCH_URL, 200, branch_card())
        .add("GET", "/merge_requests/62", 200, MR_RUNNING_PIPELINE)
    )

    report = reading(transport, tmp_path, mr="62")

    assert report["ok"] is True
    assert [j["name"] for j in report["jobs"]["running"]] == ["lint"]
    assert report["jobs"]["waiting-count"] == 21
    assert report["jobs"]["waiting-by-status"] == {"created": 21}
    assert len(report["jobs"]["waiting"]) == 21
    assert "идёт lint 45 с, ждут раннера: 21" in report["message"]
    for i in range(1, 22):
        assert f"job-waiting-{i:02d}" not in report["message"]

    from devflowctl import brief

    compact = brief.mr_get_answer(report, "mr-get")
    assert compact["jobs"] == {
        "running": report["jobs"]["running"],
        "failed": [],
        "waiting-count": 21,
        "waiting-by-status": {"created": 21},
    }
    assert "waiting" not in compact["jobs"]

"""Tests for CI management, wait --pipeline, Package Registry, ci-vars, and ci-runners."""

from __future__ import annotations

import hashlib
import importlib
import inspect
import json
from types import SimpleNamespace

import pytest

from devflowctl import brief, ciops, cli, commands, gitlabread, taskclose
from devflowctl.errors import ConfigError
from devflowctl.httpjson import HttpResponse, JsonApi

from fixtures import CONTOUR, JOB_FAILED, JOB_OK, JOB_RUNNING, JOB_TRACE, RouteTransport

PROJECT = "acme/web"


def _client(transport):
    return JsonApi(base="https://git.example.com/api/v4", transport=transport)


class _Clock:
    def __init__(self, start: float = 100.0):
        self.now = start
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


# -- ci-run, ci-retry, ci-cancel, ci-play ----------------------


def test_ci_run_dry_run_masks_secret_values_and_makes_no_http_calls(tmp_path):
    no_calls = RouteTransport()
    logs: list[str] = []
    report = ciops.ci_run(
        profile=CONTOUR,
        project=PROJECT,
        repo=str(tmp_path),
        ref="main",
        var=["ENV=staging", "API_TOKEN=super-secret-123", "DB_PASSWORD=p@ss!"],
        client=_client(no_calls),
        log=logs.append,
    )
    assert report["ok"] is True
    assert report["mode"] == "dry-run"
    assert report["status"] == "planned"
    assert report["needs"] == "--apply"
    assert report["ref"] == "main"
    assert report["variable-keys"] == ["ENV", "API_TOKEN", "DB_PASSWORD"]
    assert report["variables"] == [
        {"key": "ENV", "value": "staging", "masked": False},
        {"key": "API_TOKEN", "value": "***", "masked": True},
        {"key": "DB_PASSWORD", "value": "***", "masked": True},
    ]
    assert "super-secret-123" not in json.dumps(report, ensure_ascii=False)
    assert "p@ss!" not in json.dumps(report, ensure_ascii=False)
    assert all("super-secret-123" not in line and "p@ss!" not in line for line in logs)
    assert no_calls.calls == []


def test_ci_run_apply_posts_pipeline_and_returns_core_fields(tmp_path):
    created = {
        "id": 9001,
        "status": "created",
        "ref": "release/1.0",
        "sha": "abc123def456",
        "source": "api",
        "web_url": "https://git.example.com/acme/web/-/pipelines/9001",
    }
    transport = RouteTransport().add("POST", "/projects/acme%2Fweb/pipeline", 201, created)
    report = ciops.ci_run(
        profile=CONTOUR,
        project=PROJECT,
        repo=str(tmp_path),
        ref="release/1.0",
        var="ENV=prod",
        variables=["DEPLOY_TOKEN=tok-999"],
        apply=True,
        client=_client(transport),
    )
    assert report["ok"] is True and report["mode"] == "apply"
    assert report["id"] == 9001
    assert report["status"] == "created"
    assert report["ref"] == "release/1.0"
    assert report["sha"] == "abc123def456"
    assert report["web-url"] == created["web_url"]
    assert "tok-999" not in json.dumps(report, ensure_ascii=False)
    assert len(transport.calls) == 1
    sent = json.loads(transport.calls[0]["data"].decode("utf-8"))
    assert sent == {
        "ref": "release/1.0",
        "variables": [
            {"key": "ENV", "value": "prod"},
            {"key": "DEPLOY_TOKEN", "value": "tok-999"},
        ],
    }


def test_ci_run_validates_before_network(tmp_path):
    no_calls = RouteTransport()
    api_client = _client(no_calls)

    with pytest.raises(ConfigError, match="--ref"):
        ciops.ci_run(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), ref="   ", client=api_client)
    with pytest.raises(ConfigError, match="KEY=VALUE"):
        ciops.ci_run(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), ref="main", var=["NO_EQUALS"], client=api_client)
    with pytest.raises(ConfigError, match="некорректное имя переменной"):
        ciops.ci_run(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), ref="main", var=["1BAD=val"], client=api_client)
    with pytest.raises(ConfigError, match="несколько раз"):
        ciops.ci_run(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), ref="main", var=["A=1"], variables=["A=2"], client=api_client)
    assert no_calls.calls == []


def test_ci_retry_and_cancel_validation_dry_run_and_apply(tmp_path):
    no_calls = RouteTransport()
    api_client = _client(no_calls)

    for fn in (ciops.ci_retry, ciops.ci_cancel):
        with pytest.raises(ConfigError, match="укажите цель"):
            fn(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), client=api_client)
        with pytest.raises(ConfigError, match="что-то одно"):
            fn(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), job=10, pipeline=20, client=api_client)
        for bad in (0, -3, "abc", True):
            with pytest.raises(ConfigError):
                fn(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), job=bad, client=api_client)
            with pytest.raises(ConfigError):
                fn(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), pipeline=bad, client=api_client)

    dry_retry = ciops.ci_retry(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), job=900910, client=api_client)
    assert dry_retry["ok"] is True and dry_retry["mode"] == "dry-run" and dry_retry["target-type"] == "job"
    dry_cancel = ciops.ci_cancel(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), pipeline=165901, client=api_client)
    assert dry_cancel["ok"] is True and dry_cancel["mode"] == "dry-run" and dry_cancel["target-type"] == "pipeline"
    assert no_calls.calls == []

    transport = (
        RouteTransport()
        .add("POST", "/projects/acme%2Fweb/jobs/900910/retry", 201, {
            "id": 900999, "status": "pending", "name": "code-lint", "stage": "lint",
            "ref": "main", "web_url": "https://git.example.com/acme/web/-/jobs/900999",
        })
        .add("POST", "/projects/acme%2Fweb/pipelines/165901/retry", 201, {
            "id": 165901, "status": "running", "ref": "main", "sha": "aaa111",
            "web_url": "https://git.example.com/acme/web/-/pipelines/165901",
        })
        .add("POST", "/projects/acme%2Fweb/pipelines/165901/cancel", 200, {
            "id": 165901, "status": "canceled", "ref": "main", "sha": "aaa111",
            "web_url": "https://git.example.com/acme/web/-/pipelines/165901",
        })
        .add("POST", "/projects/acme%2Fweb/jobs/900910/cancel", 200, {
            "id": 900910, "status": "canceled", "name": "code-lint", "stage": "lint",
            "ref": "main", "web_url": "https://git.example.com/acme/web/-/jobs/900910",
        })
    )
    t_client = _client(transport)

    r_job = ciops.ci_retry(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), job=900910, apply=True, client=t_client)
    assert r_job["ok"] is True and r_job["id"] == 900999 and r_job["requested-job-id"] == 900910 and r_job["status"] == "pending"

    r_pl = ciops.ci_retry(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), pipeline=165901, apply=True, client=t_client)
    assert r_pl["ok"] is True and r_pl["id"] == 165901 and r_pl["status"] == "running"

    c_pl = ciops.ci_cancel(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), pipeline=165901, apply=True, client=t_client)
    assert c_pl["ok"] is True and c_pl["id"] == 165901 and c_pl["status"] == "canceled"

    c_job = ciops.ci_cancel(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), job=900910, apply=True, client=t_client)
    assert c_job["ok"] is True and c_job["id"] == 900910 and c_job["status"] == "canceled"


def test_ci_play_dry_run_apply_and_validation(tmp_path):
    no_calls = RouteTransport()
    api_client = _client(no_calls)

    with pytest.raises(ConfigError, match="--job"):
        ciops.ci_play(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), client=api_client)
    with pytest.raises(ConfigError, match="номер джобы"):
        ciops.ci_play(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), job=0, client=api_client)

    dry = ciops.ci_play(
        profile=CONTOUR, project=PROJECT, repo=str(tmp_path),
        job=900920, var=["DEPLOY_ENV=stage", "DEPLOY_SECRET=s3cr3t"], client=api_client,
    )
    assert dry["ok"] is True and dry["mode"] == "dry-run" and dry["variable-keys"] == ["DEPLOY_ENV", "DEPLOY_SECRET"]
    assert "s3cr3t" not in json.dumps(dry, ensure_ascii=False)
    assert no_calls.calls == []

    transport = RouteTransport().add("POST", "/projects/acme%2Fweb/jobs/900920/play", 200, {
        "id": 900920, "status": "pending", "name": "deploy-stage", "stage": "deploy",
        "ref": "main", "web_url": "https://git.example.com/acme/web/-/jobs/900920",
    })
    rep = ciops.ci_play(
        profile=CONTOUR, project=PROJECT, repo=str(tmp_path),
        job=900920, var=["DEPLOY_ENV=stage", "DEPLOY_SECRET=s3cr3t"], apply=True, client=_client(transport),
    )
    assert rep["ok"] is True and rep["mode"] == "apply" and rep["id"] == 900920 and rep["status"] == "pending"
    sent = json.loads(transport.calls[0]["data"].decode("utf-8"))
    assert sent == {
        "job_variables_attributes": [
            {"key": "DEPLOY_ENV", "value": "stage"},
            {"key": "DEPLOY_SECRET", "value": "s3cr3t"},
        ]
    }
    assert "s3cr3t" not in json.dumps(rep, ensure_ascii=False)


# -- wait --pipeline -------------------------------------------


def test_wait_pipeline_validation_before_network(tmp_path):
    no_calls = RouteTransport()
    api_client = _client(no_calls)

    for bad in (0, -7, "abc", True):
        with pytest.raises(ConfigError, match="номер конвейера"):
            taskclose.wait(pipeline=bad, profile=CONTOUR, project=PROJECT, repo=str(tmp_path), gitlab_client=api_client)

    with pytest.raises(ConfigError, match="не сочетается"):
        taskclose.wait("merged", pipeline=165900, profile=CONTOUR, project=PROJECT, repo=str(tmp_path), gitlab_client=api_client)
    with pytest.raises(ConfigError, match="--pipeline"):
        taskclose.wait("pipeline", profile=CONTOUR, project=PROJECT, repo=str(tmp_path), gitlab_client=api_client)
    with pytest.raises(ConfigError, match="чего ждать"):
        taskclose.wait("", profile=CONTOUR, project=PROJECT, repo=str(tmp_path), gitlab_client=api_client)
    assert no_calls.calls == []


def test_wait_pipeline_polls_until_success_and_formats_brief(tmp_path):
    clock = _Clock()
    pl_running = {"id": 165900, "status": "running", "ref": "main", "sha": "aaa", "source": "api", "web_url": "https://git.example.com/p/-/pipelines/165900"}
    pl_ok = {**pl_running, "status": "success"}

    transport = (
        RouteTransport()
        .add("GET", "/projects/acme%2Fweb/pipelines/165900/jobs", 200, [JOB_OK])
        .sequence("GET", "/projects/acme%2Fweb/pipelines/165900", [(200, pl_running), (200, pl_ok)])
    )
    report = taskclose.wait(
        pipeline=165900,
        profile=CONTOUR,
        project=PROJECT,
        repo=str(tmp_path),
        poll=10,
        pipeline_timeout=60,
        gitlab_client=_client(transport),
        sleep=clock.sleep,
        clock=clock,
    )
    assert report["ok"] is True
    assert report["wait"] == "pipeline"
    assert report["pipeline-id"] == 165900
    step = report["steps"][0]
    assert step["status"] == "ok" and step["ticks"] == 1 and step["waited"] == 10
    brief_text = brief.text(report, "wait")
    assert "wait · pipeline #165900 · ожидание" in brief_text
    assert "конвейер 165900 success" in brief_text
    compact = brief.procedure_answer(report, "wait")
    assert compact["ok"] is True and "конвейер 165900 success" in compact["steps"][0]["fact"]


def test_wait_pipeline_early_failed_job_and_failed_terminal_status(tmp_path):
    clock = _Clock()
    pl_running = {"id": 165901, "status": "running", "ref": "main", "sha": "bbb", "web_url": "https://git.example.com/p/-/pipelines/165901"}
    pl_failed = {**pl_running, "status": "failed"}

    transport = (
        RouteTransport()
        .add("GET", "/projects/acme%2Fweb/jobs/900910/trace", 200, JOB_TRACE)
        .sequence("GET", "/projects/acme%2Fweb/pipelines/165901/jobs", [(200, [JOB_RUNNING, JOB_FAILED]), (200, [JOB_OK, JOB_FAILED])])
        .sequence("GET", "/projects/acme%2Fweb/pipelines/165901", [(200, pl_running), (200, pl_failed)])
    )
    events: list[str] = []
    report = taskclose.wait(
        until="pipeline",
        pipeline=165901,
        profile=CONTOUR,
        project=PROJECT,
        repo=str(tmp_path),
        poll=10,
        pipeline_timeout=60,
        gitlab_client=_client(transport),
        events=events.append,
        sleep=clock.sleep,
        clock=clock,
    )
    assert report["ok"] is False and report["stopped-at"] == "wait"
    step = report["steps"][0]
    assert step["status"] == "failed"
    assert step["early-failed-jobs"] and step["early-failed-jobs"][0]["name"] == "code-lint"
    assert any("уже упало задание" in line and "code-lint" in line for line in events)
    assert step["failed-jobs"] and step["failed-jobs"][0]["id"] == JOB_FAILED["id"]
    assert "code-lint" in brief.text(report, "wait")


def test_wait_pipeline_respects_mcp_safe_budget(tmp_path):
    clock = _Clock()
    pl_running = {"id": 165902, "status": "running", "ref": "main", "sha": "ccc", "web_url": "https://git.example.com/p/-/pipelines/165902"}
    transport = (
        RouteTransport()
        .add("GET", "/projects/acme%2Fweb/pipelines/165902/jobs", 200, [JOB_RUNNING])
        .add("GET", "/projects/acme%2Fweb/pipelines/165902", 200, pl_running)
    )
    report = taskclose.wait(
        pipeline=165902,
        profile=CONTOUR,
        project=PROJECT,
        repo=str(tmp_path),
        poll=30,
        pipeline_timeout=2700,
        mcp_budget=120,
        gitlab_client=_client(transport),
        sleep=clock.sleep,
        clock=clock,
    )
    assert report["ok"] is True
    assert report["pending"] is True
    assert report["mcp-wait-capped"] is True
    assert report["mcp-wait-budget"] == 120
    assert report["stopped-at"] == "wait"
    step = report["steps"][0]
    assert step["status"] == "timeout"
    assert step["mcp-wait-capped"] is True
    assert step["mcp-wait-budget"] == 120
    assert sum(clock.slept) == 120
    compact = brief.procedure_answer(report, "wait")
    assert compact["ok"] is True
    assert compact["pending"] is True
    assert compact["mcp-wait-capped"] is True
    assert compact["mcp-wait-budget"] == 120
    assert compact["stopped-at"] == "wait"
    assert compact["steps"][0]["mcp-wait-capped"] is True
    assert compact["steps"][0]["mcp-wait-budget"] == 120
    assert "итог: ok, ожидание продолжается на шаге wait (лимит MCP 120 с)" in brief.text(report, "wait")

    # Capped wait with an already-failed job must stay ok=False and omit pending.
    clock_fail = _Clock()
    fail_transport = (
        RouteTransport()
        .add("GET", "/projects/acme%2Fweb/pipelines/165902/jobs", 200, [JOB_RUNNING, JOB_FAILED])
        .add("GET", "/projects/acme%2Fweb/pipelines/165902", 200, pl_running)
    )
    fail_report = taskclose.wait(
        pipeline=165902,
        profile=CONTOUR,
        project=PROJECT,
        repo=str(tmp_path),
        poll=30,
        pipeline_timeout=2700,
        mcp_budget=120,
        gitlab_client=_client(fail_transport),
        sleep=clock_fail.sleep,
        clock=clock_fail,
    )
    assert fail_report["ok"] is False
    assert "pending" not in fail_report
    assert "mcp-wait-capped" not in fail_report
    assert fail_report["stopped-at"] == "wait"
    fail_compact = brief.procedure_answer(fail_report, "wait")
    assert fail_compact["ok"] is False
    assert "pending" not in fail_compact

    # Regular timeout without mcp_budget still fails with ok=False and no pending flag.
    clock_regular = _Clock()
    regular = taskclose.wait(
        pipeline=165902,
        profile=CONTOUR,
        project=PROJECT,
        repo=str(tmp_path),
        poll=30,
        pipeline_timeout=60,
        gitlab_client=_client(transport),
        sleep=clock_regular.sleep,
        clock=clock_regular,
    )
    assert regular["ok"] is False
    assert "pending" not in regular
    assert "mcp-wait-capped" not in regular
    assert regular["stopped-at"] == "wait"


def test_wait_merged_and_mr_pipelines_respect_mcp_safe_budget(tmp_path):
    """wait --until merged and --until mr-pipelines also return ok=True + pending=True on the
    120s MCP cap instead of ok=False.
    """
    open_mr = {
        "iid": 48,
        "title": "Fix",
        "state": "opened",
        "source_branch": "feat/wait-cap",
        "target_branch": "master",
        "web_url": "https://git.example.com/acme/web/-/merge_requests/48",
    }
    clock_merged = _Clock()
    t_merged = (
        RouteTransport()
        .add("GET", "/merge_requests/48", 200, open_mr)
        .add("GET", "/merge_requests?source_branch=feat%2Fwait-cap", 200, [open_mr])
    )
    rep_merged = taskclose.wait(
        until="merged",
        branch="feat/wait-cap",
        target="master",
        profile=CONTOUR,
        project=PROJECT,
        repo=str(tmp_path),
        poll=40,
        pipeline_timeout=2700,
        mcp_budget=120,
        gitlab_client=_client(t_merged),
        sleep=clock_merged.sleep,
        clock=clock_merged,
    )
    assert rep_merged["ok"] is True
    assert rep_merged["pending"] is True
    assert rep_merged["mcp-wait-capped"] is True
    assert rep_merged["mcp-wait-budget"] == 120
    assert rep_merged["stopped-at"] == "wait"
    assert sum(clock_merged.slept) == 120

    clock_mrp = _Clock()
    running_mrp = {
        "id": 9001,
        "status": "running",
        "source": "merge_request_event",
        "ref": "refs/merge-requests/48/head",
        "sha": "aaa",
        "web_url": "https://git.example.com/acme/web/-/pipelines/9001",
    }
    t_mrp = (
        RouteTransport()
        .add("GET", "/projects/acme%2Fweb/pipelines/9001/jobs", 200, [JOB_RUNNING])
        .add("GET", "/projects/acme%2Fweb/pipelines?source=merge_request_event", 200, [running_mrp])
    )
    rep_mrp = taskclose.wait(
        until="mr-pipelines",
        target="master",
        profile=CONTOUR,
        project=PROJECT,
        repo=str(tmp_path),
        poll=40,
        pipeline_timeout=2700,
        mcp_budget=120,
        gitlab_client=_client(t_mrp),
        sleep=clock_mrp.sleep,
        clock=clock_mrp,
    )
    assert rep_mrp["ok"] is True
    assert rep_mrp["pending"] is True
    assert rep_mrp["mcp-wait-capped"] is True
    assert rep_mrp["mcp-wait-budget"] == 120
    assert rep_mrp["stopped-at"] == "wait"
    assert sum(clock_mrp.slept) == 120


# -- ci-packages (files / download / delete-file) --------------


def test_ci_packages_files_download_sha256_and_delete_file_verified(tmp_path):
    wheel_bytes = b"PK\x03\x04fake-wheel-content-12345"
    wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()
    pkg_card = {"id": 304, "name": "devflowctl", "version": "0.42.0", "package_type": "pypi"}
    file_1 = {
        "id": 25,
        "file_name": "devflowctl-0.42.0-py3-none-any.whl",
        "size": len(wheel_bytes),
        "file_sha256": wheel_sha,
        "created_at": "2026-12-01T10:00:00Z",
    }
    file_2 = {
        "id": 26,
        "file_name": "devflowctl-0.42.0.tar.gz",
        "size": 999,
        "created_at": "2026-12-01T10:00:01Z",
    }

    # 1. --files
    t_files = RouteTransport().add("GET", "/projects/4242/packages/304/package_files", 200, [file_1, file_2])
    rep_files = gitlabread.ci_packages(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        package_id=304, files=True, client=_client(t_files),
    )
    assert rep_files["ok"] is True and rep_files["action"] == "files" and rep_files["count"] == 2
    assert rep_files["files"][0]["id"] == 25 and rep_files["files"][0]["sha256"] == wheel_sha
    assert "пакет #304" in brief.text(rep_files, "ci-packages")

    # 2. --download (by name + by id into dir)
    t_dl = (
        RouteTransport()
        .add("GET", f"/projects/4242/packages/pypi/files/{wheel_sha}/{file_1['file_name']}", 200, wheel_bytes)
        .add("GET", "/projects/4242/packages/304/package_files", 200, [file_1, file_2])
        .add("GET", "/projects/4242/packages/304", 200, pkg_card)
    )
    out_file = tmp_path / "downloaded.whl"
    rep_dl = gitlabread.ci_packages(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        package_id=304, download=file_1["file_name"], out=str(out_file), client=_client(t_dl),
    )
    assert rep_dl["ok"] is True and rep_dl["action"] == "download"
    assert rep_dl["bytes"] == len(wheel_bytes) and rep_dl["sha256"] == wheel_sha and rep_dl["sha256-verified"] is True
    assert out_file.read_bytes() == wheel_bytes

    out_dir = tmp_path / "pkgdir"
    out_dir.mkdir()
    rep_dl_id = gitlabread.ci_packages(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        package_id=304, download="25", out=str(out_dir), client=_client(t_dl),
    )
    assert rep_dl_id["ok"] is True
    assert (out_dir / file_1["file_name"]).read_bytes() == wheel_bytes

    # 3. --delete-file dry-run -> apply with re-read verification
    t_del = (
        RouteTransport()
        .add("DELETE", "/projects/4242/packages/304/package_files/25", 204, b"")
        .sequence(
            "GET",
            "/projects/4242/packages/304/package_files",
            [(200, [file_1, file_2]), (200, [file_1, file_2]), (200, [file_2])],
        )
    )
    del_dry = gitlabread.ci_packages(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        package_id=304, delete_file=25, client=_client(t_del),
    )
    assert del_dry["ok"] is True and del_dry["mode"] == "dry-run" and del_dry["needs"] == "--apply"
    assert not any(c["method"] == "DELETE" for c in t_del.calls)

    del_apply = gitlabread.ci_packages(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        package_id=304, delete_file=25, apply=True, client=_client(t_del),
    )
    assert del_apply["ok"] is True and del_apply["mode"] == "apply"
    assert del_apply["deleted"] is True and del_apply["verified"] is True and del_apply["remaining-files"] == 1
    assert any(c["method"] == "DELETE" and "/package_files/25" in c["url"] for c in t_del.calls)


def test_ci_packages_path_traversal_and_validation_blocked_before_network(tmp_path):
    no_calls = RouteTransport()
    api_client = _client(no_calls)

    # Path traversal in --out
    for evil_out in ("../evil.whl", "sub/../../evil.whl", "a\\..\\b.whl"):
        with pytest.raises(ConfigError, match="path traversal"):
            gitlabread.ci_packages(
                profile=CONTOUR, project=4242, repo=str(tmp_path),
                package_id=304, download="pkg.whl", out=evil_out, client=api_client,
            )

    # Path traversal in --download
    for evil_name in ("../pkg.whl", "dir/pkg.whl", "dir\\pkg.whl"):
        with pytest.raises(ConfigError, match="path traversal"):
            gitlabread.ci_packages(
                profile=CONTOUR, project=4242, repo=str(tmp_path),
                package_id=304, download=evil_name, out=str(tmp_path / "ok.whl"), client=api_client,
            )

    # Missing --package-id, conflicting actions, --out without --download, --apply without --delete-file
    with pytest.raises(ConfigError, match="--package-id"):
        gitlabread.ci_packages(profile=CONTOUR, project=4242, repo=str(tmp_path), files=True, client=api_client)
    with pytest.raises(ConfigError, match="взаимоисключающие"):
        gitlabread.ci_packages(profile=CONTOUR, project=4242, repo=str(tmp_path), package_id=304, files=True, delete_file=25, client=api_client)
    with pytest.raises(ConfigError, match="--out"):
        gitlabread.ci_packages(profile=CONTOUR, project=4242, repo=str(tmp_path), package_id=304, download="pkg.whl", client=api_client)
    with pytest.raises(ConfigError, match="--apply"):
        gitlabread.ci_packages(profile=CONTOUR, project=4242, repo=str(tmp_path), package_id=304, files=True, apply=True, client=api_client)
    assert no_calls.calls == []

    # Malicious remote file_name returned by GitLab API
    evil_remote = (
        RouteTransport()
        .add("GET", "/projects/4242/packages/304/package_files", 200, [{"id": 99, "file_name": "../../escape.txt", "size": 5}])
        .add("GET", "/projects/4242/packages/304", 200, {"id": 304, "name": "p", "version": "1", "package_type": "generic"})
    )
    with pytest.raises(ConfigError, match="path traversal"):
        gitlabread.ci_packages(
            profile=CONTOUR, project=4242, repo=str(tmp_path),
            package_id=304, download="99", out=str(tmp_path), client=_client(evil_remote),
        )


# -- ci-vars (strictly no values) & ci-runners -----------------


def test_ci_vars_never_exposes_values_or_value_lengths(tmp_path):
    secret_a = "glpat-EXTREMELY-SECRET-VALUE-XYZ987654321"
    secret_b = "plain-config-value-must-not-leak-either"
    transport = RouteTransport().add("GET", "/projects/4242/variables", 200, [
        {
            "key": "DEPLOY_TOKEN",
            "value": secret_a,
            "variable_type": "env_var",
            "protected": True,
            "masked": True,
            "raw": True,
            "environment_scope": "prod",
            "description": "Токен деплоя",
        },
        {
            "key": "APP_ENV",
            "value": secret_b,
            "variable_type": "file",
            "protected": False,
            "masked": False,
            "raw": False,
            "environment_scope": "*",
            "description": "",
        },
        {
            "key": "EMPTY_VAR",
            "value": "",
            "variable_type": "env_var",
            "protected": False,
            "masked": False,
            "raw": False,
            "environment_scope": "*",
        },
    ])
    logs: list[str] = []
    report = ciops.ci_vars(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        client=_client(transport), log=logs.append,
    )
    assert report["ok"] is True and report["count"] == 3
    serialized = json.dumps(report, ensure_ascii=False)
    assert secret_a not in serialized
    assert secret_b not in serialized
    assert all(secret_a not in line and secret_b not in line for line in logs)
    for card in report["variables"]:
        assert "value" not in card
        assert "value-length" not in card
    first = report["variables"][0]
    assert first == {
        "key": "DEPLOY_TOKEN",
        "variable-type": "env_var",
        "protected": True,
        "masked": True,
        "raw": True,
        "environment-scope": "prod",
        "has-value": True,
        "description": "Токен деплоя",
    }
    assert report["variables"][2]["has-value"] is False
    assert "description" not in report["variables"][2]

    # --key and --scope filters + brief
    filtered = ciops.ci_vars(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        key="deploy", scope="prod", client=_client(transport),
    )
    assert filtered["count"] == 1 and filtered["variables"][0]["key"] == "DEPLOY_TOKEN"
    brief_out = brief.text(filtered, "ci-vars")
    assert "DEPLOY_TOKEN – env_var – scope=prod – protected, masked, raw" in brief_out
    assert secret_a not in brief_out


def test_ci_runners_filters_fields_and_brief(tmp_path):
    runners_data = [
        {
            "id": 101,
            "description": "runner-01.example.com",
            "status": "online",
            "online": True,
            "paused": False,
            "active": True,
            "is_shared": False,
            "runner_type": "group_type",
            "tag_list": ["docker", "linux"],
        },
        {
            "id": 102,
            "description": "shared-win-01",
            "status": "offline",
            "online": False,
            "paused": True,
            "active": False,
            "is_shared": True,
            "runner_type": "instance_type",
            "tag_list": ["windows"],
        },
    ]
    transport = RouteTransport().add("GET", "/projects/4242/runners", 200, runners_data)
    all_rep = ciops.ci_runners(profile=CONTOUR, project=4242, repo=str(tmp_path), client=_client(transport))
    assert all_rep["ok"] is True and all_rep["count"] == 2
    r0 = all_rep["runners"][0]
    assert r0 == {
        "id": 101,
        "description": "runner-01.example.com",
        "status": "online",
        "online": True,
        "paused": False,
        "active": True,
        "is-shared": False,
        "runner-type": "group_type",
        "tag-list": ["docker", "linux"],
    }

    filtered = ciops.ci_runners(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        status="online", tag=["docker"], paused="false", client=_client(transport),
    )
    assert filtered["ok"] is True and filtered["count"] == 1 and filtered["runners"][0]["id"] == 101
    last_url = transport.calls[-1]["url"]
    assert "status=online" in last_url and "tag_list=docker" in last_url and "paused=false" in last_url

    brief_out = brief.text(filtered, "ci-runners")
    assert "ci-runners · ok · status=online, paused=false, tag=docker · всего: 1" in brief_out
    assert "#101 – online – runner-01.example.com – group_type – tags: docker, linux" in brief_out

    with pytest.raises(ConfigError, match="--paused"):
        ciops.ci_runners(profile=CONTOUR, project=4242, repo=str(tmp_path), paused="maybe", client=_client(RouteTransport()))


# -- CLI + MCP integration ----------------------------------------------------


def test_new_ci_commands_cli_parsing_and_brief(monkeypatch, capsys):
    parser = cli.build_parser()
    run_args = parser.parse_args(["ci-run", "--ref", "main", "--var", "A=1", "--var", "B=2"])
    assert run_args.ref == "main" and run_args.var == ["A=1", "B=2"] and run_args.apply is False
    run_vars = parser.parse_args(["ci-run", "--ref", "main", "--variables", "A=1", "--variables", "B=2"])
    assert run_vars.var == ["A=1", "B=2"]

    assert parser.parse_args(["wait", "--pipeline", "165900"]).pipeline == 165900
    assert parser.parse_args(["wait", "--pipeline", "165900"]).until is None
    assert parser.parse_args(["ci-runners", "--status", "online", "--tag", "docker", "--tag", "linux", "--paused", "false"]).tag == ["docker", "linux"]

    monkeypatch.setattr(
        commands.ciops, "ci_run",
        lambda **k: {
            "ok": True, "mode": "dry-run", "action": "run", "status": "planned",
            "needs": "--apply", "ref": k["ref"], "variable-keys": ["A"],
            "message": f"будет запущен конвейер для {k['ref']}",
        },
    )
    assert cli.main(["--quiet", "--brief", "ci-run", "--ref", "main", "--var", "A=1"]) == 0
    out = capsys.readouterr().out
    assert "ci-run · ok · сухой прогон" in out and "переменные: A" in out


def test_ci_ops_and_wait_pipeline_through_cli_and_mcp(monkeypatch, capsys):
    pytest.importorskip("mcp")
    from devflowctl import mcp_server

    declared = {spec.name: spec for spec in commands.specs(mcp_only=True)}
    for name in ("ci-run", "ci-retry", "ci-cancel", "ci-play", "ci-vars", "ci-runners", "ci-packages", "wait"):
        assert name in declared

    # Check MCP signatures
    run_tool = mcp_server._build_spec_tool(declared["ci-run"])
    assert {"ref", "var", "variables", "apply"} <= set(inspect.signature(run_tool).parameters)

    wait_tool = mcp_server._build_spec_tool(declared["wait"])
    assert {"until", "pipeline"} <= set(inspect.signature(wait_tool).parameters)

    pkg_tool = mcp_server._build_spec_tool(declared["ci-packages"])
    assert {"package_id", "files", "download", "out", "delete_file", "apply"} <= set(inspect.signature(pkg_tool).parameters)

    # Check MCP wait passes mcp_budget=120 while CLI passes None
    seen_wait = []
    monkeypatch.setattr(
        commands.taskclose, "wait",
        lambda until="", **k: (seen_wait.append((until, k.get("pipeline"), k.get("mcp_budget"))), {"ok": True, "steps": []})[1],
    )
    assert cli.main(["--quiet", "--json", "wait", "--pipeline", "165900"]) == 0, capsys.readouterr().err
    capsys.readouterr()
    wait_tool(pipeline=165900)
    assert seen_wait == [("", 165900, None), ("", 165900, taskclose.MCP_SAFE_WAIT_BUDGET)]

    # Check CLI passes repeated --var to ci-run
    seen_run = []
    monkeypatch.setattr(
        commands.ciops, "ci_run",
        lambda **k: (seen_run.append((k.get("ref"), k.get("var"), k.get("apply"))), {"ok": True, "mode": "dry-run"})[1],
    )
    assert cli.main(["--quiet", "--json", "ci-run", "--ref", "main", "--var", "A=1", "--var", "B=2"]) == 0, capsys.readouterr().err
    capsys.readouterr()
    assert seen_run == [("main", ["A=1", "B=2"], False)]


def test_wait_pipeline_terminal_canceled_skipped_manual_and_already_done(tmp_path):
    for status, expected_ok, expected_step_status in (
        ("success", True, "done"),
        ("canceled", False, "failed"),
        ("skipped", False, "failed"),
        ("manual", False, "blocked"),
    ):
        pl = {"id": 165950, "status": status, "ref": "main", "sha": "ddd", "web_url": "https://git.example.com/p/-/pipelines/165950"}
        transport = (
            RouteTransport()
            .add("GET", "/projects/acme%2Fweb/pipelines/165950/jobs", 200, [JOB_OK])
            .add("GET", "/projects/acme%2Fweb/pipelines/165950", 200, pl)
        )
        rep = taskclose.wait(
            pipeline=165950, profile=CONTOUR, project=PROJECT, repo=str(tmp_path),
            gitlab_client=_client(transport),
        )
        assert rep["ok"] is expected_ok, status
        assert rep["steps"][0]["status"] == expected_step_status, status
        if status == "success":
            assert rep["steps"][0]["already"] is True


def test_ci_packages_generic_download_sha_mismatch_and_delete_verification_cases(tmp_path):
    # Generic download + SHA-256 mismatch refused without writing file
    good_bytes = b"binary-payload-v1"
    wrong_sha = "0" * 64
    pkg = {"id": 500, "name": "my-app", "version": "1.2.3", "package_type": "generic"}
    pfile = {"id": 77, "file_name": "app.bin", "size": len(good_bytes), "file_sha256": wrong_sha}
    t_bad_sha = (
        RouteTransport()
        .add("GET", "/projects/4242/packages/generic/my-app/1.2.3/app.bin", 200, good_bytes)
        .add("GET", "/projects/4242/packages/500/package_files", 200, [pfile])
        .add("GET", "/projects/4242/packages/500", 200, pkg)
    )
    out_file = tmp_path / "app.bin"
    rep_bad = gitlabread.ci_packages(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        package_id=500, download="app.bin", out=str(out_file), client=_client(t_bad_sha),
    )
    assert rep_bad["ok"] is False and "SHA-256" in rep_bad["error"]
    assert not out_file.exists()

    # Delete file where GitLab still returns the file on re-read -> verified: False, ok: False
    t_stuck = (
        RouteTransport()
        .add("DELETE", "/projects/4242/packages/500/package_files/77", 204, b"")
        .add("GET", "/projects/4242/packages/500/package_files", 200, [pfile])
    )
    rep_stuck = gitlabread.ci_packages(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        package_id=500, delete_file=77, apply=True, client=_client(t_stuck),
    )
    assert rep_stuck["ok"] is False and rep_stuck["verified"] is False

    # Delete last file where package returns 404 on re-read -> verified: True, remaining-files: 0
    t_last = (
        RouteTransport()
        .add("DELETE", "/projects/4242/packages/500/package_files/77", 204, b"")
        .sequence("GET", "/projects/4242/packages/500/package_files", [(200, [pfile]), (404, {"message": "404 Not Found"})])
    )
    rep_last = gitlabread.ci_packages(
        profile=CONTOUR, project=4242, repo=str(tmp_path),
        package_id=500, delete_file=77, apply=True, client=_client(t_last),
    )
    assert rep_last["ok"] is True and rep_last["verified"] is True and rep_last["remaining-files"] == 0


def test_review_regressions_limit_truncation_whitespace_secret_error_and_packages_limit(tmp_path):
    # 1. ci_vars & ci_runners: truncation by --limit sets complete=False; exact cap keeps complete=True
    vars_transport = RouteTransport().add("GET", "/projects/4242/variables", 200, [
        {"key": "VAR_A", "value": "x", "environment_scope": "*"},
        {"key": "VAR_B", "value": "y", "environment_scope": "*"},
        {"key": "VAR_C", "value": "z", "environment_scope": "*"},
    ])
    vars_cut = ciops.ci_vars(profile=CONTOUR, project=4242, repo=str(tmp_path), limit=2, client=_client(vars_transport))
    assert vars_cut["ok"] is True and vars_cut["count"] == 2 and vars_cut["complete"] is False
    vars_exact = ciops.ci_vars(profile=CONTOUR, project=4242, repo=str(tmp_path), limit=3, client=_client(vars_transport))
    assert vars_exact["ok"] is True and vars_exact["count"] == 3 and vars_exact["complete"] is True

    runners_transport = RouteTransport().add("GET", "/projects/4242/runners", 200, [
        {"id": 1, "description": "r1", "status": "online", "online": True, "paused": False, "active": True, "is_shared": False, "runner_type": "project_type"},
        {"id": 2, "description": "r2", "status": "online", "online": True, "paused": False, "active": True, "is_shared": False, "runner_type": "project_type"},
        {"id": 3, "description": "r3", "status": "offline", "online": False, "paused": False, "active": True, "is_shared": False, "runner_type": "project_type"},
    ])
    runners_cut = ciops.ci_runners(
        profile=CONTOUR, project=4242, repo=str(tmp_path), status="online", limit=1, client=_client(runners_transport),
    )
    assert runners_cut["ok"] is True and runners_cut["count"] == 1 and runners_cut["complete"] is False
    runners_exact = ciops.ci_runners(
        profile=CONTOUR, project=4242, repo=str(tmp_path), status="online", limit=2, client=_client(runners_transport),
    )
    assert runners_exact["ok"] is True and runners_exact["count"] == 2 and runners_exact["complete"] is True

    # 2. parse_limit handles whitespace-only string cleanly without TypeError
    assert ciops.parse_limit("   ", 25) == 25

    # 3. _iter_var_entries does not leak secret value after '=' in ConfigError
    with pytest.raises(ConfigError) as exc_info:
        ciops.parse_variables(["123_TOKEN=super-secret-leak-999"])
    assert "123_TOKEN" in str(exc_info.value)
    assert "super-secret-leak-999" not in str(exc_info.value)

    # 4. ci-packages command handler does not silently turn limit=0 / limit=False into DEFAULT_PACKAGES_LIMIT
    runtime = commands.Runtime()
    for bad_limit in (0, False):
        with pytest.raises(ConfigError, match="предел записей"):
            commands.CI_PACKAGES.handler(runtime, package_id=304, files=True, limit=bad_limit)
        with pytest.raises(ConfigError, match="предел записей"):
            commands.CI_PACKAGES.handler(runtime, limit=bad_limit)


def test_ci_packages_generic_upload_dry_run_apply_and_verification(tmp_path):
    payload = b"generic-package-binary-payload-v1"
    digest = hashlib.sha256(payload).hexdigest()
    local_file = tmp_path / "tool-bundle.zip"
    local_file.write_bytes(payload)

    # 1. Dry-run makes zero network calls and reports target endpoint, size, and SHA-256.
    no_calls = RouteTransport()
    plan = gitlabread.ci_packages(
        profile=CONTOUR,
        project="acme/demo",
        repo=str(tmp_path),
        upload=True,
        package_name="demo-pkg",
        package_version="1.2.3",
        file=str(local_file),
        client=_client(no_calls),
    )
    assert plan["ok"] is True
    assert plan["mode"] == "dry-run"
    assert plan["action"] == "upload"
    assert plan["status"] == "planned"
    assert plan["needs"] == "--apply"
    assert plan["remote-name"] == "tool-bundle.zip"
    assert plan["bytes"] == len(payload)
    assert plan["sha256"] == digest
    assert plan["endpoint"] == "PUT /projects/acme%2Fdemo/packages/generic/demo-pkg/1.2.3/tool-bundle.zip"
    assert no_calls.calls == []

    # 2. Apply with explicit --remote-name uploads raw bytes and verifies via re-read.
    upload_transport = (
        RouteTransport()
        .add(
            "PUT",
            "/projects/acme%2Fdemo/packages/generic/demo-pkg/1.2.3/custom-name.zip",
            201,
            {"message": "201 Created"},
        )
        .add(
            "GET",
            "/projects/acme%2Fdemo/packages/910/package_files",
            200,
            [
                {
                    "id": 4401,
                    "file_name": "custom-name.zip",
                    "size": len(payload),
                    "file_sha256": digest,
                    "created_at": "2026-12-14T10:00:00Z",
                }
            ],
        )
        .add(
            "GET",
            "/projects/acme%2Fdemo/packages",
            200,
            [{"id": 910, "name": "demo-pkg", "version": "1.2.3", "package_type": "generic"}],
        )
    )
    applied = gitlabread.ci_packages(
        profile=CONTOUR,
        project="acme/demo",
        repo=str(tmp_path),
        upload=True,
        package_name="demo-pkg",
        package_version="1.2.3",
        file=str(local_file),
        remote_name="custom-name.zip",
        apply=True,
        client=_client(upload_transport),
    )
    assert applied["ok"] is True
    assert applied["mode"] == "apply"
    assert applied["action"] == "upload"
    assert applied["status"] == "uploaded"
    assert applied["verified"] is True
    assert applied["package-id"] == 910
    assert applied["file-id"] == 4401
    assert applied["remote-name"] == "custom-name.zip"
    put_call = next(c for c in upload_transport.calls if c["method"] == "PUT")
    assert put_call["data"] == payload
    assert put_call["headers"]["Content-Type"] == "application/octet-stream"

    # 3. Verification failure (re-read returns mismatched SHA-256) returns ok=False, verified=False.
    bad_verify_transport = (
        RouteTransport()
        .add(
            "PUT",
            "/projects/acme%2Fdemo/packages/generic/demo-pkg/1.2.3/tool-bundle.zip",
            201,
            {"message": "201 Created"},
        )
        .add(
            "GET",
            "/projects/acme%2Fdemo/packages/910/package_files",
            200,
            [{"id": 4402, "file_name": "tool-bundle.zip", "size": len(payload), "file_sha256": "0" * 64}],
        )
        .add(
            "GET",
            "/projects/acme%2Fdemo/packages",
            200,
            [{"id": 910, "name": "demo-pkg", "version": "1.2.3", "package_type": "generic"}],
        )
    )
    failed = gitlabread.ci_packages(
        profile=CONTOUR,
        project="acme/demo",
        repo=str(tmp_path),
        upload=True,
        package_name="demo-pkg",
        package_version="1.2.3",
        file=str(local_file),
        apply=True,
        client=_client(bad_verify_transport),
    )
    assert failed["ok"] is False and failed["verified"] is False


def test_ci_packages_upload_validation_blocked_before_network(tmp_path):
    no_calls = RouteTransport()
    api_client = _client(no_calls)
    existing = tmp_path / "ok.bin"
    existing.write_bytes(b"123")

    invalid_cases = (
        {"package_version": "1.0.0"},  # without --upload
        {"file": str(existing)},  # without --upload
        {"remote_name": "ok.bin"},  # without --upload
        {"upload": True, "package_version": "1.0.0", "file": str(existing)},  # missing package_name
        {"upload": True, "package_name": "pkg", "file": str(existing)},  # missing package_version
        {"upload": True, "package_name": "pkg", "package_version": "1.0.0"},  # missing file
        {"upload": True, "package_name": "pkg", "package_version": "1.0.0", "file": str(tmp_path / "missing.bin")},
        {"upload": True, "package_name": "../evil", "package_version": "1.0.0", "file": str(existing)},
        {"upload": True, "package_name": "pkg", "package_version": "1.0/2", "file": str(existing)},
        {"upload": True, "package_name": "pkg", "package_version": "1.0.0", "file": str(existing), "remote_name": "../a.bin"},
        {"upload": True, "package_id": 10, "package_name": "pkg", "package_version": "1.0.0", "file": str(existing)},
        {"upload": True, "package_type": "pypi", "package_name": "pkg", "package_version": "1.0.0", "file": str(existing)},
        {"upload": True, "files": True, "package_name": "pkg", "package_version": "1.0.0", "file": str(existing)},
    )
    for kwargs in invalid_cases:
        with pytest.raises(ConfigError):
            gitlabread.ci_packages(
                profile=CONTOUR,
                project="acme/demo",
                repo=str(tmp_path),
                client=api_client,
                **kwargs,
            )
    assert no_calls.calls == []


def test_ci_retry_cancel_play_and_wait_accept_id_aliases_and_reject_conflicts(tmp_path):
    """ci_retry, ci_cancel, ci_play, and wait accept job_id/pipeline_id aliases and reject
    mismatches before any network request.
    """
    no_calls = RouteTransport()
    api_client = _client(no_calls)

    for fn in (ciops.ci_retry, ciops.ci_cancel):
        with pytest.raises(ConfigError):
            fn(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), job=10, job_id=20, client=api_client)
        with pytest.raises(ConfigError):
            fn(
                profile=CONTOUR, project=PROJECT, repo=str(tmp_path),
                pipeline=10, pipeline_id=20, client=api_client,
            )
        with pytest.raises(ConfigError, match="что-то одно"):
            fn(
                profile=CONTOUR, project=PROJECT, repo=str(tmp_path),
                job_id=10, pipeline_id=20, client=api_client,
            )
        rep_job = fn(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), job_id=900910, client=api_client)
        assert rep_job["ok"] is True and rep_job["target-type"] == "job" and rep_job["job-id"] == 900910
        rep_pl = fn(
            profile=CONTOUR, project=PROJECT, repo=str(tmp_path),
            pipeline=165901, pipeline_id=165901, client=api_client,
        )
        assert rep_pl["ok"] is True and rep_pl["target-type"] == "pipeline" and rep_pl["pipeline-id"] == 165901

    with pytest.raises(ConfigError):
        ciops.ci_play(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), job=10, job_id=20, client=api_client)
    play_rep = ciops.ci_play(profile=CONTOUR, project=PROJECT, repo=str(tmp_path), job_id=900920, client=api_client)
    assert play_rep["ok"] is True and play_rep["job-id"] == 900920

    with pytest.raises(ConfigError):
        taskclose.wait(
            profile=CONTOUR, project=PROJECT, repo=str(tmp_path),
            pipeline=10, pipeline_id=20, gitlab_client=api_client,
        )
    assert taskclose._resolve_wait_target("", None, pipeline_id=165901) == ("pipeline", 165901)
    assert taskclose._resolve_wait_target("pipeline", 165901, pipeline_id=165901) == ("pipeline", 165901)
    assert no_calls.calls == []

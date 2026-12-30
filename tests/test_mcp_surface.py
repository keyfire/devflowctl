"""Tests for the built-in devflowctl MCP server surface."""

from __future__ import annotations

import asyncio

import pytest

mcp = pytest.importorskip("mcp")

from devflowctl import commands, i18n, mcp_server  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def test_mcp_server_registers_all_non_cli_only_commands():
    server = mcp_server.create_server()
    tools = _run(server.list_tools())
    names = {tool.name for tool in tools}
    expected = {spec.name.replace("-", "_") for spec in commands.specs(mcp_only=True)}
    assert names == expected
    assert "profile" not in names
    assert "plugins" not in names
    assert "self_update" not in names
    assert "mcp" not in names
    assert "doctor" in names
    assert "task_close" in names
    assert "issue_get" in names


def test_mcp_doctor_runs_and_rejects_unknown_arguments(tmp_path):
    prof = tmp_path / "devflowctl.toml"
    prof.write_text(
        '[jira]\nbase = "https://issues.example.com"\n'
        '[gitlab]\nbase = "https://git.example.com"\n'
        '[confluence]\nbase = "https://wiki.example.com"\nspace = "DOCS"\n',
        encoding="utf-8",
        newline="\n",
    )
    server = mcp_server.create_server(default_profile=str(prof))
    result = _run(server.call_tool("doctor", {"repo": str(tmp_path)}))
    payload = mcp_server.call_result_dict(result)
    assert payload["ok"] is True
    assert payload["process"]["surface"] == "mcp"
    assert payload["profile"]["path"] == str(prof.resolve())

    bad = mcp_server.call_result_dict(
        _run(server.call_tool("doctor", {"reop": str(tmp_path)}))
    )
    assert bad["ok"] is False
    assert "repo" in bad["error"]
    assert bad.get("hint")


def test_mcp_english_language_switches_tool_descriptions():
    i18n.set_lang("en")
    server = mcp_server.create_server()
    tools = {t.name: t for t in _run(server.list_tools())}
    assert "Create a Jira issue" in (tools["issue_create"].description or "")
    assert "Compact response by default" in (tools["issue_get"].description or "")


def test_mcp_coerces_integer_and_single_item_array_arguments():
    server = mcp_server.create_server()
    tools = {t.name: t for t in _run(server.list_tools())}
    coerced = mcp_server._coerce_tool_arguments(
        tools["confluence_get"],
        {"page": 12345},
    )
    assert coerced["page"] == "12345"

    coerced_arr = mcp_server._coerce_tool_arguments(
        tools["mr_create"],
        {"allow_keys": "PROJ-1"},
    )
    assert coerced_arr["allow_keys"] == ["PROJ-1"]


def _write_profile(tmp_path):
    prof = tmp_path / "devflowctl.toml"
    prof.write_text(
        '[jira]\nbase = "https://issues.example.com"\n'
        '[gitlab]\nbase = "https://git.example.com"\n'
        '[confluence]\nbase = "https://wiki.example.com"\nspace = "DOCS"\n',
        encoding="utf-8",
        newline="\n",
    )
    return prof


def test_mcp_ci_run_and_ci_play_accept_dict_and_list_variables(tmp_path, monkeypatch):
    prof = _write_profile(tmp_path)
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-token")
    server = mcp_server.create_server(default_profile=str(prof))
    tools = {t.name: t for t in _run(server.list_tools())}

    for name in ("ci_run", "ci_play"):
        props = mcp_server.tool_input_schema(tools[name])["properties"]
        for field in ("var", "variables"):
            assert mcp_server._schema_accepts_type(props[field], ("array",))
            assert mcp_server._schema_accepts_type(props[field], ("object",))

    run_dict = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "ci_run",
                {
                    "ref": "main",
                    "project": "acme/demo",
                    "variables": {"PIPELINE_MODE": "build-image", "API_TOKEN": "s3cr3t"},
                },
            )
        )
    )
    assert run_dict["ok"] is True
    assert run_dict["mode"] == "dry-run"
    assert run_dict["variable-keys"] == ["PIPELINE_MODE", "API_TOKEN"]
    assert run_dict["variables"] == [
        {"key": "PIPELINE_MODE", "value": "build-image", "masked": False},
        {"key": "API_TOKEN", "value": "***", "masked": True},
    ]

    run_list = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "ci_run",
                {
                    "ref": "main",
                    "project": "acme/demo",
                    "variables": ["PIPELINE_MODE=build-image"],
                },
            )
        )
    )
    assert run_list["ok"] is True
    assert run_list["variable-keys"] == ["PIPELINE_MODE"]

    play_dict = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "ci_play",
                {
                    "job": 55,
                    "project": "acme/demo",
                    "var": {"STEP": "deploy", "RETRIES": 3},
                },
            )
        )
    )
    assert play_dict["ok"] is True
    assert play_dict["variables"] == [
        {"key": "STEP", "value": "deploy", "masked": False},
        {"key": "RETRIES", "value": "3", "masked": False},
    ]

    conflict_err = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "ci_run",
                {
                    "ref": "main",
                    "project": "acme/demo",
                    "var": ["A=1"],
                    "variables": {"A": "2"},
                },
            )
        )
    )
    assert conflict_err["ok"] is False
    assert "A" in conflict_err["error"] and conflict_err.get("hint")

    bad_key_err = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "ci_play",
                {
                    "job": 55,
                    "project": "acme/demo",
                    "variables": {"BAD=KEY": "1"},
                },
            )
        )
    )
    assert bad_key_err["ok"] is False
    assert "BAD=KEY" in bad_key_err["error"] and bad_key_err.get("hint")


def test_mcp_aliases_schema_and_conflict_checks(tmp_path):
    prof = _write_profile(tmp_path)
    server = mcp_server.create_server(default_profile=str(prof))
    tools = {t.name: t for t in _run(server.list_tools())}

    # Positional CLI key on issue-comment/issue-update keeps MCP issue/key schema intact.
    for name in ("issue_comment", "issue_update"):
        schema = mcp_server.tool_input_schema(tools[name])
        assert "issue" in schema["properties"]
        assert "key" in schema["properties"]
        assert "issue" not in (schema.get("required") or ())
    assert "file" in mcp_server.tool_input_schema(tools["issue_comment"])["properties"]

    # Optional CLI positionals on ci-jobs, ci-pipelines, ci-trace, and ci-artifact
    # and short -p flag keep MCP schemas intact.
    jobs_schema = mcp_server.tool_input_schema(tools["ci_jobs"])
    assert "pipeline" in jobs_schema["properties"] and "pipeline_id" in jobs_schema["properties"]
    assert "pipeline" not in (jobs_schema.get("required") or ())
    assert "p" not in jobs_schema["properties"]
    pipelines_schema = mcp_server.tool_input_schema(tools["ci_pipelines"])
    assert "project" in pipelines_schema["properties"] and "p" not in pipelines_schema["properties"]
    assert "project" not in (pipelines_schema.get("required") or ())
    trace_schema = mcp_server.tool_input_schema(tools["ci_trace"])
    assert {"job", "job_id", "project"} <= set(trace_schema["properties"])
    assert "p" not in trace_schema["properties"]
    assert "job" not in (trace_schema.get("required") or ())
    artifact_schema = mcp_server.tool_input_schema(tools["ci_artifact"])
    assert {"job", "job_id", "path", "project"} <= set(artifact_schema["properties"])
    assert "p" not in artifact_schema["properties"]
    assert "path" not in (artifact_schema.get("required") or ())

    # Unified CI aliases and ci_artifact path_prefix are exposed in MCP tool schemas.
    for name in ("ci_retry", "ci_cancel"):
        schema = mcp_server.tool_input_schema(tools[name])
        assert {"job", "job_id", "pipeline", "pipeline_id"} <= set(schema["properties"])
    for name in ("ci_play", "ci_artifact"):
        schema = mcp_server.tool_input_schema(tools[name])
        assert {"job", "job_id"} <= set(schema["properties"])
        assert "job" not in (schema.get("required") or ())
    assert "path_prefix" in mcp_server.tool_input_schema(tools["ci_artifact"])["properties"]
    assert {"pipeline", "pipeline_id"} <= set(mcp_server.tool_input_schema(tools["wait"])["properties"])

    conflicts = (
        ("ci_packages", {"package_name": "a", "name": "b"}),
        ("ci_jobs", {"pipeline": 1, "pipeline_id": 2}),
        ("ci_trace", {"job": 1, "job_id": 2}),
        ("ci_trace", {"job": 1, "grep": ["a"], "match": ["b"]}),
        ("ci_artifact", {"job": 1, "job_id": 2, "list_paths": True}),
        ("ci_artifact", {"job": 1, "path": "f", "out": "a", "output": "b"}),
        ("ci_retry", {"job": 1, "job_id": 2}),
        ("ci_retry", {"pipeline": 1, "pipeline_id": 2}),
        ("ci_cancel", {"job": 1, "job_id": 2}),
        ("ci_cancel", {"pipeline": 1, "pipeline_id": 2}),
        ("ci_play", {"job": 1, "job_id": 2}),
        ("wait", {"pipeline": 1, "pipeline_id": 2}),
        ("confluence_search", {"text": "a", "query": "b"}),
        ("confluence_publish", {"file": "a.xml", "body_file": "b.xml"}),
        ("confluence_publish", {"file": "a.xml", "message": "m1", "version_message": "m2"}),
        ("confluence_template", {"template": "10020", "id": "10021"}),
        ("issue_comment", {"issue": "WEB-1", "body_file": "a.txt", "file": "b.txt"}),
    )
    for tool_name, args in conflicts:
        err = mcp_server.call_result_dict(_run(server.call_tool(tool_name, args)))
        assert err["ok"] is False
        assert err.get("error") and err.get("hint")


def test_mcp_returns_structured_json_errors_for_validation_and_runtime_failures(tmp_path, monkeypatch):
    """Expected validation, API, SystemExit, ValueError, and RuntimeError failures return
    structured JSON {"ok": false, "error": ..., "hint": ...} instead of an unhandled tool error.
    """
    from devflowctl import jira, taskclose
    from devflowctl.errors import TransportError
    from fixtures import RouteTransport

    prof = _write_profile(tmp_path)
    monkeypatch.setenv("JIRA_USER", "tester")
    monkeypatch.setenv("JIRA_PWD", "secret")
    monkeypatch.setenv("CONFLUENCE_USER", "tester")
    monkeypatch.setenv("CONFLUENCE_PWD", "secret")
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-token")
    server = mcp_server.create_server(default_profile=str(prof))

    # 1. issue_create with a nonexistent version in fields=["versions=..."]
    meta_reply = {
        "projects": [
            {
                "id": "100",
                "key": "APP",
                "name": "Demo App",
                "issuetypes": [
                    {
                        "id": "1",
                        "name": "Bug",
                        "fields": {
                            "summary": {"name": "Summary", "required": True, "schema": {"type": "string"}},
                            "versions": {
                                "name": "Affects Versions",
                                "required": False,
                                "schema": {"type": "array", "items": "version"},
                                "allowedValues": [
                                    {"id": "1", "name": "1.0.7.1"},
                                    {"id": "2", "name": "1.0.7.2"},
                                ],
                            },
                        },
                    }
                ],
            }
        ]
    }
    transport = RouteTransport().add("GET", "/issue/createmeta", 200, meta_reply)
    real_api = jira.api
    monkeypatch.setattr(
        jira,
        "api",
        lambda profile, base="", **kw: real_api(profile, base, transport=transport, **kw),
    )
    bad_version = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "issue_create",
                {
                    "project": "APP",
                    "summary": "Broken version",
                    "type": "Bug",
                    "fields": ["versions=1.0.7.3"],
                },
            )
        )
    )
    assert bad_version["ok"] is False
    assert "1.0.7.3" in bad_version["error"]
    assert "1.0.7.2" in bad_version["error"]
    assert bad_version.get("hint")

    # 2. issue_comment_edit with expected_sha256 without expected_author
    body_file = tmp_path / "comment.txt"
    body_file.write_text("Updated text", encoding="utf-8")
    missing_author = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "issue_comment_edit",
                {
                    "issue": "APP-1",
                    "comment_id": "42",
                    "body_file": str(body_file),
                    "expected_sha256": "a" * 64,
                    "apply": True,
                },
            )
        )
    )
    assert missing_author["ok"] is False
    assert "--expected-author" in missing_author["error"]
    assert missing_author.get("hint")

    # 3. confluence_publish with invalid budget format ("Анализ=8000/8000")
    md_file = tmp_path / "doc.md"
    md_file.write_text("## Анализ\n\nТекст.\n", encoding="utf-8")
    bad_budget = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "confluence_publish",
                {
                    "from_md": str(md_file),
                    "page": "200156",
                    "budget": ["Текущее положение=1000", "Анализ=8000/8000"],
                },
            )
        )
    )
    assert bad_budget["ok"] is False
    assert "Анализ" in bad_budget["error"]
    assert "8000/8000" in bad_budget["error"]
    assert bad_budget.get("hint")

    # 4. Schema type validation error (e.g. non-integer job) returns structured JSON too
    bad_type = mcp_server.call_result_dict(
        _run(server.call_tool("ci_trace", {"job": "not-an-int"}))
    )
    assert bad_type["ok"] is False
    assert bad_type.get("error") and "Error executing tool" not in bad_type["error"]
    assert bad_type.get("hint")

    # 5. SystemExit, ValueError, RuntimeError, and TransportError raised by a handler
    for exc_obj, expected_text in (
        (SystemExit(2), "2"),
        (SystemExit("aborted by exit"), "aborted by exit"),
        (ValueError("bad value detail"), "bad value detail"),
        (RuntimeError("runtime boom"), "runtime boom"),
        (TransportError("connection timed out"), "connection timed out"),
    ):
        def _boom(*_a, _exc=exc_obj, **_kw):
            raise _exc

        monkeypatch.setattr(taskclose, "page_export", _boom)
        res = mcp_server.call_result_dict(
            _run(server.call_tool("confluence_get", {"page": "200156"}))
        )
        assert res["ok"] is False
        assert expected_text in res["error"]
        assert res.get("hint")


def test_mcp_ci_packages_upload_dry_run_schema_and_execution(tmp_path, monkeypatch):
    prof = _write_profile(tmp_path)
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-token")
    server = mcp_server.create_server(default_profile=str(prof))
    tools = {t.name: t for t in _run(server.list_tools())}
    props = mcp_server.tool_input_schema(tools["ci_packages"])["properties"]
    for key in ("upload", "package_name", "package_version", "file", "remote_name", "apply"):
        assert key in props

    artifact = tmp_path / "bundle.tar.gz"
    artifact.write_bytes(b"payload-bytes")
    plan = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "ci_packages",
                {
                    "project": "acme/demo",
                    "upload": True,
                    "package_name": "demo-tools",
                    "package_version": "1.2.3",
                    "file": str(artifact),
                    "remote_name": "bundle-v1.tar.gz",
                },
            )
        )
    )
    assert plan["ok"] is True
    assert plan["mode"] == "dry-run"
    assert plan["action"] == "upload"
    assert plan["status"] == "planned"
    assert plan["remote-name"] == "bundle-v1.tar.gz"
    assert plan["bytes"] == len(b"payload-bytes")


def test_mcp_mr_update_without_title_and_with_blank_title(tmp_path, monkeypatch):
    """MCP mr_update omits title as None so ready/reviewer/description updates work without title,
    while explicit empty/whitespace title is still refused.
    """
    import json

    from devflowctl import gitlab
    from fixtures import MR_OPEN, RouteTransport

    prof = _write_profile(tmp_path)
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-token")
    server = mcp_server.create_server(default_profile=str(prof))

    base_title = MR_OPEN["title"]
    draft_mr = {**MR_OPEN, "iid": 5244, "title": f"Draft: {base_title}", "draft": True}
    reviewer = {"id": 88, "username": "galr", "name": "Reviewer"}
    after_mr = {**MR_OPEN, "iid": 5244, "title": base_title, "draft": False, "reviewers": [reviewer]}
    transport = (
        RouteTransport()
        .add("GET", "/users?username=galr", 200, [reviewer])
        .add("PUT", "/merge_requests/5244", 200, after_mr)
        .sequence("GET", "/merge_requests/5244", [(200, draft_mr), (200, after_mr)])
    )
    real_api = gitlab.api
    monkeypatch.setattr(
        gitlab,
        "api",
        lambda profile, base="", **kw: real_api(profile, base, transport=transport, **kw),
    )

    updated = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "mr_update",
                {
                    "mr": "5244",
                    "project": "acme/web",
                    "ready": True,
                    "reviewer": "galr",
                    "apply": True,
                },
            )
        )
    )
    assert updated["ok"] is True, updated
    assert updated["status"] == "updated"
    assert updated["draft-change"] == {"from": True, "to": False}
    assert updated["reviewer-change"] == {"from": [], "to": ["galr"]}
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    assert len(puts) == 1
    assert json.loads(puts[0]["data"]) == {"title": base_title, "reviewer_ids": [88]}

    for blank in ("", "   "):
        err = mcp_server.call_result_dict(
            _run(
                server.call_tool(
                    "mr_update",
                    {
                        "mr": "5244",
                        "project": "acme/web",
                        "ready": True,
                        "title": blank,
                    },
                )
            )
        )
        assert err["ok"] is False
        assert "новый заголовок MR пуст (--title)" in err["error"]
        assert err.get("hint")


def test_mcp_mr_create_auto_cloneless_from_foreign_git_cwd_vs_explicit_repo(tmp_path, monkeypatch):
    """MCP mr_create without repo auto-switches to cloneless in a foreign git cwd, while explicit
    repo='.' reports a project-mismatch hint.
    """
    import subprocess

    from devflowctl import gitlab
    from fixtures import RouteTransport

    prof = _write_profile(tmp_path)
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-token")
    server = mcp_server.create_server(default_profile=str(prof))

    foreign = tmp_path / "foreign-mcp-repo"
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(foreign)],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    subprocess.run(
        ["git", "-C", str(foreign), "remote", "add", "origin", "https://git.example.com/acme/other.git"],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    monkeypatch.chdir(foreign)

    remote_sha = "e" * 40
    transport = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Fremote", 200, {"name": "feat/remote", "commit": {"id": remote_sha}})
        .add("GET", "/merge_requests?", 200, [])
    )
    real_api = gitlab.api
    monkeypatch.setattr(
        gitlab,
        "api",
        lambda profile, base="", **kw: real_api(profile, base, transport=transport, **kw),
    )

    planned = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "mr_create",
                {
                    "project": "acme/web-portal",
                    "source": "feat/remote",
                    "target": "main",
                    "title": "Remote MR",
                    "step": "mr",
                    "full": True,
                },
            )
        )
    )
    assert planned["ok"] is True, planned
    mr_step = next(s for s in planned["steps"] if s["step"] == "mr")
    assert mr_step["status"] == "planned"
    assert mr_step["branch"]["cloneless"] is True
    assert "acme/other" in mr_step["branch"]["cloneless-reason"]
    assert any("режим без локального клона" in line for line in planned.get("log", []))

    blocked = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "mr_create",
                {
                    "repo": ".",
                    "project": "acme/web-portal",
                    "source": "feat/remote",
                    "target": "main",
                    "title": "Remote MR",
                    "step": "mr",
                    "full": True,
                },
            )
        )
    )
    assert blocked["ok"] is False
    mr_blocked = next(s for s in blocked["steps"] if s["step"] == "mr")
    assert mr_blocked["status"] == "blocked"
    assert "acme/other" in mr_blocked["message"]
    assert "acme/web-portal" in mr_blocked["message"]


def test_mcp_exposes_new_aliases_and_rejects_conflicts_before_network(tmp_path):
    """MCP schemas expose issue_comments, issue_get.comments, repo_file/repo_tree branch+grep,
    mr_create.branch and confluence_get.save, returning structured errors on conflict before I/O.
    """
    prof = _write_profile(tmp_path)
    server = mcp_server.create_server(default_profile=str(prof))
    tools = {tool.name: tool for tool in _run(server.list_tools())}

    assert "issue_comments" in tools
    assert "comments" in mcp_server.tool_input_schema(tools["issue_get"])["properties"]
    assert "branch" in mcp_server.tool_input_schema(tools["repo_file"])["properties"]
    assert {"branch", "grep", "match"} <= set(mcp_server.tool_input_schema(tools["repo_tree"])["properties"])
    assert "branch" in mcp_server.tool_input_schema(tools["mr_create"])["properties"]
    assert "save" in mcp_server.tool_input_schema(tools["confluence_get"])["properties"]

    err_tree = mcp_server.call_result_dict(
        _run(server.call_tool("repo_tree", {"ref": "main", "branch": "dev"}))
    )
    assert err_tree["ok"] is False and "ref=main" in err_tree["error"]

    err_file = mcp_server.call_result_dict(
        _run(server.call_tool("repo_file", {"path": "a.py", "ref": "main", "branch": "dev"}))
    )
    assert err_file["ok"] is False and "branch=dev" in err_file["error"]

    err_mr = mcp_server.call_result_dict(
        _run(server.call_tool("mr_create", {"source": "feat/a", "branch": "feat/b"}))
    )
    assert err_mr["ok"] is False and "branch=feat/b" in err_mr["error"]

    err_conf = mcp_server.call_result_dict(
        _run(server.call_tool("confluence_get", {"page": "200156", "out": "a.html", "save": "b.html"}))
    )
    assert err_conf["ok"] is False and "save=b.html" in err_conf["error"]


def test_mcp_confluence_publish_budget_exceeded_returns_hint_in_ru_and_en(tmp_path):
    """MCP confluence_publish preserves the word-budget hint in both compact and full responses
    and respects RU/EN locale settings.
    """
    from devflowctl import i18n

    prof = tmp_path / "devflowctl.toml"
    prof.write_text(
        '[jira]\nbase = "https://issues.example.com"\n'
        '[gitlab]\nbase = "https://git.example.com"\n'
        '[confluence]\nbase = "https://wiki.example.com"\nspace = "DOCS"\n'
        '[docs.budgets]\n"Тема" = 10\n',
        encoding="utf-8",
        newline="\n",
    )
    over_md = tmp_path / "over.md"
    over_md.write_text("## Тема\n\n" + ("слово " * 25) + "\n", encoding="utf-8", newline="\n")

    try:
        for lang, expected_phrase in (("ru", "не снимает проверку бюджета"), ("en", "does not bypass")):
            i18n.set_lang(lang)
            server = mcp_server.create_server(default_profile=str(prof))
            for full_flag in (False, True):
                res = mcp_server.call_result_dict(
                    _run(
                        server.call_tool(
                            "confluence_publish",
                            {
                                "from_md": str(over_md),
                                "page": "200300",
                                "apply": True,
                                "force": True,
                                "full": full_flag,
                            },
                        )
                    )
                )
                assert res["ok"] is False
                assert "превышен бюджет слов" in res["error"]
                hint = res.get("hint", "")
                assert expected_phrase in hint
                assert "--force" in hint and "expand" in hint and "--budget" in hint and "budget" in hint
    finally:
        i18n.set_lang(None)


def test_mcp_ux25_aliases_and_semantic_parameter_suggestions(tmp_path, monkeypatch):
    """MCP schemas expose confluence_get.output, repo_file.file/output, and ci_pipelines.per_page,
    reject alias conflicts (including limit=20 vs per_page=5) before network calls, and prefer
    semantic parameter suggestions over misleading difflib guesses.
    """
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    prof = _write_profile(tmp_path)
    server = mcp_server.create_server(default_profile=str(prof))
    tools = {tool.name: tool for tool in _run(server.list_tools())}

    assert "output" in mcp_server.tool_input_schema(tools["confluence_get"])["properties"]
    rf_schema = mcp_server.tool_input_schema(tools["repo_file"])
    assert {"path", "file", "out", "output"} <= set(rf_schema["properties"])
    assert "path" not in (rf_schema.get("required") or ())
    assert {"limit", "per_page"} <= set(mcp_server.tool_input_schema(tools["ci_pipelines"])["properties"])

    # Pre-network conflict & missing-path checks.
    for tool_name, args, expected_fragment in (
        ("confluence_get", {"page": "200156", "out": "a.html", "output": "b.html"}, "output=b.html"),
        ("confluence_get", {"page": "200156", "save": "a.html", "output": "b.html"}, "output=b.html"),
        ("repo_file", {"path": "a.py", "file": "b.py"}, "file=b.py"),
        ("repo_file", {"path": "a.py", "out": "a.txt", "output": "b.txt"}, "output=b.txt"),
        ("repo_file", {"project": "acme/demo"}, "--path"),
        ("ci_pipelines", {"limit": 20, "per_page": 5}, "per_page=5"),
        ("ci_pipelines", {"limit": 5, "per_page": 10}, "per_page=10"),
    ):
        res = mcp_server.call_result_dict(_run(server.call_tool(tool_name, args)))
        assert res["ok"] is False, (tool_name, args, res)
        assert expected_fragment in res["error"], (tool_name, args, res)

    # Semantic parameter suggestions override misleading difflib matches.
    for tool_name, bad_arg, expected_suggestion in (
        ("ci_artifact", "artifact_path", '"path"'),
        ("ci_artifact", "file", '"path"'),
        ("ci_artifact", "file_path", '"path"'),
        ("ci_artifact", "output_path", '"out"'),
        ("confluence_get", "output_path", '"out"'),
        ("mr_list", "per_page", '"limit"'),
        ("mr_list", "page_size", '"limit"'),
        ("mr_list", "max_results", '"limit"'),
        ("issue_search", "count", '"limit"'),
        ("mr_get", "mr_id", '"mr"'),
        ("ci_trace", "job_name", '"name"'),
        ("issue_comment", "text", '"body"'),
        ("mr_create", "text", '"description"'),
        ("issue_create", "text", '"description_file"'),
        ("issue_create", "parent_key", '"parent"'),
        ("issue_create", "parent_issue", '"parent"'),
        ("wait", "interval", '"poll"'),
        ("wait", "poll_interval", '"poll"'),
        ("doc_pull", "id", '"page_id"'),
        ("confluence_get", "content_id", '"page_id"'),
        ("confluence_publish", "version_comment", '"version_message"'),
    ):
        err = mcp_server.call_result_dict(_run(server.call_tool(tool_name, {bad_arg: "x"})))
        assert err["ok"] is False, (tool_name, bad_arg, err)
        assert expected_suggestion in err["error"], (tool_name, bad_arg, err)
        if bad_arg == "artifact_path":
            assert '"list_paths"' not in err["error"]
        if bad_arg in ("file", "file_path"):
            assert '"profile"' not in err["error"]
        if bad_arg in ("interval", "poll_interval"):
            assert '"insecure"' not in err["error"]

    # On tools without `poll`, `interval` must not suggest `insecure`.
    no_bogus = mcp_server.call_result_dict(
        _run(server.call_tool("confluence_get", {"page": "200156", "interval": 15}))
    )
    assert no_bogus["ok"] is False
    assert '"insecure"' not in no_bogus["error"]


def test_mcp_issue_create_subtask_parent_schema_and_dry_run(tmp_path, monkeypatch):
    """MCP issue_create exposes optional `parent`, returns structured error on malformed parent
    key, and returns `parent` in compact dry-run output for subtasks.
    """
    from devflowctl import jira
    from fixtures import RouteTransport

    prof = _write_profile(tmp_path)
    monkeypatch.setenv("JIRA_USER", "tester")
    monkeypatch.setenv("JIRA_PWD", "secret")
    server = mcp_server.create_server(default_profile=str(prof))
    tools = {tool.name: tool for tool in _run(server.list_tools())}
    schema = mcp_server.tool_input_schema(tools["issue_create"])
    assert "parent" in schema["properties"]
    assert "parent" not in (schema.get("required") or ())

    bad = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "issue_create",
                {"project": "APP", "summary": "Подзадача", "type": "Дефект", "parent": "bad"},
            )
        )
    )
    assert bad["ok"] is False and bad.get("hint")

    meta_reply = {
        "projects": [
            {
                "id": "100",
                "key": "APP",
                "name": "Demo App",
                "issuetypes": [
                    {
                        "id": "10100",
                        "name": "Дефект",
                        "subtask": True,
                        "fields": {
                            "summary": {"name": "Тема", "required": True, "schema": {"type": "string"}},
                            "parent": {
                                "name": "Родительский",
                                "required": True,
                                "schema": {"type": "issuelink", "system": "parent"},
                            },
                        },
                    }
                ],
            }
        ]
    }
    transport = RouteTransport().add("GET", "/issue/createmeta", 200, meta_reply)
    orig_api = jira.api
    monkeypatch.setattr(jira, "api", lambda *a, **kw: orig_api(*a, transport=transport, **kw))

    planned = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "issue_create",
                {"project": "APP", "summary": "Дефект", "type": "Дефект", "parent": "app-42"},
            )
        )
    )
    assert planned["ok"] is True and planned["status"] == "planned", planned
    assert planned["parent"] == "APP-42"
    assert "под APP-42" in planned["message"]


def test_mcp_task_close_reuses_compound_current_branch(tmp_path, monkeypatch):
    """MCP task_close without branch reuses the repo HEAD branch when it contains the issue key."""
    import subprocess

    from devflowctl import jira
    from fixtures import RouteTransport

    prof = tmp_path / "devflowctl.toml"
    prof.write_text(
        '[jira]\nbase = "https://issues.example.com"\ndone-status = ["Done"]\n'
        '[gitlab]\nbase = "https://git.example.com"\n'
        '[confluence]\nbase = "https://wiki.example.com"\nspace = "DOCS"\n',
        encoding="utf-8",
        newline="\n",
    )
    repo = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "-q", "-b", "bugfix/APP-519-APP-520-APP-521", str(repo)],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    monkeypatch.setenv("JIRA_USER", "tester")
    monkeypatch.setenv("JIRA_PWD", "secret")
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    issue_payload = {
        "key": "APP-519",
        "fields": {
            "summary": "Compound branch fix",
            "status": {"name": "Done"},
            "issuetype": {"id": "1", "name": "Bug"},
        },
    }
    transport = RouteTransport().add("GET", "/issue/APP-519", 200, issue_payload)
    orig_api = jira.api
    monkeypatch.setattr(jira, "api", lambda *a, **kw: orig_api(*a, transport=transport, **kw))

    server = mcp_server.create_server(default_profile=str(prof))
    res = mcp_server.call_result_dict(
        _run(
            server.call_tool(
                "task_close",
                {"issue": "APP-519", "repo": str(repo), "step": "jira", "full": True},
            )
        )
    )
    assert res["ok"] is True, res
    assert res["branch"] == "bugfix/APP-519-APP-520-APP-521", res
    assert res["branch-source"] == "текущая ветка репозитория", res


def test_mcp_ux34_aliases_schemas_pre_network_conflicts_and_dispatch(tmp_path, monkeypatch):
    """MCP exposes file_path on repo_file, id on confluence-* page tools, max_results on
    issue_search, and source_branch/target_branch on mr_create, rejecting conflicts before
    network calls and dispatching aliased calls cleanly.
    """
    from devflowctl import gitlabread, searchops, taskclose

    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.delenv("CONFLUENCE_PWD", raising=False)
    monkeypatch.delenv("JIRA_PWD", raising=False)
    prof = _write_profile(tmp_path)
    server = mcp_server.create_server(default_profile=str(prof))
    tools = {tool.name: tool for tool in _run(server.list_tools())}

    # Schema checks.
    assert "file_path" in mcp_server.tool_input_schema(tools["repo_file"])["properties"]
    assert "max_results" in mcp_server.tool_input_schema(tools["issue_search"])["properties"]
    mr_props = mcp_server.tool_input_schema(tools["mr_create"])["properties"]
    assert {"source", "branch", "source_branch", "target", "target_branch"} <= set(mr_props)
    for conf_tool in (
        "confluence_get",
        "confluence_versions",
        "confluence_children",
        "confluence_publish",
        "confluence_attach",
        "confluence_tasks",
        "confluence_comments",
    ):
        schema = mcp_server.tool_input_schema(tools[conf_tool])
        assert {"page", "page_id", "id"} <= set(schema["properties"]), conf_tool
        assert "page" not in (schema.get("required") or ()), conf_tool

    # Pre-network conflict checks (no tokens set; errors must come from alias validation, not auth).
    for tool_name, args, expected_fragment in (
        ("repo_file", {"path": "a.py", "file_path": "b.py"}, "file_path=b.py"),
        ("repo_file", {"file": "a.py", "file_path": "b.py"}, "file_path=b.py"),
        ("confluence_children", {"page": "111", "id": "222"}, "id=222"),
        ("confluence_children", {"page_id": "111", "id": "222"}, "id=222"),
        ("confluence_get", {"page": "111", "id": "222"}, "id=222"),
        ("confluence_comments", {"page_id": "111", "id": "222"}, "id=222"),
        ("confluence_versions", {"page": "111", "id": "222"}, "id=222"),
        ("confluence_tasks", {"page_id": "111", "id": "222"}, "id=222"),
        ("confluence_attach", {"page": "111", "id": "222"}, "id=222"),
        ("confluence_publish", {"page_id": "111", "id": "222"}, "id=222"),
        ("issue_search", {"jql": "project = WEB", "limit": 20, "max_results": 5}, "max_results=5"),
        ("issue_search", {"jql": "project = WEB", "limit": 5, "max_results": 10}, "max_results=10"),
        ("mr_create", {"source": "feat/a", "source_branch": "feat/b"}, "source_branch=feat/b"),
        ("mr_create", {"branch": "feat/a", "source_branch": "feat/b"}, "source_branch=feat/b"),
        ("mr_create", {"source": "feat/a", "target": "main", "target_branch": "dev"}, "target_branch=dev"),
    ):
        res = mcp_server.call_result_dict(_run(server.call_tool(tool_name, args)))
        assert res["ok"] is False, (tool_name, args, res)
        assert expected_fragment in res["error"], (tool_name, args, res)

    # Dispatch checks via aliased parameter names.
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        gitlabread,
        "repo_file",
        lambda **kw: (seen.__setitem__("repo_file", kw["path"]) or {"ok": True, "path": kw["path"]}),
    )
    monkeypatch.setattr(
        taskclose,
        "page_children",
        lambda page_id, **kw: (seen.__setitem__("children", page_id) or {"ok": True, "page": page_id, "children": []}),
    )
    monkeypatch.setattr(
        taskclose,
        "page_comments",
        lambda page_id, **kw: (seen.__setitem__("comments", page_id) or {"ok": True, "page": page_id, "comments": []}),
    )
    monkeypatch.setattr(
        searchops,
        "issue_search",
        lambda jql, **kw: (seen.__setitem__("issue_search", kw["limit"]) or {"ok": True, "jql": jql, "total": 0, "shown": 0, "issues": []}),
    )
    monkeypatch.setattr(
        taskclose,
        "mr_create",
        lambda source="", **kw: (
            seen.__setitem__("mr_create", (kw.get("source_branch") or source, kw.get("target")))
            or {"ok": True, "steps": []}
        ),
    )

    assert mcp_server.call_result_dict(
        _run(server.call_tool("repo_file", {"file_path": "src/main.py"}))
    )["ok"] is True
    assert seen["repo_file"] == "src/main.py"

    assert mcp_server.call_result_dict(
        _run(server.call_tool("confluence_children", {"id": "200537"}))
    )["ok"] is True
    assert seen["children"] == "200537"

    assert mcp_server.call_result_dict(
        _run(server.call_tool("confluence_comments", {"id": "200538"}))
    )["ok"] is True
    assert seen["comments"] == "200538"

    assert mcp_server.call_result_dict(
        _run(server.call_tool("issue_search", {"jql": "project = WEB", "max_results": 7}))
    )["ok"] is True
    assert seen["issue_search"] == 7

    assert mcp_server.call_result_dict(
        _run(server.call_tool("mr_create", {"source_branch": "feat/ux34", "target_branch": "release"}))
    )["ok"] is True
    assert seen["mr_create"] == ("feat/ux34", "release")


def test_mcp_mr_get_mr_iid_alias_and_wait_out_report(tmp_path, monkeypatch):
    """MCP exposes `mr_iid` on `mr_get` (pre-network conflict checks + clean dispatch) and `out`
    on `wait` to write the full UTF-8 JSON report while keeping `out`/`report-file` in compact
    output.
    """
    from devflowctl import gitlab, mrget
    from fixtures import RouteTransport
    import json

    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    prof = _write_profile(tmp_path)
    server = mcp_server.create_server(default_profile=str(prof))
    tools = {tool.name: tool for tool in _run(server.list_tools())}

    mr_get_props = mcp_server.tool_input_schema(tools["mr_get"])["properties"]
    assert {"mr", "iid", "mr_iid"} <= set(mr_get_props)
    wait_props = mcp_server.tool_input_schema(tools["wait"])["properties"]
    assert "out" in wait_props

    # Pre-network conflicts on mr_get (no GITLAB_TOKEN set).
    for args, fragment in (
        ({"mr": "62", "mr_iid": "63"}, "mr_iid=63"),
        ({"iid": "62", "mr_iid": "63"}, "mr_iid=63"),
        ({"mr": "62", "iid": "62", "mr_iid": "63"}, "mr_iid=63"),
    ):
        res = mcp_server.call_result_dict(_run(server.call_tool("mr_get", args)))
        assert res["ok"] is False, (args, res)
        assert fragment in res["error"], (args, res)

    # Dispatch via mr_iid (both int and str).
    seen_mr: list[str] = []
    monkeypatch.setattr(
        mrget,
        "mr_get",
        lambda **kw: (
            seen_mr.append(kw["mr"])
            or {"ok": True, "merge-request": {"iid": int(str(kw["mr"]).lstrip("!"))}}
        ),
    )
    assert mcp_server.call_result_dict(
        _run(server.call_tool("mr_get", {"mr_iid": 581}))
    )["ok"] is True
    assert mcp_server.call_result_dict(
        _run(server.call_tool("mr_get", {"mr_iid": "!582"}))
    )["ok"] is True
    assert seen_mr == ["581", "!582"]

    # MCP wait writes the full UTF-8 JSON report to `out` and preserves the path in compact output.
    monkeypatch.setenv("GITLAB_TOKEN", "secret")
    pipeline_ok = {
        "id": 777,
        "status": "success",
        "sha": "b" * 40,
        "ref": "main",
        "web_url": "https://git.example.com/acme/demo/-/pipelines/777",
    }
    transport = RouteTransport().add("GET", "/pipelines/777", 200, pipeline_ok)
    orig_api = gitlab.api
    monkeypatch.setattr(gitlab, "api", lambda *a, **kw: orig_api(*a, transport=transport, **kw))

    out_file = tmp_path / "mcp-wait.json"
    wait_res = mcp_server.call_result_dict(
        _run(server.call_tool("wait", {"pipeline": 777, "project": "acme/demo", "out": str(out_file)}))
    )
    assert wait_res["ok"] is True, wait_res
    assert wait_res["out"] == str(out_file.resolve())
    assert wait_res["report-file"] == str(out_file.resolve())
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["ok"] is True and saved["pipeline-id"] == 777

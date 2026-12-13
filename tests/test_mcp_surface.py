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

    with pytest.raises(Exception) as exc:
        _run(server.call_tool("doctor", {"reop": str(tmp_path)}))
    assert "repo" in str(exc.value)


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

    with pytest.raises(Exception):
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

    with pytest.raises(Exception):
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

    conflicts = (
        ("ci_packages", {"package_name": "a", "name": "b"}),
        ("ci_jobs", {"pipeline": 1, "pipeline_id": 2}),
        ("ci_trace", {"job": 1, "job_id": 2}),
        ("ci_trace", {"job": 1, "grep": ["a"], "match": ["b"]}),
        ("ci_artifact", {"job": 1, "path": "f", "out": "a", "output": "b"}),
        ("confluence_search", {"text": "a", "query": "b"}),
        ("confluence_publish", {"file": "a.xml", "body_file": "b.xml"}),
        ("confluence_publish", {"file": "a.xml", "message": "m1", "version_message": "m2"}),
        ("confluence_template", {"template": "10020", "id": "10021"}),
        ("issue_comment", {"issue": "WEB-1", "body_file": "a.txt", "file": "b.txt"}),
    )
    for tool_name, args in conflicts:
        with pytest.raises(Exception):
            _run(server.call_tool(tool_name, args))

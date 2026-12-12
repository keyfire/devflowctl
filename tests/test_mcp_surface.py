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

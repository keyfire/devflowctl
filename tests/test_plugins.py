"""Tests for devflowctl plugin discovery (devflowctl.profiles and devflowctl.commands)."""

from __future__ import annotations

from importlib.metadata import EntryPoint
import json

import pytest

from devflowctl import cli, commands, plugins, profile


class _FakeEntryPoint:
    def __init__(self, name: str, loader, dist_name: str = "team-plugin"):
        self.name = name
        self.value = f"{dist_name}:{name}"
        self._loader = loader
        self.dist = type("_Dist", (), {"name": dist_name})()

    def load(self):
        return self._loader


def test_plugin_profile_becomes_default_and_available(tmp_path, monkeypatch):
    monkeypatch.setenv(plugins.ENV_DISABLE, "0")
    prof_file = tmp_path / "corp.toml"
    prof_file.write_text(
        'name = "corp"\ntitle = "Corporate Contour"\n'
        '[jira]\nbase = "https://issues.example.com"\ndone-status = "Done"\n'
        '[gitlab]\nbase = "https://git.example.com"\n'
        '[confluence]\nbase = "https://wiki.example.com"\nspace = "DOCS"\n',
        encoding="utf-8",
        newline="\n",
    )

    def _fake_points(group: str, environ=None):
        if plugins.disabled(environ):
            return []
        if group == plugins.PROFILES_GROUP:
            return [
                _FakeEntryPoint(
                    "corp",
                    lambda: plugins.ProfileEntry(name="corp", path=prof_file, default=True),
                )
            ]
        return []

    monkeypatch.setattr(plugins, "_points", _fake_points)

    assert "corp" in profile.available()
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    loaded = profile.load(start=empty_dir, environ={plugins.ENV_DISABLE: "0"})
    assert loaded.name == "corp"
    assert "плагин" in loaded.source


def test_plugin_command_registers_on_cli_and_plugins_report(monkeypatch, capsys):
    monkeypatch.setenv(plugins.ENV_DISABLE, "0")

    custom_spec = commands.Spec(
        name="custom-ping",
        help="проверить плагин команды",
        handler=lambda runtime, *, target="box": {"ok": True, "target": target},
        cli_only=True,
        arguments=[commands.Option("--target", default="box", help="имя цели")],
    )

    def _fake_points(group: str, environ=None):
        if plugins.disabled(environ):
            return []
        if group == plugins.COMMANDS_GROUP:
            return [_FakeEntryPoint("ping", lambda: [custom_spec])]
        return []

    monkeypatch.setattr(plugins, "_points", _fake_points)

    assert cli.main(["custom-ping", "--target", "vm-01", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"ok": True, "target": "vm-01"}

    assert cli.main(["plugins", "--json"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["ok"] is True
    assert listing["commands"] == [{"name": "custom-ping", "mcp": False, "source": "team-plugin:ping"}]


def test_broken_plugin_is_isolated_and_reported(monkeypatch, capsys):
    monkeypatch.setenv(plugins.ENV_DISABLE, "0")

    def _boom():
        raise RuntimeError("broken entry point")

    def _fake_points(group: str, environ=None):
        if plugins.disabled(environ):
            return []
        if group == plugins.COMMANDS_GROUP:
            return [_FakeEntryPoint("bad", _boom)]
        return []

    monkeypatch.setattr(plugins, "_points", _fake_points)

    assert cli.main(["plugins", "--json"]) == 1
    listing = json.loads(capsys.readouterr().out)
    assert listing["ok"] is False
    assert len(listing["failures"]) == 1
    assert "broken entry point" in listing["failures"][0]["error"]


def test_disable_env_hides_plugins(monkeypatch):
    monkeypatch.setenv(plugins.ENV_DISABLE, "1")
    assert plugins.disabled() is True
    assert plugins.discover_profiles() == ([], [])
    assert plugins.discover_commands() == ([], [])

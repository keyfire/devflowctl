"""Diagnostics of real config sources without network requests or printing credential values."""

import json
import sys

import pytest

from devflowctl import cli, commands
from devflowctl.httpjson import JsonApi


@pytest.fixture()
def local_profile(tmp_path, monkeypatch):
    monkeypatch.delenv("DEVFLOW_PROFILE", raising=False)
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "devflowctl.toml"
    target.write_text('''
[jira]
base = "https://profile-issues.invalid"
base-env = ["DIAG_JIRA_BASE"]
user-env = ["DIAG_USER_FIRST", "DIAG_USER_SECOND"]
password-env = ["DIAG_PWD_FIRST", "DIAG_PWD_SECOND"]
[gitlab]
base = "https://profile-git.invalid"
base-env = ["DIAG_GITLAB_BASE"]
token-env = ["DIAG_TOKEN_FIRST", "DIAG_TOKEN_SECOND"]
[confluence]
base = "https://profile-wiki.invalid"
base-env = ["DIAG_CONFLUENCE_BASE"]
user-env = ["DIAG_USER_FIRST", "DIAG_USER_SECOND"]
password-env = ["DIAG_PWD_FIRST", "DIAG_PWD_SECOND"]
''', encoding="utf-8")
    for name in ("DIAG_JIRA_BASE", "DIAG_GITLAB_BASE", "DIAG_CONFLUENCE_BASE",
                 "DIAG_USER_FIRST", "DIAG_USER_SECOND", "DIAG_PWD_FIRST",
                 "DIAG_PWD_SECOND", "DIAG_TOKEN_FIRST", "DIAG_TOKEN_SECOND"):
        monkeypatch.delenv(name, raising=False)
    def no_client(*args, **kwargs):
        pytest.fail("doctor must not create HTTP clients")
    monkeypatch.setattr(JsonApi, "__init__", no_client)
    return target


def diagnose(**values):
    spec = next((s for s in commands.specs() if s.name == "doctor"), None)
    assert spec is not None, "safe diagnostics must be a shared command"
    return commands.invoke(spec, commands.Runtime(), values)


def test_doctor_reports_ordered_environment_selection_without_values(local_profile, monkeypatch):
    monkeypatch.setenv("DIAG_TOKEN_FIRST", "")
    monkeypatch.setenv("DIAG_TOKEN_SECOND", "secret-token-sentinel")
    monkeypatch.setenv("DIAG_PWD_FIRST", "secret-password-sentinel")
    monkeypatch.setenv("DIAG_PWD_SECOND", "unused-secret-sentinel")
    monkeypatch.setenv("DIAG_USER_SECOND", "private-login-sentinel")
    monkeypatch.setenv("DIAG_JIRA_BASE", "https://private:secret@host.invalid")
    monkeypatch.setenv("UNRELATED_SECRET", "irrelevant-secret-sentinel")
    report = diagnose()
    assert report["ok"] is True
    token = report["services"]["gitlab"]["token"]
    assert token["variables"] == [
        {"name": "DIAG_TOKEN_FIRST", "present": True, "nonempty": False},
        {"name": "DIAG_TOKEN_SECOND", "present": True, "nonempty": True},
    ]
    assert token["selected"] == "DIAG_TOKEN_SECOND"
    assert token["source"] == "environment" and token["available"] is True
    assert report["services"]["jira"]["password"]["selected"] == "DIAG_PWD_FIRST"
    assert report["services"]["jira"]["user"]["selected"] == "DIAG_USER_SECOND"
    assert report["services"]["jira"]["base"]["source"] == "environment"
    assert report["services"]["gitlab"]["base"]["source"] == "profile"
    assert report["profile"]["path"] == str(local_profile.resolve())
    assert report["process"]["python"] == sys.executable
    assert report["process"]["cwd"] == str(local_profile.parent)
    serialized = json.dumps(report)
    for value in ("secret-token-sentinel", "secret-password-sentinel", "unused-secret-sentinel",
                  "private-login-sentinel", "irrelevant-secret-sentinel", "UNRELATED_SECRET",
                  "https://private:secret@host.invalid", "https://profile-issues.invalid"):
        assert value not in serialized


def test_missing_environment_is_a_diagnostic_success(local_profile):
    report = diagnose()
    assert report["ok"] is True
    assert report["services"]["gitlab"]["token"]["selected"] is None
    assert report["services"]["gitlab"]["token"]["available"] is False
    assert report["services"]["jira"]["password"]["source"] == "missing"
    assert report["environment"]["env-file-loaded"] is False
    assert report["next"]


def test_explicit_credentials_select_only_requested_variables(local_profile, monkeypatch):
    monkeypatch.setenv("DIAG_TOKEN_FIRST", "default-token-sentinel")
    monkeypatch.setenv("DIAG_PWD_FIRST", "default-password-sentinel")
    monkeypatch.setenv("DIAG_OVERRIDE_PWD", "explicit-password-sentinel")
    report = diagnose(token_env="DIAG_MISSING_TOKEN", password_env="DIAG_OVERRIDE_PWD",
                      user="private-explicit-login")
    assert report["services"]["gitlab"]["token"]["variables"] == [
        {"name": "DIAG_MISSING_TOKEN", "present": False, "nonempty": False}
    ]
    assert report["services"]["gitlab"]["token"]["available"] is False
    for service in ("jira", "confluence"):
        assert report["services"][service]["password"]["selected"] == "DIAG_OVERRIDE_PWD"
        assert report["services"][service]["user"]["source"] == "argument --user"
        assert report["services"][service]["user"]["selected"] is None
    assert "private-explicit-login" not in json.dumps(report)


@pytest.mark.parametrize("source", ["argument", "environment", "local", "packaged"])
def test_doctor_identifies_the_effective_profile(local_profile, monkeypatch, source):
    selected = local_profile.parent / "other.toml"
    selected.write_text(local_profile.read_text(encoding="utf-8"), encoding="utf-8")
    values = {}
    if source == "argument":
        monkeypatch.setenv("DEVFLOW_PROFILE", "example")
        values["profile"] = str(selected)
    elif source == "environment":
        monkeypatch.setenv("DEVFLOW_PROFILE", str(selected))
    elif source == "packaged":
        local_profile.unlink()
    report = diagnose(**values)
    if source in ("argument", "environment"):
        assert report["profile"]["path"] == str(selected.resolve())
    elif source == "local":
        assert report["profile"]["path"] == str(local_profile.resolve())
    else:
        assert report["profile"]["path"].endswith("example.toml")
    assert {"argument": "аргумент --profile", "environment": "переменная DEVFLOW_PROFILE",
            "local": "файл ", "packaged": "встроенный профиль"}[source] in report["profile"]["source"]


def test_invalid_profile_does_not_echo_its_contents(local_profile):
    local_profile.write_text('secret-token-sentinel = ["broken"', encoding="utf-8")
    report = diagnose()
    assert report["ok"] is False
    assert "secret-token-sentinel" not in json.dumps(report)


def test_real_cli_reports_process_environment(local_profile, monkeypatch, capsys):
    monkeypatch.setenv("DIAG_TOKEN_SECOND", "cli-token-sentinel")
    assert cli.main(["doctor", "--profile", str(local_profile), "--json"]) == 0
    streams = capsys.readouterr()
    report = json.loads(streams.out)
    assert report["process"]["surface"] == "cli"
    assert report["services"]["gitlab"]["token"]["selected"] == "DIAG_TOKEN_SECOND"
    assert "cli-token-sentinel" not in streams.out + streams.err


def test_doctor_accepts_common_keys_and_reports_overrides_without_values(local_profile, capsys):
    assert cli.main(["doctor", "--profile", str(local_profile),
                     "--gitlab-base", "https://token-secret@override.invalid",
                     "--jira-base", "https://password-secret@override.invalid",
                     "--base", "https://private-user@override.invalid",
                     "--fallback-host", "private-fallback.invalid", "--verify-tls"]) == 0
    streams = capsys.readouterr()
    report = json.loads(streams.out)
    assert report["services"]["gitlab"]["base"]["source"] == "argument --gitlab-base"
    assert report["services"]["jira"]["base"]["source"] == "argument --jira-base"
    assert report["services"]["confluence"]["base"]["source"] == "argument --base"
    assert report["services"]["confluence"]["fallback-host"]["source"] == "argument --fallback-host"
    assert report["net"]["verify-tls"] is True
    assert report["net"]["source"] == "argument"
    assert "ignored-keys" not in report
    for value in ("token-secret", "password-secret", "private-user", "private-fallback.invalid"):
        assert value not in streams.out + streams.err


@pytest.mark.parametrize("section,key", [
    ("jira", "user-env"), ("jira", "password-env"), ("jira", "base-env"),
    ("gitlab", "token-env"), ("gitlab", "base-env"),
    ("confluence", "user-env"), ("confluence", "password-env"),
    ("confluence", "base-env"), ("confluence", "fallback-env"),
])
@pytest.mark.parametrize("entry", ['{password = "secret-token-sentinel"}',
                                   '["secret-token-sentinel"]'])
def test_malformed_profile_env_names_never_expose_nested_values(local_profile, section, key, entry):
    local_profile.write_text(f"[{section}]\n{key} = [{entry}]\n", encoding="utf-8")
    report = diagnose()
    assert report["ok"] is False
    assert "secret-token-sentinel" not in json.dumps(report)


@pytest.mark.parametrize("argument", ["token_env", "password_env"])
@pytest.mark.parametrize("value", ['{"password": "secret-token-sentinel"}',
                                  '["secret-token-sentinel"]',
                                  {"password": "secret-token-sentinel"},
                                  ["secret-token-sentinel"]])
def test_explicit_invalid_env_names_fail_without_echoing_values(local_profile, argument, value):
    report = diagnose(**{argument: value})
    assert report["ok"] is False
    assert "secret-token-sentinel" not in json.dumps(report)


def test_non_utf8_profile_is_a_safe_cli_failure(local_profile, capsys):
    local_profile.write_bytes(b"# secret-token-sentinel\n\xff")
    assert cli.main(["doctor", "--profile", str(local_profile)]) == 1
    streams = capsys.readouterr()
    assert "secret-token-sentinel" not in streams.out + streams.err
    assert "Traceback" not in streams.err
    assert json.loads(streams.out or streams.err)["ok"] is False


@pytest.mark.parametrize("source", ["argument", "environment", "profile"])
@pytest.mark.parametrize("value", ["-", "off", "нет"])
def test_disabled_fallback_is_unavailable_from_each_source(local_profile, monkeypatch, source, value):
    monkeypatch.delenv("DIAG_FALLBACK_HOST", raising=False)
    local_profile.write_text(local_profile.read_text(encoding="utf-8")
                             + 'fallback-env = ["DIAG_FALLBACK_HOST"]\n'
                             + f'fallback-host = "{value if source == "profile" else "profile.invalid"}"\n',
                             encoding="utf-8")
    arguments = {}
    if source == "argument":
        arguments["fallback_host"] = value
    elif source == "environment":
        monkeypatch.setenv("DIAG_FALLBACK_HOST", value)
    report = diagnose(**arguments)
    field = report["services"]["confluence"]["fallback-host"]
    assert field["available"] is False
    assert field["disabled"] is True
    assert field["source"] == {"argument": "argument --fallback-host", "environment": "environment",
                                "profile": "profile"}[source]

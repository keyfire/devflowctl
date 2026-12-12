"""Repeatable flags: a second occurrence appends values instead of overwriting the first.

`--allow-keys` (`task-close`, `mr-create`, `mr-update`, `target-push`), `--fields`
(`issue-create`, `issue-update`, `task-close`), `--grep` in `ci-trace`, and `--mr` in `mr-ready`
used to keep only the last value. Now every repeated occurrence reaches the handler and is
joined in the existing format (comma-separated keys/MRs, "&"-separated fields), combining with
inline lists; `--grep` patterns are passed as a list so a log line matches any of them.

No network needed: procedure modules are monkeypatched to record received arguments.
"""

from __future__ import annotations

import argparse
import json

import pytest

from devflowctl import cli, commands, gitlabread

#: Command -> procedure module and function receiving the flag values.
PROCEDURES = {
    "task-close": (commands.taskclose, "close"),
    "mr-create": (commands.taskclose, "mr_create"),
    "target-push": (commands.taskclose, "target_push"),
    "mr-update": (commands.mrupdate, "mr_update"),
    "issue-create": (commands.taskstart, "issue_create"),
    "issue-update": (commands.taskstart, "issue_update"),
    "ci-trace": (commands.gitlabread, "ci_trace"),
    "mr-ready": (commands.mrready, "mr_ready"),
}

#: Required command arguments without which parsing legitimately fails.
NEEDED = {
    "task-close": ["--issue", "WEB-33"],
    "mr-create": ["--source", "chore/заметки"],
    "target-push": [],
    "mr-update": ["502", "--description-file", "описание.md"],
    "issue-create": ["--project", "WEB", "--summary", "Тема"],
    "issue-update": ["--issue", "WEB-33", "--status", "Закрыт"],
    "ci-trace": ["--job", "1559521"],
    "mr-ready": [],
}


@pytest.fixture()
def seen(monkeypatch, tmp_path):
    """Arguments received by each command's procedure; empty directory and built-in profile."""
    monkeypatch.chdir(tmp_path)
    got = {}
    for name, (module, function) in PROCEDURES.items():

        def catch(*args, _name=name, **values):
            got[_name] = {"args": args, **values}
            return {"ok": True}

        monkeypatch.setattr(module, function, catch)
    return got


def _run(name, *keys):
    return cli.main(["--json", "--quiet", name, *NEEDED[name], *keys])


@pytest.mark.parametrize("name", ["task-close", "mr-create", "mr-update", "target-push"])
def test_a_repeated_allow_keys_adds_to_the_comma_list(seen, capsys, name):
    code = _run(name, "--allow-keys", "WEB-292,APP-17995", "--allow-keys", "web-325")
    capsys.readouterr()
    assert code == 0
    assert seen[name]["allow_keys"] == "WEB-292,APP-17995,web-325"


@pytest.mark.parametrize("name", ["task-close", "mr-create", "mr-update", "target-push"])
def test_a_single_allow_keys_and_none_at_all_answer_as_before(seen, capsys, name):
    assert _run(name, "--allow-keys", "WEB-292,APP-17995") == 0
    assert seen[name]["allow_keys"] == "WEB-292,APP-17995"
    assert _run(name) == 0
    assert seen[name]["allow_keys"] == ""
    capsys.readouterr()


@pytest.mark.parametrize("name, key", [
    ("task-close", "fields"), ("issue-update", "fields"), ("issue-create", "field_pairs"),
])
def test_a_repeated_fields_key_adds_its_fields_to_the_string(seen, capsys, name, key):
    code = _run(
        name, "--fields", "Порядок выкладки=Не требуется&Компоненты=Абоненты",
        "--fields", "Компоненты=Центр идей",
    )
    capsys.readouterr()
    assert code == 0
    assert seen[name][key] == (
        "Порядок выкладки=Не требуется&Компоненты=Абоненты&Компоненты=Центр идей"
    )


def test_the_grep_key_repeats_and_every_expression_goes_on(seen, capsys):
    assert _run("ci-trace", "--grep", "Traceback", "--grep", " FAILED ") == 0
    capsys.readouterr()
    # Pattern is passed verbatim: leading/trailing spaces are part of the match.
    assert seen["ci-trace"]["grep"] == ["Traceback", " FAILED "]


def test_the_mr_numbers_come_by_repeated_key_or_by_commas_alike(seen, capsys):
    assert _run("mr-ready", "--mr", "485", "--mr", "!486") == 0
    assert seen["mr-ready"]["mr"] == "485,!486"
    assert _run("mr-ready", "485,486") == 0
    assert seen["mr-ready"]["mr"] == "485,486"
    capsys.readouterr()


@pytest.mark.parametrize("name, key", [
    ("task-close", "--allow-keys"), ("mr-create", "--allow-keys"), ("mr-update", "--allow-keys"),
    ("target-push", "--allow-keys"), ("task-close", "--fields"), ("issue-create", "--fields"),
    ("issue-update", "--fields"), ("ci-trace", "--grep"), ("mr-ready", "--mr"),
])
def test_the_key_is_built_to_repeat_and_its_help_says_so(capsys, name, key):
    parser = cli.build_parser()
    commands_action = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    action = commands_action.choices[name]._option_string_actions[key]
    assert isinstance(action, argparse._AppendAction), key
    assert action.help.endswith(cli.MULTIPLE_HELP), action.help
    with pytest.raises(SystemExit):
        cli.main([name, "--help"])
    assert cli.MULTIPLE_HELP in " ".join(capsys.readouterr().out.split())


# -- ci-trace: multiple patterns in a single extract -----------------------------


def test_several_expressions_make_one_excerpt_and_the_report_names_them_all(monkeypatch):
    lines = ["начало", "Traceback (most recent call last)", "шаг", "шаг", "FAILED test_x", "конец"]

    class Reader:
        client = project = None

        def say(self, text):
            pass

        def report(self, **fields):
            return {"ok": True, **fields}

    monkeypatch.setattr(gitlabread, "_reader", lambda *args, **kwargs: Reader())
    monkeypatch.setattr(
        gitlabread.gitlab, "job",
        lambda client, project, job: ({"id": job, "name": "tests", "status": "failed"}, None),
    )
    monkeypatch.setattr(
        gitlabread.gitlab, "job_trace",
        lambda client, project, job: ("\n".join(lines), type("Reply", (), {"ok": True})()),
    )

    both = gitlabread.ci_trace(job=7, grep=["Traceback", "FAILED"], context=0)
    assert both["mode"] == "grep" and both["matches"] == 2
    assert both["pattern"] == ["Traceback", "FAILED"]
    assert [block["line"] for block in both["blocks"]] == [2, 5]

    one = gitlabread.ci_trace(job=7, grep=["FAILED"], context=0)
    assert one["pattern"] == "FAILED" and one["matches"] == 1

    as_str = gitlabread.ci_trace(job=7, grep="FAILED", context=0)
    assert as_str == one


def test_a_repeated_grep_with_sections_is_refused_the_same_way():
    with pytest.raises(gitlabread.ConfigError, match="--grep"):
        gitlabread.ci_trace(name="tests", sections=True, grep=["a", "b"])


def test_the_report_answer_stays_json(seen, capsys):
    """`--json` prints the procedure response verbatim: repeating the flag does not alter the
    response format.
    """
    assert _run("task-close", "--allow-keys", "WEB-1", "--allow-keys", "WEB-2") == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

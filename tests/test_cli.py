"""Custom CLI: declarations map to subcommands, and failures surface via exit code.

No network needed: tests verify CLI parsing, defaults (dry-run enabled, destructive actions
disabled), and that errors print to stderr instead of raising a traceback.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib
import inspect
import io
import json
import os
import sys
import types
from dataclasses import dataclass

import pytest

from devflowctl import cli, commands
from devflowctl.errors import DevflowError


def test_every_declared_command_becomes_a_subcommand():
    parser = cli.build_parser()
    names = {spec.name for spec in commands.SPECS}
    # Negative control for parsing: an unknown subcommand is rejected.
    for name in names:
        assert parser.parse_args([name] + _needed(name)).spec.name == name
    with pytest.raises(SystemExit):
        parser.parse_args(["выдуманная-команда"])


def test_every_declared_argument_reaches_its_handler():
    """A declared flag not accepted by the handler crashes the entire command.

    Parsing succeeds and help shows the flag, but invocation fails with `TypeError: got an
    unexpected keyword argument` when the dispatcher passes all declared values to a handler
    missing those parameters. This check is cheap and covers the entire command set at once.
    """
    for spec in commands.SPECS:
        accepted = set(inspect.signature(spec.handler).parameters)
        declared = {a.name.lstrip("-").replace("-", "_") for a in spec.arguments}
        missing = sorted(declared - accepted)
        assert not missing, f"{spec.name}: обработчик не принимает {missing}"


def _needed(name: str) -> list:
    """Required subcommand arguments: parsing must fail when they are omitted."""
    if name in ("task-close", "doc-new", "issue-update"):
        return ["--issue", "WEB-33"]
    if name == "issue-create":
        return ["--project", "WEB", "--summary", "Тема"]
    if name == "issue-comment":
        return ["--issue", "WEB-33", "--body-file", "комментарий.txt"]
    if name == "issue-comment-edit":
        return ["--issue", "WEB-33", "--comment-id", "42"]
    if name in (
        "confluence-get", "confluence-versions", "confluence-children", "confluence-attach",
        "confluence-tasks", "confluence-comments",
    ):
        return ["200156"]
    if name == "doc-pull":
        return ["200156", "--dir", "разделы"]
    if name == "doc-journal":
        return ["200156", "--text", "Запись"]
    if name == "doc-cp":
        return ["200156", "--cp", "1"]
    if name == "doc-check":
        return ["проект.md"]
    if name in ("issue-get", "issue-comments"):
        return ["WEB-33"]
    if name == "issue-search":
        return ["--jql", "project = WEB"]
    if name == "issue-attach":
        return ["--issue", "WEB-33", "--file", "вложение.txt"]
    if name == "issue-link":
        return ["--from", "WEB-33", "--to", "WEB-34", "--type", "Отношение"]
    if name == "issue-unlink":
        return ["--from", "WEB-33", "--to", "WEB-34"]
    if name == "issue-transitions":
        return ["--issue", "WEB-33"]
    if name == "mr-ready":
        return ["485"]
    if name == "mr-update":
        return ["--description-file", "описание.md"]
    if name == "confluence-publish":
        return ["page.xml", "--title", "Заголовок"]
    if name == "mr-create":
        return ["--source", "chore/заметки"]
    if name == "wait":
        return ["--until", "merged"]
    if name == "ci-artifact":
        return ["--job", "900910"]
    if name == "ci-run":
        return ["--ref", "main"]
    if name == "ci-play":
        return ["--job", "900910"]
    if name == "repo-file":
        return ["--path", "README.md"]
    return []


def test_dry_run_is_the_default_and_irreversible_is_off():
    args = cli.build_parser().parse_args(
        ["task-close", "--issue", "WEB-33", "--branch", "feature/WEB-33", "--step", "merge"]
    )
    assert args.issue == "WEB-33"
    assert args.step == "merge"
    assert args.apply is False and args.force is False
    # Environment defaults are omitted from arguments; they come from the profile.
    assert args.project is None and args.target is None


def test_unknown_step_is_refused_by_the_parser():
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["task-close", "--issue", "WEB-33", "--step", "документы"])
    assert isinstance(parser, argparse.ArgumentParser)


def test_positional_arguments_reach_their_names():
    parser = cli.build_parser()
    args = parser.parse_args(["confluence-get", "200156", "--out", "etalon.xml"])
    assert args.page == "200156" and args.out == "etalon.xml"
    args = parser.parse_args(
        ["confluence-publish", "page.xml", "--title", "Описание задачи", "--parent", "200053"]
    )
    assert args.file == "page.xml" and args.apply is False


def test_confluence_get_takes_the_page_as_a_key_too():
    """confluence-publish takes the page via --page, whereas confluence-get only accepted it
    positionally, so confluence-get --page 200073 failed with unrecognized arguments.
    """
    parser = cli.build_parser()
    assert parser.parse_args(["confluence-get", "--page", "200073"]).page == "200073"
    assert parser.parse_args(["confluence-get", "200073"]).page == "200073"
    by_key = parser.parse_args(["confluence-get", "--page", "200073", "--out", "page.xml"])
    assert by_key.page == "200073" and by_key.out == "page.xml"
    assert parser.parse_args(["confluence-children", "--page", "200537"]).page == "200537"


def test_confluence_versions_accepts_the_page_positionally_or_by_key():
    parser = cli.build_parser()
    assert parser.parse_args(["confluence-versions", "200156"]).page == "200156"
    parsed = parser.parse_args(
        ["confluence-versions", "--page", "200156", "--version", "3", "--out", "version.xml"]
    )
    assert (parsed.page, parsed.version, parsed.out) == ("200156", 3, "version.xml")


def test_the_page_given_twice_or_not_at_all_is_refused():
    """Positional and flag forms are mutually exclusive; omitting the page entirely also fails
    parsing.
    """
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["confluence-get", "1", "--page", "2"])
    with pytest.raises(SystemExit):
        parser.parse_args(["confluence-get"])


def test_the_alias_is_a_cli_convenience_and_keeps_one_value_per_name():
    """In MCP parameters are already named, so an alias does not create a duplicate argument."""
    for name in (
        "confluence-get", "confluence-versions", "confluence-children", "confluence-attach",
        "confluence-tasks",
    ):
        spec = next(item for item in commands.specs() if item.name == name)
        assert [option.name for option in spec.arguments if option.cli_alias] == ["page"]
        assert len({option.dest for option in spec.arguments}) == len(spec.arguments)


def test_confluence_attach_takes_the_page_as_a_key_too():
    """Same positional/flag trap as confluence-get: the attachments page is accepted both
    positionally and via --page (cli_alias was already declared, but lacked a test for both
    forms).
    """
    parser = cli.build_parser()
    assert parser.parse_args(["confluence-attach", "200537"]).page == "200537"
    by_key = parser.parse_args(["confluence-attach", "--page", "200537", "--pattern", "*.png"])
    assert by_key.page == "200537" and by_key.pattern == ["*.png"]


def test_a_repeated_file_key_keeps_every_file(monkeypatch, capsys):
    """Repeating --file previously overwrote earlier values silently, leaving only the last file in
    the report. The handler now receives all files and masks in order, or empty lists when
    omitted.
    """
    seen = {}

    def attach(page, **values):
        seen.update(values, page=page)
        return {"ok": True, "page": page}

    monkeypatch.setattr(commands.taskclose, "page_attach", attach)
    argv = [
        "confluence-attach", "200537", "--file", "a.png", "--file", "b.png",
        "--pattern", "кадры/*.png", "--pattern", "схемы/*.svg",
    ]
    assert cli.main(argv) == 0
    assert seen["files"] == ["a.png", "b.png"]
    assert seen["pattern"] == ["кадры/*.png", "схемы/*.svg"]

    seen.clear()
    assert cli.main(["confluence-attach", "200537"]) == 0
    assert (seen["files"], seen["pattern"]) == ([], [])
    capsys.readouterr()


def test_the_help_of_a_repeatable_key_says_so(capsys):
    with pytest.raises(SystemExit):
        cli.main(["confluence-attach", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "--file FILE файл к загрузке" in text
    assert "(ключ можно повторить)" in text


def test_the_checkbox_keys_repeat_and_the_page_is_taken_by_key_too():
    parser = cli.build_parser()
    args = parser.parse_args([
        "confluence-tasks", "--page", "200470", "--tick", "8", "--tick", "10",
        "--untick-text", "Карта сайта", "--column", "Stage",
    ])
    assert args.page == "200470" and args.tick == ["8", "10"]
    assert args.untick_text == ["Карта сайта"] and args.untick is None
    assert args.apply is False and args.column == "Stage"
    assert parser.parse_args(["confluence-tasks", "200470"]).page == "200470"


def test_an_identifier_given_twice_is_refused_on_every_command_that_accepts_it_two_ways():
    """Mutual exclusion was tested for confluence-get separately; here it covers remaining commands
    with the same positional/flag pair so the fix stays general.
    """
    parser = cli.build_parser()
    cases = [
        ["issue-get", "WEB-1", "--issue", "WEB-2"],
        ["confluence-template", "1", "--template", "2"],
        ["confluence-children", "1", "--page", "2"],
        ["confluence-attach", "1", "--page", "2"],
    ]
    for argv in cases:
        with pytest.raises(SystemExit) as error:
            parser.parse_args(argv)
        assert error.value.code == 2, argv  # parse error (argparse.error), not --help


def test_an_identifier_missing_entirely_is_refused_where_it_is_required():
    """Already tested separately for confluence-get and issue-get; this covers sibling commands
    with the same required ID (confluence-template does not require one and lists space
    templates instead of failing).
    """
    parser = cli.build_parser()
    for argv in (["confluence-children"], ["confluence-attach"]):
        with pytest.raises(SystemExit) as error:
            parser.parse_args(argv)
        assert error.value.code == 2, argv
    # Negative control: confluence-template does NOT require an ID.
    assert parser.parse_args(["confluence-template"]).template is None


def test_issue_update_takes_an_out_file_like_issue_create():
    """--out on report commands aliases the global --report flag: both map to a single value."""
    parser = cli.build_parser()
    args = parser.parse_args(["issue-update", "--issue", "WEB-35", "--out", "report.json"])
    assert args.report == "report.json"
    # The alias value is not passed to the handler; the CLI writes the file using report-file.
    assert not hasattr(args, "out")


def test_task_close_takes_the_number_of_log_lines():
    parser = cli.build_parser()
    assert parser.parse_args(["task-close", "--issue", "WEB-33"]).log_lines == 30
    assert parser.parse_args(["task-close", "--issue", "WEB-33", "--log-lines", "50"]).log_lines == 50


def test_both_issue_commands_take_an_assignee():
    parser = cli.build_parser()
    update = parser.parse_args(["issue-update", "--issue", "WEB-35", "--assignee", "alice"])
    assert update.assignee == "alice"
    create = parser.parse_args(
        ["issue-create", "--project", "APP", "--summary", "Тема", "--assignee", "alice"]
    )
    assert create.assignee == "alice"
    subtask = parser.parse_args(
        [
            "issue-create",
            "--project",
            "APP",
            "--type",
            "Дефект",
            "--parent",
            "APP-100",
            "--summary",
            "Тема",
        ]
    )
    assert subtask.parent == "APP-100" and subtask.type == "Дефект"


def test_global_option_is_accepted_on_both_sides_of_the_subcommand():
    """Putting "--timeout before the subcommand" is not an intuitive rule."""
    parser = cli.build_parser()
    before = parser.parse_args(["--timeout", "5", "confluence-get", "1"])
    after = parser.parse_args(["confluence-get", "1", "--timeout", "5"])
    assert before.timeout == 5.0 and after.timeout == 5.0
    # When omitted, the profile supplies the value.
    assert parser.parse_args(["confluence-get", "1"]).timeout is None


def test_profile_command_reports_the_contour(capsys):
    assert cli.main(["profile"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["source"]
    assert report["jira"]["done-status"]
    assert report["projects"], "профиль по умолчанию не перечислил проекты"
    # No secrets in output - only environment variable names.
    assert all(name.isupper() for name in report["jira"]["password-env"])


def test_profile_command_shows_the_no_proxy_key(capsys, tmp_path):
    """devflowctl profile exposes [net] no-proxy."""
    assert cli.main(["profile"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["net"]["no-proxy"] is False
    custom = tmp_path / "custom.toml"
    custom.write_text("[net]\nno-proxy = true\n", encoding="utf-8", newline="\n")
    assert cli.main(["profile", "--profile", str(custom)]) == 0
    assert json.loads(capsys.readouterr().out)["net"]["no-proxy"] is True


def test_profile_command_answers_where_a_task_would_go(capsys):
    """Key question for a multi-project setup: where issue closing is routed."""
    assert cli.main(["profile", "--issue", "НЕТТАКОГО-1"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["settings"]["key"] == "НЕТТАКОГО"
    assert report["settings"]["described"] is False
    assert "умолчания контура" in report["settings"]["note"]
    # GitLab supplies the target for such a project, and the note states this rule.
    assert "default_branch" in report["settings"]["note"]


def test_profile_command_prints_the_example_as_text(capsys):
    assert cli.main(["profile", "--example"]) == 0
    out = capsys.readouterr().out
    assert "[gitlab]" in out and "\n" in out


def test_unknown_profile_fails_with_a_message_not_a_traceback(capsys):
    """Negative control: failure returns exit code 1 and writes JSON to stderr."""
    assert cli.main(["profile", "--profile", "несуществующий"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "несуществующий" in json.loads(captured.err)["error"]


def test_no_command_prints_help_and_fails(capsys):
    assert cli.main([]) == 1
    assert "devflow" in capsys.readouterr().err


def test_diagnostic_command_stays_out_of_mcp():
    """profile is a diagnostic for the custom CLI; elemctl has its own, so a second one would be
    redundant there.
    """
    assert "profile" in {spec.name for spec in commands.specs()}
    assert "profile" not in {spec.name for spec in commands.specs(mcp_only=True)}


def test_commands_of_both_ends_of_the_cycle_are_declared():
    """Both ends of the lifecycle are covered: creating an issue and its document are commands too.
    """
    names = [spec.name for spec in commands.specs()]
    assert names[:7] == [
        "issue-create", "issue-update", "issue-get", "issue-comment", "issue-comment-edit",
        "doc-new", "task-close",
    ], (
        "порядок команд – порядок цикла: постановку правят сразу после заведения, а "
        "читают и комментируют рядом с правкой"
    )
    assert set(names) >= {"issue-create", "issue-update", "issue-get", "issue-comment", "doc-new"}


def test_issue_comment_is_a_dry_run_by_default_and_accepts_body_or_file(capsys):
    """issue-comment accepts either --body or --body-file mutually exclusively; passing neither or
    both fails.
    """
    parser = cli.build_parser()
    args_file = parser.parse_args(["issue-comment", "--issue", "WEB-256", "--body-file", "итог.txt"])
    assert (args_file.issue, args_file.body, args_file.body_file, args_file.apply) == (
        "WEB-256", None, "итог.txt", False,
    )
    args_body = parser.parse_args(["issue-comment", "--issue", "WEB-256", "--body", "Короткий текст"])
    assert (args_body.issue, args_body.body, args_body.body_file, args_body.apply) == (
        "WEB-256", "Короткий текст", None, False,
    )
    assert cli.main(["issue-comment", "--issue", "WEB-256", "--quiet"]) == 1
    err_missing = json.loads(capsys.readouterr().err)
    assert err_missing["ok"] is False and "--body" in err_missing["error"]
    assert cli.main(
        ["issue-comment", "--issue", "WEB-256", "--body", "a", "--body-file", "b.txt", "--quiet"]
    ) == 1
    err_both = json.loads(capsys.readouterr().err)
    assert err_both["ok"] is False and "не оба сразу" in err_both["error"]
    assert "issue-comment" in {spec.name for spec in commands.specs(mcp_only=True)}


def test_issue_get_takes_the_issue_as_a_key_too():
    """issue-get accepts the issue key positionally or via --issue / --key."""
    parser = cli.build_parser()
    assert parser.parse_args(["issue-get", "WEB-236"]).issue == "WEB-236"
    assert parser.parse_args(["issue-get", "--key", "WEB-236"]).issue == "WEB-236"
    args = parser.parse_args(
        ["issue-get", "--issue", "WEB-236", "--out", "описание.txt", "--body"]
    )
    assert (args.issue, args.out, args.body) == ("WEB-236", "описание.txt", True)
    # --out writes the description, not the report; --report writes the report.
    assert args.report is None
    with pytest.raises(SystemExit):
        parser.parse_args(["issue-get"])
    for conflicting in (
        ["issue-get", "WEB-1", "--key", "WEB-2"],
        ["issue-get", "--issue", "WEB-1", "--key", "WEB-2"],
    ):
        with pytest.raises(SystemExit) as error:
            parser.parse_args(conflicting)
        assert error.value.code == 2, conflicting


def test_confluence_template_lists_the_space_without_an_id():
    parser = cli.build_parser()
    listing = parser.parse_args(["confluence-template", "--space", "DOCS"])
    assert listing.template is None and listing.space == "DOCS" and listing.limit == 100
    one = parser.parse_args(["confluence-template", "10020", "--out", "шаблон.xml"])
    assert (one.template, one.out, one.report) == ("10020", "шаблон.xml", None)
    by_key = parser.parse_args(["confluence-template", "--template", "10020"])
    assert by_key.template == "10020"
    for name in ("issue-get", "confluence-template"):
        spec = next(item for item in commands.specs() if item.name == name)
        out = next(option for option in spec.arguments if option.name == "--out")
        assert out.report_alias is False and "--report" in out.cli_help
        assert "Только чтение" in spec.help


def test_mr_create_parses_without_a_source():
    """The MR branch comes from --repo: argument parsing must not require --source."""
    args = cli.build_parser().parse_args(["mr-create", "--title", "Заметки", "--repo", "C:/Users/me/work/repo"])
    assert args.source is None and args.repo == "C:/Users/me/work/repo"


def test_new_commands_default_to_a_dry_run():
    parser = cli.build_parser()
    issue = parser.parse_args(["issue-create", "--project", "WEB", "--summary", "Тема"])
    assert issue.apply is False and issue.type is None and issue.estimate is None
    doc = parser.parse_args(["doc-new", "--issue", "WEB-35"])
    assert doc.apply is False and doc.force is False and doc.no_link is False


def test_profile_command_shows_role_fields_and_stages(capsys, tmp_path):
    """devflowctl profile reports role-mapped fields, stages and merged project stage."""
    custom = tmp_path / "roles.toml"
    custom.write_text(
        '[jira]\nbase = "https://issues.example.com"\nstage-field = "Stage"\n'
        '[projects.WEB]\nstage = "1.0"\n'
        '[stages]\n"1.0" = "100200"\n',
        encoding="utf-8",
        newline="\n",
    )
    assert cli.main(["profile", "--profile", str(custom), "--issue", "WEB-35"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["jira"]["stage-field"] == "Stage", "роль поля этапа не показана"
    assert report["stages"] == {"1.0": "100200"}, "таблица этапов не показана"
    assert report["settings"]["stage"] == "1.0", "этап проекта не показан"


# -- MR merge readiness ------------------------------------------------------------


def test_mr_ready_stands_right_after_mr_create_and_takes_numbers_both_ways():
    """Ordered by lifecycle: MR created, ready for merge, waiting in queue.

    Accepts MR numbers positionally or via --mr, matching confluence-get; MCP tools have no
    positional arguments, so the option form is required there.
    """
    names = [spec.name for spec in commands.specs()]
    assert names[names.index("mr-create") + 1] == "mr-ready"
    assert "mr-ready" in {spec.name for spec in commands.specs(mcp_only=True)}

    parser = cli.build_parser()
    assert parser.parse_args(["mr-ready", "485,486"]).mr == "485,486"
    by_key = parser.parse_args(["mr-ready", "--mr", "485", "--project", "acme/web"])
    assert by_key.mr == ["485"] and by_key.project == "acme/web" and by_key.repo == "."
    # Repeatable flag: a second MR number appends rather than overwriting the first.
    assert parser.parse_args(["mr-ready", "--mr", "485", "--mr", "!486"]).mr == ["485", "!486"]
    with pytest.raises(SystemExit):
        parser.parse_args(["mr-ready"])
    # Providing both positional and flag forms must fail parsing rather than silently picking
    # one.
    with pytest.raises(SystemExit):
        parser.parse_args(["mr-ready", "485", "--mr", "486"])


def test_mr_update_follows_mr_ready_and_takes_the_number_both_ways():
    """Description editing lives alongside MR commands; accepts the MR number positionally or via
    --mr like mr-ready, or resolves the branch MR when omitted.
    """
    names = [spec.name for spec in commands.specs()]
    assert names[names.index("mr-ready") + 1] == "mr-update"
    assert "mr-update" in {spec.name for spec in commands.specs(mcp_only=True)}

    parser = cli.build_parser()
    args = parser.parse_args(["mr-update", "502", "--description-file", "описание.md"])
    assert (args.mr, args.description_file, args.apply) == ("502", "описание.md", False)
    by_key = parser.parse_args(["mr-update", "--mr", "!502", "--description-file", "d.md"])
    assert by_key.mr == "!502"
    by_branch = parser.parse_args(["mr-update", "--source", "feature/x", "--description-file", "d.md"])
    assert by_branch.source == "feature/x" and getattr(by_branch, "mr", None) is None
    # Unmarking a draft does not require a description file: --ready is a standalone edit.
    undraft = parser.parse_args(["mr-update", "538", "--ready", "--apply"])
    assert (undraft.mr, undraft.ready, undraft.apply, undraft.description_file, undraft.title) == (
        "538", True, True, None, None
    )
    renamed = parser.parse_args(["mr-update", "538", "--title", "WEB-33 Новый заголовок"])
    assert (renamed.mr, renamed.title, renamed.ready, renamed.apply) == (
        "538", "WEB-33 Новый заголовок", False, False
    )
    with pytest.raises(SystemExit):
        parser.parse_args(["mr-update", "502", "--mr", "503", "--description-file", "d.md"])


def test_mr_update_without_a_file_and_without_ready_is_refused_before_any_request(capsys):
    """Description file is no longer required by argument parsing, yet an empty call still fails
    before network I/O and lists all edit flags.
    """
    assert cli.main(["mr-update", "502", "--quiet"]) == 1
    error = capsys.readouterr().err
    assert "--description-file" in error and "--ready" in error and "--title" in error

    assert cli.main(["mr-update", "502", "--title", "   ", "--quiet"]) == 1
    assert "--title" in capsys.readouterr().err

    assert cli.main(["mr-update", "502", "--title", "Draft: Тема", "--ready", "--quiet"]) == 1
    assert "конфликт параметров" in capsys.readouterr().err


def test_mr_ready_promises_only_reading():
    spec = next(item for item in commands.specs() if item.name == "mr-ready")
    assert "Только чтение" in spec.help


# -- Read-only GitLab access without cloning ---------------------------------------

READING = ("ci-jobs", "ci-trace", "ci-artifact", "repo-file", "repo-tree")


def test_reading_commands_are_declared_and_visible_to_mcp():
    """Triaging failed regressions uses the same commands in both CLI and MCP tools."""
    names = [spec.name for spec in commands.specs()]
    assert all(name in names for name in READING)
    # Right after workflow procedures: pipeline triage starts with task-close, and the last
    # procedure is waiting on external work.
    assert names[names.index("wait") + 1:names.index("wait") + 6] == list(READING)
    assert set(READING) <= {spec.name for spec in commands.specs(mcp_only=True)}


def test_reading_commands_parse_their_keys():
    parser = cli.build_parser()
    jobs = parser.parse_args(["ci-jobs", "--pipeline", "165901", "--failed"])
    assert jobs.pipeline == 165901 and jobs.failed is True and jobs.mr is None
    assert jobs.branch is None and jobs.repo == "." and jobs.project is None
    by_branch = parser.parse_args(["ci-jobs", "--branch", "feature/WEB-33", "--project", "acme/web"])
    assert by_branch.branch == "feature/WEB-33" and by_branch.project == "acme/web"
    trace = parser.parse_args(["ci-trace", "--job", "900910", "--tail", "0", "--raw", "--out", "job.log"])
    assert trace.job == 900910 and trace.tail == 0 and trace.head == 0 and trace.raw is True and trace.out == "job.log"
    assert parser.parse_args(["ci-trace", "--job", "1"]).tail == 30, "хвост по умолчанию – как у task-close"
    headed = parser.parse_args(["ci-trace", "--job", "1", "--head", "60"])
    assert headed.head == 60 and headed.tail == 30
    named = parser.parse_args(["ci-trace", "--name", "code-lint", "--mr", "62"])
    assert named.name == "code-lint" and named.mr == 62 and named.job is None
    artifact = parser.parse_args(["ci-artifact", "--job", "900910", "--archive", "--out", "a.zip"])
    assert artifact.archive is True and artifact.out == "a.zip" and artifact.path is None
    by_path = parser.parse_args(["ci-artifact", "--job", "1", "--path", "reports/junit.xml", "--out", "j.xml"])
    assert by_path.path == "reports/junit.xml"
    file = parser.parse_args(["repo-file", "--ref", "master", "--path", "README.md", "--max-chars", "500"])
    assert file.ref == "master" and file.path == "README.md" and file.max_chars == 500
    assert parser.parse_args(["repo-file", "--path", "README.md"]).max_chars == 20000
    tree = parser.parse_args(["repo-tree", "--ref", "master", "--path", "acme/tasks", "--recursive"])
    assert tree.recursive is True and tree.path == "acme/tasks"
    assert parser.parse_args(["repo-tree"]).recursive is False


def test_ci_trace_takes_the_keys_of_the_time_of_a_job():
    """Where job time went: a single job, the last N runs by name, or a time range."""
    parser = cli.build_parser()
    one = parser.parse_args(["ci-trace", "--job", "903785", "--sections"])
    assert one.sections is True and one.last is None and one.since is None
    many = parser.parse_args(
        ["ci-trace", "--name", "build-app", "--last", "6", "--sections"]
    )
    assert (many.name, many.last, many.sections) == ("build-app", 6, True)
    period = parser.parse_args(
        ["ci-trace", "--name", "build-app", "--sections", "--since", "2026-09-24",
         "--until", "2026-09-25"]
    )
    assert (period.since, period.until) == ("2026-09-24", "2026-09-25")
    spec = next(item for item in commands.specs(mcp_only=True) if item.name == "ci-trace")
    assert {"--sections", "--last", "--since", "--until"} <= {option.name for option in spec.arguments}


def test_reading_commands_out_means_content_not_the_report():
    """For ci-trace, ci-artifact, and repo-file, --out writes the content (log, artifact, or file)
    like confluence-get; --report writes the report, as documented in CLI help.
    """
    parser = cli.build_parser()
    args = parser.parse_args(["ci-trace", "--job", "1", "--out", "job.log", "--report", "r.json"])
    assert args.out == "job.log" and args.report == "r.json"
    for name in ("ci-trace", "ci-artifact", "repo-file"):
        spec = next(item for item in commands.specs() if item.name == name)
        out = next(option for option in spec.arguments if option.name == "--out")
        assert out.report_alias is False
        assert "--report" in out.cli_help and "--report" not in out.help


def test_reading_commands_share_the_gitlab_keys_of_mr_create():
    """Credentials and profile use the same flags as mr-create to avoid confusing inconsistencies.
    """
    mr_create = next(item for item in commands.specs() if item.name == "mr-create")
    shared = {"--profile", "--repo", "--project", "--gitlab-base", "--token-env", "--verify-tls", "--insecure"}
    assert shared <= {option.name for option in mr_create.arguments}
    for name in READING:
        spec = next(item for item in commands.specs() if item.name == name)
        assert shared <= {option.name for option in spec.arguments}, name
        assert "чтение" in spec.help.casefold(), f"{name}: справка не говорит, что команда только читает"


# -- Common credential options -----------------------------------------------------

# Trailing options shared by all commands: working directory and credentials for all three
# systems.
COMMON_TAIL = [
    "--repo", "C:/Users/me/work/acme-web",
    "--gitlab-base", "https://git.example.com",
    "--token-env", "GITLAB_TOKEN",
    "--jira-base", "https://issues.example.com",
    "--base", "https://wiki.example.com",
    "--fallback-host", "10.0.0.1",
    "--user", "alice",
    "--password-env", "JIRA_PWD",
    "--verify-tls",
    "--insecure",
]


def test_mr_create_takes_the_user_it_needs_for_the_issue(monkeypatch, capsys):
    """mr-create with --issue reads Jira, so --user must be accepted by the parser instead of
    failing with "unrecognized arguments: --user alice" (which background "| tail" masked
    with exit code 0). The flag reaches the procedure, and dry-run remains the default.
    """
    seen = {}

    def spy(source, **values):
        seen.update(values, source=source)
        return {"ok": True, "mode": "dry-run", "steps": []}

    monkeypatch.setattr(commands.taskclose, "mr_create", spy)
    assert cli.main(["mr-create", "--source", "x", "--user", "alice", "--quiet"]) == 0
    assert seen["source"] == "x" and seen["user"] == "alice"
    assert seen["apply"] is False
    # The flag is declared by the command, so it must not appear in ignored options.
    assert "ignored-keys" not in capsys.readouterr().out


def test_commands_of_jira_and_confluence_still_take_the_user():
    parser = cli.build_parser()
    for name in ("task-close", "mr-create", "issue-create", "issue-update", "issue-get",
                 "doc-new", "confluence-get", "confluence-versions", "confluence-template", "confluence-children",
                 "confluence-publish", "confluence-attach"):
        args = parser.parse_args([name, *_needed(name), "--user", "alice"])
        assert args.user == "alice", name
        assert cli.ignored_keys(args, args.spec) == [], name


def test_every_command_takes_the_whole_common_tail_of_keys():
    """Commands that do not need a credential option accept and ignore it instead of failing
    parsing.
    """
    parser = cli.build_parser()
    common = [option.name for option in commands.COMMON_KEYS]
    assert set(common) == {word for word in COMMON_TAIL if word.startswith("--")}
    for spec in commands.SPECS:
        args = parser.parse_args([spec.name, *_needed(spec.name), *COMMON_TAIL])
        declared = {option.name for option in spec.arguments}
        assert cli.ignored_keys(args, spec) == [
            name for name in common if name not in declared
        ], spec.name
    # Negative check: unknown flags are still rejected.
    with pytest.raises(SystemExit):
        parser.parse_args(["mr-create", "--source", "x", "--выдуманный", "1"])


def test_a_key_the_command_does_not_use_is_noted_in_progress_and_report(monkeypatch, capsys):
    seen = {}

    def export(page, **values):
        seen.update(values)
        return {"ok": True, "page": page}

    monkeypatch.setattr(commands.taskclose, "page_export", export)
    argv = ["confluence-get", "200156", "--token-env", "GITLAB_TOKEN", "--repo", "."]
    assert cli.main(argv) == 0
    captured = capsys.readouterr()
    assert "ключи --repo, --token-env команде confluence-get не нужны – приняты и пропущены" in (
        captured.err
    )
    assert json.loads(captured.out)["ignored-keys"] == ["--repo", "--token-env"]
    # The handler does not receive values of ignored options.
    assert "token_env" not in seen and "repo" not in seen
    # --quiet suppresses progress output while the report still records ignored options for background runs.
    assert cli.main(["confluence-get", "200156", "--user", "alice", "--gitlab-base", "g",
                     "--quiet"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out)["ignored-keys"] == ["--gitlab-base"]


def test_credential_keys_come_from_the_one_common_declaration():
    """Each command's trailing credential flags must match the shared declaration for the systems
    it accesses; per-command copies with drifted help text or missing flags (like --user on
    mr-create) are disallowed.
    """
    credential = {option.name for option in commands.COMMON_KEYS} - {"--repo"}
    tails = [
        commands.credentials(gitlab=gitlab, jira=jira, confluence=confluence)
        for gitlab in (False, True)
        for jira in (False, True)
        for confluence in (False, True)
    ]
    for spec in commands.SPECS:
        tail = [option for option in spec.arguments if option.name in credential]
        assert not tail or tail in tails, f"{spec.name}: ключи реквизитов объявлены копией"
    mr_create = next(spec for spec in commands.SPECS if spec.name == "mr-create")
    assert {"--jira-base", "--user", "--password-env"} <= {o.name for o in mr_create.arguments}
    assert all(
        "--profile" in {option.name for option in spec.arguments}
        for spec in commands.SPECS
        if spec.name not in ("plugins", "self-update")
    ), "--profile нужен каждой команде контура и в общий хвост пропускаемых не входит"


def test_tls_choice_needs_two_flags_to_be_reversible():
    assert commands.tls_choice(True, False) is True
    assert commands.tls_choice(False, True) is False
    # With no flags given, the environment profile decides.
    assert commands.tls_choice(False, False) is None


def test_quiet_leaves_only_the_json_in_the_output(capsys):
    """Progress goes to stderr, which callers often merge with stdout; --quiet silences it."""
    assert cli.main(["profile", "--quiet"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["ok"] is True
    assert captured.err == ""


def test_quiet_is_accepted_on_both_sides_of_the_subcommand():
    parser = cli.build_parser()
    assert parser.parse_args(["--quiet", "confluence-get", "1"]).quiet is True
    assert parser.parse_args(["confluence-get", "1", "--quiet"]).quiet is True
    assert parser.parse_args(["confluence-get", "1"]).quiet is False


# -- File report: one flag across all commands -------------------------------------


def test_report_is_accepted_on_both_sides_of_the_subcommand():
    parser = cli.build_parser()
    assert parser.parse_args(["--report", "r.json", "confluence-get", "1"]).report == "r.json"
    assert parser.parse_args(["confluence-get", "1", "--report", "r.json"]).report == "r.json"
    assert parser.parse_args(["confluence-get", "1"]).report is None


def test_report_writes_the_same_json_as_stdout(tmp_path, capsys):
    target = tmp_path / "report.json"
    assert cli.main(["profile", "--quiet", "--report", str(target)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is True
    # The output path appears identically in both the written report file and stdout.
    assert printed["report-file"] == str(target.resolve())
    assert json.loads(target.read_text(encoding="utf-8")) == printed


def test_report_is_written_when_the_command_answers_ok_false(tmp_path, capsys):
    """Command failure is still reported: the report file is written and exit code stays 1."""
    empty = tmp_path / "empty.xml"
    empty.write_text("", encoding="utf-8")
    # The report directory is created automatically, matching legacy --out behavior.
    target = tmp_path / "reports" / "publish.json"
    argv = [
        "confluence-publish", str(empty), "--title", "Тема", "--quiet", "--report", str(target)
    ]
    assert cli.main(argv) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is False and "пуст" in printed["error"]
    assert json.loads(target.read_text(encoding="utf-8")) == printed


def test_report_is_written_on_a_refusal_too(tmp_path, capsys):
    """DevflowError is printed to stderr and written with the same payload to the --report file.
    Unlike legacy per-command --out (handled too late inside the handler), failures in
    profile or credential resolution still produce a report.
    """
    target = tmp_path / "report.json"
    assert cli.main(["profile", "--profile", "несуществующий", "--report", str(target)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    failed = json.loads(captured.err)
    assert failed["ok"] is False and "несуществующий" in failed["error"]
    assert failed["report-file"] == str(target.resolve())
    assert json.loads(target.read_text(encoding="utf-8")) == failed


def test_out_of_report_commands_is_a_synonym_of_report(tmp_path, capsys):
    """Compatibility: skills use --out, and it behaves identically."""
    empty = tmp_path / "empty.xml"
    empty.write_text("", encoding="utf-8")
    target = tmp_path / "report.json"
    argv = ["confluence-publish", str(empty), "--title", "Тема", "--quiet", "--out", str(target)]
    assert cli.main(argv) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["report-file"] == str(target.resolve())
    assert json.loads(target.read_text(encoding="utf-8")) == printed
    parser = cli.build_parser()
    for argv in (
        ["issue-create", "--project", "WEB", "--summary", "Тема"],
        ["issue-update", "--issue", "WEB-35"],
        ["task-close", "--issue", "WEB-33"],
        ["mr-create", "--source", "chore/заметки"],
    ):
        assert parser.parse_args(argv + ["--out", "r.json"]).report == "r.json"
    # Last flag wins, matching standard argparse alias behavior.
    both = parser.parse_args(["issue-update", "--issue", "WEB-35", "--out", "a.json", "--report", "b.json"])
    assert both.report == "b.json"


def test_out_of_doc_new_and_confluence_get_still_means_content():
    """For doc-new --out is markup, and for confluence-get it is storage format; --report writes
    their report.
    """
    parser = cli.build_parser()
    args = parser.parse_args(
        ["doc-new", "--issue", "WEB-35", "--out", "draft.xml", "--report", "r.json"]
    )
    assert args.out == "draft.xml" and args.report == "r.json"
    args = parser.parse_args(["confluence-get", "200156", "--out", "page.xml"])
    assert args.out == "page.xml" and args.report is None
    for name in ("doc-new", "confluence-get"):
        spec = next(item for item in commands.specs() if item.name == name)
        out = next(option for option in spec.arguments if option.name == "--out")
        assert out.report_alias is False
        assert "--report" in out.cli_help and "--report" not in out.help


def test_content_out_reaches_the_handler_and_report_out_does_not(tmp_path, monkeypatch):
    """The doc-new handler needs the --out value (markup), while a report-only handler does not."""
    seen = {}

    def handler(runtime, **values):
        seen.update(values)
        return {"ok": True}

    fake = [
        commands.Spec(
            name="content", help="", handler=handler,
            arguments=[commands.Option("--out", help="разметка")],
        ),
        commands.Spec(
            name="reporting", help="", handler=handler,
            arguments=[commands.Option("--out", help="отчёт", report_alias=True)],
        ),
    ]
    monkeypatch.setattr(commands, "SPECS", fake)
    assert cli.main(["content", "--out", "draft.xml", "--quiet"]) == 0
    assert seen["out"] == "draft.xml"
    seen.clear()
    target = tmp_path / "report.json"
    assert cli.main(["reporting", "--out", str(target), "--quiet"]) == 0
    assert seen["out"] is None
    assert json.loads(target.read_text(encoding="utf-8"))["ok"] is True


def test_mcp_surface_is_built_from_the_same_declarations():
    """Global CLI flags (--report, --quiet, --timeout) never leak into MCP tool parameters."""
    from devflowctl import mcp_server

    for spec in commands.specs(mcp_only=True):
        fn = mcp_server._build_spec_tool(spec)
        param_names = set(fn.__annotations__)
        assert not param_names & {"report", "quiet", "timeout"}
    publish = next(spec for spec in commands.specs(mcp_only=True) if spec.name == "confluence-publish")
    out = next(opt for opt in publish.arguments if opt.name == "--out")
    assert "отчёт" in out.help and "--report" not in out.help


# -- Output format: summary for humans, JSON for machines ------------------------


def _fake_specs(monkeypatch, payload):
    """Two commands of the same shape: one prints a summary, the other prints the full report."""

    def handler(runtime, **values):
        return payload

    monkeypatch.setattr(
        commands,
        "SPECS",
        [
            commands.Spec(name="процедура", help="", handler=handler, arguments=[], brief=True),
            commands.Spec(name="одношаговая", help="", handler=handler, arguments=[]),
        ],
    )


PROCEDURE_REPORT = {
    "ok": True,
    "mode": "apply",
    "issue": "WEB-33",
    "branch": "feature/WEB-33",
    "target": "master",
    "steps": [
        {
            "step": "mr",
            "status": "ok",
            "merge-request": {"iid": 62, "state": "opened", "url": "https://gitlab/mr/62"},
            "message": "MR !62 открыт",
        }
    ],
    "next": "процедура выполнена",
}


def test_a_procedure_prints_a_summary_and_a_one_step_command_prints_json(monkeypatch, capsys):
    """The command owns its default output format: procedure reports are meant for human readers,
    not parsers.
    """
    _fake_specs(monkeypatch, PROCEDURE_REPORT)
    assert cli.main(["процедура", "--quiet"]) == 0
    printed = capsys.readouterr().out
    assert printed.splitlines()[0].startswith("процедура · WEB-33")
    assert "mr       ok       MR !62 opened https://gitlab/mr/62" in printed
    # A summary is not JSON and must not pretend to be.
    with pytest.raises(json.JSONDecodeError):
        json.loads(printed)
    assert cli.main(["одношаговая", "--quiet"]) == 0
    assert json.loads(capsys.readouterr().out)["steps"][0]["status"] == "ok"


def test_the_form_is_switched_by_a_key_at_either_end(monkeypatch, capsys):
    _fake_specs(monkeypatch, PROCEDURE_REPORT)
    assert cli.main(["процедура", "--quiet", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cli.main(["--json", "процедура", "--quiet"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cli.main(["одношаговая", "--quiet", "--brief"]) == 0
    assert capsys.readouterr().out.splitlines()[0].startswith("одношаговая · WEB-33")


def test_json_is_the_machine_output_of_every_declared_command(monkeypatch, capsys):
    """Machine-readable output follows one rule across all commands: --json. Every declared command
    passed --json (either before or after the subcommand) prints a single JSON document to
    stdout, while --quiet leaves the output format unchanged (summary for summary-default
    commands like target-push, JSON for the rest).
    """
    canned = {"ok": True, "mode": "dry-run", "steps": [{"step": "mr", "status": "done"}]}

    def handler(runtime, **values):
        return dict(canned)

    declared = list(commands.SPECS)
    monkeypatch.setattr(
        commands, "SPECS", [dataclasses.replace(spec, handler=handler) for spec in declared]
    )
    for spec in declared:
        needed = _needed(spec.name)
        for argv in (
            [spec.name, *needed, "--json", "--quiet"],
            ["--json", spec.name, *needed, "--quiet"],
        ):
            assert cli.main(argv) == 0, argv
            assert json.loads(capsys.readouterr().out) == canned, argv
        assert cli.main([spec.name, *needed, "--quiet"]) == 0
        printed = capsys.readouterr().out
        if spec.brief:
            with pytest.raises(json.JSONDecodeError):
                json.loads(printed)
        else:
            assert json.loads(printed) == canned, spec.name


def test_the_json_help_names_every_command_that_prints_a_summary():
    """Help text for --json must stay in sync with command declarations: the list of
    summary-default commands is derived from them rather than hardcoded.
    """
    for text in (cli._json_help(), cli._brief_help()):
        for name in ("task-close", "mr-create", "target-push", "wait"):
            assert name in text, (name, text)
        assert "{brief}" not in text
    assert "--quiet" in cli._json_help()
    assert "форм" in cli.QUIET_HELP and "--json" in cli.QUIET_HELP


def test_the_profile_example_rides_in_json_when_json_is_named(capsys):
    """The profile sample prints as plain text by default (ready to copy into a file), but explicit
    --json takes precedence so every command shares one machine output mode.
    """
    assert cli.main(["profile", "--example", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and "[gitlab]" in report["example"]
    assert cli.main(["profile", "--example"]) == 0
    assert not capsys.readouterr().out.lstrip().startswith("{")


# -- Progress output in interactive terminals and non-TTY streams ------------------


def _window(monkeypatch, columns: int, rows: int):
    """Terminal width for in-place status lines. Patchable with a fallback argument because
    argparse calls the same shared shutil.get_terminal_size without arguments.
    """
    size = os.terminal_size((columns, rows))
    monkeypatch.setattr(cli.shutil, "get_terminal_size", lambda fallback=(80, 24): size)


class FakeTerminal(io.StringIO):
    """Stream stub that reports itself as an interactive terminal (isatty)."""

    def isatty(self):
        return True


def test_in_a_terminal_the_wait_line_is_rewritten_in_place(monkeypatch):
    """In a TTY, the waiting line updates in place using "\\r" instead of looking hung during long
    waits; state transitions preserve the prior line in scrollback, and normal lines
    terminate any active in-place line with a newline first.
    """
    _window(monkeypatch, 200, 40)
    screen = FakeTerminal()
    prog = cli.Progress(screen)
    assert prog.interactive is True
    long_line, short_line = "конвейер 1: running, прошло 15 с из 45 мин", "конвейер 1: running, прошло 30 с"
    prog.line("шаг mr: ok")
    prog.live(long_line, False)
    prog.live(short_line, False)
    prog.live("конвейер 1: success, прошло 45 с", True)
    prog.line("шаг pipeline: ok")
    assert screen.getvalue() == (
        "шаг mr: ok\n"
        "\r" + long_line
        # When shorter than the previous line, the trailing tail is padded with spaces to avoid
        # leftover artifacts.
        + "\r" + short_line + " " * (len(long_line) - len(short_line))
        + "\n\rконвейер 1: success, прошло 45 с"
        "\nшаг pipeline: ok\n"
    )


def test_a_live_line_wider_than_the_window_is_cut(monkeypatch):
    """"\\r" only returns to the start of the last terminal row, so lines wider than the terminal
    are truncated to prevent wrapping artifacts.
    """
    _window(monkeypatch, 40, 20)
    screen = FakeTerminal()
    cli.Progress(screen).live("конвейер 175666 у головы 0a49e587: running (джоба test 2 мин)", False)
    shown = screen.getvalue().lstrip("\r")
    assert len(shown) < 40 and shown.endswith("...")


def test_outside_a_terminal_the_cli_gives_no_live_line(monkeypatch, capsys):
    """Files and pipes (such as background agent runs) receive plain lines as before, with no live
    in-place updates.
    """
    seen = {}

    def handler(runtime, **values):
        seen["live"] = runtime.live
        runtime.say("строка хода")
        return {"ok": True}

    monkeypatch.setattr(
        commands, "SPECS", [commands.Spec(name="процедура", help="", handler=handler, brief=True)]
    )
    assert cli.main(["процедура", "--json"]) == 0
    assert seen["live"] is None
    assert capsys.readouterr().err == "строка хода\n"


def test_in_a_terminal_the_live_line_ends_before_the_result(monkeypatch, capsys):
    """The in-place line never merges into the summary: the CLI finalizes it before printing the
    result. With --quiet, progress and in-place lines are suppressed completely.
    """
    screen = FakeTerminal()
    monkeypatch.setattr(sys, "stderr", screen)
    _window(monkeypatch, 200, 40)
    seen = {}

    def handler(runtime, **values):
        seen["live"] = runtime.live
        if runtime.live:
            runtime.live("конвейер 1: running, прошло 15 с", False)
        return {"ok": True, "steps": []}

    monkeypatch.setattr(
        commands, "SPECS", [commands.Spec(name="процедура", help="", handler=handler, brief=True)]
    )
    assert cli.main(["процедура"]) == 0
    assert seen["live"] is not None
    assert screen.getvalue() == "\rконвейер 1: running, прошло 15 с\n"
    assert cli.main(["процедура", "--quiet"]) == 0
    assert seen["live"] is None


def test_the_last_named_form_wins():
    """Both flags target the same destination, so "--brief --json" resolves cleanly without
    ambiguity.
    """
    parser = cli.build_parser()
    assert parser.parse_args(["task-close", "--issue", "WEB-33"]).output_format is None
    assert parser.parse_args(["task-close", "--issue", "WEB-33", "--brief"]).output_format == "brief"
    both = parser.parse_args(["task-close", "--issue", "WEB-33", "--brief", "--json"])
    assert both.output_format == "json"
    both = parser.parse_args(["--json", "task-close", "--issue", "WEB-33", "--brief"])
    assert both.output_format == "brief"


def test_the_report_file_keeps_the_whole_json_even_when_stdout_is_a_summary(
    tmp_path, monkeypatch, capsys
):
    """Summary output does not disable machine reports: --report still writes the same JSON."""
    _fake_specs(monkeypatch, PROCEDURE_REPORT)
    target = tmp_path / "report.json"
    assert cli.main(["процедура", "--quiet", "--report", str(target)]) == 0
    printed = capsys.readouterr().out
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["steps"][0]["merge-request"]["iid"] == 62
    assert saved["report-file"] == str(target.resolve())
    # The written report path is shown in the summary as well, so callers do not have to look it
    # up from arguments.
    assert printed.strip().endswith(str(target.resolve()))


def test_the_json_key_promises_the_same_contract_as_the_neighbouring_cli():
    """The same flag name must share one contract across surfaces: --json means "machine-readable
    JSON on stdout" everywhere, while help text documents that suppressing progress side
    effects requires --quiet.
    """
    assert "в stdout" in cli.JSON_HELP
    assert "--quiet" in cli.JSON_HELP
    # Negative check: format flags must NOT affect progress output, matching the documented
    # contract.
    parsed = cli.build_parser().parse_args(["--json", "task-close", "--issue", "WEB-33"])
    assert parsed.output_format == "json" and parsed.quiet is False


def test_the_report_path_reaches_the_handler_and_the_procedure(monkeypatch, tmp_path):
    """The report file is updated incrementally during execution, not only at CLI exit, so an
    interrupted run preserves partial state such as a created MR ID. The path flows through
    Runtime.report into report_path, which rewrites the file after each step.
    """
    seen = {}

    def handler(runtime, **values):
        seen["runtime"] = runtime.report
        return {"ok": True, "steps": []}

    monkeypatch.setattr(
        commands,
        "SPECS",
        [commands.Spec(name="процедура", help="", handler=handler, arguments=[], brief=True)],
    )
    target = tmp_path / "report.json"
    assert cli.main(["процедура", "--quiet", "--report", str(target)]) == 0
    assert seen["runtime"] == str(target)

    # The procedure handler forwards this path to the run rather than keeping it to itself.
    passed = {}
    monkeypatch.setattr(
        commands.taskclose, "close", lambda *args, **kwargs: passed.update(kwargs) or {"ok": True}
    )
    commands.task_close(
        commands.Runtime(report=str(target)), issue="WEB-33", profile="example"
    )
    assert passed["report_path"] == str(target)


def test_the_procedure_handlers_do_not_retell_the_summary_in_progress(monkeypatch):
    """Avoid duplicate narration where the handler emitted verbose summary lines to stderr while
    the CLI printed its compact summary to stdout. Runs now emit short step markers during
    execution and print the summary once; both handlers are verified for consistent surface
    behavior.
    """
    canned = {
        "ok": True,
        "steps": [{"step": "mr", "status": "ok", "message": "MR !62 открыт"}],
        "summary": ["mr: ok – MR !62 открыт"],
    }
    monkeypatch.setattr(commands.taskclose, "close", lambda *args, **kwargs: canned)
    monkeypatch.setattr(commands.taskclose, "mr_create", lambda *args, **kwargs: canned)

    for call in (
        lambda runtime: commands.task_close(runtime, issue="WEB-33", profile="example"),
        lambda runtime: commands.mr_create(runtime, source="chore/заметки", profile="example"),
    ):
        said = []
        assert call(commands.Runtime(log=said.append)) is canned
        assert not [line for line in said if line in canned["summary"]]
        # Verbose per-step messages are omitted from progress output too; they appear in the
        # final summary.
        assert not [line for line in said if "MR !62 открыт" in line]


def test_a_refusal_of_a_procedure_is_a_line_and_still_a_failure(monkeypatch, capsys):
    """Errors render in the same format to stderr and preserve exit code 1."""

    def refuse(runtime, **values):
        raise DevflowError("нет встроенного профиля \"нет-такого\"")

    monkeypatch.setattr(
        commands,
        "SPECS",
        [commands.Spec(name="процедура", help="", handler=refuse, arguments=[], brief=True)],
    )
    assert cli.main(["процедура", "--quiet"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines()[0] == "процедура · не ok"
    assert captured.err.splitlines()[1].startswith("ошибка: нет встроенного профиля")


def test_only_the_procedures_are_declared_brief():
    """Other commands are parsed by skills and must not change format silently. wait and
    target-push default to brief summaries like task-close because their reports carry
    human-readable steps, while --json and --report remain available for machines.
    """
    brief_named = {spec.name for spec in commands.SPECS if spec.brief}
    assert brief_named == {"task-close", "mr-create", "target-push", "wait"}


def test_every_command_takes_its_context_positionally():
    """The core invokes handlers as handler(context, **values), so a flag named --context collides
    with the first parameter and raises "got multiple values for argument" (as happened with
    ci-trace). Making the first parameter positional-only prevents any flag name from
    colliding.
    """
    for spec in commands.SPECS:
        params = list(inspect.signature(spec.handler).parameters.values())
        assert params, f"{spec.name}: обработчик без параметров"
        first = params[0]
        assert first.kind is inspect.Parameter.POSITIONAL_ONLY, (
            f"{spec.name}: первый параметр {first.name!r} должен быть positional-only, "
            "иначе одноимённый ключ команды сломает вызов из ядра"
        )


def test_the_context_key_no_longer_collides_with_the_context_itself():
    """Negative check on ci-trace itself, which defines a --context flag."""
    ci_trace = next(spec for spec in commands.SPECS if spec.name == "ci-trace")
    assert "context" in {argument.dest for argument in ci_trace.arguments}

    recorded = {}

    def intercept(**values):
        recorded.update(values)
        return {"ok": True}

    original = commands.gitlabread.ci_trace
    commands.gitlabread.ci_trace = intercept
    try:
        answer = ci_trace.handler(commands.Runtime(), job=1, context=7, errors=True)
    finally:
        commands.gitlabread.ci_trace = original
    assert answer == {"ok": True}
    assert recorded["context"] == 7
    assert recorded["errors"] is True


# -- Command cancellation: reason instead of traceback -----------------------------


def test_a_soft_stop_signal_becomes_an_interruption_named_by_the_signal():
    """CLI converts SIGTERM (and Ctrl+Break on Windows) into errors.Interrupted so procedures
    report the reason and resume guidance instead of dying silently, then restores previous
    signal handlers.
    """
    import signal

    from devflowctl.errors import Interrupted, interruption_words

    before = signal.getsignal(signal.SIGTERM)
    caught = cli.catch_signals()
    try:
        if before is signal.SIG_DFL:
            assert signal.getsignal(signal.SIGTERM) is cli._interrupt
        with pytest.raises(Interrupted) as stop:
            cli._interrupt(signal.SIGTERM, None)
        assert stop.value.signal == "SIGTERM"
        assert interruption_words(stop.value) == "сигнал SIGTERM"
        assert interruption_words(Interrupted("SIGBREAK")) == "Ctrl+Break"
        assert interruption_words(KeyboardInterrupt()) == "Ctrl+C"
    finally:
        cli.release_signals(caught)
    assert signal.getsignal(signal.SIGTERM) is before


def test_an_interrupted_one_step_command_says_so_instead_of_a_traceback(monkeypatch, capsys):
    def export(page, **values):
        raise KeyboardInterrupt

    monkeypatch.setattr(commands.taskclose, "page_export", export)
    assert cli.main(["confluence-get", "200156", "--quiet"]) == 1
    payload = json.loads(capsys.readouterr().err)
    assert payload == {"ok": False, "error": "команда снята (Ctrl+C)", "interrupted": "Ctrl+C"}


def test_invoke_rejects_unknown_parameters_with_closest_suggestion():
    from devflowctl.errors import ConfigError

    with pytest.raises(ConfigError) as typo:
        commands.invoke(commands.ISSUE_GET, commands.Runtime(), {"isue": "WEB-236"})
    message = str(typo.value)
    assert '"isue" (возможно, "issue")' in message
    assert "допустимые:" in message

    with pytest.raises(ConfigError) as unrelated:
        commands.invoke(commands.ISSUE_GET, commands.Runtime(), {"ticket": "WEB-236"})
    other = str(unrelated.value)
    assert '"ticket"' in other and "возможно," not in other
    assert "issue" in other and "key" in other


def test_page_id_and_key_aliases_work_and_conflict_in_cli():
    """--page-id on confluence-get/confluence-children and --key on issue-transitions."""
    parser = cli.build_parser()
    assert parser.parse_args(["confluence-get", "--page-id", "200073"]).page == "200073"
    assert parser.parse_args(["confluence-children", "--page-id", "200537"]).page == "200537"
    assert parser.parse_args(["issue-transitions", "--key", "WEB-42"]).issue == "WEB-42"

    for bad in (
        ["confluence-get", "1", "--page-id", "2"],
        ["confluence-get", "--page", "1", "--page-id", "2"],
        ["confluence-children", "1", "--page-id", "2"],
        ["confluence-children", "--page", "1", "--page-id", "2"],
        ["issue-transitions", "--issue", "WEB-1", "--key", "WEB-2"],
        ["issue-transitions"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(bad)


def test_cli_delete_description_and_extended_aliases():
    """Repeatable --delete, unambiguous --description, and extended --page-id/--key aliases."""
    parser = cli.build_parser()

    # Repeatable --delete on confluence-attach.
    del_args = parser.parse_args(
        ["confluence-attach", "--page-id", "200156", "--delete", "old.png", "--delete", "att2"]
    )
    assert del_args.page == "200156"
    assert del_args.delete == ["old.png", "att2"]

    # --description is not matched by the --description-file prefix.
    mr_inline = parser.parse_args(
        ["mr-create", "--source", "feat/x", "--title", "Заголовок", "--description", "Удален файл"]
    )
    assert mr_inline.description == "Удален файл"
    assert mr_inline.description_file is None
    mr_file = parser.parse_args(
        ["mr-create", "--source", "feat/x", "--title", "Заголовок", "--description-file", "desc.md"]
    )
    assert mr_file.description_file == "desc.md"
    assert mr_file.description is None

    # --page-id is supported on all remaining Confluence and doc-* commands.
    assert parser.parse_args(["confluence-versions", "--page-id", "101"]).page == "101"
    assert parser.parse_args(["confluence-publish", "p.xml", "--page-id", "102"]).page == "102"
    assert parser.parse_args(["confluence-attach", "--page-id", "103"]).page == "103"
    assert parser.parse_args(["confluence-tasks", "--page-id", "104"]).page == "104"
    assert parser.parse_args(["confluence-comments", "--page-id", "105"]).page == "105"
    assert parser.parse_args(["confluence-comment-resolve", "--page-id", "106", "--all-open"]).page == "106"
    assert parser.parse_args(["doc-pull", "--page-id", "107", "--dir", "out"]).page == "107"
    assert parser.parse_args(["doc-journal", "--page-id", "108", "--text", "ok"]).page == "108"
    assert parser.parse_args(["doc-cp", "--page-id", "109", "--cp", "1"]).page == "109"
    assert parser.parse_args(["doc-check", "--page-id", "110"]).page == "110"

    # Positional key in issue-transitions and --key in sibling issue-* commands.
    assert parser.parse_args(["issue-transitions", "WEB-42"]).issue == "WEB-42"
    assert parser.parse_args(["issue-transitions", "--issue", "WEB-42"]).issue == "WEB-42"
    assert parser.parse_args(["issue-transitions", "--key", "WEB-42"]).issue == "WEB-42"
    assert parser.parse_args(["issue-update", "--key", "WEB-42", "--summary", "Новая"]).issue == "WEB-42"
    assert parser.parse_args(["issue-comment", "--key", "WEB-42", "--body", "Привет"]).issue == "WEB-42"
    assert parser.parse_args(["issue-comment-edit", "--key", "WEB-42", "--comment-id", "7"]).issue == "WEB-42"
    assert parser.parse_args(["issue-attach", "--key", "WEB-42", "--file", "a.png"]).issue == "WEB-42"

    for bad in (
        ["confluence-versions", "1", "--page-id", "2"],
        ["confluence-publish", "p.xml", "--page", "1", "--page-id", "2"],
        ["confluence-attach", "--page", "1", "--page-id", "2"],
        ["confluence-tasks", "1", "--page-id", "2"],
        ["confluence-comments", "1", "--page-id", "2"],
        ["confluence-comment-resolve", "1", "--page-id", "2"],
        ["doc-pull", "1", "--page-id", "2", "--dir", "out"],
        ["doc-journal", "1", "--page-id", "2", "--text", "ok"],
        ["doc-cp", "1", "--page-id", "2", "--cp", "1"],
        ["doc-check", "--page", "1", "--page-id", "2"],
        ["issue-transitions", "WEB-1", "--key", "WEB-2"],
        ["issue-update", "--issue", "WEB-1", "--key", "WEB-2"],
        ["issue-comment", "--issue", "WEB-1", "--key", "WEB-2", "--body", "x"],
        ["issue-attach", "--issue", "WEB-1", "--key", "WEB-2", "--file", "a.png"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(bad)


def test_cli_parses_issue_get_attachments_and_confluence_get_format_and_diff():
    parser = cli.build_parser()

    ig = parser.parse_args([
        "issue-get", "WEB-42", "--download-attachments", "D:/tmp/att",
        "--attachment", "a.png", "--attachment", "b.txt",
    ])
    assert ig.issue == "WEB-42"
    assert ig.download_attachments == "D:/tmp/att"
    assert ig.attachment == ["a.png", "b.txt"]

    cg = parser.parse_args([
        "confluence-get", "200156", "--format", "md", "--version", "7", "--diff-version", "5", "--body",
    ])
    assert cg.page == "200156"
    assert cg.format == "md"
    assert cg.version == 7
    assert cg.diff_version == 5
    assert cg.body is True


def test_cli_parameter_aliases_and_positional_issue_keys():
    """Unified parameter aliases across CI, Confluence, and Jira commands and positional issue keys."""
    parser = cli.build_parser()

    assert parser.parse_args(["ci-packages", "--name", "demo-pkg"]).package_name == "demo-pkg"
    assert parser.parse_args(["ci-jobs", "--pipeline-id", "501"]).pipeline == 501
    trace_args = parser.parse_args([
        "ci-trace", "--job-id", "77", "--match", "ERROR", "--match", "FAIL",
    ])
    assert trace_args.job == 77
    assert trace_args.grep == ["ERROR", "FAIL"]
    assert parser.parse_args(["ci-trace", "--name", "unit", "--pipeline-id", "502"]).pipeline == 502
    art_args = parser.parse_args(["ci-artifact", "--job", "77", "--path", "a.xml", "--output", "out.xml"])
    assert art_args.out == "out.xml"
    art_alias = parser.parse_args([
        "ci-artifact", "--job-id", "78", "--list-paths", "--path-prefix", "\\reports\\",
    ])
    assert art_alias.job == 78
    assert art_alias.list_paths is True
    assert art_alias.path_prefix == "\\reports\\"
    assert parser.parse_args(["ci-retry", "--job-id", "81"]).job == 81
    assert parser.parse_args(["ci-retry", "--pipeline-id", "91"]).pipeline == 91
    assert parser.parse_args(["ci-cancel", "--job-id", "82"]).job == 82
    assert parser.parse_args(["ci-cancel", "--pipeline-id", "92"]).pipeline == 92
    assert parser.parse_args(["ci-play", "--job-id", "83"]).job == 83
    assert parser.parse_args(["wait", "--pipeline-id", "93"]).pipeline == 93

    # Optional positional arguments for ci-jobs [PIPELINE] and ci-pipelines [PROJECT].
    assert cli._positional_type(int)(argparse.SUPPRESS) is argparse.SUPPRESS
    assert cli._positional_type(int)("505") == 505
    assert parser.parse_args(["ci-jobs"]).pipeline is None
    assert parser.parse_args(["ci-jobs", "505"]).pipeline == 505
    jobs_pos_after = parser.parse_args(["ci-jobs", "--project", "acme/web", "506", "--failed"])
    assert jobs_pos_after.pipeline == 506 and jobs_pos_after.project == "acme/web" and jobs_pos_after.failed is True
    assert parser.parse_args(["ci-jobs", "--mr", "12"]).pipeline is None
    assert parser.parse_args(["ci-pipelines"]).project is None
    assert parser.parse_args(["ci-pipelines", "acme/web"]).project == "acme/web"
    pl_pos = parser.parse_args(["ci-pipelines", "--ref", "main", "42"])
    assert pl_pos.project == "42" and pl_pos.ref == "main"

    assert parser.parse_args(["confluence-search", "--query", "release notes"]).text == "release notes"
    pub_args = parser.parse_args([
        "confluence-publish", "--body-file", "page.xml", "--page", "100", "--version-message", "update",
    ])
    assert pub_args.file == "page.xml"
    assert pub_args.message == "update"
    assert parser.parse_args(["confluence-template", "--id", "10020"]).template == "10020"
    assert parser.parse_args(["confluence-template"]).template is None

    comment_pos = parser.parse_args(["issue-comment", "WEB-10", "--file", "note.txt"])
    assert comment_pos.issue == "WEB-10"
    assert comment_pos.body_file == "note.txt"
    assert parser.parse_args(["issue-comment", "--issue", "WEB-10", "--file", "note.txt"]).body_file == "note.txt"
    assert parser.parse_args(["issue-update", "WEB-10", "--summary", "New"]).issue == "WEB-10"

    for bad in (
        ["ci-packages", "--package-name", "a", "--name", "b"],
        ["ci-jobs", "--pipeline", "1", "--pipeline-id", "2"],
        ["ci-jobs", "1", "--pipeline", "2"],
        ["ci-jobs", "1", "--pipeline-id", "2"],
        ["ci-pipelines", "acme/web", "--project", "other/repo"],
        ["ci-pipelines", "acme/web", "--project", "acme/web"],
        ["ci-trace", "--job", "1", "--job-id", "2"],
        ["ci-trace", "--pipeline", "1", "--pipeline-id", "2"],
        ["ci-trace", "--job", "1", "--grep", "a", "--match", "b"],
        ["ci-artifact", "--job", "1", "--job-id", "2", "--list-paths"],
        ["ci-artifact", "--job", "1", "--path", "a", "--out", "x", "--output", "y"],
        ["ci-retry", "--job", "1", "--job-id", "2"],
        ["ci-retry", "--pipeline", "1", "--pipeline-id", "2"],
        ["ci-cancel", "--job", "1", "--job-id", "2"],
        ["ci-cancel", "--pipeline", "1", "--pipeline-id", "2"],
        ["ci-play", "--job", "1", "--job-id", "2"],
        ["wait", "--pipeline", "1", "--pipeline-id", "2"],
        ["confluence-search", "--text", "a", "--query", "b"],
        ["confluence-publish", "a.xml", "--body-file", "b.xml"],
        ["confluence-publish", "--file", "a.xml", "--body-file", "b.xml"],
        ["confluence-publish", "a.xml", "--message", "m1", "--version-message", "m2"],
        ["confluence-template", "10020", "--id", "10021"],
        ["confluence-template", "--template", "10020", "--id", "10021"],
        ["issue-comment", "WEB-1", "--issue", "WEB-2", "--body", "x"],
        ["issue-comment", "WEB-1", "--key", "WEB-2", "--body", "x"],
        ["issue-comment", "WEB-1", "--body-file", "a.txt", "--file", "b.txt"],
        ["issue-update", "WEB-1", "--issue", "WEB-2", "--summary", "x"],
        ["issue-update", "WEB-1", "--key", "WEB-2", "--summary", "x"],
        ["issue-update", "--summary", "x"],
        ["issue-comment", "--body", "x"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(bad)


def test_command_aliases_reject_conflicting_values_before_network():
    """Conflicting primary and alias values fail immediately with ConfigError before any network call."""
    from devflowctl.errors import ConfigError

    cases = (
        (commands.CI_PACKAGES, {"package_name": "a", "name": "b"}),
        (commands.CI_JOBS, {"pipeline": 10, "pipeline_id": 20}),
        (commands.CI_TRACE, {"job": 10, "job_id": 20}),
        (commands.CI_TRACE, {"pipeline": 10, "pipeline_id": 20}),
        (commands.CI_TRACE, {"job": 10, "grep": ["a"], "match": ["b"]}),
        (commands.CI_ARTIFACT, {"job": 10, "job_id": 20, "list_paths": True}),
        (commands.CI_ARTIFACT, {"job": 10, "path": "a.txt", "out": "a", "output": "b"}),
        (commands.CI_RETRY, {"job": 10, "job_id": 20}),
        (commands.CI_RETRY, {"pipeline": 10, "pipeline_id": 20}),
        (commands.CI_CANCEL, {"job": 10, "job_id": 20}),
        (commands.CI_CANCEL, {"pipeline": 10, "pipeline_id": 20}),
        (commands.CI_PLAY, {"job": 10, "job_id": 20}),
        (commands.WAIT, {"pipeline": 10, "pipeline_id": 20}),
        (commands.CONFLUENCE_SEARCH, {"text": "alpha", "query": "beta"}),
        (commands.CONFLUENCE_PUBLISH, {"file": "a.xml", "body_file": "b.xml"}),
        (commands.CONFLUENCE_PUBLISH, {"file": "a.xml", "message": "m1", "version_message": "m2"}),
        (commands.CONFLUENCE_TEMPLATE, {"template": "10020", "id": "10021"}),
        (commands.ISSUE_COMMENT, {"issue": "WEB-1", "body_file": "a.txt", "file": "b.txt"}),
    )
    for spec, params in cases:
        with pytest.raises(ConfigError):
            commands.invoke(spec, commands.Runtime(), params)


def test_command_aliases_forward_values_and_allow_identical_pairs(monkeypatch):
    """Alias parameters forward resolved values to backends and accept identical primary+alias."""
    from devflowctl import ciops, gitlabread, searchops, taskclose, taskstart

    seen = {}

    def record(name):
        def _stub(*args, **kwargs):
            seen[name] = (args, kwargs)
            return {"ok": True}

        return _stub

    monkeypatch.setattr(gitlabread, "ci_packages", record("ci_packages"))
    monkeypatch.setattr(gitlabread, "ci_jobs", record("ci_jobs"))
    monkeypatch.setattr(gitlabread, "ci_trace", record("ci_trace"))
    monkeypatch.setattr(gitlabread, "ci_artifact", record("ci_artifact"))
    monkeypatch.setattr(ciops, "ci_retry", record("ci_retry"))
    monkeypatch.setattr(ciops, "ci_cancel", record("ci_cancel"))
    monkeypatch.setattr(ciops, "ci_play", record("ci_play"))
    monkeypatch.setattr(taskclose, "wait", record("wait"))
    monkeypatch.setattr(searchops, "confluence_search", record("confluence_search"))
    monkeypatch.setattr(taskclose, "page_publish", record("page_publish"))
    monkeypatch.setattr(taskclose, "template_export", record("template_export"))
    monkeypatch.setattr(taskstart, "issue_comment", record("issue_comment"))

    commands.invoke(commands.CI_PACKAGES, commands.Runtime(), {"name": "demo-pkg"})
    assert seen["ci_packages"][1]["package_name"] == "demo-pkg"
    commands.invoke(commands.CI_PACKAGES, commands.Runtime(), {"package_name": "demo-pkg", "name": "demo-pkg"})
    assert seen["ci_packages"][1]["package_name"] == "demo-pkg"

    commands.invoke(commands.CI_JOBS, commands.Runtime(), {"pipeline_id": 501})
    assert seen["ci_jobs"][1]["pipeline"] == 501
    commands.invoke(commands.CI_JOBS, commands.Runtime(), {"pipeline": 501, "pipeline_id": 501})
    assert seen["ci_jobs"][1]["pipeline"] == 501

    commands.invoke(commands.CI_TRACE, commands.Runtime(), {"job_id": 77, "match": ["ERROR"], "pipeline_id": 502})
    assert seen["ci_trace"][1]["job"] == 77
    assert seen["ci_trace"][1]["grep"] == ["ERROR"]
    assert seen["ci_trace"][1]["pipeline"] == 502

    commands.invoke(
        commands.CI_ARTIFACT,
        commands.Runtime(),
        {"job_id": 77, "path": "a.xml", "output": "out.xml"},
    )
    assert seen["ci_artifact"][1]["job"] == 77
    assert seen["ci_artifact"][1]["out"] == "out.xml"
    commands.invoke(
        commands.CI_ARTIFACT,
        commands.Runtime(),
        {"job": 77, "job_id": 77, "list_paths": True, "path_prefix": "reports/"},
    )
    assert seen["ci_artifact"][1]["job"] == 77
    assert seen["ci_artifact"][1]["path_prefix"] == "reports/"

    commands.invoke(commands.CI_RETRY, commands.Runtime(), {"job_id": 81})
    assert seen["ci_retry"][1]["job"] == 81 and seen["ci_retry"][1]["pipeline"] is None
    commands.invoke(commands.CI_RETRY, commands.Runtime(), {"pipeline_id": 91})
    assert seen["ci_retry"][1]["pipeline"] == 91 and seen["ci_retry"][1]["job"] is None
    commands.invoke(commands.CI_RETRY, commands.Runtime(), {"pipeline": 91, "pipeline_id": 91})
    assert seen["ci_retry"][1]["pipeline"] == 91

    commands.invoke(commands.CI_CANCEL, commands.Runtime(), {"job_id": 82})
    assert seen["ci_cancel"][1]["job"] == 82 and seen["ci_cancel"][1]["pipeline"] is None
    commands.invoke(commands.CI_CANCEL, commands.Runtime(), {"pipeline_id": 92})
    assert seen["ci_cancel"][1]["pipeline"] == 92 and seen["ci_cancel"][1]["job"] is None
    commands.invoke(commands.CI_CANCEL, commands.Runtime(), {"job": 82, "job_id": 82})
    assert seen["ci_cancel"][1]["job"] == 82

    commands.invoke(commands.CI_PLAY, commands.Runtime(), {"job_id": 83})
    assert seen["ci_play"][1]["job"] == 83
    commands.invoke(commands.CI_PLAY, commands.Runtime(), {"job": 83, "job_id": 83})
    assert seen["ci_play"][1]["job"] == 83

    commands.invoke(commands.WAIT, commands.Runtime(), {"pipeline_id": 93})
    assert seen["wait"][1]["pipeline"] == 93
    commands.invoke(commands.WAIT, commands.Runtime(), {"pipeline": 93, "pipeline_id": 93})
    assert seen["wait"][1]["pipeline"] == 93

    commands.invoke(commands.CONFLUENCE_SEARCH, commands.Runtime(), {"query": "architecture"})
    assert seen["confluence_search"][1]["text"] == "architecture"

    commands.invoke(
        commands.CONFLUENCE_PUBLISH,
        commands.Runtime(),
        {"body_file": "page.xml", "version_message": "sync", "page": "100"},
    )
    assert seen["page_publish"][0][0] == "page.xml"
    assert seen["page_publish"][1]["message"] == "sync"

    commands.invoke(commands.CONFLUENCE_TEMPLATE, commands.Runtime(), {"id": "10020"})
    assert seen["template_export"][0][0] == "10020"

    commands.invoke(commands.ISSUE_COMMENT, commands.Runtime(), {"issue": "WEB-10", "file": "note.txt"})
    assert seen["issue_comment"][0][0] == "WEB-10"
    assert seen["issue_comment"][1]["body_file"] == "note.txt"


def test_ci_artifact_cli_returns_zero_on_ok_true_even_for_failed_job(tmp_path, monkeypatch, capsys):
    """Downloading an artifact from a failed job exits with code 0 when ok is True, and 1 on ok=False."""
    from devflowctl import gitlabread

    out_file = tmp_path / "messages.json"

    def fake_ok(**kwargs):
        out_file.write_text('{"messages": []}', encoding="utf-8")
        return {
            "ok": True,
            "project": "acme/demo",
            "job": {"id": 1745703, "name": "test-run", "status": "failed"},
            "path": "results/messages.json",
            "bytes": 16,
            "out": str(out_file),
        }

    monkeypatch.setattr(gitlabread, "ci_artifact", fake_ok)
    code_ok = cli.main([
        "ci-artifact", "--project", "acme/demo", "--job", "1745703",
        "--path", "results/messages.json", "--out", str(out_file), "--quiet",
    ])
    assert code_ok == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["ok"] is True and payload_ok["job"]["status"] == "failed"

    monkeypatch.setattr(
        gitlabread,
        "ci_artifact",
        lambda **kwargs: {"ok": False, "status": 404, "error": "artifact not found"},
    )
    code_err = cli.main([
        "ci-artifact", "--project", "acme/demo", "--job", "1745703",
        "--path", "results/missing.json", "--out", str(out_file), "--quiet",
    ])
    assert code_err == 1
    payload_err = json.loads(capsys.readouterr().out)
    assert payload_err["ok"] is False


def test_ci_packages_upload_cli_flags_parse_and_forward(monkeypatch):
    """CLI parses --upload, --package-name/--name, --package-version, --file, --remote-name, and --apply."""
    from devflowctl import gitlabread

    parser = cli.build_parser()
    parsed = parser.parse_args([
        "ci-packages",
        "--project", "acme/demo",
        "--upload",
        "--package-name", "demo-tools",
        "--package-version", "2.0.0",
        "--file", "dist/app.bin",
        "--remote-name", "app-v2.bin",
        "--apply",
    ])
    assert parsed.upload is True
    assert parsed.package_name == "demo-tools"
    assert parsed.package_version == "2.0.0"
    assert parsed.file == "dist/app.bin"
    assert parsed.remote_name == "app-v2.bin"
    assert parsed.apply is True

    seen = {}
    monkeypatch.setattr(gitlabread, "ci_packages", lambda **kw: (seen.update(kw) or {"ok": True}))
    commands.invoke(
        commands.CI_PACKAGES,
        commands.Runtime(),
        {
            "upload": True,
            "name": "demo-tools",
            "package_version": "2.0.0",
            "file": "dist/app.bin",
            "remote_name": "app-v2.bin",
            "apply": True,
        },
    )
    assert seen["upload"] is True
    assert seen["package_name"] == "demo-tools"
    assert seen["package_version"] == "2.0.0"
    assert seen["file"] == "dist/app.bin"
    assert seen["remote_name"] == "app-v2.bin"
    assert seen["apply"] is True


def test_cli_mr_create_auto_cloneless_from_foreign_git_cwd_vs_explicit_repo(
    tmp_path, monkeypatch, capsys
):
    """CLI mr-create without --repo auto-enables cloneless in a foreign git cwd, while explicit
    --repo . stays local and prints a project-mismatch hint.
    """
    import subprocess

    from devflowctl import gitlab
    from fixtures import RouteTransport

    prof = tmp_path / "devflowctl.toml"
    prof.write_text(
        '[jira]\nbase = "https://issues.example.com"\n'
        '[gitlab]\nbase = "https://git.example.com"\n'
        '[confluence]\nbase = "https://wiki.example.com"\nspace = "DOCS"\n',
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-token")

    foreign = tmp_path / "foreign-cli-repo"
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

    remote_sha = "d" * 40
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

    rc_auto = cli.main([
        "mr-create",
        "--profile", str(prof),
        "--project", "acme/web-portal",
        "--source", "feat/remote",
        "--target", "main",
        "--title", "Remote MR",
        "--step", "mr",
        "--json",
        "--quiet",
    ])
    assert rc_auto == 0
    auto_payload = json.loads(capsys.readouterr().out)
    assert auto_payload["ok"] is True
    mr_auto = next(s for s in auto_payload["steps"] if s["step"] == "mr")
    assert mr_auto["status"] == "planned"
    assert mr_auto["branch"]["cloneless"] is True
    assert "acme/other" in mr_auto["branch"]["cloneless-reason"]

    rc_explicit = cli.main([
        "mr-create",
        "--profile", str(prof),
        "--repo", ".",
        "--project", "acme/web-portal",
        "--source", "feat/remote",
        "--target", "main",
        "--title", "Remote MR",
        "--step", "mr",
        "--json",
        "--quiet",
    ])
    assert rc_explicit == 1
    explicit_payload = json.loads(capsys.readouterr().out)
    assert explicit_payload["ok"] is False
    mr_explicit = next(s for s in explicit_payload["steps"] if s["step"] == "mr")
    assert mr_explicit["status"] == "blocked"
    assert "acme/other" in mr_explicit["message"]
    assert "acme/web-portal" in mr_explicit["message"]


def test_short_project_flag_and_optional_ci_trace_and_artifact_positionals(tmp_path, monkeypatch, capsys):
    """Short -p works on every command declaring --project, and CLI ci-trace [JOB] /
    ci-artifact [PATH] accept optional positionals with pre-network conflict checks.
    """
    from devflowctl import gitlab
    from fixtures import RouteTransport

    parser = cli.build_parser()

    # 1. Every command that accepts --project accepts -p without short-flag conflicts.
    project_specs = [
        spec for spec in commands.SPECS if any(opt.dest == "project" for opt in spec.arguments)
    ]
    assert len(project_specs) >= 25
    required_stubs = {
        "issue-create": ["--summary", "Demo"],
        "task-close": ["--issue", "WEB-1"],
        "mr-ready": ["42"],
        "ci-artifact": ["--job", "77", "--list-paths"],
        "repo-file": ["--path", "README.md"],
        "ci-run": ["--ref", "main"],
        "ci-play": ["--job", "77"],
    }
    for spec in project_specs:
        argv = [spec.name, "-p", "acme/web", *required_stubs.get(spec.name, [])]
        parsed = parser.parse_args(argv)
        assert parsed.project == "acme/web", spec.name

    # 2. Optional positional JOB on ci-trace and PATH on ci-artifact alongside -p.
    tr_pos = parser.parse_args(["ci-trace", "-p", "acme/web", "1758389", "--errors"])
    assert (tr_pos.project, tr_pos.job, tr_pos.errors) == ("acme/web", 1758389, True)
    assert parser.parse_args(["ci-trace", "1758389"]).job == 1758389
    assert parser.parse_args(["ci-trace", "--name", "build", "--pipeline", "502"]).job is None

    art_pos = parser.parse_args([
        "ci-artifact", "-p", "acme/web", "--job", "1758389", "results/summary.json", "--out", "out.json",
    ])
    assert (art_pos.project, art_pos.job, art_pos.path, art_pos.out) == (
        "acme/web",
        1758389,
        "results/summary.json",
        "out.json",
    )
    art_list = parser.parse_args(["ci-artifact", "-p", "acme/web", "--job", "1758389", "--list-paths"])
    assert art_list.path is None and art_list.list_paths is True

    # 3. Conflicts with --job / --job-id / --path / -p fail at parse time before network.
    for bad in (
        ["ci-pipelines", "acme/web", "-p", "other/repo"],
        ["ci-trace", "1758389", "--job", "999"],
        ["ci-trace", "1758389", "--job", "1758389"],
        ["ci-trace", "1758389", "--job-id", "999"],
        ["ci-artifact", "--job", "1758389", "a.json", "--path", "b.json", "--out", "x"],
        ["ci-artifact", "--job", "1758389", "a.json", "--path", "a.json", "--out", "x"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(bad)

    # 4. Positional PATH combined with --list-paths or --archive is refused before any HTTP call.
    prof = tmp_path / "devflowctl.toml"
    prof.write_text(
        '[jira]\nbase = "https://issues.example.com"\n'
        '[gitlab]\nbase = "https://git.example.com"\n'
        '[confluence]\nbase = "https://wiki.example.com"\nspace = "DOCS"\n',
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-token")
    transport = RouteTransport()
    real_api = gitlab.api
    monkeypatch.setattr(
        gitlab,
        "api",
        lambda profile, base="", **kw: real_api(profile, base, transport=transport, **kw),
    )

    for extra_flags, expected_flag in (
        (["--list-paths"], "--list-paths"),
        (["--archive", "--out", str(tmp_path / "a.zip")], "--archive"),
    ):
        rc = cli.main([
            "ci-artifact",
            "--profile", str(prof),
            "-p", "acme/web",
            "--job", "1758389",
            "results/summary.json",
            *extra_flags,
            "--quiet",
        ])
        assert rc == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False and expected_flag in payload["error"]
        assert transport.calls == []


def test_confluence_publish_budget_exceeded_hint_cli_ru_and_en(tmp_path, monkeypatch, capsys):
    """Budget-exceeded refusal in confluence-publish returns hint in JSON and text output
    in both RU and EN locales without touching the network.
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
        # RU JSON + stderr hint
        rc_ru = cli.main([
            "--lang", "ru",
            "confluence-publish",
            "--profile", str(prof),
            "--from-md", str(over_md),
            "--page", "200300",
            "--apply",
            "--force",
        ])
        assert rc_ru == 1
        cap_ru = capsys.readouterr()
        data_ru = json.loads(cap_ru.out)
        assert data_ru["ok"] is False
        assert "превышен бюджет слов" in data_ru["error"]
        hint_ru = data_ru.get("hint", "")
        assert "--force" in hint_ru and "expand" in hint_ru and "--budget" in hint_ru and "budget" in hint_ru
        assert "подсказка:" in cap_ru.err and "--force" in cap_ru.err

        # RU --brief text output
        rc_ru_brief = cli.main([
            "--lang", "ru",
            "confluence-publish",
            "--profile", str(prof),
            "--from-md", str(over_md),
            "--page", "200300",
            "--brief",
            "--quiet",
        ])
        assert rc_ru_brief == 1
        brief_ru = capsys.readouterr().out
        assert "подсказка:" in brief_ru and "--budget" in brief_ru

        # EN JSON + --brief text output
        rc_en = cli.main([
            "--lang", "en",
            "confluence-publish",
            "--profile", str(prof),
            "--from-md", str(over_md),
            "--page", "200300",
            "--apply",
            "--force",
        ])
        assert rc_en == 1
        cap_en = capsys.readouterr()
        data_en = json.loads(cap_en.out)
        assert data_en["ok"] is False
        hint_en = data_en.get("hint", "")
        assert "--force" in hint_en and "expand" in hint_en and "--budget" in hint_en and "budget" in hint_en
        assert "does not bypass" in hint_en
        assert "hint:" in cap_en.err and "does not bypass" in cap_en.err

        rc_en_brief = cli.main([
            "--lang", "en",
            "confluence-publish",
            "--profile", str(prof),
            "--from-md", str(over_md),
            "--page", "200300",
            "--brief",
            "--quiet",
        ])
        assert rc_en_brief == 1
        brief_en = capsys.readouterr().out
        assert "hint:" in brief_en and "--budget" in brief_en
    finally:
        i18n.set_lang(None)


def test_ux25_cli_aliases_output_file_and_per_page():
    """confluence-get --output, repo-file --file/--output, and ci-pipelines --per-page parse
    and enforce mutual exclusion in the CLI.
    """
    parser = cli.build_parser()

    assert parser.parse_args(["confluence-get", "200156", "--output", "page.xml"]).out == "page.xml"
    rf = parser.parse_args(["repo-file", "--file", "src/app.py", "--output", "out.py"])
    assert rf.path == "src/app.py" and rf.out == "out.py"
    assert parser.parse_args(["ci-pipelines", "--per-page", "7"]).limit == 7
    assert parser.parse_args(["ci-pipelines"]).limit is None

    for bad in (
        ["confluence-get", "200156", "--out", "a.xml", "--output", "b.xml"],
        ["confluence-get", "200156", "--save", "a.xml", "--output", "b.xml"],
        ["repo-file"],
        ["repo-file", "--path", "a.py", "--file", "b.py"],
        ["repo-file", "--path", "a.py", "--out", "a.txt", "--output", "b.txt"],
        ["ci-pipelines", "--limit", "5", "--per-page", "10"],
        ["ci-pipelines", "--limit", "20", "--per-page", "20"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(bad)


def test_cli_did_you_mean_hints_ru_and_en(capsys):
    """Argparse errors suggest space-joined/typo commands and semantic/close flags in RU and EN,
    leaving --help and --version untouched.
    """
    from devflowctl import i18n

    try:
        # --help and --version exit 0 without error hints.
        with pytest.raises(SystemExit) as help_exit:
            cli.build_parser().parse_args(["--help"])
        assert help_exit.value.code == 0
        assert "возможно," not in capsys.readouterr().out

        with pytest.raises(SystemExit) as ver_exit:
            cli.build_parser().parse_args(["--version"])
        assert ver_exit.value.code == 0
        assert "возможно," not in capsys.readouterr().out

        # RU suggestions: space-separated subcommand, underscore subcommand, and semantic flags.
        i18n.set_lang("ru")
        for argv, expected_substring in (
            (["confluence", "get", "200156"], 'возможно, имелась в виду команда "confluence-get"'),
            (["mr", "discussion", "resolve", "12"], 'возможно, имелась в виду команда "mr-discussion-resolve"'),
            (["confluence_get", "200156"], 'возможно, имелась в виду команда "confluence-get"'),
            (["confluenc-get", "200156"], 'возможно, имелась в виду команда "confluence-get"'),
            (["ci-artifact", "--job", "1", "--artifact-path", "a.xml"], 'возможно, имелся в виду ключ "--path"'),
            (["ci-pipelines", "--per_page", "5"], 'возможно, имелся в виду ключ "--per-page"'),
            (["mr-list", "--per-page", "5"], 'возможно, имелся в виду ключ "--limit"'),
            (["confluence-get", "200156", "--output-path", "a.html"], 'возможно, имелся в виду ключ "--out"'),
            (["--tiemout", "5", "profile"], 'возможно, имелся в виду ключ "--timeout"'),
        ):
            with pytest.raises(SystemExit) as exc:
                cli.main(argv)
            assert exc.value.code != 0
            err = capsys.readouterr().err
            assert expected_substring in err, (argv, err)

        # No bogus suggestions on unrelated flags or --version on a subcommand.
        for no_hint_argv in (
            ["confluence-get", "200156", "--version"],
            ["confluence-get", "200156", "--xyzzy"],
        ):
            with pytest.raises(SystemExit) as exc:
                cli.main(no_hint_argv)
            assert exc.value.code != 0
            err = capsys.readouterr().err
            assert "возможно," not in err, (no_hint_argv, err)

        # EN suggestions via --lang en.
        for argv, expected_substring in (
            (["--lang", "en", "confluence", "get", "200156"], 'did you mean "confluence-get"?'),
            (["--lang", "en", "ci-artifact", "--job", "1", "--artifact-path", "a.xml"], 'did you mean "--path"?'),
        ):
            with pytest.raises(SystemExit) as exc:
                cli.main(argv)
            assert exc.value.code != 0
            err = capsys.readouterr().err
            assert expected_substring in err, (argv, err)
    finally:
        i18n.set_lang(None)


def test_ux27_global_json_brief_do_not_collide_with_local_output(tmp_path, monkeypatch, capsys):
    """Global --json/--brief (output_format) must not collide with local --output (alias of --out)
    in ci-artifact, repo-file, and confluence-get, regardless of flag order.
    """
    from devflowctl import gitlabread, taskclose

    # Structural invariant: no command argument dest collides with global flag dests.
    global_dests = {"timeout", "quiet", "lang", "output_format"}
    for spec in commands.specs():
        for opt in spec.arguments:
            assert opt.dest not in global_dests, (spec.name, opt.dest)
            if opt.dest == "report":
                assert opt.report_alias, (spec.name, opt.dest)

    seen: list[tuple[str, str]] = []

    def fake_ci_artifact(**kwargs):
        seen.append(("ci-artifact", kwargs["out"]))
        return {"ok": True, "command": "ci-artifact", "out": kwargs["out"]}

    def fake_repo_file(**kwargs):
        seen.append(("repo-file", kwargs["out"]))
        return {"ok": True, "command": "repo-file", "out": kwargs["out"]}

    def fake_page_export(page_id, **kwargs):
        seen.append(("confluence-get", kwargs["out"]))
        return {"ok": True, "command": "confluence-get", "page": page_id, "out": kwargs["out"]}

    monkeypatch.setattr(gitlabread, "ci_artifact", fake_ci_artifact)
    monkeypatch.setattr(gitlabread, "repo_file", fake_repo_file)
    monkeypatch.setattr(taskclose, "page_export", fake_page_export)

    out_file = str(tmp_path / "saved.bin")

    cases = [
        # ci-artifact
        (["ci-artifact", "--job", "42", "--path", "junit.xml", "--out", out_file, "--json"], "ci-artifact", out_file),
        (["ci-artifact", "--job", "42", "--path", "junit.xml", "--output", out_file, "--json"], "ci-artifact", out_file),
        (["--json", "ci-artifact", "--job", "42", "--path", "junit.xml", "--out", out_file], "ci-artifact", out_file),
        (["--json", "ci-artifact", "--job", "42", "--path", "junit.xml", "--output", out_file], "ci-artifact", out_file),
        (["ci-artifact", "--job", "42", "--path", "junit.xml", "--out", out_file, "--brief", "--json"], "ci-artifact", out_file),
        # repo-file
        (["repo-file", "--path", "src/app.py", "--out", out_file, "--json"], "repo-file", out_file),
        (["repo-file", "--path", "src/app.py", "--output", out_file, "--json"], "repo-file", out_file),
        (["--json", "repo-file", "--path", "src/app.py", "--out", out_file], "repo-file", out_file),
        (["--json", "repo-file", "--path", "src/app.py", "--output", out_file], "repo-file", out_file),
        (["repo-file", "--path", "src/app.py", "--json"], "repo-file", ""),
        # confluence-get
        (["confluence-get", "200156", "--out", out_file, "--json"], "confluence-get", out_file),
        (["confluence-get", "200156", "--output", out_file, "--json"], "confluence-get", out_file),
        (["--json", "confluence-get", "200156", "--out", out_file], "confluence-get", out_file),
        (["--json", "confluence-get", "200156", "--output", out_file], "confluence-get", out_file),
        (["confluence-get", "200156", "--json"], "confluence-get", ""),
    ]

    for argv, expected_cmd, expected_out in cases:
        seen.clear()
        rc = cli.main(["--quiet", *argv])
        captured = capsys.readouterr()
        assert rc == 0, (argv, captured.out, captured.err)
        payload = json.loads(captured.out)
        assert payload["ok"] is True and payload["command"] == expected_cmd
        assert payload["out"] == expected_out
        assert seen == [(expected_cmd, expected_out)], (argv, seen)


def test_ux28_cli_hints_for_wait_interval_confluence_id_and_version_comment(capsys):
    """CLI did-you-mean suggests --poll for --interval (never --insecure), --page-id for --id,
    and --version-message for --version-comment in both RU and EN.
    """
    from devflowctl import i18n

    try:
        i18n.set_lang("ru")
        for argv, expected_substring in (
            (["wait", "--pipeline", "123", "--interval", "15"], 'возможно, имелся в виду ключ "--poll"'),
            (["wait", "--pipeline", "123", "--poll-interval", "15"], 'возможно, имелся в виду ключ "--poll"'),
            (["doc-pull", "--id", "200156", "--dir", "out"], 'возможно, имелся в виду ключ "--page-id"'),
            (["confluence-get", "--content-id", "200156"], 'возможно, имелся в виду ключ "--page-id"'),
            (["confluence-publish", "page.xml", "--version-comment", "fix"], 'возможно, имелся в виду ключ "--version-message"'),
        ):
            with pytest.raises(SystemExit) as exc:
                cli.main(argv)
            assert exc.value.code != 0
            err = capsys.readouterr().err
            assert expected_substring in err, (argv, err)
            assert "--insecure" not in err, (argv, err)

        # On commands without --poll, --interval must not produce a bogus --insecure suggestion.
        with pytest.raises(SystemExit) as exc:
            cli.main(["confluence-get", "200156", "--interval", "15"])
        assert exc.value.code != 0
        err = capsys.readouterr().err
        assert "--insecure" not in err and "возможно," not in err, err

        # EN hints
        for argv, expected_substring in (
            (["--lang", "en", "wait", "--pipeline", "123", "--interval", "15"], 'did you mean "--poll"?'),
            (["--lang", "en", "doc-pull", "--id", "200156", "--dir", "out"], 'did you mean "--page-id"?'),
            (["--lang", "en", "confluence-get", "--content-id", "200156"], 'did you mean "--page-id"?'),
            (["--lang", "en", "confluence-publish", "page.xml", "--version-comment", "fix"], 'did you mean "--version-message"?'),
        ):
            with pytest.raises(SystemExit) as exc:
                cli.main(argv)
            assert exc.value.code != 0
            err = capsys.readouterr().err
            assert expected_substring in err, (argv, err)
            assert "--insecure" not in err, (argv, err)
    finally:
        i18n.set_lang(None)


def test_ux31_cli_space_separated_and_bare_group_prefix_hints_ru_and_en(capsys):
    """Space-separated command prefixes (including with --help) and bare group prefixes produce
    localized RU/EN hints across all command groups instead of only `invalid choice`.
    """
    from devflowctl import i18n

    exact_join_cases = (
        (["ci", "artifact", "--help"], "ci-artifact"),
        (["mr", "create", "--help"], "mr-create"),
        (["mr", "discussion", "resolve", "--help"], "mr-discussion-resolve"),
        (["issue", "get", "--help"], "issue-get"),
        (["confluence", "get", "--help"], "confluence-get"),
        (["confluence", "comment", "resolve", "--help"], "confluence-comment-resolve"),
        (["repo", "file", "--help"], "repo-file"),
        (["doc", "check", "--help"], "doc-check"),
        (["task", "close", "--help"], "task-close"),
        (["target", "push", "--help"], "target-push"),
        (["ci", "artifac"], "ci-artifact"),
        (["mr", "discussion"], "mr-discussion-resolve"),
    )

    multi_group_cases = (
        ("ci", ("ci-jobs", "ci-trace", "ci-artifact")),
        ("mr", ("mr-create", "mr-get", "mr-list")),
        ("issue", ("issue-create", "issue-get", "issue-search")),
        ("confluence", ("confluence-get", "confluence-publish", "confluence-search")),
        ("repo", ("repo-file", "repo-tree")),
        ("doc", ("doc-new", "doc-pull", "doc-check")),
    )
    single_group_cases = (
        ("task", "task-close"),
        ("target", "target-push"),
    )

    try:
        # RU: exact joins and typos.
        i18n.set_lang("ru")
        for argv, expected_cmd in exact_join_cases:
            with pytest.raises(SystemExit) as exc:
                cli.main(argv)
            assert exc.value.code != 0
            err = capsys.readouterr().err
            assert f'возможно, имелась в виду команда "{expected_cmd}"' in err, (argv, err)

        # RU: bare group prefixes (both alone and with --help).
        for group, sample_cmds in multi_group_cases:
            for argv in ([group], [group, "--help"]):
                with pytest.raises(SystemExit) as exc:
                    cli.main(argv)
                assert exc.value.code != 0
                err = capsys.readouterr().err
                assert f'команды группы "{group}" пишутся через дефис' in err, (argv, err)
                assert "возможно, имелась в виду одна из них:" in err, (argv, err)
                for cmd_name in sample_cmds:
                    assert cmd_name in err, (argv, cmd_name, err)

        for group, only_cmd in single_group_cases:
            for argv in ([group], [group, "--help"]):
                with pytest.raises(SystemExit) as exc:
                    cli.main(argv)
                assert exc.value.code != 0
                err = capsys.readouterr().err
                assert f'возможно, имелась в виду команда "{only_cmd}"' in err, (argv, err)

        # Unrelated unknown command must not emit a bogus suggestion.
        with pytest.raises(SystemExit) as exc:
            cli.main(["xyzzy"])
        assert exc.value.code != 0
        err = capsys.readouterr().err
        assert "возможно," not in err, err

        # EN: exact joins, multi-command groups, and single-command groups.
        for argv, expected_cmd in exact_join_cases:
            with pytest.raises(SystemExit) as exc:
                cli.main(["--lang", "en", *argv])
            assert exc.value.code != 0
            err = capsys.readouterr().err
            assert f'hint: did you mean "{expected_cmd}"?' in err, (argv, err)

        for group, sample_cmds in multi_group_cases:
            for argv in (["--lang", "en", group], ["--lang", "en", group, "--help"]):
                with pytest.raises(SystemExit) as exc:
                    cli.main(argv)
                assert exc.value.code != 0
                err = capsys.readouterr().err
                assert f'hint: "{group}" commands use hyphens' in err, (argv, err)
                assert "did you mean one of:" in err, (argv, err)
                for cmd_name in sample_cmds:
                    assert cmd_name in err, (argv, cmd_name, err)

        for group, only_cmd in single_group_cases:
            with pytest.raises(SystemExit) as exc:
                cli.main(["--lang", "en", group])
            assert exc.value.code != 0
            err = capsys.readouterr().err
            assert f'hint: did you mean "{only_cmd}"?' in err, (group, err)
    finally:
        i18n.set_lang(None)


def test_ux34_cli_aliases_and_conflicts():
    """CLI parses --file-path on repo-file, --id on confluence-* page commands, --max-results on
    issue-search, and --source-branch/--target-branch on mr-create, rejecting conflicting pairs.
    """
    parser = cli.build_parser()

    assert parser.parse_args(["repo-file", "--file-path", "src/app.py"]).path == "src/app.py"
    assert parser.parse_args(["issue-search", "--jql", "project = WEB", "--max-results", "7"]).limit == 7
    mr_args = parser.parse_args([
        "mr-create", "--source-branch", "feat/alias", "--target-branch", "release", "--title", "Alias"
    ])
    assert mr_args.source == "feat/alias"
    assert mr_args.target == "release"

    for cmd in (
        "confluence-get",
        "confluence-versions",
        "confluence-children",
        "confluence-attach",
        "confluence-tasks",
        "confluence-comments",
    ):
        assert parser.parse_args([cmd, "--id", "200156"]).page == "200156"
    assert parser.parse_args(["confluence-publish", "p.xml", "--id", "200156"]).page == "200156"

    # Existing --id flags on confluence-template and confluence-comment-resolve keep their meaning.
    assert parser.parse_args(["confluence-template", "--id", "10020"]).template == "10020"
    cr = parser.parse_args(["confluence-comment-resolve", "200156", "--id", "55"])
    assert cr.page == "200156" and cr.id == ["55"]

    for bad in (
        ["repo-file", "--path", "a.py", "--file-path", "b.py"],
        ["repo-file", "--file", "a.py", "--file-path", "b.py"],
        ["issue-search", "--jql", "project = WEB", "--limit", "5", "--max-results", "10"],
        ["mr-create", "--source", "feat/a", "--source-branch", "feat/b"],
        ["mr-create", "--branch", "feat/a", "--source-branch", "feat/b"],
        ["mr-create", "--source", "feat/a", "--target", "main", "--target-branch", "dev"],
        ["confluence-get", "1", "--id", "2"],
        ["confluence-get", "--page-id", "1", "--id", "2"],
        ["confluence-children", "--page", "1", "--id", "2"],
        ["confluence-children", "--page-id", "1", "--id", "2"],
        ["confluence-comments", "1", "--id", "2"],
        ["confluence-versions", "--page-id", "1", "--id", "2"],
        ["confluence-tasks", "--page", "1", "--id", "2"],
        ["confluence-attach", "--page-id", "1", "--id", "2"],
        ["confluence-publish", "p.xml", "--page", "1", "--id", "2"],
        ["confluence-publish", "p.xml", "--page-id", "1", "--id", "2"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(bad)


def test_wait_cli_out_writes_report_and_rejects_conflicting_report_path(
    tmp_path, monkeypatch, capsys
):
    """CLI `wait --out` writes the full UTF-8 JSON report; passing both `--out` and `--report`
    with different paths fails before invoking the handler and writes neither file, while
    matching paths succeed.
    """
    from devflowctl import taskclose

    seen: list[tuple[str, str]] = []

    def fake_wait(until="", **kwargs):
        seen.append((kwargs.get("out") or "", kwargs.get("report_path") or ""))
        return {
            "ok": True,
            "mode": "wait",
            "wait": "pipeline",
            "pipeline-id": kwargs.get("pipeline"),
            "steps": [{"step": "wait", "wait": "pipeline", "status": "ok", "message": "готов"}],
        }

    monkeypatch.setattr(taskclose, "wait", fake_wait)

    out_path = tmp_path / "reports" / "wait-result.json"
    rc = cli.main(["wait", "--pipeline", "501", "--out", str(out_path), "--json", "--quiet"])
    captured = capsys.readouterr()
    assert rc == 0, captured
    printed = json.loads(captured.out)
    assert printed["ok"] is True
    assert printed["report-file"] == str(out_path.resolve())
    assert json.loads(out_path.read_text(encoding="utf-8")) == printed
    assert seen == [("", str(out_path))]

    # Same path in both --out and --report is allowed (including relative vs absolute).
    seen.clear()
    same_path = tmp_path / "same.json"
    rc = cli.main([
        "--report", str(same_path), "wait", "--pipeline", "501", "--out", str(same_path), "--json", "--quiet"
    ])
    captured = capsys.readouterr()
    assert rc == 0, captured
    assert json.loads(same_path.read_text(encoding="utf-8"))["ok"] is True
    assert seen == [("", str(same_path))]

    # Different paths in --out and --report conflict before handler invocation in any flag order.
    rep_a = tmp_path / "a.json"
    out_b = tmp_path / "b.json"
    for argv in (
        ["wait", "--pipeline", "501", "--out", str(out_b), "--report", str(rep_a), "--json", "--quiet"],
        ["wait", "--pipeline", "501", "--report", str(rep_a), "--out", str(out_b), "--json", "--quiet"],
        ["--report", str(rep_a), "wait", "--pipeline", "501", "--out", str(out_b), "--json", "--quiet"],
    ):
        seen.clear()
        rc = cli.main(argv)
        captured = capsys.readouterr()
        assert rc == 1, (argv, captured)
        err = json.loads(captured.err)
        assert err["ok"] is False
        assert "два разных пути отчёта" in err["error"]
        assert str(rep_a) in err["error"] and str(out_b) in err["error"]
        assert seen == []
        assert not rep_a.exists() and not out_b.exists()

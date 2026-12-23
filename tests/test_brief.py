"""Compact report summary: one line per step, with details only for failed steps.\\n\\nNo network
access is needed: procedure-shaped reports are passed in and output\\nlines are checked.
Fixtures are trimmed from real runs to the fields read by\\nthe summary formatter.
"""

from __future__ import annotations

from devflowctl import brief

CLOSING = {
    "ok": True,
    "mode": "apply",
    "issue": "WEB-221",
    "branch": "feature/WEB-221",
    "target": "master",
    "steps": [
        {
            "step": "issue",
            "status": "ok",
            "issue": {
                "key": "WEB-221",
                "summary": "Рефакторинг по замечаниям ревью платформы",
                "status": "В работе",
            },
            "message": "WEB-221: \"Рефакторинг по замечаниям ревью платформы\"",
        },
        {
            "step": "mr",
            "status": "ok",
            "merge-request": {
                "iid": 424,
                "state": "opened",
                "url": "https://git.example.com/acme/web/-/merge_requests/424",
            },
            "message": "MR !424 открыт",
        },
        {
            "step": "pipeline",
            "status": "ok",
            "pipeline": {"id": 172605, "status": "success"},
            "jobs": {"total": 3},
            "message": "пайплайн 172605 зелёный у головы 4f59c76c",
        },
        {
            "step": "merge",
            "status": "ok",
            "merge-commit": "0533a11e9c1d4b7a",
            "target-pipeline": {"id": 172610, "status": "success"},
            "message": "слито в master, merge-коммит 0533a11e",
        },
        {
            "step": "jira",
            "status": "ok",
            "issue": {"key": "WEB-221", "status": "Готово"},
            "message": "задача переведена в \"Готово\"",
        },
    ],
    "next": "процедура выполнена; остались документы Confluence",
}


def by_step(report, name="task-close") -> dict:
    """Map summary lines as `{first_word: line}` for concise assertions."""
    return {row.split()[0]: row for row in brief.lines(report, name)}


def test_every_step_takes_one_line_with_its_main_number():
    rows = brief.lines(CLOSING, "task-close")
    # Header, five steps, outcome, and hint - no extra lines.
    assert len(rows) == 8
    steps = by_step(CLOSING)
    assert "MR !424" in steps["mr"]
    assert "https://git.example.com/acme/web/-/merge_requests/424" in steps["mr"]
    assert "конвейер 172605 success" in steps["pipeline"]
    assert "merge-коммит 0533a11e в master" in steps["merge"]
    assert "конвейер master 172610 success" in steps["merge"]
    assert "WEB-221" in steps["issue"] and "В работе" in steps["issue"]
    assert "Готово" in steps["jira"]
    assert rows[0] == "task-close · WEB-221 · feature/WEB-221 -> master · выполнение"
    assert rows[-2] == "итог: ok"
    assert rows[-1].startswith("дальше: ")


def test_the_jira_line_names_the_process_subtasks_it_closed_and_waited_for():
    """Waiting on human-deleted subtasks can take minutes: the step line shows which\\nsubtasks
    completed and how long it waited, which is invisible from issue status.
    """
    step = {
        "step": "jira",
        "status": "ok",
        "issue": {"key": "WEB-311", "status": "На закрытие"},
        "subtasks-closed": [{"key": "WEB-312"}],
        "subtasks-waits": [
            {"subtasks": [{"key": "WEB-401", "gone": "удалена"}], "waited": 30},
            {"subtasks": [{"key": "WEB-402", "gone": "закрыта"}, {"key": "WEB-403", "gone": None}],
             "waited": 60},
        ],
        "subtasks-left": [{"key": "WEB-404"}],
    }
    report = {**CLOSING, "steps": [step]}
    line = by_step(report)["jira"]
    assert "закрыты подзадачи процесса: WEB-312" in line
    assert "дождались подзадач процесса: WEB-401, WEB-402, ждали 90 с" in line
    assert "открыты подзадачи процесса, их удаляет человек: WEB-404" in line
    fact = brief.procedure_answer(report, "task-close")["steps"][0]["fact"]
    assert "дождались подзадач процесса: WEB-401, WEB-402" in fact


def test_the_jira_line_of_a_dry_run_names_the_subtasks_the_apply_run_would_close_or_wait_for():
    step = {
        "step": "jira",
        "status": "planned",
        "issue": {"key": "WEB-311", "status": "Аудит"},
        "subtasks-to-close": [{"key": "WEB-312"}],
        "subtasks-to-wait": [{"key": "WEB-313"}],
    }
    line = by_step({**CLOSING, "steps": [step]})["jira"]
    assert "закрыть подзадачи процесса: WEB-312" in line
    assert "дождаться удаления подзадач процесса: WEB-313" in line


def test_a_passed_step_says_nothing_beyond_its_line():
    """Details appear only on the failed step - the core purpose of the compact summary."""
    for row in brief.lines(CLOSING, "task-close"):
        assert not row.startswith(brief.INDENT)


def test_a_failed_step_brings_its_message_and_its_jobs():
    report = {
        **CLOSING,
        "ok": False,
        "stopped-at": "pipeline",
        "steps": CLOSING["steps"][:2]
        + [
            {
                "step": "pipeline",
                "status": "failed",
                "pipeline": {"id": 172700, "status": "failed"},
                "jobs": {"total": 3},
                "message": "пайплайн 172700 у головы 4f59c76c в состоянии \"failed\"",
                "failed-jobs": [
                    {
                        "name": "deploy-preview",
                        "stage": "deploy",
                        "failure-reason": "script_failure",
                        "url": "https://git.example.com/acme/web/-/jobs/900910",
                        "log-tail": ["ERROR: Job failed"],
                    }
                ],
            }
        ],
        "next": "разобраться с шагом pipeline",
    }
    rows = brief.lines(report, "task-close")
    assert any(row.startswith("pipeline failed") for row in rows)
    details = [row for row in rows if row.startswith(brief.INDENT)]
    assert len(details) == 2
    assert "в состоянии" in details[0]
    assert "джоба deploy-preview (deploy): script_failure" in details[1]
    # The log tail is omitted from the summary because it is long and lives in JSON.
    assert not any("ERROR: Job failed" in row for row in rows)
    assert "итог: остановлено на шаге pipeline" in rows


def test_an_expired_wait_reads_as_a_wait_and_not_as_a_red_pipeline():
    """The summary line uses the same `timeout` status word as the report."""
    report = {
        **CLOSING,
        "ok": False,
        "stopped-at": "pipeline",
        "steps": [
            {
                "step": "pipeline",
                "status": "timeout",
                "pipeline": {"id": 172762, "status": "running"},
                "jobs": {"total": 14},
                "message": "предел ожидания 2700 с исчерпан, пайплайн 172762 ещё идёт",
            }
        ],
    }
    rows = brief.lines(report, "task-close")
    assert rows[1].startswith("pipeline timeout ")
    assert "конвейер 172762 running" in rows[1]
    assert rows[2] == brief.INDENT + "предел ожидания 2700 с исчерпан, пайплайн 172762 ещё идёт"


def test_a_step_without_numbers_falls_back_to_its_own_message():
    report = {
        "ok": False,
        "mode": "dry-run",
        "branch": "chore/заметки",
        "target": "master",
        "steps": [
            {"step": "issue", "status": "skip", "message": "ветка chore/заметки ведётся без задачи"},
            {
                "step": "mr",
                "status": "blocked",
                "message": "ветка не запушена – push сделает --apply",
            },
        ],
        "stopped-at": "mr",
    }
    rows = brief.lines(report, "mr-create")
    assert rows[0] == "mr-create · chore/заметки -> master · сухой прогон"
    assert rows[1].startswith("issue    skip") and "без задачи" in rows[1]
    # A failed step includes its full message on the same line, with no second line.
    assert rows[2].startswith("mr       blocked") and "push сделает --apply" in rows[2]
    assert [row for row in rows if row.startswith(brief.INDENT)] == []


def test_a_long_title_is_cut_and_the_line_stays_one_line():
    report = {
        "ok": True,
        "mode": "dry-run",
        "issue": "WEB-225",
        "steps": [
            {
                "step": "issue",
                "status": "ok",
                "issue": {
                    "key": "WEB-225",
                    "summary": "Рефакторинг по ревью кода за 06-09.09.2026 " * 3,
                    "status": "Готово",
                },
                "message": "длинное сообщение\nв две строки",
            }
        ],
    }
    rows = brief.lines(report, "task-close")
    assert len(rows[1]) < 100 and rows[1].endswith("...\" – Готово")
    assert "\n" not in "".join(rows)


def test_a_report_without_steps_says_the_verdict_and_the_few_facts():
    report = {
        "ok": True,
        "mode": "apply",
        "status": "created",
        "message": "задача WEB-227 заведена",
        "issue": "WEB-227",
        "url": "https://issues.example.com/browse/WEB-227",
        "created": {"key": "WEB-227", "status": "Открыта"},
        "report-file": "D:\\tmp\\issue.json",
    }
    rows = brief.lines(report, "issue-create")
    assert rows[0] == "issue-create · ok · выполнение"
    assert "состояние: created" in rows and "сообщение: задача WEB-227 заведена" in rows
    assert "задача: WEB-227" in rows
    assert "адрес: https://issues.example.com/browse/WEB-227" in rows
    assert rows[-1] == "отчёт: D:\\tmp\\issue.json"


def test_a_refusal_is_a_line_too():
    rows = brief.lines({"ok": False, "error": "нет встроенного профиля \"нет-такого\""}, "profile")
    assert rows[0] == "profile · не ok"
    assert rows[1].startswith("ошибка: нет встроенного профиля")


# -- compact MCP tool response ----------------------------------------------

# Environment profile and project settings in the exact shape returned by\nprocedure reports:
# this payload was previously repeated on every MCP call.
PROFILE_CARD = {
    "name": "example",
    "title": "прикладного контура: Jira issues.example.com, GitLab git.example.com, Confluence wiki.example.com",
    "source": "встроенный профиль example (свой контур – --profile <файл.toml>)",
    "path": "",
    "projects": ["WEB", "APP", "SA", "STL", "LIBEXT"],
    "stages": {"2026.1": "200053", "2026.2": "200054"},
}
PROJECT_CARD = {
    "key": "WEB",
    "described": True,
    "jira-id": 10200,
    "done-status": ["Готово"],
    "gitlab-project": "acme/web",
    "target": "master",
    "confluence-space": "DOCS",
    "issue-type-id": "10001",
    "stage": "2026.2",
    "document-template": "200100",
}


def full_closing(**changes) -> dict:
    """Close report shaped like a live run: profile, project, cards, and job summary."""
    steps = [dict(step) for step in CLOSING["steps"]]
    steps[0]["project"] = PROJECT_CARD
    steps[2]["jobs"] = {
        "total": 3,
        "failed": [],
        "failed-allowed": [],
        "running": [],
        "ok": True,
        "names": ["code-lint", "build-app", "deploy-preview"],
    }
    steps[1]["branch"] = {"local-sha": "4f59c76c" * 5, "remote-sha": "4f59c76c" * 5, "pushed": True}
    report = {
        **CLOSING,
        "profile": PROFILE_CARD,
        "project": PROJECT_CARD,
        "branch-source": "шаблон проекта",
        "repo": "C:/Users/me/work/acme-web",
        "started": "2026-09-13T21:04:11+03:00",
        "steps": steps,
        "summary": [f"{step['step']}: {step['status']} – {step['message']}" for step in steps],
    }
    report.update(changes)
    return report


def test_the_procedure_answer_names_the_contour_once_and_each_step_by_its_facts():
    import json

    report = full_closing()
    answer = brief.procedure_answer(report, "task-close")

    assert answer["contour"] == PROFILE_CARD["source"]
    assert "profile" not in answer and "project" not in answer and "summary" not in answer
    assert (answer["ok"], answer["mode"], answer["issue"]) == (True, "apply", "WEB-221")
    rows = {row["step"]: row for row in answer["steps"]}
    assert rows["mr"] == {
        "step": "mr",
        "status": "ok",
        "fact": "MR !424 opened https://git.example.com/acme/web/-/merge_requests/424",
    }
    assert rows["merge"]["fact"] == "merge-коммит 0533a11e в master; конвейер master 172610 success"
    assert answer["next"] == CLOSING["next"]
    # Verify quantitatively: the compact response is significantly smaller than the\nfull report
    # it was built from.
    full, short = (len(json.dumps(item, ensure_ascii=False)) for item in (report, answer))
    assert short * 2 < full, (short, full)


def test_poll_failures_of_a_passed_step_show_in_the_cli_summary_and_the_mcp_answer():
    """Network resilience is demonstrated when a step succeeds despite polling\\nerrors - those
    errors must not be dropped from compact CLI output or MCP responses.
    """
    report = {
        "ok": True, "mode": "apply", "issue": "WEB-221",
        "steps": [
            {
                "step": "pipeline", "status": "ok",
                "pipeline": {"id": 172614, "status": "success"},
                "poll-failures": {"total": 2, "max-consecutive": 1},
                "message": "пайплайн 172614 зелёный",
            },
        ],
    }
    rows = brief.lines(report, "task-close")
    assert any("сбоев опроса: 2" in row for row in rows)

    answer = brief.procedure_answer(report, "task-close")
    assert answer["steps"][0]["poll-failures"] == {"total": 2, "max-consecutive": 1}


def test_target_jobs_error_of_a_passed_merge_step_shows_in_the_cli_summary_and_the_mcp_answer():
    """The `merge` step stays `ok` (the merge happened) even if target-branch pipeline\\njobs fail
    to load afterward; compact outputs must still surface this instead of\\nhiding it inside
    the full JSON.
    """
    report = {
        "ok": True, "mode": "apply", "issue": "WEB-221",
        "steps": [
            {
                "step": "merge", "status": "ok",
                "merge-commit": "abc12345",
                "target-pipeline": {"id": 172614, "status": "running"},
                "target-jobs-error": "джобы не прочитаны",
                "message": "слито в master, merge-коммит abc12345",
            },
        ],
    }
    rows = brief.lines(report, "task-close")
    assert any("джобы целевой ветки: джобы не прочитаны" in row for row in rows)

    answer = brief.procedure_answer(report, "task-close")
    assert answer["steps"][0]["target-jobs-error"] == "джобы не прочитаны"


def test_a_failed_post_check_of_a_passed_merge_step_shows_in_the_cli_summary_and_the_mcp_answer():
    """Mirrors `test_access_denied_after_merge_also_marks_the_check_unchecked_not_failed`\\nin
    `tests/test_taskclose.py` (403 while checking the target-branch pipeline AFTER\\nmerge):
    `merge` stays `ok` (merge is a fact), while `post-check.ok` is `false`.\\nCompact forms
    must preserve `fact` ("merge-commit ...") so agents closing tasks\\nsee that
    verification did NOT run rather than burying it in full JSON.
    """
    report = {
        "ok": True, "mode": "apply", "issue": "WEB-221",
        "steps": [
            {
                "step": "merge", "status": "ok",
                "merge-commit": "ffffffff",
                "post-check": {
                    "ok": False,
                    "reason": "нет прав: конвейеры коммита ffffffff (HTTP 403)",
                },
                "message": (
                    "слито в master, merge-коммит ffffffff; последующая проверка НЕ "
                    "выполнена: нет прав: конвейеры коммита ffffffff (HTTP 403)"
                ),
            },
        ],
    }
    rows = brief.lines(report, "task-close")
    assert any(
        "проверка после слияния: нет прав: конвейеры коммита ffffffff (HTTP 403)" in row
        for row in rows
    )

    answer = brief.procedure_answer(report, "task-close")
    assert answer["steps"][0]["post-check"] == {
        "ok": False, "reason": "нет прав: конвейеры коммита ffffffff (HTTP 403)",
    }


def test_a_passed_post_check_does_not_show_up_in_the_cli_summary_or_the_mcp_answer():
    """Negative control: `post-check.ok = true` (the normal case) must not add an\\nextra line in
    either CLI output or MCP responses.
    """
    report = {
        "ok": True, "mode": "apply", "issue": "WEB-221",
        "steps": [
            {
                "step": "merge", "status": "ok",
                "merge-commit": "abc12345",
                "post-check": {"ok": True},
                "message": "слито в master, merge-коммит abc12345",
            },
        ],
    }
    rows = brief.lines(report, "task-close")
    assert not any("проверка после слияния" in row for row in rows)

    answer = brief.procedure_answer(report, "task-close")
    assert "post-check" not in answer["steps"][0]


def test_server_errors_of_poll_failures_show_up_too():
    """5xx responses are tracked separately in `server-errors` - compact forms must\\npreserve this
    count just like network errors (adjacent test).
    """
    report = {
        "ok": True, "mode": "apply", "issue": "WEB-221",
        "steps": [
            {
                "step": "pipeline", "status": "ok",
                "pipeline": {"id": 172614, "status": "success"},
                "poll-failures": {"total": 0, "max-consecutive": 0, "server-errors": 7},
                "message": "пайплайн 172614 зелёный",
            },
        ],
    }
    rows = brief.lines(report, "task-close")
    assert any("ответов сервера 5xx: 7" in row for row in rows)

    answer = brief.procedure_answer(report, "task-close")
    assert answer["steps"][0]["poll-failures"]["server-errors"] == 7


def test_a_stopped_step_keeps_its_message_and_its_jobs_without_the_log():
    failed = {
        "step": "pipeline",
        "status": "failed",
        "pipeline": {"id": 172700, "status": "failed"},
        "jobs": {"total": 3},
        "message": "пайплайн 172700 у головы 4f59c76c в состоянии \"failed\"",
        "failed-jobs": [
            {
                "id": 900910,
                "name": "deploy-preview",
                "stage": "deploy",
                "failure-reason": "script_failure",
                "url": "https://git.example.com/acme/web/-/jobs/900910",
                "log-tail": ["ERROR: Job failed"] * 30,
            }
        ],
    }
    report = full_closing(
        ok=False, steps=CLOSING["steps"][:2] + [failed], **{"stopped-at": "pipeline"}
    )
    answer = brief.procedure_answer(report, "task-close")
    row = answer["steps"][-1]
    assert row["message"] == failed["message"] and row["fact"] == "конвейер 172700 failed, джоб 3"
    assert row["failed-jobs"] == [
        {
            "id": 900910,
            "name": "deploy-preview",
            "stage": "deploy",
            "reason": "script_failure",
            "url": "https://git.example.com/acme/web/-/jobs/900910",
        }
    ]
    assert answer["stopped-at"] == "pipeline" and answer["ok"] is False


def test_the_exit_code_of_the_core_survives_every_brief_answer():
    """Core CLI contract: the subcommand exit code is taken from `exit-code`."""
    for compact in (
        brief.procedure_answer, brief.page_answer, brief.publish_answer, brief.ci_jobs_answer,
        brief.ci_registry_answer,
        brief.issue_answer, brief.transitions_answer, brief.update_answer, brief.comment_answer,
        brief.create_answer,
        brief.mr_update_answer, brief.doc_pull_answer, brief.doc_journal_answer,
        brief.doc_cp_answer, brief.doc_check_answer,
    ):
        for report in (
            {"ok": False, "exit-code": 2, "steps": [], "error": "сбой"},
            {"ok": True, "exit-code": 0, "steps": []},
        ):
            answer = compact(report, "команда")
            assert answer["ok"] is report["ok"] and answer["exit-code"] == report["exit-code"]


def test_the_page_answer_counts_the_headings_and_keeps_what_was_read():
    report = {
        "ok": True,
        "id": "200156",
        "title": "Описание задачи",
        "space": "DOCS",
        "version": 4,
        "version-by": "alice",
        "parent": "200100",
        "base-version": 4,
        "url": "https://wiki.example.com/pages/viewpage.action?pageId=200156",
        "length": 5080,
        "headings": [{"level": 1, "text": "Оглавление"}, {"level": 2, "text": "1.1. Причины"}],
        "typography": {"ok": True, "problems": [], "warnings": ["многоточие одним символом"]},
        "via": "",
        "storage": "<h1>Оглавление</h1>",
        "storage-truncated": True,
    }
    answer = brief.page_answer(report, "confluence-get")
    assert answer["headings-count"] == 2 and "headings" not in answer
    assert answer["typography"] == {"warnings": ["многоточие одним символом"]}
    assert answer["storage"] == "<h1>Оглавление</h1>" and answer["storage-truncated"] is True
    assert "version-by" not in answer and "via" not in answer
    # Failure responses are already short: the raw server response body is omitted\nfrom the
    # compact response.
    refusal = {
        "ok": False, "page": "999", "status": 404, "url": "u", "body": "x" * 600, "error": "нет"
    }
    assert brief.page_answer(refusal, "confluence-get") == {
        "ok": False, "page": "999", "status": 404, "url": "u", "error": "нет"
    }


def test_the_template_answer_keeps_its_name_and_the_listing_stays_whole():
    template = {
        "ok": True,
        "template": "10020",
        "name": "Описание задачи",
        "description": "Заполняется перед передачей задачи на тестирование.",
        "type": "page",
        "space": "DOCS",
        "labels": [],
        "url": "https://wiki.example.com/pages/templates2/viewpagetemplate.action?entityId=10020",
        "length": 5080,
        "headings": [{"level": 1, "text": "Оглавление"}],
        "typography": {"ok": True, "problems": [], "warnings": [], "unknown-entities": []},
        "via": "",
        "out": "шаблон.xml",
    }
    assert brief.page_answer(template, "confluence-template") == {
        "ok": True,
        "template": "10020",
        "name": "Описание задачи",
        "description": "Заполняется перед передачей задачи на тестирование.",
        "space": "DOCS",
        "url": "https://wiki.example.com/pages/templates2/viewpagetemplate.action?entityId=10020",
        "length": 5080,
        "headings-count": 1,
        "out": "шаблон.xml",
    }
    # Template list is already concise: id, name, and description are the exact fields\ncallers
    # need.
    listing = {
        "ok": True,
        "space": "TEST",
        "count": 1,
        "truncated": False,
        "templates": [{"template": "10020", "name": "Описание задачи"}],
        "url": "https://wiki.example.com/pages/templates2/listpagetemplates.action?key=TEST",
    }
    assert brief.page_answer(listing, "confluence-template") == listing


def test_the_publish_answer_is_the_verdict_the_versions_the_check_and_the_link():
    report = {
        "ok": True,
        "mode": "apply",
        "file": "page.xml",
        "length": 5120,
        "headings": [{"level": 1, "text": f"Раздел {number}"} for number in range(24)],
        "typography": {"ok": True, "problems": [], "warnings": [], "unknown-entities": []},
        "space": "DOCS",
        "page": {
            "id": "200236", "title": "WEB-236 Разнесение", "space": "DOCS",
            "version": 5, "version-by": "alice", "parent": "200053", "url": "новый",
        },
        "title": "WEB-236 Разнесение",
        "base-version": 4,
        "current": {
            "id": "200236", "title": "WEB-236 Разнесение", "version": 4, "url": "старый"
        },
        "own-page": True,
        "own-page-reason": "issue-key",
        "title-issue-key": "WEB-236",
        "result": {
            "id": "200236", "title": "WEB-236 Разнесение", "version": 5, "url": "новый"
        },
        "stored-length": 5211,
        "compare": {"same": True, "normalized": False, "notes": ["storage длиннее на 91 символ"]},
        "note": "storage длиннее отправленного на 91 символ",
        "normalized-by-server": False,
    }
    answer = brief.publish_answer(report, "confluence-publish")
    assert answer == {
        "ok": True,
        "mode": "apply",
        # Page is returned as a compact card like `doc-new` (`page.id` and `page.url`);\nversion
        # author and parent remain in `full`.
        "page": {"id": "200236", "title": "WEB-236 Разнесение", "version": 5, "url": "новый"},
        "title": "WEB-236 Разнесение",
        "version": 5,
        "version-before": 4,
        "url": "новый",
        "headings-count": 24,
        "compare": {"same": True, "normalized": False},
        "base-version": 4,
        "own-page": True,
        "own-page-reason": "issue-key",
    }
    refused = brief.publish_answer(
        {
            **report,
            "ok": False,
            "page": report["current"],
            "result": None,
            "compare": None,
            "base-version-mismatch": {"expected": 3, "actual": 4},
            "error": "страница 200236 на сервере версии 4, а файл готовился от версии 3",
        },
        "confluence-publish",
    )
    assert refused["base-version-mismatch"] == {"expected": 3, "actual": 4}
    assert refused["version"] == 4 and refused["url"] == "старый" and "error" in refused
    assert refused["page"] == {
        "id": "200236", "title": "WEB-236 Разнесение", "version": 4, "url": "старый"
    }
    # Legacy report format (string version number, card under `result`) produces the\nsame
    # compact card.
    legacy = brief.publish_answer({**report, "page": "200236"}, "confluence-publish")
    assert legacy["page"] == answer["page"]


def test_a_draft_mr_is_named_in_the_step_line():
    report = {
        **CLOSING,
        "steps": [
            {
                "step": "mr",
                "status": "done",
                "merge-request": {
                    "iid": 470, "state": "opened", "draft": True, "url": "https://g/470"
                },
            }
        ],
    }
    row = brief.lines(report, "mr-create")[1]
    assert row == "mr       done     MR !470 opened черновик https://g/470"


# -- ci-jobs: compact response ----------------------------------------------\n\n`ci-jobs` has no `steps` (it is a single read command), so its summary uses one\nline per pipeline (status and verdict text, matching JSON `message`), followed by\none line per job. Fixtures are trimmed to fields read by the summary (full\nreports also include `project`, `branch`, etc.).

CI_JOBS_RUNNING = {
    "ok": True,
    "pipeline": {"id": 172614, "status": "running"},
    "jobs": [
        {"id": 900909, "name": "code-lint", "status": "success", "duration": 12.3},
        {"id": 900910, "name": "Test:flow", "status": "running", "duration": None},
    ],
    "summary": {"total": 2, "failed": [], "failed-allowed": [], "running": [], "ok": False},
    "verdict": "джобы ещё идут: Test:flow",
    "message": "пайплайн 172614: running; джобы ещё идут: Test:flow",
    "failed-only": False,
}

CI_JOBS_GREEN = {
    "ok": True,
    "pipeline": {"id": 172605, "status": "success"},
    "jobs": [
        {"id": 900909, "name": "code-lint", "status": "success", "duration": 12.3},
        {"id": 900911, "name": "Test:flow", "status": "success", "duration": 245.0},
    ],
    "summary": {"total": 2, "failed": [], "failed-allowed": [], "running": [], "ok": True},
    "verdict": "",
    "message": "пайплайн 172605: success",
    "failed-only": False,
}

CI_JOBS_FAILED = {
    "ok": True,
    "pipeline": {"id": 172614, "status": "failed"},
    "jobs": [
        {"id": 900909, "name": "code-lint", "status": "success", "duration": 12.3},
        {
            "id": 900910, "name": "Test:flow", "status": "failed", "duration": 128.0,
            "failure-reason": "script_failure",
        },
    ],
    "summary": {
        "total": 2, "failed": [{"id": 900910, "name": "Test:flow"}], "failed-allowed": [],
        "running": [], "ok": False,
    },
    "verdict": "упали джобы – Test:flow (test): script_failure",
    "message": "пайплайн 172614: failed; упали джобы – Test:flow (test): script_failure",
    "failed-only": False,
}


def test_ci_jobs_brief_names_the_pipeline_and_one_line_per_job():
    """Header shows only "pipeline N: status", WITHOUT the verdict (which would\\nduplicate the job
    names listed on the lines below - each job is named once).
    """
    lines = brief.lines(CI_JOBS_RUNNING, "ci-jobs")
    assert lines[0] == "ci-jobs · пайплайн 172614: running"
    assert "code-lint – success – 12с" in lines
    assert "Test:flow – running – ?" in lines
    # Each job takes exactly one line, and its name appears nowhere else.
    job_rows = lines[1:]
    assert sum(1 for row in job_rows if row.startswith("code-lint")) == 1
    assert sum(1 for row in job_rows if row.startswith("Test:flow")) == 1
    assert "Test:flow" not in lines[0]


def test_ci_jobs_brief_of_a_green_pipeline():
    lines = brief.lines(CI_JOBS_GREEN, "ci-jobs")
    assert lines[0] == "ci-jobs · пайплайн 172605: success"
    assert "code-lint – success – 12с" in lines
    assert "Test:flow – success – 245с" in lines


def test_ci_jobs_brief_of_a_failed_pipeline_names_the_job_id_for_ci_trace():
    lines = brief.lines(CI_JOBS_FAILED, "ci-jobs")
    job_rows = lines[1:]
    failed_rows = [row for row in job_rows if row.startswith("Test:flow")]
    assert len(failed_rows) == 1
    assert failed_rows[0] == "Test:flow – failed – 128с – ci-trace --job 900910"


def test_ci_jobs_brief_of_a_refusal_falls_back_to_the_plain_form():
    refusal = {"ok": False, "error": "пайплайн 999 не найден"}
    lines = brief.lines(refusal, "ci-jobs")
    assert any("не найден" in line for line in lines)


def test_ci_jobs_brief_of_an_empty_pipeline_says_so():
    empty = {**CI_JOBS_GREEN, "jobs": [], "message": "пайплайн 172605: success"}
    lines = brief.lines(empty, "ci-jobs")
    assert "джоб нет" in lines[1]


# -- ci-jobs: compact MCP tool response -------------------------------------


def test_ci_jobs_answer_keeps_the_pipeline_and_short_job_cards():
    answer = brief.ci_jobs_answer(CI_JOBS_FAILED, "ci-jobs")
    assert answer["pipeline"] == {"id": 172614, "status": "failed"}
    assert [job["name"] for job in answer["jobs"]] == ["code-lint", "Test:flow"]
    assert answer["jobs"][1] == {
        "id": 900910, "name": "Test:flow", "status": "failed", "duration": 128.0,
        "failure-reason": "script_failure",
    }
    # A job with no failure reason (did not fail) omits the field instead of emitting\n`null`.
    assert answer["jobs"][0] == {"id": 900909, "name": "code-lint", "status": "success", "duration": 12.3}
    assert answer["message"] == CI_JOBS_FAILED["message"]
    # `verdict` is omitted from the response: `message` already includes it in text\n(see
    # `gitlabread.ci_jobs`), and job cards name the failed job; a separate field\nwould
    # duplicate both.
    assert "verdict" not in answer
    # Full job cards (`stage`, `url`, `allow-failure`), `summary`, and metadata
    # fields\n(`project`, `branch-source`, ...) remain in `full` and are omitted from
    # the\ncompact response.
    assert "summary" not in answer and "project" not in answer and "count" not in answer


def test_ci_jobs_answer_drops_the_empty_duration_of_a_running_job():
    answer = brief.ci_jobs_answer(CI_JOBS_RUNNING, "ci-jobs")
    running_job = answer["jobs"][1]
    assert running_job == {"id": 900910, "name": "Test:flow", "status": "running"}
    assert "duration" not in running_job and "failure-reason" not in running_job


def test_ci_jobs_answer_of_a_refusal_is_short():
    refusal = {"ok": False, "error": "пайплайн 999 не найден", "project": "acme/web"}
    assert brief.ci_jobs_answer(refusal, "ci-jobs") == {"ok": False, "error": "пайплайн 999 не найден"}


def test_ci_jobs_answer_survives_the_core_exit_code():
    for report in (
        {"ok": False, "exit-code": 2, "error": "сбой"},
        {"ok": True, "exit-code": 0, "pipeline": {"id": 1, "status": "success"}, "jobs": []},
    ):
        answer = brief.ci_jobs_answer(report, "ci-jobs")
        assert answer["ok"] is report["ok"] and answer["exit-code"] == report["exit-code"]


# -- compact issue remote-links ---------------------------------------------\n\nIssues with multiple MRs can return 15+ `remote-links` cards (commits mixed\nwith MRs) totaling 3-4k chars even when only the status was requested. This\nfixture models that exact scenario: commits, two MRs, and a page.

REMOTE_LINKS_MIX = (
    [
        {
            "title": "Страница проекта",
            "url": "https://wiki.example.com/pages/viewpage.action?pageId=200100",
            "relationship": "mentioned in",
            "application": "Confluence",
        },
    ]
    + [
        {
            "title": f"WEB-236 Разнесение объектов сайта по пакетам подсистем (!{iid})",
            "url": f"https://git.example.com/acme/web/-/merge_requests/{iid}",
            "relationship": "mentioned on",
            "application": None,
        }
        for iid in (463, 465)
    ]
    + [
        {
            "title": f"{n:07x}",
            "url": f"https://git.example.com/acme/web/-/commit/{n:040x}",
            "relationship": "mentioned on",
            "application": None,
        }
        for n in range(12)
    ]
)


def test_remote_links_brief_counts_by_kind_and_lists_only_mr_and_confluence():
    summary = brief.remote_links_brief(REMOTE_LINKS_MIX)
    assert summary["total"] == 15
    assert summary["by-kind"] == {"confluence": 1, "mr": 2, "other": 12}
    assert [item["url"] for item in summary["mr"]] == [
        "https://git.example.com/acme/web/-/merge_requests/463",
        "https://git.example.com/acme/web/-/merge_requests/465",
    ]
    assert summary["confluence"] == [
        {
            "title": "Страница проекта",
            "url": "https://wiki.example.com/pages/viewpage.action?pageId=200100",
        }
    ]
    # "Other" links (commits) are not listed individually - only counted in `by-kind`.
    assert "other" not in summary


def test_remote_links_brief_of_an_empty_list_has_no_kinds():
    assert brief.remote_links_brief([]) == {"total": 0, "by-kind": {}}
    assert brief.remote_links_brief(None) == {"total": 0, "by-kind": {}}


def test_issue_answer_summarizes_remote_links_and_keeps_everything_else():
    """Only `remote-links` were trimmed - all other fields (summary, status,
    subtasks,\\ndescription) pass through unchanged in the compact response.
    """
    report = {
        "ok": True,
        "issue": "WEB-236",
        "summary": "Разнесение объектов сайта по пакетам подсистем",
        "status": "В работе",
        "type": "Задача",
        "labels": ["important"],
        "subtasks": [],
        "description": "Что сделать...",
        "description-length": 15,
        "remote-links": REMOTE_LINKS_MIX,
    }
    import json

    answer = brief.issue_answer(report, "issue-get")
    assert answer["remote-links"] == brief.remote_links_brief(REMOTE_LINKS_MIX)
    assert set(answer) == set(report)
    for key, value in report.items():
        if key != "remote-links":
            assert answer[key] == value
    full_len = len(json.dumps(report, ensure_ascii=False))
    short_len = len(json.dumps(answer, ensure_ascii=False))
    assert short_len < full_len


def test_issue_answer_without_remote_links_is_unchanged():
    """Error responses (e.g., issue not found) have no `remote-links` and are left\\nuntouched."""
    report = {"ok": False, "issue": "WEB-9999", "error": "нет в Jira"}
    assert brief.issue_answer(report, "issue-get") == report


def test_issue_answer_survives_the_core_exit_code():
    for report in (
        {"ok": False, "exit-code": 2, "error": "сбой"},
        {"ok": True, "exit-code": 0, "issue": "WEB-1"},
    ):
        answer = brief.issue_answer(report, "issue-get")
        assert answer["ok"] is report["ok"] and answer["exit-code"] == report["exit-code"]


def test_a_plain_report_shows_the_remote_links_summary_not_the_full_list():
    report = {"ok": True, "issue": "WEB-236", "remote-links": REMOTE_LINKS_MIX}
    text = brief.text(report, "issue-get")
    assert "ссылки: 15 всего" in text
    assert "confluence 1" in text and "mr 2" in text and "other 12" in text
    assert "463" in text and "465" in text
    # "Other" links (commits) are not listed individually - no `/-/commit/` URL is\nexposed.
    assert "/-/commit/" not in text


def test_a_plain_report_without_remote_links_says_nothing_about_them():
    assert "ссылки:" not in brief.text({"ok": True, "issue": "WEB-1"}, "issue-get")


def test_issue_answer_collapses_custom_fields_and_keeps_editmeta():
    report = {
        "ok": True,
        "issue": "APP-18768",
        "summary": "Задача",
        "remote-links": REMOTE_LINKS_MIX,
        "custom-fields": {
            "customfield_10072": {"name": "Плановые трудозатраты, дни", "value": 5.0},
            "customfield_10021": {"name": "Команда", "value": "Платформа"},
        },
        "editmeta": [
            {
                "id": "customfield_10072",
                "name": "Плановые трудозатраты, дни",
                "required": False,
                "settable": True,
                "operations": ["set"],
                "type": "number",
                "allowed-count": 0,
            }
        ],
    }
    answer = brief.issue_answer(report, "issue-get")
    assert "custom-fields" not in answer
    assert answer["custom-fields-count"] == 2
    assert answer["editmeta"] == report["editmeta"]

    text = brief.text(report, "issue-get")
    assert "пользовательские поля: 2" in text
    assert "экран редактирования: 1 (записываемых: 1)" in text


def test_task_close_does_not_read_or_print_remote_links():
    """Negative control: even if the issue step carried remote-links (as issue-get does -
    tests/test_taskclose.py:389 separately checks that the procedure never reads them, while
    this test verifies brief forms omit them even if received), task-close never prints them
    in either the issue step report or CLI/MCP brief forms. Unlike issue-get, the procedure
    has no renderer for this field.
    """
    report = full_closing()
    issue_step = next(step for step in report["steps"] if step["step"] == "issue")
    issue_step["remote-links"] = REMOTE_LINKS_MIX

    answer = brief.procedure_answer(report, "task-close")
    issue_row = next(row for row in answer["steps"] if row["step"] == "issue")
    assert "remote-links" not in issue_row
    assert "ссылки:" not in brief.text(report, "task-close")


# -- write commands: brief answer and summary -----------------------------------
#
# Reports below are captured from command runs against the Jira stub (tests/jira_process) across
# issue-update transitions; for UPDATED, the transition cleared the second screen field so the
# kept annotation appears for both values.

MR_URL = "https://git.example.com/acme/web/-/merge_requests/590"
LOST_FIELD_WARNING = (
    "после перехода 121 пусты поля экрана: Ссылка на merge request – их сбрасывает сам процесс "
    "(постфункция перехода) либо поле не хранится в задаче; это настройка процесса у "
    "администратора Jira"
)

UPDATED = {
    "ok": True,
    "mode": "apply",
    "profile": "example",
    "source": "встроенный профиль example (свой контур – --profile <файл.toml>)",
    "issue": "WEB-400",
    "current": {
        "key": "WEB-400", "summary": "Список пользователей админки", "status": "Разработка",
        "status-id": "10101", "type": "Задача",
    },
    "changes": {},
    "transition": {"id": "121", "name": "На аудит", "to": "Аудит"},
    "transition-fields": [
        {"id": "customfield_10900", "name": "Порядок выкладки", "sent": "11002 Не требуется",
         "kept": True},
        {"id": "customfield_10700", "name": "Ссылка на merge request", "sent": MR_URL,
         "kept": False},
    ],
    "saved": {
        "key": "WEB-400", "summary": "Список пользователей админки", "status": "Аудит",
        "status-id": "10102", "type": "Задача",
    },
    "status-change": {"from": "Разработка", "to": "Аудит", "already": False},
    "warning": LOST_FIELD_WARNING,
    "status": "updated",
    "message": f"статус \"Разработка\" → \"Аудит\" (перечитано). ВНИМАНИЕ: {LOST_FIELD_WARNING}",
}

WIPED_RESOLUTION = {
    **{key: value for key, value in UPDATED.items() if key != "transition-fields"},
    "current": {**UPDATED["current"], "status": "Продуктив", "status-id": "10303"},
    "transition": {"id": "181", "name": "Успешно запущена", "to": "На закрытие"},
    "resolution": {
        "sent": "1 Готово",
        "picked": [{
            "name": "Готово", "namesakes": ["1", "10602"], "chosen": "1",
            "source": "values процесса \"Standard Workflow\"",
        }],
        "stored": None,
        "kept": False,
    },
    "status-change": {"from": "Продуктив", "to": "На закрытие", "already": False},
    "warning": (
        "решение 1 Готово не сохранилось после перехода 181: в задаче решения нет – его "
        "сбрасывает сам процесс (постфункция перехода); это настройка процесса у администратора "
        "Jira, команда ее не лечит"
    ),
    "message": "статус \"Продуктив\" → \"На закрытие\" (перечитано). ВНИМАНИЕ: решение ...",
}

PLANNED = {
    "ok": True,
    "mode": "dry-run",
    "profile": "example",
    "source": "фикстуры тестов",
    "issue": "WEB-35",
    "current": {"key": "WEB-35", "summary": "Тема", "status": "Сделать", "status-id": "10700",
                "type": "Задача"},
    "changes": {},
    "transition": {"id": "121", "name": "На аудит", "to": "Аудит"},
    "transition-required": ["Порядок выкладки"],
    "missing-fields": [{
        "id": "customfield_10900", "name": "Порядок выкладки", "status": "Аудит",
        "allowed": ["12602 До обновления", "11000 Сразу после обновления", "11001 Отложенное",
                    "11002 Не требуется"],
        "allowed-total": 4,
    }],
    "rerun-keys": "--fields \"Порядок выкладки=<значение>\"",
    "status": "planned",
    "message": (
        "задача WEB-35: перевести статус \"Сделать\" → \"Аудит\" переходом 121; экран "
        "перехода отмечает обязательными: Порядок выкладки – без значения их ставит процесс "
        "либо отказывает сервер; назвать значения – --fields \"Порядок выкладки=<значение>\""
    ),
    "needs": "--apply",
}

ALREADY_THERE = {
    "ok": True,
    "mode": "apply",
    "profile": "example",
    "source": "фикстуры тестов",
    "issue": "WEB-400",
    "current": {"key": "WEB-400", "summary": "Тема", "status": "Аудит", "status-id": "10102",
                "type": "Задача"},
    "changes": {},
    "status-change": {"from": "Аудит", "to": "Аудит", "already": True},
    "warning": (
        "поля экрана перехода (--fields) не отправлены: задача уже в статусе \"Аудит\", "
        "перехода нет"
    ),
    "status": "skip",
    "message": "задача WEB-400: статус уже \"Аудит\"",
}


def test_the_update_answer_names_the_status_change_and_the_kept_marks():
    answer = brief.update_answer(UPDATED, "issue-update")

    assert answer == {
        "ok": True,
        "mode": "apply",
        "issue": "WEB-400",
        "status": "updated",
        "status-change": {"from": "Разработка", "to": "Аудит"},
        "transition-fields": [
            {"name": "Порядок выкладки", "sent": "11002 Не требуется", "kept": True},
            {"name": "Ссылка на merge request", "sent": MR_URL, "kept": False},
        ],
        "warning": LOST_FIELD_WARNING,
    }


def test_the_update_answer_names_what_is_left_of_a_wiped_resolution():
    answer = brief.update_answer(WIPED_RESOLUTION, "issue-update")

    assert answer["resolution"] == {"sent": "1 Готово", "kept": False, "stored": None}
    assert answer["status-change"] == {"from": "Продуктив", "to": "На закрытие"}
    assert "transition-fields" not in answer and "transition" not in answer


def test_the_update_answer_of_a_plan_is_the_message_and_the_allowed_values():
    """The plan names the transition, fields, and retry key in prose, without listing allowed
    values.
    """
    answer = brief.update_answer(PLANNED, "issue-update")

    assert set(answer) == {"ok", "mode", "issue", "status", "message", "needs", "missing-fields"}
    assert answer["missing-fields"] == PLANNED["missing-fields"]


def test_the_update_answer_of_a_status_already_there_says_it_once():
    answer = brief.update_answer(ALREADY_THERE, "issue-update")

    assert answer["status-change"] == {"from": "Аудит", "to": "Аудит", "already": True}
    assert "message" not in answer and answer["warning"] == ALREADY_THERE["warning"]


def test_the_update_answer_of_a_refusal_is_the_whole_report():
    refusal = {
        key: value for key, value in PLANNED.items() if key not in ("status", "message", "needs")
    }
    refusal.update(
        ok=False,
        mode="apply",
        error=(
            "статус не изменен: Jira отвергла запрос (HTTP 400): customfield_10900: Необходимо "
            "заполнить поле; экран перехода отмечает обязательными: Порядок выкладки – "
            "повторить со значениями: --fields \"Порядок выкладки=<значение>\""
        ),
    )

    assert brief.update_answer(refusal, "issue-update") == refusal


def test_the_cli_summary_of_issue_update_says_what_the_brief_answer_says():
    """The --brief summary and elemctl brief answer report the same data: old and new status,
    transition screen fields and resolution with whether they were kept, and allowed values
    for a plan.
    """
    for report in (UPDATED, WIPED_RESOLUTION):
        rows = brief.lines(report, "issue-update")
        answer = brief.update_answer(report, "issue-update")
        change = answer["status-change"]
        assert any(f"\"{change['from']}\" → \"{change['to']}\"" in row for row in rows)
        for item in answer.get("transition-fields") or []:
            kept = "сохранено" if item["kept"] else "не сохранилось"
            assert f"поле перехода: {item['name']} = {item['sent']} – {kept}" in rows
        assert "внимание: " + answer["warning"] in rows
    assert "решение: 1 Готово – не сохранилось, в задаче решения нет" in brief.lines(
        WIPED_RESOLUTION, "issue-update"
    )
    assert brief.lines(PLANNED, "issue-update")[-1] == (
        "недостающие поля: \"Порядок выкладки\" (customfield_10900) – допустимые: 12602 До "
        "обновления, 11000 Сразу после обновления, 11001 Отложенное, 11002 Не требуется"
    )


def test_transitions_brief_and_compact_answer_show_required_fields_and_open_subtasks():
    """issue-transitions summary and brief response show required fields and open subtasks."""
    report = {
        "ok": True,
        "issue": "WEB-400",
        "status": "Разработка",
        "open-subtasks": [
            {"key": "WEB-401", "summary": "Аудит: задача", "status": "В работе"},
        ],
        "transitions": [
            {
                "id": "121",
                "name": "На аудит",
                "to": "Аудит",
                "required-fields": [
                    {
                        "id": "customfield_10900",
                        "name": "Порядок выкладки",
                        "required": True,
                        "type": "option",
                        "source": "profile",
                        "allowed": ["11002 Не требуется", "12602 До обновления"],
                    }
                ],
                "fields": {
                    "customfield_10900": {
                        "name": "Порядок выкладки", "required": True, "type": "option",
                        "countAllowed": 2, "allowed": ["11002 Не требуется", "12602 До обновления"],
                    },
                    "customfield_10700": {
                        "name": "Ссылка на merge request", "required": False, "type": "string",
                        "countAllowed": 0,
                    },
                },
            },
            {
                "id": "181",
                "name": "Закрыть",
                "to": "Закрыт",
                "closing": True,
                "open-subtasks": ["WEB-401"],
                "required-fields": [
                    {
                        "id": "resolution",
                        "name": "Решение",
                        "required": True,
                        "type": "resolution",
                        "allowed": ["1 Готово"],
                    }
                ],
                "fields": {
                    "resolution": {
                        "name": "Решение", "required": True, "type": "resolution",
                        "countAllowed": 1, "allowed": ["1 Готово"],
                    },
                },
            },
        ],
    }

    text = brief.text(report, "issue-transitions")
    assert "issue-transitions · ok · WEB-400 · статус: Разработка · открытых подзадач: 1" in text
    assert 'WEB-401 "Аудит: задача" (В работе)' in text
    assert "121 На аудит → Аудит" in text
    assert 'обязательно: "Порядок выкладки" (customfield_10900, option, профиль) – допустимые: 11002 Не требуется, 12602 До обновления' in text
    assert "181 Закрыть → Закрыт [закрывающий] (открыты подзадачи: WEB-401)" in text

    compact = brief.transitions_answer(report, "issue-transitions")
    assert compact["open-subtasks"] == report["open-subtasks"]
    assert compact["status"] == "Разработка"
    t1, t2 = compact["transitions"]
    assert t1["required-fields"] == report["transitions"][0]["required-fields"]
    assert t1["optional-fields"] == ["Ссылка на merge request (customfield_10700)"]
    assert "fields" not in t1
    assert t2["closing"] is True and t2["open-subtasks"] == ["WEB-401"]

    # update_answer and brief.lines for issue-update also show open-subtasks.
    planned_with_subs = {
        **PLANNED,
        "open-subtasks": [{"key": "WEB-401", "summary": "Аудит: задача", "status": "В работе"}],
    }
    upd_compact = brief.update_answer(planned_with_subs, "issue-update")
    assert upd_compact["open-subtasks"] == planned_with_subs["open-subtasks"]
    assert 'открытые подзадачи: WEB-401 "Аудит: задача" (В работе)' in brief.lines(
        planned_with_subs, "issue-update"
    )


COMMENT_URL = (
    "https://issues.example.com/browse/WEB-35?focusedCommentId=50040&page=com.atlassian.jira.plugin."
    "system.issuetabpanels%3Acomment-tabpanel#comment-50040"
)
COMMENTED = {
    "ok": True,
    "mode": "apply",
    "profile": "example",
    "source": "фикстуры тестов",
    "issue": "WEB-35",
    "body-file": "D:\\tmp\\комментарий.txt",
    "length": 67,
    "current": {"key": "WEB-35", "summary": "Тема", "status": "Сделать", "status-id": "10700",
                "type": "Задача"},
    "comments-before": 1,
    "comment": {"id": "50040", "author": "alice", "created": "2026-09-19T12:00:00.000+0000",
                "url": COMMENT_URL},
    "status": "added",
    "verified": True,
    "message": f"комментарий добавлен к WEB-35 и перечитан: {COMMENT_URL}",
}


def test_the_comment_answer_is_the_verdict_and_the_comment_card():
    assert brief.comment_answer(COMMENTED, "issue-comment") == {
        "ok": True, "mode": "apply", "issue": "WEB-35", "status": "added", "verified": True,
        "comment": {"id": "50040", "url": COMMENT_URL},
    }
    already = {key: value for key, value in COMMENTED.items() if key != "verified"}
    already.update(
        status="skip", already=True, message=f"такой комментарий уже есть: {COMMENT_URL}"
    )
    assert brief.comment_answer(already, "issue-comment") == {
        "ok": True, "mode": "apply", "issue": "WEB-35", "status": "skip", "already": True,
        "comment": {"id": "50040", "url": COMMENT_URL},
    }
    planned = {
        key: value for key, value in COMMENTED.items() if key not in ("comment", "verified")
    }
    planned.update(mode="dry-run", status="planned", needs="--apply", message="добавить ...")
    assert brief.comment_answer(planned, "issue-comment") == {
        "ok": True, "mode": "dry-run", "issue": "WEB-35", "status": "planned",
        "message": "добавить ...", "needs": "--apply",
    }


CREATED = {
    "ok": True,
    "mode": "apply",
    "profile": "example",
    "source": "фикстуры тестов",
    "project": {"key": "APP", "id": "10105", "name": "Сервис Управления"},
    "summary": "Тема",
    "type": {"id": "10001", "name": "Задача", "subtask": False},
    "required": [{"id": "summary", "name": "Тема", "source": "экран создания"}],
    "fields": {"summary": "Тема", "Этап релиза": "2026.1"},
    "role-fields": {
        "stage": {"id": "customfield_10071", "name": "Этап релиза", "value": "2026.1"},
    },
    "issue": "APP-35",
    "key": "APP-35",
    "url": "https://issues.example.com/browse/APP-35",
    "created": {"key": "APP-35", "summary": "Тема", "status": "Новый", "status-id": "1",
                "type": "Задача"},
    "verified": True,
}


def test_the_create_answer_is_the_key_and_the_address_of_the_new_issue():
    assert brief.create_answer(CREATED, "issue-create") == {
        "ok": True, "mode": "apply", "issue": "APP-35", "key": "APP-35",
        "url": "https://issues.example.com/browse/APP-35", "verified": True,
    }
    planned = {
        key: value for key, value in CREATED.items()
        if key not in ("issue", "key", "url", "created", "verified")
    }
    planned.update(
        mode="dry-run", status="planned", needs="--apply",
        message="завести в APP задачу типа \"Задача\" (10001) с темой \"Тема\"",
    )
    assert brief.create_answer(planned, "issue-create") == {
        "ok": True, "mode": "dry-run", "status": "planned", "message": planned["message"],
        "needs": "--apply",
    }

    subtask_created = {**CREATED, "parent": "APP-10"}
    assert brief.create_answer(subtask_created, "issue-create")["parent"] == "APP-10"
    subtask_planned = {
        **planned,
        "parent": "APP-10",
        "message": "завести в APP подзадачу типа \"Дефект\" (10100) под APP-10 с темой \"Тема\"",
    }
    assert brief.create_answer(subtask_planned, "issue-create")["parent"] == "APP-10"
    assert "родитель: APP-10" in brief.lines(subtask_created, "issue-create")
    assert "родитель: APP-10" in brief.lines(subtask_planned, "issue-create")


MR_CARD = {
    "iid": 62,
    "title": "WEB-33 Темная схема",
    "state": "merged",
    "draft": False,
    "sha": "0a49e58751fa335d80bec7de6a798950b0ff4484",
    "detailed-merge-status": "not_open",
    "has-conflicts": False,
    "merge-commit": "7f72bdcf8f2c895a2606899f9328aa07f67bff78",
    "url": "https://git.example.com/acme/web/-/merge_requests/62",
    "pipeline": {"id": 165766, "status": "success", "sha": "0a49e587",
                 "url": "https://git.example.com/acme/web/-/pipelines/165766"},
}
MR_PLANNED = {
    "ok": True,
    "project": "acme/web",
    "project-source": "аргумент --project",
    "mode": "dry-run",
    "description-file": "D:\\tmp\\описание.md",
    "length": 13,
    "merge-request": MR_CARD,
    "mr-source": "аргумент --mr",
    "difference": {"line": 2, "was": ["", "Подпись инструмента со ссылкой"], "will-be": []},
    "status": "planned",
    "needs": "--apply",
    "message": (
        "заменить описание MR !62 \"WEB-33 Темная схема\" проекта acme/web, состояние "
        "\"merged\": знаков было 44, станет 12"
    ),
}


def test_the_mr_update_answer_keeps_the_message_and_a_short_card():
    """The message names the MR title and project: MR numbers can collide across projects."""
    short_card = {"iid": 62, "state": "merged", "draft": False, "url": MR_CARD["url"]}
    assert brief.mr_update_answer(MR_PLANNED, "mr-update") == {
        "ok": True, "mode": "dry-run", "status": "planned", "message": MR_PLANNED["message"],
        "needs": "--apply", "merge-request": short_card, "difference": MR_PLANNED["difference"],
    }
    updated = {key: value for key, value in MR_PLANNED.items() if key != "needs"}
    updated.update(mode="apply", status="updated", verified=True, message="описание заменено")
    assert brief.mr_update_answer(updated, "mr-update") == {
        "ok": True, "mode": "apply", "status": "updated", "message": "описание заменено",
        "verified": True, "merge-request": short_card,
    }


def test_mr_update_brief_and_compact_answer_show_title_change():
    """title-change is reflected in the MCP brief response and --brief summary."""
    renamed = {
        **MR_PLANNED,
        "mode": "apply",
        "status": "updated",
        "verified": True,
        "title-change": {"from": "WEB-33 Старая", "to": "WEB-33 Новая"},
        "message": 'заголовок MR !62 сменён ("WEB-33 Старая" -> "WEB-33 Новая") и перечитан',
    }
    renamed.pop("needs", None)
    compact = brief.mr_update_answer(renamed, "mr-update")
    assert compact["title-change"] == {"from": "WEB-33 Старая", "to": "WEB-33 Новая"}
    assert 'смена заголовка: "WEB-33 Старая" -> "WEB-33 Новая"' in brief.lines(
        renamed, "mr-update"
    )


def test_a_refusal_of_any_write_command_is_the_whole_report():
    for compact, report in (
        (brief.comment_answer, COMMENTED),
        (brief.create_answer, CREATED),
        (brief.mr_update_answer, MR_PLANNED),
    ):
        refusal = {**report, "ok": False, "error": "отказ сервера"}
        assert compact(refusal, "команда") == refusal


def test_mr_get_answer_keeps_actionable_state_and_requested_description():
    url = "https://git.example.com/site/-/merge_requests/62"
    card = {
        "iid": 62, "title": "Fix", "state": "opened", "draft": False,
        "readiness": "ready", "readiness-reason": None, "has-conflicts": False,
        "url": url, "author": "developer", "source-branch": "feature/x",
        "target-branch": "main",
    }
    head = {"sha": "a" * 40, "source": "branch", "card-sha": "b" * 40}
    pipeline = {
        "id": 42, "status": "running", "sha": "a" * 40,
        "url": "https://git.example.com/pipelines/42", "found-by": "head", "ref": "feature/x",
    }
    jobs = {"running": [{"id": 3, "name": "test", "status": "running"}], "failed": []}
    full = {
        "ok": True, "exit-code": 0, "url": url, "merge-request": card,
        "head": head, "pipeline": pipeline, "jobs": jobs,
        "stale-pipeline": {"id": 41, "sha": "b" * 40},
        "description-length": 100, "description": "requested body", "out": "D:/body.md",
        "message": "MR !62 opened; pipeline 42 running",
    }

    assert brief.mr_get_answer(full, "mr-get") == {
        "ok": True, "exit-code": 0, "url": url,
        "merge-request": {key: card[key] for key in (
            "iid", "title", "state", "draft", "readiness",
            "has-conflicts", "url",
        )},
        "head": head,
        "pipeline": {key: pipeline[key] for key in (
            "id", "status", "sha", "url", "found-by",
        )},
        "jobs": jobs, "stale-pipeline": full["stale-pipeline"],
        "description-length": 100, "description": "requested body", "out": "D:/body.md",
        "message": full["message"],
    }


def test_doc_new_answer_keeps_draft_plan_without_the_issue_card_and_headings():
    full = {
        "ok": True, "mode": "dry-run", "issue": "WEB-1", "title": "WEB-1 Topic",
        "space": "PRODUCT", "stage": "Design", "parent": "100",
        "task": {"description": "long" * 100},
        "document": {"kind": "space-template", "id": "7", "length": 2500, "source": "x"},
        "headings": [{"text": str(i)} for i in range(3)],
        "placeholders": ["fill one", "fill two"],
        "typography": {"ok": True, "problems": [], "warnings": []},
        "page-status": "planned", "page-message": "create page",
        "link": {"status": "planned", "field": "document", "message": "link page", "extra": "x"},
        "out": "D:/draft.xml",
    }

    assert brief.doc_new_answer(full, "doc-new") == {
        "ok": True, "mode": "dry-run", "issue": "WEB-1", "title": "WEB-1 Topic",
        "space": "PRODUCT", "stage": "Design", "parent": "100",
        "document": {"kind": "space-template", "id": "7", "length": 2500},
        "headings-count": 3, "placeholders-count": 2,
        "page-status": "planned", "page-message": "create page",
        "link": {"status": "planned", "field": "document", "message": "link page"},
        "out": "D:/draft.xml",
    }


def test_doc_new_answer_keeps_created_page_and_warning():
    full = {
        "ok": True, "mode": "apply", "issue": "WEB-1", "title": "WEB-1 Topic",
        "page-status": "ok",
        "page": {"id": "101", "title": "WEB-1 Topic", "version": 1,
                 "url": "https://wiki.example.com/101", "space": "PRODUCT"},
        "link": {"status": "unavailable", "message": "enter manually"},
        "link-note": "enter manually", "warning": "server normalized markup",
        "compare": {"same": True, "normalized": True, "details": "long"},
    }
    answer = brief.doc_new_answer(full, "doc-new")
    assert answer["page"] == {
        "id": "101", "title": "WEB-1 Topic", "version": 1,
        "url": "https://wiki.example.com/101",
    }
    assert answer["link"] == {"status": "unavailable", "message": "enter manually"}
    assert answer["link-note"] == "enter manually"
    assert answer["warning"] == "server normalized markup"
    assert answer["compare"] == {"same": True, "normalized": True}


def test_new_read_answers_leave_refusals_intact():
    refusal = {"ok": False, "exit-code": 4, "error": "missing", "markup": "line 3"}
    assert brief.mr_get_answer(refusal, "mr-get") == refusal
    assert brief.doc_new_answer(refusal, "doc-new") == refusal


def test_ci_pipelines_brief_displays_mr_filter_rows_and_empty_state():
    report = {
        "ok": True,
        "filters": {"mr": 12, "status": "failed", "source": "merge_request_event"},
        "count": 1,
        "pipelines": [
            {
                "id": 187100,
                "status": "failed",
                "ref": "refs/merge-requests/12/head",
                "source": "merge_request_event",
                "sha": "1234567890abcdef",
                "url": "https://git.example.com/p/-/pipelines/187100",
            }
        ],
    }
    text = brief.text(report, "ci-pipelines")
    assert "ci-pipelines · ok · MR !12, status=failed, source=merge_request_event · всего: 1" in text
    assert "#187100 – failed – refs/merge-requests/12/head – merge_request_event – 12345678 – https://git.example.com/p/-/pipelines/187100" in text

    empty = brief.text({"ok": True, "filters": {"mr": 12}, "count": 0, "pipelines": []}, "ci-pipelines")
    assert "ci-pipelines · ok · MR !12 · всего: 0" in empty
    assert "конвейеров нет" in empty

    refusal = brief.text({"ok": False, "error": "MR !999 не найден"}, "ci-pipelines")
    assert "ci-pipelines · не ok" in refusal and "MR !999 не найден" in refusal


def test_ci_registry_brief_and_compact_answer():
    many_tags = [{"name": f"v{i}", "path": f"p:v{i}", "location": f"reg/p:v{i}"} for i in range(25)]
    repos_report = {
        "ok": True,
        "project": "docker/images",
        "project-source": "аргумент --project",
        "filters": {"name": "app"},
        "count": 1,
        "repositories": [
            {
                "id": 11,
                "name": "app",
                "path": "docker/images/app",
                "location": "reg/docker/images/app",
                "created-at": "2026-12-01T00:00:00Z",
                "tags-count": 25,
                "tags": many_tags,
            }
        ],
    }
    text = brief.text(repos_report, "ci-registry")
    assert "ci-registry · ok · name=app · всего: 1" in text
    assert "#11 – docker/images/app – тегов: 25 – reg/docker/images/app" in text
    assert "(+17 ещё)" in text

    compact = brief.ci_registry_answer(repos_report, "ci-registry")
    assert compact["ok"] is True and compact["count"] == 1
    assert "project-source" not in compact
    card = compact["repositories"][0]
    assert len(card["tags"]) == 20 and card["tags-truncated"] is True and card["tags-total"] == 25

    tags_report = {
        "ok": True,
        "project": "docker/images",
        "repository-id": 11,
        "filters": {"repository-id": 11, "tag": "v1"},
        "count": 1,
        "tags": [{"name": "v1", "path": "docker/images/app:v1", "location": "reg/docker/images/app:v1"}],
    }
    tags_text = brief.text(tags_report, "ci-registry")
    assert "ci-registry · ok · репозиторий #11 · tag=v1 · тегов: 1" in tags_text
    assert "v1 – reg/docker/images/app:v1" in tags_text
    compact_tags = brief.ci_registry_answer(tags_report, "ci-registry")
    assert compact_tags["tags"] == [{"name": "v1", "location": "reg/docker/images/app:v1"}]

    empty = brief.text({"ok": True, "count": 0, "repositories": []}, "ci-registry")
    assert "репозиториев нет" in empty
    refusal = {"ok": False, "exit-code": 1, "error": "нет прав"}
    assert brief.ci_registry_answer(refusal, "ci-registry") == refusal


def test_attach_delete_brief_and_compact_answer():
    """Summary and brief answer for confluence-attach --delete."""
    dry = {
        "ok": False,
        "apply": False,
        "action": "delete",
        "page": "200156",
        "title": "Документ",
        "url": "https://wiki.example.com/pages/200156",
        "count": 2,
        "planned": [{"id": "att1", "name": "old.png", "size": 2048, "how": "удаление"}],
        "missing": ["ghost.png"],
        "problems": ["вложения не найдены на странице 200156: ghost.png"],
        "error": "вложения не найдены на странице 200156: ghost.png",
        "attachments": [{"id": "att1", "title": "old.png", "size": 2048, "version": 1}],
    }
    text = brief.text(dry, "confluence-attach")
    assert "сухой прогон удаления" in text
    assert "old.png" in text and "будет удалено" in text
    assert "ghost.png – не найдено" in text
    compact_dry = brief.attach_answer(dry, "confluence-attach")
    assert compact_dry["action"] == "delete"
    assert compact_dry["missing"] == ["ghost.png"]
    assert compact_dry["planned"] == [
        {"id": "att1", "name": "old.png", "size": 2048, "result": "будет удалено"}
    ]
    assert "attachments" not in compact_dry

    applied = {
        "ok": True,
        "apply": True,
        "action": "delete",
        "page": "200156",
        "title": "Документ",
        "url": "https://wiki.example.com/pages/200156",
        "count": 1,
        "deleted": [{"id": "att1", "name": "old.png", "size": 2048, "how": "удаление"}],
        "verified": True,
        "problems": [],
        "attachments": [{"id": "att2", "title": "keep.png", "size": 512, "version": 1}],
    }
    applied_text = brief.text(applied, "confluence-attach")
    assert "удаление" in applied_text
    assert "old.png" in applied_text and "удалено" in applied_text
    assert "сверка: подтверждено" in applied_text
    compact_applied = brief.attach_answer(applied, "confluence-attach")
    assert compact_applied["verified"] is True
    assert compact_applied["deleted"] == [
        {"id": "att1", "name": "old.png", "size": 2048, "result": "удалено"}
    ]
    assert "attachments" not in compact_applied


def test_procedure_answer_keeps_mcp_wait_capped():
    """Brief answer from procedure_answer preserves top-level pending/mcp-wait-capped and next."""
    report = {
        "ok": True,
        "pending": True,
        "mcp-wait-capped": True,
        "mcp-wait-budget": 120,
        "mode": "apply",
        "branch": "feat/x",
        "target": "main",
        "stopped-at": "pipeline",
        "steps": [
            {"step": "mr", "status": "ok", "merge-request": {"iid": 48, "state": "opened", "url": "https://gl/mr/48"}},
            {
                "step": "pipeline",
                "status": "timeout",
                "mcp-wait-capped": True,
                "mcp-wait-budget": 120,
                "pipeline": {"id": 900, "status": "running", "url": "https://gl/p/900"},
                "message": "ожидание в синхронном вызове MCP ограничено 120 с",
            },
        ],
        "next": "MR !48 (https://gl/mr/48), конвейер #900: продолжить --from-step pipeline --apply",
    }
    ans = brief.procedure_answer(report, "mr-create")
    assert ans["ok"] is True
    assert ans["pending"] is True
    assert ans["mcp-wait-capped"] is True
    assert ans["mcp-wait-budget"] == 120
    assert ans["stopped-at"] == "pipeline"
    pipe_step = ans["steps"][1]
    assert pipe_step["status"] == "timeout"
    assert pipe_step["mcp-wait-capped"] is True
    assert pipe_step["mcp-wait-budget"] == 120
    assert "--from-step pipeline" in ans["next"]
    rendered = brief.text(report, "mr-create")
    assert "итог: ok, ожидание продолжается на шаге pipeline (лимит MCP 120 с)" in rendered


def test_brief_formats_issue_attachments_and_confluence_diff_and_mr_waiting_jobs():
    # 1. issue-get: attachments and downloaded files in --brief and issue_answer
    issue_rep = {
        "ok": True,
        "issue": "WEB-10",
        "status": "В работе",
        "attachments": [{"id": "11", "filename": "shot.png", "size": 512, "mime-type": "image/png"}],
        "downloaded-attachments": [{"id": "11", "filename": "shot.png", "path": "D:/dl/shot.png", "size": 512}],
    }
    issue_txt = brief.text(issue_rep, "issue-get")
    assert "вложения: 1" in issue_txt and "shot.png (512 Б, id 11)" in issue_txt
    assert "скачано вложений: 1" in issue_txt and "D:/dl/shot.png (512 Б)" in issue_txt
    issue_ans = brief.issue_answer(issue_rep, "issue-get")
    assert issue_ans["attachments"] == issue_rep["attachments"]
    assert issue_ans["downloaded-attachments"] == issue_rep["downloaded-attachments"]

    # 2. confluence-get: format / content / diff in page_answer and --brief
    diff_rep = {
        "ok": True,
        "id": "200156",
        "title": "Документ",
        "version": 7,
        "format": "markdown",
        "from-version": 5,
        "to-version": 7,
        "changed": True,
        "added-lines": 3,
        "removed-lines": 1,
        "diff-length": 40,
        "diff": "@@ -1 +1 @@\n-старое\n+новое",
        "diff-truncated": False,
    }
    diff_ans = brief.page_answer(diff_rep, "confluence-get")
    assert diff_ans["format"] == "markdown"
    assert diff_ans["from-version"] == 5 and diff_ans["to-version"] == 7
    assert diff_ans["changed"] is True and "+новое" in diff_ans["diff"]
    diff_txt = brief.text(diff_rep, "confluence-get")
    assert "формат: markdown" in diff_txt
    assert "сравнение версий: v5 -> v7 (+3/-1)" in diff_txt

    # 3. mr_get_answer collapses pending jobs even from the legacy running format
    legacy_mr = {
        "ok": True,
        "url": "https://gl/62",
        "jobs": {
            "running": [
                {"name": "build", "status": "running", "seconds": 10},
                {"name": "t1", "status": "created", "seconds": None},
                {"name": "t2", "status": "pending", "seconds": None},
            ],
            "failed": [],
        },
        "message": "MR !62",
    }
    mr_ans = brief.mr_get_answer(legacy_mr, "mr-get")
    assert mr_ans["jobs"] == {
        "running": [{"name": "build", "status": "running", "seconds": 10}],
        "failed": [],
        "waiting-count": 2,
        "waiting-by-status": {"created": 1, "pending": 1},
    }

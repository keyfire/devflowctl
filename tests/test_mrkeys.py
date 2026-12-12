"""Foreign issue keys in MR text: dry-run warning and --apply write refusal.

GitLab-Jira integration attaches an MR as a remote link to every issue key mentioned in its
description. Dry-run flags foreign keys ahead of time (own key comes from the branch name), and
--apply refuses to write text containing foreign issue keys unless --allow-keys is specified.

Uses real git to read the directory branch; GitLab is stubbed.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from devflowctl import brief, cli, commands, gitlab, mrupdate, profile, taskclose
from devflowctl.errors import ConfigError
from devflowctl.httpjson import JsonApi

from fixtures import BASE_CONTOUR, CONTOUR, MR_OPEN, RouteTransport

# Test harness configured with both projects: the site and the main service.
TWO_PROJECTS = profile.parse(
    {**BASE_CONTOUR, "projects": {"WEB": {"gitlab-project": 4242}, "APP": {}}},
    source="фикстуры тестов",
)

BUG_BRANCH = "bugfix/WEB-309"
TEXT = (
    "Исправлена кодировка UTF-8 в ответе ExtAPI.\n\n"
    "Родственная доработка – WEB-292, там же обсуждали APP-18482. Хеш SHA-256 не меняется.\n"
    "Сама ошибка – WEB-309; повтор WEB-292 считается одним ключом, а xWEB-1 – не ключ.\n"
)


def git(path, *args) -> str:
    done = subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True,
        encoding="utf-8",
     stdin=subprocess.DEVNULL)
    return done.stdout.strip()


@pytest.fixture
def work(tmp_path):
    """Clone with origin and a bugfix branch pushed to origin."""
    origin = tmp_path / "origin.git"
    tree = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "master", str(origin)], check=True, stdin=subprocess.DEVNULL, capture_output=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(tree)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    git(tree, "config", "user.email", "test@example.test")
    git(tree, "config", "user.name", "Тест")
    (tree / "handoff.md").write_text("общий файл\n", encoding="utf-8")
    git(tree, "add", ".")
    git(tree, "commit", "-qm", "начало")
    git(tree, "push", "-q", "-u", "origin", "master")
    git(tree, "checkout", "-qb", BUG_BRANCH)
    (tree / "правка.txt").write_text("правка\n", encoding="utf-8")
    git(tree, "add", ".")
    git(tree, "commit", "-qm", "правка")
    return tree


def description(tmp_path, text=TEXT):
    # Keep the description file outside the working tree so it stays clean.
    path = tmp_path / "описание.md"
    path.write_text(text, encoding="utf-8")
    return str(path)


def gitlab_api(transport):
    return JsonApi(base="https://git.example.com/api/v4", transport=transport)


def test_the_keys_are_found_as_the_integration_finds_them():
    assert gitlab.jira_keys(TEXT) == ["UTF-8", "WEB-292", "APP-18482", "SHA-256", "WEB-309"]
    found = gitlab.mentioned_keys(TEXT, own=["WEB-309"], projects={"WEB": {}, "APP": {}})
    assert found == {
        "own": ["WEB-309"],
        "foreign": ["WEB-292", "APP-18482"],
        "key-like": ["UTF-8", "SHA-256"],
    }
    # Own issue key's project is known even without a profile section.
    assert gitlab.mentioned_keys("см. SRV-5 и SRV-7", own=["SRV-7"])["foreign"] == ["SRV-5"]
    warning = gitlab.foreign_keys_warning(["WEB-292", "APP-18482"])
    assert "WEB-292, APP-18482" in warning and "GitLab-Jira" in warning
    assert "\"WEB 292\"" in warning
    assert gitlab.foreign_keys_warning([]) == ""


def test_mr_create_dry_run_warns_about_the_keys_of_other_tasks(work, tmp_path):
    """Issue WEB-309 with foreign key WEB-292 in description; own key comes from the branch."""
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])

    report = taskclose.mr_create(
        BUG_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        title="WEB-309 Кодировка ответа ExtAPI",
        description_file=description(tmp_path),
        step="mr",
        gitlab_client=gitlab_api(transport),
    )

    mr = next(step for step in report["steps"] if step["step"] == "mr")
    assert mr["status"] == "planned", mr
    assert mr["description-keys"] == {
        "own": ["WEB-309"], "foreign": ["WEB-292"], "key-like": ["UTF-8", "APP-18482", "SHA-256"],
    }
    assert "ключи других задач: WEB-292" in mr["warning"]
    # Dry run predicts --apply: the MR would be created with this text, and writing stops unless
    # explicitly allowed.
    assert "--allow-keys WEB-292" in mr["warning"]
    assert "запись под --apply остановится" in mr["warning"]
    assert "внимание: в описании MR ключи других задач: WEB-292" in brief.text(report, "mr-create")
    assert brief.procedure_answer(report)["steps"][-1]["warning"] == mr["warning"]
    assert not transport.made("POST", "/merge_requests")


def test_a_description_with_only_the_own_key_warns_about_nothing(work, tmp_path):
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])

    report = taskclose.mr_create(
        BUG_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        title="WEB-309 Кодировка ответа ExtAPI",
        description_file=description(tmp_path, "Исправлена WEB-309.\n"),
        step="mr",
        gitlab_client=gitlab_api(transport),
    )

    mr = next(step for step in report["steps"] if step["step"] == "mr")
    assert mr["description-keys"]["own"] == ["WEB-309"]
    assert "warning" not in mr
    assert "внимание" not in brief.text(report, "mr-create")


def test_a_branch_without_a_key_has_no_own_task(work, tmp_path):
    """A docs or handoff branch carries no own issue key: any project key in the description is
    foreign.
    """
    git(work, "checkout", "-qb", "chore/заметки")
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])

    report = taskclose.mr_create(
        "chore/заметки",
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        title="Доки: раздел о настройке",
        description_file=description(tmp_path, "Раздел вырос из WEB-292.\n"),
        step="mr",
        gitlab_client=gitlab_api(transport),
    )

    mr = next(step for step in report["steps"] if step["step"] == "mr")
    assert mr["description-keys"] == {"own": [], "foreign": ["WEB-292"], "key-like": []}
    assert "WEB-292" in mr["warning"]


def _open_mr_routes(work, description_now=""):
    """Open MR for the bugfix branch with an empty description; PUT responds with description from
    TEXT.
    """
    git(work, "push", "-q", "-u", "origin", BUG_BRANCH)
    sha = git(work, "rev-parse", "HEAD")
    opened = {
        **MR_OPEN, "sha": sha, "source_branch": BUG_BRANCH, "title": "WEB-309 Кодировка",
        "description": description_now,
    }
    filled = {**opened, "description": TEXT}
    return (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [opened])
        .sequence("GET", "/merge_requests/62", [(200, opened), (200, filled)])
        .add("PUT", "/merge_requests/62", 200, filled)
    )


def _closing(work, tmp_path, transport, **kwargs):
    kwargs.setdefault("title", "WEB-309 Кодировка")
    kwargs.setdefault("profile", CONTOUR)
    return taskclose.Closing(
        "WEB-309",
        BUG_BRANCH,
        repo=str(work),
        project="4242",
        apply=True,
        description_file=description(tmp_path),
        gitlab_client=gitlab_api(transport),
        **kwargs,
    )


def test_the_step_of_task_close_stops_before_writing_the_keys_of_other_tasks(work, tmp_path):
    """Under --apply, a description containing WEB-292 is rejected: editing the description later
    cannot undo the link and comment on the foreign issue. --force does not bypass this
    check since normal closing uses it too.
    """
    transport = _open_mr_routes(work)

    result = _closing(work, tmp_path, transport, force=True).step_mr()

    assert result["status"] == "blocked", result
    assert "запись не выполнена" in result["message"]
    assert "--allow-keys WEB-292" in result["message"]
    assert "\"WEB 292\"" in result["message"]
    assert result["description-keys"]["foreign"] == ["WEB-292"]
    assert "warning" not in result, "отказ уже называет ключи – второй раз незачем"
    assert not transport.made("PUT", "/merge_requests/62")


def test_the_allowed_keys_let_the_step_write_the_description(work, tmp_path):
    """When the link is intentional, passing the key lets the step write the description as before.
    """
    transport = _open_mr_routes(work)

    result = _closing(work, tmp_path, transport, allow_keys="web-292").step_mr()

    assert result["status"] == "ok", result
    assert result["description-written"] is True
    assert result["description-keys"]["foreign"] == ["WEB-292"]
    assert result["description-keys"]["allowed"] == ["WEB-292"]
    assert "warning" not in result
    assert json.loads(next(c for c in transport.calls if c["method"] == "PUT")["data"]) == {
        "description": TEXT
    }


def test_a_description_already_in_the_mr_does_not_hold_the_step(work, tmp_path):
    """A description already on the MR is not rewritten: the integration already processed it, so
    blocking the step is pointless, though the warning remains.
    """
    transport = _open_mr_routes(work, description_now=TEXT)

    result = _closing(work, tmp_path, transport).step_mr()

    assert result["status"] == "ok", result
    assert "description-written" not in result
    assert "WEB-292" in result["warning"]
    assert "остановится" not in result["warning"]
    assert not transport.made("PUT", "/merge_requests/62")


def test_a_title_that_renames_the_mr_is_held_by_its_keys(work, tmp_path):
    """--title is also MR text, so renaming with a foreign issue key stops too. Existing WEB-292 in
    the MR description does not trigger this since it is not rewritten.
    """
    transport = _open_mr_routes(work, description_now=TEXT)

    result = _closing(
        work, tmp_path, transport, profile=TWO_PROJECTS,
        title="WEB-309 Кодировка, как в APP-18482",
    ).step_mr()

    assert result["status"] == "blocked", result
    # Rejection names the title, not the description, so the user does not look in the wrong
    # file.
    assert result["message"].startswith("в заголовке MR ключи других задач: APP-18482 –")
    # Title is set via --title, so the issue summary hint is omitted.
    assert "темы задачи" not in result["message"]
    assert not transport.made("PUT", "/merge_requests/62")


def test_mr_create_stops_before_git_and_before_the_new_mr(work, tmp_path):
    """A new MR would receive a foreign key in its description: the step stops before pushing or
    creating the MR, without suggesting an allow flag since accidental keys are usually
    fixed by editing the description.
    """
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])

    report = taskclose.mr_create(
        BUG_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        title="WEB-309 Кодировка ответа ExtAPI",
        description_file=description(tmp_path),
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(transport),
    )

    mr = next(step for step in report["steps"] if step["step"] == "mr")
    assert mr["status"] == "blocked", mr
    assert report["ok"] is False and report["stopped-at"] == "mr"
    assert not transport.made("POST", "/merge_requests")
    assert git(work, "ls-remote", "origin", BUG_BRANCH) == "", "ветка не запушена"
    assert report["next"].startswith("разобраться с шагом mr")
    assert "повторить командой" not in report["next"]
    summary = brief.text(report, "mr-create")
    assert "blocked" in summary and "--allow-keys WEB-292" in summary


def test_the_allowed_keys_are_read_before_any_request():
    assert gitlab.allowed_keys("web-292, APP-17995;WEB-292  SRV-5") == [
        "WEB-292", "APP-17995", "SRV-5",
    ]
    assert gitlab.allowed_keys("") == [] and gitlab.allowed_keys(None) == []
    with pytest.raises(ConfigError, match="не ключ задачи"):
        gitlab.allowed_keys("WEB-292,WEB")
    # Validation runs before any request: the GitLab stub has no routes configured.
    transport = RouteTransport()
    with pytest.raises(ConfigError, match="--allow-keys"):
        mrupdate.mr_update(
            profile=CONTOUR, client=gitlab_api(transport), mr="62", project="acme/web",
            description_file="нет-такого-файла.md", allow_keys="292", apply=True,
        )
    assert transport.calls == []


# -- mr-update ----------------------------------------------------------------------

# Description with four issue keys while the batch branch carries no own issue key.
BATCH_BRANCH = "integration/backlog-20260926-batch27"
BATCH_TEXT = (
    "Перенос записи у target-push, mr-get, ключи чужих задач в MR.\n\n"
    "Случаи: WEB-292 и WEB-309 (MR !580), закрытие WEB-310, поля перехода APP-17995.\n"
)


def batch_update(tmp_path, transport, **kwargs):
    current = {
        **MR_OPEN, "iid": 15, "source_branch": BATCH_BRANCH,
        "title": "Второй круг бэклога: target-push, mr-get", "description": "",
    }
    transport.add("GET", "/merge_requests/15", 200, current)
    return mrupdate.mr_update(
        profile=TWO_PROJECTS,
        client=gitlab_api(transport),
        mr="15",
        project="utilites/devflowctl",
        repo=str(tmp_path / "нет-такого-каталога"),
        description_file=description(tmp_path, BATCH_TEXT),
        **kwargs,
    )


def test_mr_update_refuses_the_keys_of_other_tasks_under_apply(tmp_path):
    """mr-update --apply without a prior dry run stops before writing."""
    transport = RouteTransport().add("PUT", "/merge_requests/15", 200, {})

    report = batch_update(tmp_path, transport, apply=True)

    assert report["ok"] is False and report["status"] == "blocked", report
    assert "WEB-292, WEB-309, WEB-310, APP-17995" in report["error"]
    assert "--allow-keys WEB-292,WEB-309,WEB-310,APP-17995" in report["error"]
    assert report["description-keys"]["foreign"] == ["WEB-292", "WEB-309", "WEB-310", "APP-17995"]
    assert not transport.made("PUT", "/merge_requests/15")
    assert "ошибка: в описании MR ключи других задач" in brief.text(report, "mr-update")


def test_mr_update_dry_run_warns_that_the_write_would_stop(tmp_path):
    """Dry run emits the warning list as before and states that --apply will not write unless
    allowed.
    """
    report = batch_update(tmp_path, RouteTransport())

    assert report["ok"] is True and report["status"] == "planned"
    assert "WEB-292, WEB-309, WEB-310, APP-17995" in report["warning"]
    assert "запись под --apply остановится" in report["warning"]


def test_mr_update_writes_the_keys_it_was_allowed(tmp_path):
    written = {
        **MR_OPEN, "iid": 15, "source_branch": BATCH_BRANCH,
        "title": "Второй круг бэклога: target-push, mr-get", "description": BATCH_TEXT,
    }
    transport = RouteTransport().add("PUT", "/merge_requests/15", 200, written)
    transport.sequence("GET", "/merge_requests/15", [(200, {**written, "description": ""}), (200, written)])

    report = batch_update(
        tmp_path, transport, apply=True, allow_keys="WEB-292,WEB-309,WEB-310,APP-17995"
    )

    assert report["ok"] is True and report["status"] == "updated", report
    assert report["description-keys"]["allowed"] == [
        "WEB-292", "WEB-309", "WEB-310", "APP-17995",
    ]
    assert "warning" not in report
    assert transport.made("PUT", "/merge_requests/15")


def test_a_key_left_out_of_the_permission_still_stops_the_write(tmp_path):
    transport = RouteTransport()

    report = batch_update(tmp_path, transport, apply=True, allow_keys="WEB-310, APP-17995")

    assert report["status"] == "blocked"
    assert "ключи других задач: WEB-292, WEB-309 –" in report["error"]
    assert report["description-keys"]["allowed"] == ["WEB-310", "APP-17995"]
    assert not transport.made("PUT", "/merge_requests/15")


def test_the_draft_mark_stays_when_the_description_is_refused(tmp_path):
    """Rejection is atomic: clearing draft status without saving the description would leave a
    partial edit.
    """
    current = {
        **MR_OPEN, "iid": 15, "source_branch": BATCH_BRANCH,
        "title": "Draft: Второй круг бэклога", "description": "",
    }
    transport = RouteTransport().add("GET", "/merge_requests/15", 200, current)

    report = mrupdate.mr_update(
        profile=TWO_PROJECTS,
        client=gitlab_api(transport),
        mr="15",
        project="utilites/devflowctl",
        repo=str(tmp_path / "нет-такого-каталога"),
        description_file=description(tmp_path, BATCH_TEXT),
        ready=True,
        apply=True,
    )

    assert report["status"] == "blocked"
    assert not transport.made("PUT", "/merge_requests/15")


def test_a_description_equal_to_the_mr_is_not_refused(tmp_path):
    """The command skips rewriting an unchanged MR description, so there is nothing to reject."""
    current = {
        **MR_OPEN, "iid": 15, "source_branch": BATCH_BRANCH,
        "title": "Второй круг бэклога", "description": BATCH_TEXT,
    }
    transport = RouteTransport().add("GET", "/merge_requests/15", 200, current)

    report = mrupdate.mr_update(
        profile=TWO_PROJECTS,
        client=gitlab_api(transport),
        mr="15",
        project="utilites/devflowctl",
        repo=str(tmp_path / "нет-такого-каталога"),
        description_file=description(tmp_path, BATCH_TEXT),
        apply=True,
    )

    assert report["ok"] is True and report["status"] == "skip", report
    assert "остановится" not in report["warning"]


def test_mr_update_warns_about_the_keys_of_other_tasks(tmp_path):
    """The integration reads an mr-update description the same way as a newly created one."""
    current = {**MR_OPEN, "source_branch": BUG_BRANCH, "title": "WEB-309 Кодировка", "description": ""}
    transport = RouteTransport().add("GET", "/merge_requests/62", 200, current)

    report = mrupdate.mr_update(
        profile=CONTOUR,
        client=gitlab_api(transport),
        mr="62",
        project="acme/web",
        repo=str(tmp_path / "нет-такого-каталога"),
        description_file=description(tmp_path),
    )

    assert report["ok"] is True and report["status"] == "planned"
    assert report["description-keys"]["own"] == ["WEB-309"]
    assert report["description-keys"]["foreign"] == ["WEB-292"]
    assert "WEB-292" in report["warning"]
    assert "внимание: в описании MR ключи других задач: WEB-292" in brief.text(report, "mr-update")


def test_mr_update_title_checks_foreign_keys_in_dry_run_apply_and_allow_keys(tmp_path):
    """Foreign issue keys in --title are checked the same way as in the description."""
    current = {
        **MR_OPEN, "iid": 15, "source_branch": BUG_BRANCH,
        "title": "WEB-309 Кодировка", "description": "",
    }
    bad_title = "WEB-309 Кодировка, как в APP-18482"

    # dry-run: warning with location "в заголовке MR"
    dry_transport = RouteTransport().add("GET", "/merge_requests/15", 200, current)
    planned = mrupdate.mr_update(
        profile=TWO_PROJECTS, client=gitlab_api(dry_transport), mr="15",
        project="acme/web", repo=str(tmp_path / "нет"), title=bad_title,
    )
    assert planned["ok"] is True and planned["status"] == "planned"
    assert planned["description-keys"]["foreign"] == ["APP-18482"]
    assert planned["warning"].startswith("в заголовке MR ключи других задач: APP-18482 –")
    assert "запись под --apply остановится" in planned["warning"]

    # apply without --allow-keys: rejected before PUT
    block_transport = RouteTransport().add("GET", "/merge_requests/15", 200, current)
    blocked = mrupdate.mr_update(
        profile=TWO_PROJECTS, client=gitlab_api(block_transport), mr="15",
        project="acme/web", repo=str(tmp_path / "нет"), title=bad_title, apply=True,
    )
    assert blocked["ok"] is False and blocked["status"] == "blocked"
    assert blocked["error"].startswith("в заголовке MR ключи других задач: APP-18482 –")
    assert "--allow-keys APP-18482" in blocked["error"]
    assert not block_transport.made("PUT", "/merge_requests/15")

    # apply with --allow-keys: writes and re-reads
    updated_mr = {**current, "title": bad_title}
    ok_transport = (
        RouteTransport()
        .add("PUT", "/merge_requests/15", 200, updated_mr)
        .sequence("GET", "/merge_requests/15", [(200, current), (200, updated_mr)])
    )
    done = mrupdate.mr_update(
        profile=TWO_PROJECTS, client=gitlab_api(ok_transport), mr="15",
        project="acme/web", repo=str(tmp_path / "нет"),
        title=bad_title, allow_keys="APP-18482", apply=True,
    )
    assert done["ok"] is True and done["status"] == "updated" and done["verified"] is True
    assert done["description-keys"]["allowed"] == ["APP-18482"]
    assert "warning" not in done
    assert ok_transport.made("PUT", "/merge_requests/15")


def test_mr_update_title_and_description_foreign_keys_reported_together(tmp_path):
    """Foreign issue keys in both --title and --description-file report the combined title and description location."""
    current = {
        **MR_OPEN, "iid": 15, "source_branch": BUG_BRANCH,
        "title": "WEB-309 Кодировка", "description": "",
    }
    transport = RouteTransport().add("GET", "/merge_requests/15", 200, current)
    blocked = mrupdate.mr_update(
        profile=TWO_PROJECTS, client=gitlab_api(transport), mr="15",
        project="acme/web", repo=str(tmp_path / "нет"),
        title="WEB-309 Кодировка, как в APP-18482",
        description_file=description(tmp_path, "Связано с WEB-292.\n"),
        apply=True,
    )
    assert blocked["ok"] is False and blocked["status"] == "blocked"
    assert blocked["error"].startswith("в заголовке и описании MR ключи других задач: APP-18482, WEB-292 –")
    assert not transport.made("PUT", "/merge_requests/15")


# -- where keys appear and where the title comes from -------------------------------


def test_the_refusal_names_where_the_keys_stand():
    """The integration scans both title and description, and the rejection names where the key was
    found.
    """
    assert gitlab.keys_place(["APP-1"], title="Тема APP-1", description="текст") == "в заголовке MR"
    assert gitlab.keys_place(["APP-1"], title="Тема", description="см. APP-1") == "в описании MR"
    assert gitlab.keys_place(
        ["APP-1", "APP-2"], title="Тема APP-1", description="см. APP-2"
    ) == "в заголовке и описании MR"
    # A key found in neither location is still reported as description, preserving prior
    # behavior.
    assert gitlab.keys_place(["APP-1"]) == "в описании MR"
    refusal = gitlab.foreign_keys_refusal(["APP-1"], where="в заголовке MR")
    assert refusal.startswith("в заголовке MR ключи других задач: APP-1 –")
    assert "--force этого разрешения не дает" in refusal


def _issue_with_summary(summary):
    """Jira returns issue WEB-309 with a summary used by the mr step to build the title."""
    card = {
        "key": "WEB-309",
        "fields": {
            "summary": summary,
            "status": {"name": "В работе", "id": "3"},
            "issuetype": {"name": "Ошибка"},
        },
    }
    transport = RouteTransport().add("GET", "/issue/WEB-309", 200, card)
    return JsonApi(base="https://issues.example.com/rest/api/2", transport=transport)


def test_a_title_from_the_theme_of_the_task_is_checked_too(work, tmp_path):
    """Without --title, the title comes from the issue summary, so a foreign key there links the MR
    just like in the description. Dry run reports it and hints at --title; --apply neither
    creates the MR nor pushes.
    """
    jira_client = _issue_with_summary("Кодировка, как в APP-18482")

    def run(apply):
        transport = RouteTransport().add("GET", "/merge_requests?", 200, [])
        closing = taskclose.Closing(
            "WEB-309",
            BUG_BRANCH,
            profile=TWO_PROJECTS,
            repo=str(work),
            project="4242",
            apply=apply,
            gitlab_client=gitlab_api(transport),
            jira_client=jira_client,
        )
        return closing.step_mr(), transport

    planned, _ = run(False)
    assert planned["status"] == "planned", planned
    assert planned["expected-title"] == "WEB-309 Кодировка, как в APP-18482"
    assert planned["description-keys"]["foreign"] == ["APP-18482"]
    assert planned["warning"].startswith("в заголовке MR ключи других задач: APP-18482 –")
    assert "запись под --apply остановится" in planned["warning"]
    assert "свой заголовок задается ключом --title" in planned["warning"]

    blocked, transport = run(True)
    assert blocked["status"] == "blocked", blocked
    assert "свой заголовок задается ключом --title" in blocked["message"]
    assert not transport.made("POST", "/merge_requests")
    assert git(work, "ls-remote", "origin", BUG_BRANCH) == "", "ветка не запушена"


def test_a_theme_without_keys_of_other_tasks_passes_as_before(work, tmp_path):
    """A summary with own issue key and key-like words does not block the step."""
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])
    closing = taskclose.Closing(
        "WEB-309",
        BUG_BRANCH,
        profile=TWO_PROJECTS,
        repo=str(work),
        project="4242",
        gitlab_client=gitlab_api(transport),
        jira_client=_issue_with_summary("Кодировка UTF-8 в ответе ExtAPI"),
    )

    result = closing.step_mr()

    assert result["status"] == "planned", result
    assert result["description-keys"] == {"own": ["WEB-309"], "foreign": [], "key-like": ["UTF-8"]}
    assert "warning" not in result


def test_mr_create_opens_the_mr_with_the_keys_it_was_allowed(work, tmp_path):
    """A new MR with an allowed key is created as before using the description file."""
    created = {
        **MR_OPEN, "iid": 63, "source_branch": BUG_BRANCH, "title": "WEB-309 Кодировка ответа ExtAPI",
        "description": TEXT,
    }
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/merge_requests", 201, created)
        .add("GET", "/merge_requests/63", 200, created)
    )

    report = taskclose.mr_create(
        BUG_BRANCH,
        profile=CONTOUR,
        repo=str(work),
        project="4242",
        title="WEB-309 Кодировка ответа ExtAPI",
        description_file=description(tmp_path),
        allow_keys="WEB-292",
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(transport),
    )

    mr = next(step for step in report["steps"] if step["step"] == "mr")
    assert mr["status"] == "ok", mr
    assert mr["description-keys"]["allowed"] == ["WEB-292"]
    posted = json.loads(next(c for c in transport.calls if c["method"] == "POST")["data"])
    assert posted["description"] == TEXT
    assert git(work, "ls-remote", "origin", BUG_BRANCH) != "", "ветка запушена"


@pytest.mark.parametrize(
    "argv, target",
    [
        (["task-close", "--issue", "WEB-309"], "close"),
        (["mr-create", "--source", BUG_BRANCH], "mr_create"),
        (["mr-update", "15", "--description-file", "описание.md"], "mr_update"),
    ],
)
def test_the_permission_reaches_the_procedure_from_the_command_line(monkeypatch, capsys, argv, target):
    """The flag is declared on all three MR-writing commands and passed through unchanged."""
    seen = {}

    def spy(*args, **values):
        seen.update(values)
        return {"ok": True, "mode": "dry-run", "steps": []}

    owner = commands.mrupdate if target == "mr_update" else commands.taskclose
    monkeypatch.setattr(owner, target, spy)
    assert cli.main([*argv, "--allow-keys", "WEB-292,APP-17995", "--quiet", "--json"]) == 0
    assert seen["allow_keys"] == "WEB-292,APP-17995"
    assert "ignored-keys" not in json.loads(capsys.readouterr().out)


# -- foreign issue keys in branch commit messages -----------------------------------
#
# The mr step pushes branch commits, and the GitLab-Jira integration also links keys in commit
# messages to foreign issues. Validation mirrors descriptions: dry run warns, --apply blocks
# before pushing, and --allow-keys permits it.

KEYED_TITLE = "Кодировка, как в WEB-292"


def keyed_commit(work, message=KEYED_TITLE) -> str:
    """Bugfix branch commit with a foreign issue key in its message; returns commit SHA."""
    (work / "ключ.txt").write_text(message + "\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", message, "-m", "Тело сообщения без ключей.")
    return git(work, "rev-parse", "HEAD")


def created_mr_routes():
    created = {
        **MR_OPEN, "iid": 63, "source_branch": BUG_BRANCH, "title": "WEB-309 Кодировка ответа ExtAPI",
    }
    return (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [])
        .add("POST", "/merge_requests", 201, created)
        .add("GET", "/merge_requests/63", 200, created)
    )


def mr_step(work, transport, **kwargs):
    kwargs.setdefault("title", "WEB-309 Кодировка ответа ExtAPI")
    report = taskclose.mr_create(
        BUG_BRANCH, profile=CONTOUR, repo=str(work), project="4242", step="mr",
        gitlab_client=gitlab_api(transport), **kwargs,
    )
    return report, next(step for step in report["steps"] if step["step"] == "mr")


def test_a_dry_run_names_the_keys_of_other_tasks_in_commit_messages(work):
    sha = keyed_commit(work)
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])

    report, mr = mr_step(work, transport)

    assert mr["status"] == "planned", mr
    keys = mr["commit-keys"]
    assert keys["foreign"] == ["WEB-292"]
    assert keys["commits"] == [
        {"sha": sha[:8], "title": KEYED_TITLE, "keys": ["WEB-292"], "pushed": False}
    ]
    assert mr["warning"].startswith(
        f"в сообщениях коммитов ветки ключи других задач: WEB-292 ({sha[:8]} \"{KEYED_TITLE}\")"
    )
    assert "--allow-keys WEB-292" in mr["warning"] and "\"WEB 292\"" in mr["warning"]
    assert "пуш под --apply остановится" in mr["warning"]
    assert "внимание: в сообщениях коммитов ветки" in brief.text(report, "mr-create")
    assert not transport.made("POST", "/merge_requests")


def test_the_push_stops_before_commits_with_the_keys_of_other_tasks(work, tmp_path):
    """Under --apply, a branch with such a commit is not pushed in either mr-create or task-close.
    """
    keyed_commit(work)
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])

    report, mr = mr_step(work, transport, apply=True, force=True)

    assert mr["status"] == "blocked", mr
    assert report["stopped-at"] == "mr"
    assert "ветка не запушена" in mr["message"]
    assert "--allow-keys WEB-292" in mr["message"] and "git commit --amend" in mr["message"]
    assert "--force этого разрешения не дает" in mr["message"]
    assert git(work, "ls-remote", "origin", BUG_BRANCH) == "", "ветка не запушена"
    assert not transport.made("POST", "/merge_requests")

    closing = taskclose.Closing(
        "WEB-309", BUG_BRANCH, profile=CONTOUR, repo=str(work), project="4242", apply=True,
        force=True, title="WEB-309 Кодировка",
        description_file=description(tmp_path, "Исправлена WEB-309.\n"),
        gitlab_client=gitlab_api(RouteTransport().add("GET", "/merge_requests?", 200, [])),
    )
    closed = closing.step_mr()
    assert closed["status"] == "blocked" and "WEB-292" in closed["message"], closed
    assert git(work, "ls-remote", "origin", BUG_BRANCH) == ""


def test_the_allowed_keys_let_the_commits_be_pushed(work):
    keyed_commit(work)
    transport = created_mr_routes()

    report, mr = mr_step(work, transport, apply=True, allow_keys="WEB-292")

    assert mr["status"] == "ok", mr
    assert mr["commit-keys"]["allowed"] == ["WEB-292"]
    assert "warning" not in mr
    assert git(work, "ls-remote", "origin", BUG_BRANCH) != "", "ветка запушена"
    assert transport.made("POST", "/merge_requests")


def test_commits_already_in_origin_are_named_but_do_not_hold_the_step(work):
    """Commits already on origin were processed when pushed: the step reports them without
    blocking, since rewriting pushed history breaks other clones.
    """
    sha = keyed_commit(work)
    git(work, "push", "-q", "-u", "origin", BUG_BRANCH)
    transport = created_mr_routes()

    report, mr = mr_step(work, transport, apply=True)

    assert mr["status"] == "ok", mr
    assert mr["commit-keys"]["commits"][0] == {
        "sha": sha[:8], "title": KEYED_TITLE, "keys": ["WEB-292"], "pushed": True,
    }
    assert "коммиты уже в origin" in mr["warning"]
    assert "остановится" not in mr["warning"]
    assert transport.made("POST", "/merge_requests")


def test_the_own_key_and_key_like_words_in_commits_warn_about_nothing(work):
    keyed_commit(work, "WEB-309: кодировка UTF-8")
    transport = RouteTransport().add("GET", "/merge_requests?", 200, [])

    report, mr = mr_step(work, transport)

    assert mr["commit-keys"] == {"own": ["WEB-309"], "foreign": [], "key-like": ["UTF-8"]}
    assert "warning" not in mr

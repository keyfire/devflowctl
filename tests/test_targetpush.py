"""Push a note commit to the target branch without cancelling other MRs' pipelines (`target-push`).

Pushing to the target branch (even with `[skip ci]`) cancels running MR pipelines. The command
lists active MR pipelines, waits for their verdict in a single wait pass, runs `git fetch`,
verifies `HEAD~1` matches the target branch tip, and only then pushes.

Uses a real local Git repository with an `origin` remote to verify single-commit pushes and
ensure dry-run never updates `origin` refs; GitLab is stubbed using the same `origin` tip at
request time.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from devflowctl import brief, cli, commands, gitlab, taskclose, vcs
from devflowctl.errors import ConfigError
from devflowctl.httpjson import JsonApi

from fixtures import CONTOUR, PIPELINE_SUCCESS, RouteTransport

# Project MR pipelines in `GET /pipelines?source=merge_request_event` response format: `ref`
# holds the MR number.
MR_RUNNING = {
    **PIPELINE_SUCCESS,
    "id": 175588,
    "status": "running",
    "ref": "refs/merge-requests/551/head",
    "created_at": "2026-09-25T00:14:37.892+03:00",
}
MR_DONE = {**MR_RUNNING, "status": "success"}
MR_OLD = {**PIPELINE_SUCCESS, "id": 175583, "ref": "refs/merge-requests/553/head"}


class Clock:
    """Paired clock and sleep stub: sleeping advances fake time without real delay."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def git(path, *args) -> str:
    done = subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True,
        encoding="utf-8",
     stdin=subprocess.DEVNULL)
    return done.stdout.strip()


def commit(path, name: str, text: str, message: str) -> str:
    (path / name).write_text(text, encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", message)
    return git(path, "rev-parse", "HEAD")


@pytest.fixture
def origin(tmp_path):
    """Bare `origin` repository with a `master` branch and one initial commit."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "master", str(bare)], check=True, stdin=subprocess.DEVNULL, capture_output=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    git(seed, "config", "user.email", "test@example.test")
    git(seed, "config", "user.name", "Тест")
    commit(seed, "handoff.md", "начало\n", "начало")
    git(seed, "push", "-q", "origin", "master")
    return bare


def clone(origin, tmp_path, name: str):
    tree = tmp_path / name
    subprocess.run(["git", "clone", "-q", str(origin), str(tree)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    git(tree, "config", "user.email", "test@example.test")
    git(tree, "config", "user.name", "Тест")
    return tree


@pytest.fixture
def record(origin, tmp_path):
    """Working repo with detached HEAD at `origin/master` and one handoff commit on top."""
    tree = clone(origin, tmp_path, "запись")
    git(tree, "checkout", "-q", "--detach", "origin/master")
    commit(tree, "handoff.md", "начало\nитог сессии\n", "Хэндофф: итог сессии [skip ci]")
    return tree


def origin_head(origin) -> str:
    return git(origin, "rev-parse", "refs/heads/master")


#: Protected branch rules for `master` in `GET /protected_branches/master` response format: push
#: disallowed for everyone ("No one") vs. allowed for maintainers.
RULE_NO_ONE = {
    "id": 292,
    "name": "master",
    "push_access_levels": [{
        "id": 489, "access_level": 0, "access_level_description": "No one",
        "deploy_key_id": None, "user_id": None, "group_id": None,
    }],
    "merge_access_levels": [{"id": 338, "access_level": 40, "access_level_description": "Maintainers"}],
    "allow_force_push": False,
}
RULE_MAINTAINERS = {
    **RULE_NO_ONE,
    "push_access_levels": [{
        "id": 448, "access_level": 40, "access_level_description": "Maintainers",
        "deploy_key_id": None, "user_id": None, "group_id": None,
    }],
}


def routes(origin, pipelines, *, can_push=True, rule=None):
    """GitLab stub: MR pipelines from a reply queue, `master` tip read from `origin` at request
    time.

    The branch payload carries `protected` and `can_push` (reflecting the token's account).
    `rule` is the `GET /protected_branches/master` payload (`None` omits the route so
    unexpected requests fail).
    """
    transport = RouteTransport()
    transport.routes.append(
        ["GET", "source=merge_request_event", [(200, list(page)) for page in pipelines]]
    )
    if rule is not None:
        transport.add("GET", "/protected_branches/master", 200, rule)

    def branch(method, url, headers):
        card = {
            "name": "master",
            "protected": True,
            "can_push": can_push,
            "commit": {"id": origin_head(origin)},
        }
        return 200, json.dumps(card).encode("utf-8"), {}

    return transport.serve("/repository/branches/master", branch)


def pushing(record, transport, **kwargs):
    clock = Clock()
    return taskclose.target_push(
        profile=CONTOUR,
        repo=str(record),
        project="4242",
        gitlab_client=JsonApi(base="https://git.example.com/api/v4", transport=transport),
        sleep=clock.sleep,
        clock=clock,
        **kwargs,
    )


def step(report, name):
    return next(item for item in report["steps"] if item["step"] == name)


def test_a_dry_run_shows_the_running_mr_pipelines_and_the_plan_and_changes_nothing(origin, record):
    before = origin_head(origin)
    tracking = git(record, "rev-parse", "refs/remotes/origin/master")
    head = git(record, "rev-parse", "HEAD")
    transport = routes(origin, [[MR_RUNNING, MR_OLD]])

    report = pushing(record, transport)

    assert report["ok"] is True and report["mode"] == "dry-run", report["summary"]
    wait = step(report, "wait")
    assert wait["status"] == "planned"
    assert [card["id"] for card in wait["running"]] == [175588]
    assert wait["running"][0]["merge-request"] == 551
    assert "175588 (MR !551, running)" in wait["message"]
    push = step(report, "push")
    assert push["status"] == "planned" and push["needs"] == "--apply"
    assert push["target-head"] == {"sha": before, "source": "ветка GitLab"}
    assert f"git push origin HEAD:master" in push["message"]
    assert report["next"].endswith("--apply")
    # Nothing changed: neither `origin` nor the working repo's `origin/master` ref.
    assert origin_head(origin) == before
    assert git(record, "rev-parse", "refs/remotes/origin/master") == tracking
    assert git(record, "rev-parse", "HEAD") == head
    assert not [call for call in transport.calls if call["method"] != "GET"]


def test_the_push_waits_for_the_verdict_of_the_mr_pipelines_and_then_pushes(origin, record):
    head = git(record, "rev-parse", "HEAD")
    lines = []
    transport = routes(origin, [[MR_RUNNING, MR_OLD], [MR_RUNNING, MR_OLD], [MR_DONE, MR_OLD]])

    report = pushing(record, transport, apply=True, poll=30, log=lines.append)

    assert report["ok"] is True, report["summary"]
    wait = step(report, "wait")
    assert wait["status"] == "ok" and wait["ticks"] == 2 and wait["waited"] == 60
    assert wait["waited-for"] == [{**wait["waited-for"][0], "id": 175588, "status": "success"}]
    assert "175588 (MR !551, success)" in wait["message"]
    push = step(report, "push")
    assert push["status"] == "ok" and push["pushed"] is True
    assert origin_head(origin) == head
    assert push["target-after"] == {"sha": head, "source": "ветка GitLab"}
    assert "идут конвейеры MR: 175588 (MR !551, running)" in "\n".join(lines)


def test_the_push_is_one_fast_forward_and_never_forced(origin, record, monkeypatch):
    calls = []
    real = vcs.run

    def recording(repo, *args, **kwargs):
        calls.append(args)
        return real(repo, *args, **kwargs)

    monkeypatch.setattr(vcs, "run", recording)
    report = pushing(record, routes(origin, [[MR_OLD]]), apply=True)

    assert report["ok"] is True, report["summary"]
    pushes = [args for args in calls if args and args[0] == "push"]
    assert pushes == [("push", "origin", "HEAD:refs/heads/master")]
    assert ("fetch", "origin", "--prune") in calls


def neighbour_pushes(origin, tmp_path, name="чужое.md", text="запись соседа\n",
                     title="Запись соседа [skip ci]", count=1) -> str:
    """While waiting, a teammate pushed new commits to `master`, advancing its tip."""
    neighbour = clone(origin, tmp_path, "сосед")
    theirs = ""
    for number in range(count):
        suffix = f"-{number}" if count > 1 else ""
        theirs = commit(neighbour, name.replace(".md", f"{suffix}.md"), text, f"{title}{suffix}")
    git(neighbour, "push", "-q", "origin", "master")
    return theirs


def test_a_moved_target_is_carried_over_and_pushed(origin, record, tmp_path):
    """Rebase the single-commit note onto the updated `origin/master` and push it."""
    old_head = git(record, "rev-parse", "HEAD")
    author_date = git(record, "log", "-1", "--format=%aI")
    theirs = neighbour_pushes(origin, tmp_path, count=2)

    report = pushing(record, routes(origin, [[MR_OLD]]), apply=True)

    push = step(report, "push")
    assert report["ok"] is True and push["status"] == "ok", report["summary"]
    new_head = git(record, "rev-parse", "HEAD")
    assert new_head != old_head
    assert git(record, "rev-parse", "HEAD~1") == theirs
    assert origin_head(origin) == new_head
    assert push["carried"] == {"from": old_head, "to": new_head, "onto": theirs, "behind": 2}
    assert push["commit"]["sha"] == new_head
    assert "перенесена на свежий master" in push["message"] and "ушёл вперёд на 2" in push["message"]
    # Note commit preserves subject, body, and author timestamp; `master` contains both peers'
    # commits and the note.
    assert git(record, "log", "-1", "--format=%s") == "Хэндофф: итог сессии [skip ci]"
    assert git(record, "log", "-1", "--format=%aI") == author_date
    assert git(origin, "show", "refs/heads/master:handoff.md") == "начало\nитог сессии"
    assert git(origin, "cat-file", "-t", "refs/heads/master:чужое-1.md") == "blob"
    assert "перенесён" in brief.text(report, "target-push")


def test_a_carry_over_that_conflicts_leaves_the_record_as_it_was(origin, record, tmp_path):
    """When a peer edited the same handoff line, rebase hits a conflict: fails naming the file,
    leaving the working repo untouched and peers' commits intact.
    """
    old_head = git(record, "rev-parse", "HEAD")
    theirs = neighbour_pushes(origin, tmp_path, name="handoff.md", text="начало\nитог соседа\n")

    report = pushing(record, routes(origin, [[MR_OLD]]), apply=True)

    push = step(report, "push")
    assert report["ok"] is False and push["status"] == "blocked"
    assert push["conflicts"] == ["handoff.md"]
    assert "конфликтует: handoff.md" in push["message"] and "Каталог не тронут" in push["message"]
    assert git(record, "rev-parse", "HEAD") == old_head
    assert not vcs.rebase_in_progress(record)
    assert git(record, "status", "--porcelain") == ""
    assert origin_head(origin) == theirs, "чужая запись не снесена"


def test_uncommitted_changes_stop_the_carry_over_before_it_starts(origin, record, tmp_path):
    before = neighbour_pushes(origin, tmp_path)
    (record / "handoff.md").write_text("правка без коммита\n", encoding="utf-8")

    push = step(pushing(record, routes(origin, [[MR_OLD]]), apply=True), "push")

    assert push["status"] == "blocked"
    assert "незакоммиченные правки: handoff.md" in push["message"]
    assert origin_head(origin) == before
    assert (record / "handoff.md").read_text(encoding="utf-8") == "правка без коммита\n"


def test_new_mr_pipelines_after_the_carry_over_stop_the_push(origin, record, tmp_path):
    """Fails after waiting only if new MR pipelines started in the meantime (pushing would cancel
    them); the rebase is kept so retrying the command pushes it.
    """
    before = neighbour_pushes(origin, tmp_path)
    started = {**MR_RUNNING, "id": 175700, "ref": "refs/merge-requests/590/head"}

    report = pushing(record, routes(origin, [[MR_OLD], [started, MR_OLD]]), apply=True)

    push = step(report, "push")
    assert report["ok"] is False and push["status"] == "blocked"
    assert "завелись конвейеры MR: 175700 (MR !590, running)" in push["message"]
    assert "запись уже перенесена" in push["message"]
    assert push["new-mr-pipelines"][0]["id"] == 175700
    assert origin_head(origin) == before
    assert git(record, "rev-parse", "HEAD~1") == before


def test_a_pipeline_started_just_before_the_push_stops_it_without_a_carry_over(origin, record):
    """Pre-push check applies even without a rebase: fails if a pipeline started after waiting
    finished.
    """
    before = origin_head(origin)
    started = {**MR_RUNNING, "id": 175701, "ref": "refs/merge-requests/591/head"}

    report = pushing(record, routes(origin, [[MR_OLD], [started]]), apply=True)

    push = step(report, "push")
    assert push["status"] == "blocked" and "175701 (MR !591, running)" in push["message"]
    assert "перенесена" not in push["message"]
    assert origin_head(origin) == before


def test_a_dry_run_plans_the_carry_over_without_fetching(origin, record, tmp_path):
    """Dry-run changes nothing: without fetching, it does not know `master` moved ahead and reports
    it would rebase under `--apply` rather than failing.
    """
    neighbour_pushes(origin, tmp_path)
    tracking = git(record, "rev-parse", "refs/remotes/origin/master")
    head = git(record, "rev-parse", "HEAD")

    push = step(pushing(record, routes(origin, [[]])), "push")

    assert push["status"] == "planned" and push["needs"] == "--apply"
    assert "каталогу ещё не известна" in push["message"]
    assert "перенесёт запись" in push["message"] and "проверятся после git fetch" in push["message"]
    assert git(record, "rev-parse", "refs/remotes/origin/master") == tracking
    assert git(record, "rev-parse", "HEAD") == head


def test_a_dry_run_after_a_fetch_forecasts_the_carry_over(origin, record, tmp_path):
    neighbour_pushes(origin, tmp_path)
    git(record, "fetch", "-q", "origin")

    push = step(pushing(record, routes(origin, [[]])), "push")

    assert push["status"] == "planned"
    assert push["carry-forecast"] == "перенос пройдёт без конфликтов"
    assert push["behind"] == 1


def test_a_dry_run_after_a_fetch_names_the_conflict_in_advance(origin, record, tmp_path):
    neighbour_pushes(origin, tmp_path, name="handoff.md", text="начало\nитог соседа\n")
    git(record, "fetch", "-q", "origin")
    head = git(record, "rev-parse", "HEAD")

    push = step(pushing(record, routes(origin, [[]])), "push")

    assert push["status"] == "blocked" and push["conflicts"] == ["handoff.md"]
    assert git(record, "rev-parse", "HEAD") == head


def test_two_commits_on_an_old_snapshot_are_refused_and_not_carried(origin, record, tmp_path):
    before = neighbour_pushes(origin, tmp_path)
    commit(record, "skills.md", "урок\n", "Скиллы: урок сессии [skip ci]")

    push = step(pushing(record, routes(origin, [[MR_OLD]]), apply=True), "push")

    assert push["status"] == "blocked" and push["ahead"] == 2
    assert "пушится ровно один" in push["message"]
    assert origin_head(origin) == before


def test_more_than_one_commit_on_top_is_refused(origin, record):
    commit(record, "skills.md", "урок\n", "Скиллы: урок сессии [skip ci]")

    report = pushing(record, routes(origin, [[MR_OLD]]), apply=True)

    push = step(report, "push")
    assert push["status"] == "blocked" and push["ahead"] == 2
    assert "пушится ровно один" in push["message"]


def test_a_merge_commit_on_top_is_refused(origin, record):
    base = git(record, "rev-parse", "HEAD~1")
    git(record, "checkout", "-q", "-b", "сбоку", base)
    commit(record, "side.md", "сбоку\n", "Сбоку")
    git(record, "checkout", "-q", "--detach", "HEAD@{2}")
    git(record, "merge", "-q", "--no-ff", "-m", "Слияние", "сбоку")

    push = step(pushing(record, routes(origin, [[MR_OLD]]), apply=True), "push")

    assert push["status"] == "blocked" and "коммит слияния" in push["message"]


def test_mr_pipelines_that_do_not_finish_leave_the_record_unpushed(origin, record):
    before = origin_head(origin)
    report = pushing(record, routes(origin, [[MR_RUNNING]]), apply=True, pipeline_timeout=60)

    wait = step(report, "wait")
    assert report["ok"] is False and report["stopped-at"] == "wait"
    assert wait["status"] == "timeout" and "175588 (MR !551, running)" in wait["message"]
    assert [item["step"] for item in report["steps"]] == ["access", "wait"]
    assert origin_head(origin) == before


def test_nothing_to_push_is_done(origin, tmp_path):
    tree = clone(origin, tmp_path, "пусто")
    push = step(pushing(tree, routes(origin, [[MR_OLD]])), "push")

    assert push["status"] == "done" and "пушить нечего" in push["message"]


def test_a_head_that_the_target_already_holds_is_done_even_before_a_fetch(origin, tmp_path):
    """Working repo where the note was already pushed and `master` advanced later: `HEAD` is an
    ancestor of the local `origin/master`, so dry-run without `fetch` reports nothing to
    push rather than branch divergence.
    """
    tree = clone(origin, tmp_path, "уехала")
    neighbour = clone(origin, tmp_path, "сосед")
    commit(neighbour, "чужое.md", "запись соседа\n", "Запись соседа [skip ci]")
    git(neighbour, "push", "-q", "origin", "master")

    push = step(pushing(tree, routes(origin, [[MR_OLD]])), "push")

    assert push["status"] == "done", push
    assert "пушить нечего" in push["message"]


def test_the_wait_command_knows_the_mr_pipelines_too(origin, record):
    """Same wait behavior via the standalone `wait` command without pushing."""
    clock = Clock()
    report = taskclose.wait(
        "mr-pipelines",
        profile=CONTOUR,
        repo=str(record),
        project="4242",
        gitlab_client=JsonApi(
            base="https://git.example.com/api/v4",
            transport=routes(origin, [[MR_RUNNING], [MR_DONE]]),
        ),
        sleep=clock.sleep,
        clock=clock,
    )
    wait = report["steps"][-1]
    assert report["ok"] is True and wait["status"] == "ok" and wait["ticks"] == 1
    assert "target-push" in report["next"]


def closed_pipelines(origin, *, builds="enabled"):
    """Pipeline listing returns 403; the project payload indicates whether CI is enabled.

    The project route is registered last because its path is a prefix of all other routes.
    """
    transport = routes(origin, [])
    transport.routes.insert(
        0, ["GET", "source=merge_request_event", [(403, {"message": "403 Forbidden"})]]
    )
    card = {"id": 4242, "builds_access_level": builds, "jobs_enabled": builds != "disabled"}
    return transport.add("GET", "/projects/4242", 200, card)


def test_access_denied_to_the_pipelines_stops_before_the_push(origin, record):
    before = origin_head(origin)
    report = pushing(record, closed_pipelines(origin), apply=True)

    assert report["ok"] is False and step(report, "wait")["status"] == "failed"
    assert origin_head(origin) == before


def test_a_project_without_ci_has_no_mr_pipelines_to_wait_for(origin, record):
    """When a repository has CI disabled, listing pipelines returns 403 and must not fail the wait
    step.
    """
    head = git(record, "rev-parse", "HEAD")

    report = pushing(record, closed_pipelines(origin, builds="disabled"), apply=True)

    wait = step(report, "wait")
    assert report["ok"] is True, report["summary"]
    assert wait["status"] == "done" and wait["ci"] == "disabled"
    assert "CI у проекта выключен (builds_access_level: disabled)" in wait["message"]
    assert step(report, "push")["status"] == "ok" and origin_head(origin) == head
    assert "CI у проекта выключен – конвейеров MR нет" in brief.text(report, "target-push")


# -- protected target with push disabled -----------------------------------------
#
# Check push permission as the first step (including in dry-run) instead of discovering it from
# a `git push` failure after waiting on MR pipelines.


def test_a_target_closed_to_everyone_is_named_in_the_dry_run(origin, record):
    transport = routes(origin, [[MR_RUNNING]], can_push=False, rule=RULE_NO_ONE)

    report = pushing(record, transport)

    access = step(report, "access")
    assert report["ok"] is False and report["stopped-at"] == "access"
    assert [item["step"] for item in report["steps"]] == ["access"]
    assert access["status"] == "blocked" and access["can-push"] is False
    assert access["push-access"] == ["No one"]
    assert "push в master закрыт для всех" in access["message"]
    assert "\"Allowed to push\" – No one" in access["message"]
    assert "mr-create" in access["message"] and "отдельном репозитории" in access["message"]
    assert report["next"] == access["message"]
    # MR pipelines were not queried: no point waiting on a push-locked branch.
    assert not transport.made("GET", "merge_request_event")


def test_a_closed_target_stops_the_apply_before_the_wait_and_the_fetch(origin, record, tmp_path):
    before = origin_head(origin)
    neighbour_pushes(origin, tmp_path)
    tracking = git(record, "rev-parse", "refs/remotes/origin/master")
    transport = routes(origin, [[MR_RUNNING]], can_push=False, rule=RULE_NO_ONE)

    report = pushing(record, transport, apply=True, pipeline_timeout=600)

    assert report["stopped-at"] == "access"
    assert not transport.made("GET", "merge_request_event")
    assert git(record, "rev-parse", "refs/remotes/origin/master") == tracking, "git fetch не было"
    assert origin_head(origin) != before  # peer succeeded before the note


def test_a_role_below_the_rule_is_named_as_closed_for_the_token(origin, record):
    """Push is allowed for maintainers but not for the token account: check rule wording and
    refusal attribution.
    """
    report = pushing(record, routes(origin, [[]], can_push=False, rule=RULE_MAINTAINERS))

    access = step(report, "access")
    assert access["status"] == "blocked"
    assert "закрыт учётной записи токена" in access["message"]
    assert "\"Allowed to push\" – Maintainers" in access["message"]


def test_an_open_target_goes_on_to_the_wait_without_reading_the_rule(origin, record):
    """`can_push` already settles access for the account: the protection rule route is not fetched
    (omitted from routes so an extra request would fail).
    """
    report = pushing(record, routes(origin, [[]]))

    access = step(report, "access")
    assert access["status"] == "ok" and "открыт" in access["message"]
    assert [item["step"] for item in report["steps"]] == ["access", "wait", "push"]


def test_an_unread_branch_card_leaves_the_right_unchecked_and_goes_on(origin, record):
    transport = RouteTransport()
    transport.routes.append(["GET", "source=merge_request_event", [(200, [])]])
    transport.add("GET", "/repository/branches/master", 500, {"message": "500 Internal Server Error"})

    report = pushing(record, transport)

    access = step(report, "access")
    assert access["status"] == "skip" and "не проверено" in access["message"]
    assert step(report, "wait")["status"] == "done"


def test_the_rule_words_of_the_live_answers():
    assert gitlab.push_levels(RULE_NO_ONE) == ["No one"]
    assert gitlab.push_closed_for_all(RULE_NO_ONE) is True
    assert gitlab.push_closed_for_all(RULE_MAINTAINERS) is False
    named_user = {"push_access_levels": [{"access_level": 0, "user_id": 42}]}
    assert gitlab.push_closed_for_all(named_user) is False
    assert gitlab.push_closed_for_all({}) is False


def test_the_command_is_declared_for_both_surfaces_before_wait():
    names = [spec.name for spec in commands.specs(mcp_only=True)]
    assert names[names.index("target-push") + 1] == "wait"
    parsed = cli.build_parser().parse_args(
        ["target-push", "--repo", "C:/Users/me/work/repo", "--apply", "--pipeline-timeout", "600", "--poll", "30"]
    )
    assert (parsed.repo, parsed.apply, parsed.pipeline_timeout, parsed.poll) == (
        "C:/Users/me/work/repo", True, 600, 30
    )
    assert cli.build_parser().parse_args(["target-push"]).apply is False


def test_the_brief_form_names_the_pipelines_and_the_commit(origin, record):
    report = pushing(record, routes(origin, [[MR_RUNNING]]))
    text = brief.text(report, "target-push")

    assert "идут конвейеры MR: 175588 !551" in text
    assert "Хэндофф: итог сессии [skip ci]" in text
    assert text.splitlines()[0] == "target-push · HEAD -> master · сухой прогон"


def test_a_directory_that_is_not_git_is_refused(tmp_path, origin):
    report = pushing(tmp_path / "нет", routes(origin, [[]]))
    assert report["ok"] is False
    assert "не является рабочим деревом git" in step(report, "push")["message"]


def test_the_unknown_wait_names_all_three_kinds():
    with pytest.raises(ConfigError) as error:
        taskclose.wait("пайплайн", profile=CONTOUR, gitlab_client=object())
    assert "mr-pipelines" in str(error.value)


# -- foreign issue keys in note commit message -----------------------------------
#
# GitLab-Jira integration links and comments on every issue key mentioned in a commit message.
# `target-push` applies the same check as `mr`: warn in dry-run, fail under `--apply` before
# waiting on MR pipelines or pushing, and allow override via `--allow-keys`.

KEYED_RECORD = "Хэндофф: WEB-325 влита и закрыта [skip ci]"


@pytest.fixture
def keyed(origin, tmp_path):
    """Working repo whose commit message references issue `WEB-325`."""
    tree = clone(origin, tmp_path, "запись с ключом")
    git(tree, "checkout", "-q", "--detach", "origin/master")
    commit(tree, "handoff.md", "начало\nWEB-325 влита\n", KEYED_RECORD)
    return tree


def test_a_dry_run_warns_about_the_keys_in_the_record_message(origin, keyed):
    head = git(keyed, "rev-parse", "HEAD")

    report = pushing(keyed, routes(origin, [[MR_RUNNING]]))

    assert report["ok"] is True, report["summary"]
    access = step(report, "access")
    assert access["status"] == "ok"
    assert access["commit-keys"]["foreign"] == ["WEB-325"]
    assert access["commit-keys"]["commits"] == [
        {"sha": head[:8], "title": KEYED_RECORD, "keys": ["WEB-325"], "pushed": False}
    ]
    assert access["warning"].startswith(
        f"в сообщении коммита записи ключи других задач: WEB-325 ({head[:8]} "
    )
    assert "--allow-keys WEB-325" in access["warning"] and "\"WEB 325\"" in access["warning"]
    assert "git commit --amend)" in access["warning"]
    assert "пуш под --apply остановится" in access["warning"]
    assert "внимание: в сообщении коммита записи" in brief.text(report, "target-push")
    assert step(report, "push")["status"] == "planned"


def test_the_apply_refuses_the_keyed_record_before_the_wait_and_the_push(origin, keyed):
    before = origin_head(origin)
    tracking = git(keyed, "rev-parse", "refs/remotes/origin/master")
    transport = routes(origin, [[MR_RUNNING]])

    report = pushing(keyed, transport, apply=True, pipeline_timeout=600)

    access = step(report, "access")
    assert report["ok"] is False and report["stopped-at"] == "access", report["summary"]
    assert [item["step"] for item in report["steps"]] == ["access"]
    assert access["status"] == "blocked"
    assert "запись не запушена" in access["message"]
    assert "--allow-keys WEB-325" in access["message"] and "--force" not in access["message"]
    assert report["next"] == access["message"]
    # No pipeline wait, no `git fetch`, and no push.
    assert not transport.made("GET", "merge_request_event")
    assert git(keyed, "rev-parse", "refs/remotes/origin/master") == tracking
    assert origin_head(origin) == before


def test_the_allowed_key_lets_the_record_go(origin, keyed):
    head = git(keyed, "rev-parse", "HEAD")

    report = pushing(keyed, routes(origin, [[MR_OLD]]), apply=True, allow_keys="web-325")

    assert report["ok"] is True, report["summary"]
    access = step(report, "access")
    assert access["commit-keys"]["allowed"] == ["WEB-325"] and "warning" not in access
    assert step(report, "push")["status"] == "ok" and origin_head(origin) == head


def test_a_key_left_out_of_the_permission_still_holds_the_record(origin, keyed):
    report = pushing(keyed, routes(origin, [[MR_OLD]]), apply=True, allow_keys="WEB-1")

    access = step(report, "access")
    assert access["status"] == "blocked" and "WEB-325" in access["message"]


def test_words_that_only_look_like_keys_hold_nothing(origin, tmp_path):
    """Keys outside the configured project (`EL-2`) and key-like tokens (`UTF-8`) are not treated
    as issue keys.
    """
    tree = clone(origin, tmp_path, "запись без задач")
    git(tree, "checkout", "-q", "--detach", "origin/master")
    head = commit(tree, "handoff.md", "начало\nобзор\n", "Обзор EL-2 и кодировка UTF-8 [skip ci]")

    report = pushing(tree, routes(origin, [[MR_OLD]]), apply=True)

    access = step(report, "access")
    assert report["ok"] is True, report["summary"]
    assert access["commit-keys"] == {"own": [], "foreign": [], "key-like": ["EL-2", "UTF-8"]}
    assert "warning" not in access
    assert origin_head(origin) == head


def test_the_push_step_checks_a_record_the_access_step_did_not_see(origin, keyed):
    """Under `--apply`, the push step verifies any unvalidated commit message (if HEAD changed
    during the wait) before running `git fetch`.
    """
    tracking = git(keyed, "rev-parse", "refs/remotes/origin/master")
    closing = taskclose.Closing(
        "", "HEAD", profile=CONTOUR, repo=str(keyed), project="4242", apply=True,
        gitlab_client=JsonApi(base="https://git.example.com/api/v4", transport=routes(origin, [[MR_OLD]])),
    )

    outcome = closing.step_push()

    assert outcome["status"] == "blocked" and "запись не запушена" in outcome["message"]
    assert git(keyed, "rev-parse", "refs/remotes/origin/master") == tracking


def test_the_permission_reaches_the_command_and_its_repeat(monkeypatch, capsys, origin, keyed):
    seen = {}

    def spy(**values):
        seen.update(values)
        return {"ok": True, "mode": "dry-run", "steps": []}

    monkeypatch.setattr(commands.taskclose, "target_push", spy)
    assert cli.main([
        "target-push", "--repo", str(keyed), "--allow-keys", "WEB-325", "--quiet", "--json",
    ]) == 0
    assert seen["allow_keys"] == "WEB-325"
    monkeypatch.undo()
    # Retrying after waiting carries the override flag; without it, the commit would be rejected
    # again.
    report = pushing(keyed, routes(origin, [[MR_RUNNING]]), allow_keys="WEB-325")
    assert "--allow-keys WEB-325 --apply" in report["next"]


def test_target_push_fetches_target_past_stale_foreign_refspec(origin, record, tmp_path):
    """A stale deleted foreign branch in `remote.origin.fetch` must not block `target-push`
    from fetching `origin/master`, carrying the commit over, and pushing.
    """
    git(record, "config", "--unset-all", "remote.origin.fetch")
    git(
        record,
        "config",
        "--add",
        "remote.origin.fetch",
        "+refs/heads/deleted-foreign:refs/remotes/origin/deleted-foreign",
    )
    git(
        record,
        "config",
        "--add",
        "remote.origin.fetch",
        "+refs/heads/master:refs/remotes/origin/master",
    )
    theirs = neighbour_pushes(origin, tmp_path)

    report = pushing(record, routes(origin, [[MR_OLD]]), apply=True)

    push = step(report, "push")
    assert report["ok"] is True and push["status"] == "ok", report["summary"]
    assert git(record, "rev-parse", "HEAD~1") == theirs
    assert origin_head(origin) == git(record, "rev-parse", "HEAD")

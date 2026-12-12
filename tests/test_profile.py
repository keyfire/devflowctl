"""Contour profile: parsing, projects, lookup, and validation errors.

Verifies the core package invariant: a contour is defined by configuration rather than code, and
represents servers rather than a project. Tests verify the mechanics - merging contour defaults
with project sections, source precedence, failing on unknown keys, and requiring mandatory
values at access time.
"""

from __future__ import annotations

import json

import pytest

from devflowctl import brief, cli, profile
from devflowctl.errors import ConfigError

MINIMAL = {
    "name": "минимальный",
    "jira": {"base": "https://issues.example.com", "done-status": "Готово"},
    "gitlab": {"base": "https://git.example.com", "branch": "task/{issue}"},
    "confluence": {"base": "https://wiki.example.com", "space": "COMMON"},
    "projects": {
        "LIB": {"jira-id": 7, "gitlab-project": "группа/репо", "target": "lib/master"},
        # Same repository, different branch and different closing status name - multi-project
        # repo layout where main config and extension share a repo with distinct workflows.
        "EXT": {"gitlab-project": "группа/репо", "target": "ext/master", "done-status": "Закрыто"},
    },
}

TEXT = """
name = "файловый"
[jira]
base = "https://issues-file.example.com"
[gitlab]
project = 11
"""


# -- parsing ---------------------------------------------------------------------


def test_sections_are_parsed_with_kebab_keys():
    """Keys are kebab-case in the file and accessed as snake_case fields in code."""
    contour = profile.parse(
        {"jira": {"done-status": ["Готово"], "done-transition": 31}}, source="тест"
    )
    assert contour.jira.done_status == ("Готово",)
    assert contour.jira.done_transition == 31


def test_single_status_may_be_written_as_a_string():
    """`done-status = "Готово"` reads more naturally than a single-element list."""
    assert profile.parse({"jira": {"done-status": "Готово"}}).jira.done_status == ("Готово",)


def test_gitlab_project_takes_a_number_and_a_path():
    """GitLab accepts both numeric IDs and paths - the profile must not require quotes."""
    assert profile.parse({"gitlab": {"project": 209}}).gitlab.project == "209"
    assert profile.parse({"gitlab": {"project": "acme/app"}}).gitlab.project == "acme/app"


def test_unknown_key_is_refused_with_the_list_of_known_ones():
    """Otherwise a typo would silently fall back to the default."""
    with pytest.raises(ConfigError) as error:
        profile.parse({"jira": {"done-statas": "Готово"}})
    assert "done-statas" in str(error.value)
    assert "done-status" in str(error.value)


def test_unknown_key_inside_a_project_names_the_project():
    with pytest.raises(ConfigError) as error:
        profile.parse({"projects": {"LIB": {"gitlab-repo": "x"}}})
    assert "projects.LIB" in str(error.value)


def test_unknown_section_is_refused():
    with pytest.raises(ConfigError) as error:
        profile.parse({"jra": {"base": "https://issues.example.com"}})
    assert "jra" in str(error.value)


def test_wrong_type_is_refused_by_the_name_of_the_key():
    with pytest.raises(ConfigError) as error:
        profile.parse({"net": {"timeout": "долго"}})
    assert "timeout" in str(error.value) and "число" in str(error.value)


def test_list_of_env_names_must_not_be_a_number():
    with pytest.raises(ConfigError) as error:
        profile.parse({"jira": {"password-env": 5}})
    assert "список строк" in str(error.value)


def test_missing_value_is_demanded_only_when_it_is_needed():
    """A contour without Confluence does not need it - failure happens on access."""
    contour = profile.parse({"jira": {"base": "https://issues.example.com"}}, source="тест")
    assert contour.jira.base
    with pytest.raises(ConfigError) as error:
        contour.need("confluence", "base")
    assert "[confluence] base" in str(error.value)


# -- projects --------------------------------------------------------------------


def test_project_key_comes_from_the_issue_key():
    assert profile.issue_project("APP-17309") == "APP"
    assert profile.issue_project("web-33") == "WEB"
    assert profile.issue_project("") == ""


def test_project_section_overrides_the_contour():
    settings = profile.parse(MINIMAL, source="тест").settings("LIB-42")
    assert settings.described is True
    assert settings.gitlab_project == "группа/репо"
    assert settings.target == "lib/master"
    assert settings.jira_id == 7
    # Values omitted from the project section are inherited from the contour.
    assert settings.done_status == ("Готово",)
    assert settings.branch_for("LIB-42") == "task/LIB-42"
    assert settings.confluence_space == "COMMON"


def test_two_projects_share_a_repository_with_different_branches():
    """Multi-project repo layout: one repository with distinct target branches and closing rules.
    """
    contour = profile.parse(MINIMAL, source="тест")
    lib, ext = contour.settings("LIB-1"), contour.settings("EXT-1")
    assert lib.gitlab_project == ext.gitlab_project
    assert (lib.target, ext.target) == ("lib/master", "ext/master")
    assert (lib.done_status, ext.done_status) == (("Готово",), ("Закрыто",))


def test_unknown_project_falls_back_to_the_contour_and_says_so():
    """Not a block: closing an issue in an unconfigured project is allowed, with a notice."""
    settings = profile.parse(MINIMAL, source="тест").settings("НОВЫЙ-1")
    assert settings.described is False
    assert settings.target == "master"
    assert "НОВЫЙ" in settings.note() and "[projects.НОВЫЙ]" in settings.note()
    # Negative control: a configured project produces no notice.
    assert profile.parse(MINIMAL).settings("LIB-1").note() == ""


def test_the_note_of_an_unknown_project_names_where_the_target_comes_from():
    """Target for an unconfigured project is taken from the GitLab project's default branch. The
    run records the target source in the notice, while the `profile` command does not query
    GitLab and states the rule itself.
    """
    settings = profile.parse(MINIMAL, source="тест").settings("НОВЫЙ-1")
    found = settings.note(target="develop", target_source="ветка по умолчанию проекта GitLab g/p")
    assert "develop" in found and "ветка по умолчанию проекта GitLab g/p" in found
    rule = settings.note()
    assert "default_branch" in rule
    # The contour target remains the fallback, and the notice names it.
    assert "master" in rule


def test_settings_card_carries_the_applied_values():
    card = profile.parse(MINIMAL, source="тест").settings("EXT-9").card()
    assert card["key"] == "EXT"
    assert card["gitlab-project"] == "группа/репо"
    assert card["done-status"] == ["Закрыто"]


def test_required_fields_of_a_type_are_read_from_the_project_section():
    """Workflow validator requirements are not exposed by the create screen (for example,
    "Затронуты версии" appears optional on the issue form, yet the server rejects creation).
    The profile is the only place to declare them ahead of time.
    """
    contour = profile.parse(
        {"projects": {"APP": {"required-fields": {"Ошибка": ["versions"], "*": "components"}}}},
        source="тест",
    )
    settings = contour.settings("APP-1")
    # Issue type name matching is case-insensitive; "*" matches any type.
    assert settings.required_for("ошибка") == ("versions", "components")
    assert settings.required_for("Задача") == ("components",)
    assert contour.settings("WEB-1").required_for("Ошибка") == ()
    assert settings.card()["required-fields"] == {"Ошибка": ["versions"], "*": ["components"]}
    assert profile.parse({}).settings("APP-1").card()["required-fields"] is None


def test_required_fields_must_be_a_table_of_type_to_fields():
    with pytest.raises(ConfigError) as error:
        profile.parse({"projects": {"APP": {"required-fields": ["versions"]}}})
    assert "required-fields" in str(error.value)
    with pytest.raises(ConfigError) as error:
        profile.parse({"projects": {"APP": {"required-fields": {"Ошибка": 5}}}})
    assert "Ошибка" in str(error.value)


def test_the_default_profile_records_the_validator_requirement_of_mc_bugs():
    """Validator required-fields in a parsed multi-project profile."""
    from jira_process import synthetic_contour

    contour = synthetic_contour()
    assert contour.settings("APP-1").required_for("Ошибка") == ("versions",)


def test_the_default_profile_records_the_validator_requirement_of_esite_bugs():
    """Per-type required-fields in a parsed multi-project profile."""
    from jira_process import synthetic_contour

    contour = synthetic_contour()
    assert contour.settings("WEB-1").required_for("Ошибка") == ("versions",)
    assert contour.settings("WEB-1").required_for("Задача") == ()


def test_the_default_profile_builds_documents_from_the_space_template():
    """Space template IDs and Jira app link fields in a parsed profile."""
    from jira_process import synthetic_contour

    contour = synthetic_contour()
    for key in ("WEB-1", "APP-1"):
        settings = contour.settings(key)
        assert settings.document_space_template == "10010", key
        assert settings.card()["document-space-template"] == "10010"
        assert settings.document_template == "200100", key
    assert contour.confluence.jira_server == "Acme Tracker"
    assert contour.confluence.jira_server_id == "00000000-0000-0000-0000-000000000001"


# -- sources ---------------------------------------------------------------------


def test_packaged_profiles_are_parsed():
    """Built-in profiles must always parse - otherwise the package is broken out of the box."""
    assert profile.DEFAULT_NAME in profile.available()
    for name in profile.available():
        contour = profile.parse(profile.read(profile.packaged_path(name)), name=name)
        assert contour.name


def test_default_profile_is_complete_enough_to_work():
    """The default profile defines every required setting needed by workflows."""
    contour = profile.load(profile.DEFAULT_NAME)
    for section, key in (
        ("jira", "base"),
        ("jira", "done-status"),
        ("gitlab", "base"),
        ("confluence", "base"),
        ("confluence", "space"),
    ):
        assert contour.need(section, key)
    assert contour.projects, "в профиле по умолчанию нет ни одного проекта"
    for key in contour.projects:
        assert contour.settings(f"{key}-1").described is True


def test_unknown_name_names_the_available_ones():
    with pytest.raises(ConfigError) as error:
        profile.load("несуществующий")
    assert profile.DEFAULT_NAME in str(error.value)


def test_missing_file_is_refused_by_path():
    with pytest.raises(ConfigError) as error:
        profile.load("C:/Users/me/missing.toml")
    assert "не найден" in str(error.value)


def test_argument_wins_over_environment(tmp_path):
    own = tmp_path / "свой.toml"
    own.write_text(TEXT, encoding="utf-8")
    contour = profile.load(str(own), environ={profile.ENV_PROFILE: profile.DEFAULT_NAME})
    assert contour.jira.base == "https://issues-file.example.com"
    assert str(own) in contour.source


def test_the_profile_remembers_how_it_was_named(tmp_path):
    """The rerun hint repeats `--profile` with the exact token passed by the caller.

    Auto-discovered profiles (`devflow.toml`, env var, built-in) will be found again
    automatically, so no `--profile` flag is needed.
    """
    own = tmp_path / "свой.toml"
    own.write_text(TEXT, encoding="utf-8")
    assert profile.load(str(own), environ={}).argument == str(own)
    assert profile.load(profile.DEFAULT_NAME, environ={}).argument == profile.DEFAULT_NAME
    (tmp_path / "devflowctl.toml").write_text(TEXT, encoding="utf-8")
    assert profile.load(start=tmp_path, environ={}).argument == ""
    assert profile.load(start=tmp_path, environ={profile.ENV_PROFILE: str(own)}).argument == ""


def test_environment_wins_over_the_local_file(tmp_path):
    (tmp_path / "devflowctl.toml").write_text(TEXT, encoding="utf-8")
    other = tmp_path / "из-переменной.toml"
    other.write_text('name = "переменная"\n[gitlab]\nproject = 99\n', encoding="utf-8")
    contour = profile.load(start=tmp_path, environ={profile.ENV_PROFILE: str(other)})
    assert contour.gitlab.project == "99"
    assert profile.ENV_PROFILE in contour.source


def test_local_file_is_found_up_the_tree(tmp_path):
    (tmp_path / "devflowctl.toml").write_text(TEXT, encoding="utf-8")
    deep = tmp_path / "модуль" / "внутри"
    deep.mkdir(parents=True)
    contour = profile.load(start=deep, environ={})
    assert contour.gitlab.project == "11"
    assert "devflowctl.toml" in contour.source


def test_packaged_profile_is_the_last_resort(tmp_path):
    """When nothing is specified, the built-in profile is used and reported as the source."""
    contour = profile.load(start=tmp_path, environ={})
    assert contour.name == profile.DEFAULT_NAME
    assert "встроенный" in contour.source


def test_example_profile_is_shipped_for_copying():
    text = profile.example()
    assert "[jira]" in text and "[gitlab]" in text and "[projects." in text


def test_card_names_the_source_of_the_contour(tmp_path):
    contour = profile.load(start=tmp_path, environ={})
    card = contour.card()
    assert card["name"] == profile.DEFAULT_NAME
    assert card["path"].endswith(".toml")
    assert card["projects"], "в карточке профиля не перечислены проекты"


def test_a_gitlab_project_shared_by_two_sections_with_their_own_targets_gives_no_target():
    """A branch without an issue key resolves the section via `gitlab-project`. A repository shared
    by two projects with separate targets yields no match, since picking one at random would
    be unsafe.
    """
    contour = profile.parse(MINIMAL, source="тест")
    assert contour.target_for_gitlab("группа/репо") == ("", "")
    assert contour.target_for_gitlab("чужая/репо") == ("", "")
    alone = profile.parse(
        {**MINIMAL, "projects": {"LIB": MINIMAL["projects"]["LIB"]}}, source="тест"
    )
    target, source = alone.target_for_gitlab("Группа/Репо")
    assert target == "lib/master" and "[projects.LIB]" in source


# -- project workflows: issue path to closing ------------------------------------
#
# When a project uses a multi-step workflow (e.g. "Acme: разработка") where an issue has no
# direct closing transition (e.g. "Проработка" -> "В плане" -> "В работе" -> "Проверка" ->
# "Закрыт", or a 12-step task flow), the transition path is configured in the profile by project
# and issue type rather than hardcoded.

FLOWS = {
    "projects": {
        "SITE": {
            "done-status": "Закрыт",
            "stage": "54",
            "workflow": {
                "Процесс ошибки": {
                    "types": ["1"],
                    "path": ["Проработка", "В плане", "В работе", "Закрыт"],
                    "values": {"resolution": 1},
                },
                "Процесс задачи": {
                    "types": ["Задача", "Доработка"],
                    "path": ["Новый", "Согласование", "В плане", "На закрытие"],
                    "done-status": ["На закрытие", "Закрыт"],
                    "required": {"Согласование": "Плановые трудозатраты в днях"},
                    "values": {"Разработчик": "{login}", "Этап релиза": "{stage}"},
                    "close-subtasks": ["Аудит:"],
                },
            },
        },
    },
}


def test_a_workflow_is_chosen_by_the_type_number_or_the_type_name():
    settings = profile.parse(FLOWS, source="тест").settings("SITE-1")
    assert settings.workflow_for("1", "Ошибка").name == "Процесс ошибки"
    # Issue type ID disambiguates homonyms: legacy "Ошибка" 10603 does not inherit this path.
    assert settings.workflow_for("10603", "Ошибка") is None
    assert settings.workflow_for("10200", "доработка").name == "Процесс задачи"
    assert settings.workflow_for("10101", "Анализ") is None


def test_a_workflow_keeps_its_path_ends_requirements_and_values():
    flow = profile.parse(FLOWS, source="тест").settings("SITE-1").workflow_for("10001", "Задача")
    assert flow.path == ("Новый", "Согласование", "В плане", "На закрытие")
    assert flow.finished() == ("На закрытие", "Закрыт")
    assert flow.position("в плане") == 2 and flow.position("Закрыт") == -1
    assert flow.required_for("согласование") == ("Плановые трудозатраты в днях",)
    assert flow.values == {"Разработчик": "{login}", "Этап релиза": "{stage}"}
    assert flow.close_subtasks == ("Аудит:",)
    bug = profile.parse(FLOWS, source="тест").settings("SITE-1").workflow_for("1", "")
    # Default path target is the last status; numeric values in `values` are read as strings.
    assert bug.finished() == ("Закрыт",) and bug.values == {"resolution": "1"}


def test_the_settings_card_shows_the_workflows():
    card = profile.parse(FLOWS, source="тест").settings("SITE-1").card()
    assert card["workflows"]["Процесс ошибки"]["path"][-1] == "Закрыт"
    assert card["workflows"]["Процесс задачи"]["close-subtasks"] == ["Аудит:"]
    assert profile.parse(MINIMAL, source="тест").settings("LIB-1").card()["workflows"] is None


@pytest.mark.parametrize(
    ("flow", "words"),
    [
        ({"path": ["А", "Б"]}, "types"),
        ({"types": ["1"], "path": ["А"]}, "хотя бы два"),
        ({"types": ["1"], "path": ["А", "Б", "а"]}, "назван дважды"),
        ({"types": ["1"], "path": ["А", "Б"], "required": {"В": ["поле"]}}, "нет на пути"),
        ({"types": ["1"], "path": ["А", "Б"], "values": {"поле": "{branch}"}}, "{branch}"),
        ({"types": ["1"], "path": ["А", "Б"], "values": {"поле": ["x"]}}, "ожидается строка"),
        ({"types": ["1"], "path": ["А", "Б"], "finish": "Б"}, "незнакомый ключ \"finish\""),
        ({"types": ["1"], "path": ["А", "Б"], "wait-subtasks": [" "]}, "пустое начало темы"),
        (
            {"types": ["1"], "path": ["А", "Б"], "close-subtasks": "Аудит", "wait-subtasks": "Аудит:"},
            "пересекается с \"Аудит\" из close-subtasks",
        ),
    ],
)
def test_a_broken_workflow_section_is_refused_by_its_place(flow, words):
    with pytest.raises(ConfigError) as error:
        profile.parse({"projects": {"SITE": {"workflow": {"Процесс": flow}}}})
    assert words in str(error.value)
    assert "SITE.workflow" in str(error.value)


def test_a_type_led_by_two_workflows_is_refused():
    flows = {
        "Первый": {"types": ["Задача"], "path": ["А", "Б"]},
        "Второй": {"types": ["задача"], "path": ["А", "В"]},
    }
    with pytest.raises(ConfigError) as error:
        profile.parse({"projects": {"SITE": {"workflow": flows}}})
    assert "уже ведёт процесс \"Первый\"" in str(error.value)


def test_a_workflow_keeps_the_subtasks_it_closes_apart_from_the_ones_it_waits_for():
    flows = {"projects": {"SITE": {"workflow": {"Процесс": {
        "types": ["1"], "path": ["А", "Б"],
        "close-subtasks": ["Аудит:"], "wait-subtasks": "Запуск задачи:",
    }}}}}
    flow = profile.parse(flows, source="тест").settings("SITE-1").workflow_for("1")
    assert flow.close_subtasks == ("Аудит:",) and flow.wait_subtasks == ("Запуск задачи:",)
    card = flow.card()
    assert card["close-subtasks"] == ["Аудит:"] and card["wait-subtasks"] == ["Запуск задачи:"]


def test_the_default_profile_waits_for_the_esite_process_subtasks_instead_of_closing_them():
    """wait-subtasks and workflow default values in a multi-project profile."""
    from jira_process import synthetic_contour

    contour = synthetic_contour()
    flow = contour.settings("WEB-1").workflow_for("10001", "Задача")
    assert flow.close_subtasks == ()
    assert flow.wait_subtasks == ("Аудит:", "Тестирование:", "Документирование:", "Запуск задачи:")
    assert flow.values["resolution"] == "1"
    assert contour.settings("APP-1").workflows == ()


def test_the_default_profile_leads_esite_bugs_to_closed():
    """Bug workflow path in a multi-project profile."""
    from jira_process import synthetic_contour

    settings = synthetic_contour().settings("WEB-1")
    flow = settings.workflow_for("1", "Ошибка")
    assert flow.path[-1] == "Закрыт" and "Аудит" not in flow.path
    assert flow.values["resolution"] == "1"
    assert settings.done_status == ("Закрыт",)


# -- running process older than package on disk ----------------------------------
#
# When a long-lived server (e.g. MCP) was started before a package upgrade, its in-memory code
# may reject a newly added key in the updated built-in profile on disk (such as `jira-server`
# under `[confluence]`). Such a key is not a typo: skip it with an actionable upgrade warning,
# while still rejecting genuine typos.


@pytest.fixture
def upgraded(monkeypatch):
    """Package upgraded under a running process: 0.17.0 in memory, 0.18.0 on disk."""
    monkeypatch.setattr(profile, "__version__", "0.17.0")
    monkeypatch.setattr(profile, "installed_version", lambda: "0.18.0")


def test_a_key_newer_than_the_running_code_is_skipped_with_a_warning(upgraded):
    contour = profile.parse(
        {"confluence": {"base": "https://wiki.example.com", "jira-servr": "Acme Tracker"}},
        source="тест",
    )
    assert contour.confluence.base == "https://wiki.example.com"
    (warning,) = contour.warnings
    assert warning.startswith("пропущен ключ \"jira-servr\" в секции [confluence] профиля:")
    assert "запущен с devflowctl 0.17.0, а установлен уже 0.18.0" in warning
    assert "перезапустите" in warning and "сервер MCP (devflowctl mcp)" in warning
    # The warning goes into the `profile-warnings` report field (`commands.invoke`), not the
    # issue card.
    assert "warnings" not in contour.card()


def test_everything_newer_than_the_code_is_skipped_the_same_way(upgraded):
    """New top-level section, workflow key, and field-value substitution."""
    contour = profile.parse(
        {
            "archive": {"space": "OLD"},
            "projects": {
                "SITE": {
                    "workflow": {
                        "Ошибка": {
                            "types": ["1"],
                            "path": ["Новый", "Закрыт"],
                            "reopen": "Новый",
                            "values": {"resolution": "1", "Ссылка": "{release}"},
                        }
                    }
                }
            },
        },
        source="тест",
    )
    flow = contour.settings("SITE-1").workflow_for("1")
    assert flow.values == {"resolution": "1"}, "поле с незнакомой подстановкой не уходит в Jira"
    heads = [
        "пропущен ключ верхнего уровня \"archive\" профиля:",
        "пропущен ключ \"reopen\" в секции [projects.SITE.workflow.\"Ошибка\"] профиля:",
        "пропущено значение поля \"Ссылка\" в [projects.SITE.workflow.\"Ошибка\"] values "
        "профиля (подстановка {release} этому процессу незнакома):",
    ]
    assert len(contour.warnings) == len(heads)
    for warning, head in zip(contour.warnings, heads):
        assert warning.startswith(head), warning
        assert "перезапустите" in warning


def test_a_typo_is_still_refused_and_the_refusal_names_the_version(monkeypatch):
    """Versions match: an unknown key is a typo and remains an error."""
    monkeypatch.setattr(profile, "__version__", "0.17.0")
    monkeypatch.setattr(profile, "installed_version", lambda: "0.17.0")
    with pytest.raises(ConfigError) as error:
        profile.parse({"gitlab": {"targt": "develop"}})
    assert "незнакомый ключ \"targt\" в секции [gitlab]" in str(error.value)
    assert "версии devflowctl новее этой (0.17.0), обновите пакет" in str(error.value)
    with pytest.raises(ConfigError, match="незнакомые ключи в профиле: archive"):
        profile.parse({"archive": {}})
    # Uninstalled source tree: no on-disk package version, so parsing stays strict.
    monkeypatch.setattr(profile, "installed_version", lambda: "")
    with pytest.raises(ConfigError):
        profile.parse({"gitlab": {"targt": "develop"}})


def _packaged_with(monkeypatch, tmp_path, extra: str) -> None:
    """Built-in `fresh` profile with a key the in-memory code does not yet recognize, simulating a
    post-upgrade state.
    """
    text = (profile.PACKAGED / f"{profile.DEFAULT_NAME}.toml").read_text(encoding="utf-8")
    assert "[confluence]\n" in text
    folder = tmp_path / "profiles"
    folder.mkdir()
    (folder / f"{profile.DEFAULT_NAME}.toml").write_text(
        text.replace("[confluence]\n", "[confluence]\n" + extra, 1), encoding="utf-8"
    )
    monkeypatch.setattr(profile, "PACKAGED", folder)


def test_the_live_case_the_packaged_profile_is_newer_than_the_code(monkeypatch, tmp_path):
    """Editable install: on-disk version matches in-memory version, yet the built-in profile is
    newer than the code. Since the built-in profile ships with the code, an unrecognized key
    indicates a pre-upgrade process rather than a typo.
    """
    monkeypatch.setattr(profile, "installed_version", lambda: profile.__version__)
    _packaged_with(monkeypatch, tmp_path, "future-key = \"Acme Tracker\"\n")

    contour = profile.load(profile.DEFAULT_NAME, environ={})

    assert contour.confluence.space == "DOCS"
    (warning,) = contour.warnings
    assert "пропущен ключ \"future-key\" в секции [confluence]" in warning
    assert "встроенный профиль example.toml новее кода в памяти" in warning
    # The same content in a user profile is a typo because it is not built-in.
    own = tmp_path / "свой.toml"
    own.write_text("[confluence]\nfuture-key = \"x\"\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="future-key"):
        profile.load(str(own), environ={})


def test_the_shipped_profile_loads_without_warnings():
    """Healthy package: the built-in profile parses completely with nothing skipped."""
    contour = profile.load(profile.DEFAULT_NAME, environ={})
    assert contour.name == "example"
    assert contour.warnings == ()
    assert contour.jira.base == "https://issues.example.com"
    assert "PROJ" in contour.projects


def test_the_command_line_answers_with_the_warning_and_the_typo_with_a_refusal(
    upgraded, monkeypatch, tmp_path, capsys
):
    """Custom CLI: skipped keys appear in `profile-warnings`, progress output, and summary."""
    own = tmp_path / "свой.toml"
    own.write_text("[confluence]\nbase = \"https://c.test\"\njira-servr = \"x\"\n", encoding="utf-8")

    assert cli.main(["profile", "--profile", str(own)]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    (warning,) = report["profile-warnings"]
    assert "пропущен ключ \"jira-servr\"" in warning
    assert "внимание: пропущен ключ \"jira-servr\"" in captured.err
    assert "внимание (профиль): пропущен ключ" in brief.text(report, "profile")
    # The compact `elemctl` output includes the field for any command.
    assert brief.page_answer({"ok": True, **report}, "confluence-get")["profile-warnings"] == [warning]

    # Versions match - the same key fails with exit code 1 and a version message.
    monkeypatch.setattr(profile, "installed_version", lambda: "0.17.0")
    assert cli.main(["profile", "--profile", str(own), "--quiet"]) == 1
    refusal = json.loads(capsys.readouterr().err)
    assert refusal["ok"] is False and "jira-servr" in refusal["error"]
    assert "profile-warnings" not in refusal

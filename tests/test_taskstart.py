"""Cycle start: creating a Jira issue and its design document.

Live-environment invariants encoded by both commands:
- Issue type names in a project may be non-unique (e.g. in WEB, "Задача" maps to both 10601 and 10001), so an ambiguous name without an ID must fail rather than pick arbitrarily.
- Stage and design-doc fields exist on APP screens but not on WEB screens: specifying a value with no target field must fail instead of silently dropping it.
- Jira acknowledges writes with an empty response, so every mutation is verified by re-reading.
- Creating a Confluence page verbatim from a template requires --force.

Tests run offline with stubbed transport.
"""

from __future__ import annotations

import dataclasses
import json
import urllib.parse

import pytest

from devflowctl import confluence, jira, profile as profiles, taskstart
from devflowctl.errors import ConfigError
from devflowctl.httpjson import JsonApi

import jira_process as process
from fixtures import (
    BASE_CONTOUR,
    BUG_FIELDS,
    CONFLUENCE_USER,
    CONTOUR,
    CREATEMETA_WEB,
    CREATEMETA_WEB_BUG,
    CREATEMETA_APP,
    CREATEMETA_APP_BUG,
    CREATED_ISSUE,
    DOC_PAGE,
    DOC_PAGE_FOUND,
    DOC_STORAGE,
    DOC_URL,
    DOCUMENT_FIELD,
    EDITMETA_WITH_DOCUMENT,
    EDITMETA_WITHOUT_DOCUMENT,
    ESTIMATE_FIELD,
    FIELDS_CATALOG,
    FULL_CONTOUR,
    ISSUE_DESCRIPTION,
    ISSUE_FULL,
    ISSUE_LONG_LIVED,
    ISSUE_NEW,
    ISSUE_WITH_STAGE,
    MACRO_STORAGE,
    MACRO_STORAGE_EDITED,
    MACRO_STORAGE_SAVED,
    REMOTE_LINKS,
    STAGE_FIELD,
    SEARCH_BASE,
    SPACE_TEMPLATE_CONTOUR,
    SPACE_TEMPLATE_DOC,
    SPACE_TEMPLATE_STORAGE,
    STAGE_PAGE,
    TEMPLATE_PAGE,
    TRANSITIONS,
    TRANSITIONS_OLD_PROCESS,
    VERSIONS_FIELD,
    VERSIONS_META,
    RouteTransport,
    createmeta_server,
    old_process_issue,
)


def jira_api(transport, login="alice"):
    client = JsonApi(base="https://issues.example.com/rest/api/2", transport=transport)
    # jira.api sets the reporter login from the profile because "Автор" is required on the
    # create screen.
    client.login = login
    return client


def confluence_api(transport):
    return JsonApi(base="https://wiki.example.com/rest/api", transport=transport)


def jira_routes(createmeta, *, issue=None, created=None, catalog=True):
    """Jira stub covering field metadata, create screen, and issue re-read.

    Mimics live createmeta_server query filtering: filtering by name returns only one type
    when two share the same name, which tests must account for.
    """
    transport = RouteTransport()
    if catalog:
        transport.add("GET", "/rest/api/2/field", 200, FIELDS_CATALOG)
    transport.serve("issue/createmeta", createmeta_server(createmeta))
    if created is not None:
        transport.add("POST", "/rest/api/2/issue", 201, created)
    if issue is not None:
        transport.add("GET", "/rest/api/2/issue/", 200, issue)
    return transport


# -- issue creation -------------------------------------------------------------


def test_ambiguous_type_name_stops_and_names_the_numbers():
    """Two distinct issue types in WEB share the name "Задача".

    The createmeta name filter hides this by returning only 10601, which previously caused
    silent creation with the wrong type. Without an explicit type ID in the profile to
    disambiguate, creation must abort.
    """
    transport = jira_routes(CREATEMETA_WEB)
    report = taskstart.issue_create(
        "Тема задачи",
        profile=CONTOUR,
        project="WEB",
        type_name="Задача",
        client=jira_api(transport),
    )
    assert report["ok"] is False, report
    assert "10601" in report["error"] and "10001" in report["error"]
    assert "--type-id" in report["error"]
    assert [card["id"] for card in report["types"]] == ["10601", "10001"]
    # Negative control: no issue was created.
    assert transport.made("POST", "/rest/api/2/issue") is False


def test_the_type_number_of_the_profile_settles_a_name_with_two_types():
    """The WEB profile specifies the target "Задача" ID (10001): when two types share the name,
    resolution uses the profile ID and records its source in the report.
    """
    transport = jira_routes(CREATEMETA_WEB)
    report = taskstart.issue_create(
        "Тема задачи",
        profile=FULL_CONTOUR,
        project="WEB",
        type_name="Задача",
        client=jira_api(transport),
    )
    assert report["ok"] is True, report
    assert report["type"] == {"id": "10001", "name": "Задача", "subtask": False}
    assert "10601" in report["type-source"] and "issue-type-id" in report["type-source"]
    assert "(10001)" in report["message"]
    # Field metadata was requested for the selected type by its numeric ID.
    screens = [
        urllib.parse.parse_qs(urllib.parse.urlparse(call["url"]).query)
        for call in transport.calls
        if "createmeta" in call["url"] and "expand=" in call["url"]
    ]
    assert [query.get("issuetypeIds") for query in screens] == [["10001"]]


def test_a_screen_the_server_did_not_give_by_number_is_a_refusal():
    """The issue type list was fetched, but the create screen for the selected type ID is empty:
    creation must fail and report the ID.
    """
    empty = {"projects": [{**CREATEMETA_WEB["projects"][0], "issuetypes": []}]}
    transport = (
        RouteTransport()
        .add("GET", "issuetypeIds=", 200, empty)
        .serve("issue/createmeta", createmeta_server(CREATEMETA_WEB))
    )
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="WEB", type_name="Ошибка",
        client=jira_api(transport),
    )
    assert report["ok"] is False
    assert "10603" in report["error"] and report["type"]["name"] == "Ошибка"
    assert transport.made("POST", "/rest/api/2/issue") is False


def test_the_type_id_key_settles_a_name_with_two_types():
    """Ambiguous-name failure suggests --type-id; retrying with --type-id alongside the same --type
    must succeed.
    """
    transport = jira_routes(CREATEMETA_WEB)
    report = taskstart.issue_create(
        "Тема задачи",
        profile=CONTOUR,
        project="WEB",
        type_name="Задача",
        type_id="10001",
        client=jira_api(transport),
    )
    assert report["ok"] is True, report
    assert report["type"]["id"] == "10001"
    assert "--type-id" in report["type-source"]


def test_a_type_id_that_contradicts_a_unique_name_is_refused():
    """Name "Ошибка" matches single type 10603, while --type-id specifies 10001 ("Задача").
    Previously the ID was not cross-checked for unique names, silently creating "Ошибка";
    now it must fail naming both types without creating an issue.
    """
    transport = jira_routes(CREATEMETA_WEB)
    report = taskstart.issue_create(
        "Тема задачи",
        profile=CONTOUR,
        project="WEB",
        type_name="Ошибка",
        type_id="10001",
        client=jira_api(transport),
    )
    assert report["ok"] is False, report
    assert "10603" in report["error"] and "10001" in report["error"]
    assert "\"Задача\"" in report["error"]
    assert [card["id"] for card in report["types"]] == ["10603", "10001"]
    assert transport.made("POST", "/rest/api/2/issue") is False
    # Negative control: a --type-id matching the named type succeeds.
    agreed = taskstart.issue_create(
        "Тема задачи", profile=CONTOUR, project="WEB", type_name="Ошибка", type_id="10603",
        client=jira_api(jira_routes(CREATEMETA_WEB)),
    )
    assert agreed["ok"] is True and agreed["type"]["id"] == "10603"


def test_a_type_id_outside_the_namesakes_is_refused_not_replaced_by_the_profile():
    """Name "Задача" matches 10601 and 10001, while --type-id gives an ID absent from the project;
    it must not silently fall back to the profile ID 10001.
    """
    transport = jira_routes(CREATEMETA_WEB)
    report = taskstart.issue_create(
        "Тема задачи",
        profile=FULL_CONTOUR,
        project="WEB",
        type_name="Задача",
        type_id="99999",
        client=jira_api(transport),
    )
    assert report["ok"] is False, report
    assert "99999" in report["error"]
    assert "10601" in report["error"] and "10001" in report["error"]
    assert "type-source" not in report


def test_type_number_from_the_profile_resolves_the_clash():
    """The WEB profile specifies the ID precisely because the type name is ambiguous."""
    transport = jira_routes(CREATEMETA_WEB)
    report = taskstart.issue_create(
        "Тема задачи", profile=FULL_CONTOUR, project="WEB", client=jira_api(transport)
    )
    assert report["ok"] is True and report["status"] == "planned"
    assert report["type"] == {"id": "10001", "name": "Задача", "subtask": False}
    assert report["needs"] == "--apply"


def test_wrong_number_in_the_profile_says_where_it_came_from():
    """The type ID is the only numeric ID stored in the profile; an error there must name its
    config key so users do not look for it in CLI flags.
    """
    contour = profiles.parse(
        {
            "name": "тест",
            "jira": {"base": "https://issues.example.com"},
            "projects": {"WEB": {"issue-type-id": "99999"}},
        },
        source="тест",
    )
    report = taskstart.issue_create(
        "Тема", profile=contour, project="WEB", client=jira_api(jira_routes(CREATEMETA_WEB))
    )
    assert report["ok"] is False
    assert "issue-type-id" in report["error"] and "99999" in report["error"]


def test_a_profile_section_with_a_name_and_another_number_is_refused():
    """Both keys in the same profile section must refer to the same issue type."""
    contour = profiles.parse(
        {
            "name": "тест",
            "jira": {"base": "https://issues.example.com"},
            "projects": {"WEB": {"issue-type": "Ошибка", "issue-type-id": "10001"}},
        },
        source="тест",
    )
    transport = jira_routes(CREATEMETA_WEB)

    report = taskstart.issue_create(
        "Тема", profile=contour, project="WEB", client=jira_api(transport)
    )

    assert report["ok"] is False
    assert "[projects.WEB]" in report["error"]
    assert "issue-type" in report["error"] and "issue-type-id" in report["error"]
    assert transport.made("POST", "/rest/api/2/issue") is False


def test_an_explicit_type_overrides_a_profile_number_from_its_section():
    """An explicit --type does not have to match the default ID configured in the profile."""
    transport = jira_routes(CREATEMETA_WEB)

    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="WEB", type_name="Ошибка", client=jira_api(transport)
    )

    assert report["ok"] is True and report["type"] == {"id": "10603", "name": "Ошибка", "subtask": False}


def test_unknown_type_name_lists_what_the_project_has():
    transport = jira_routes(CREATEMETA_APP)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", type_name="Эпопея", client=jira_api(transport)
    )
    assert report["ok"] is False
    assert "Задача" in report["error"]


def test_missing_type_asks_for_it_and_lists_names():
    contour = profiles.parse(
        {"name": "тест", "jira": {"base": "https://issues.example.com"}}, source="тест"
    )
    report = taskstart.issue_create(
        "Тема", profile=contour, project="APP", client=jira_api(jira_routes(CREATEMETA_APP))
    )
    assert report["ok"] is False and "--type" in report["error"]


def test_field_absent_from_the_create_screen_is_refused_not_dropped():
    """Reject a requested stage when there is nowhere to store it.

    Otherwise the issue would be created without a stage, and the user would only find out
    later.
    """
    transport = jira_routes(CREATEMETA_WEB)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="WEB", stage="2026.1", apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is False
    assert "Этап" in report["error"] and "администратор Jira" in report["error"]
    assert transport.made("POST", "/rest/api/2/issue") is False


def test_stage_value_is_checked_against_the_allowed_list():
    """A checkbox field accepts any string - validate strictly against allowedValues."""
    transport = jira_routes(CREATEMETA_APP)
    with pytest.raises(ConfigError) as error:
        taskstart.issue_create(
            "Тема", profile=FULL_CONTOUR, project="APP", stage="99", client=jira_api(transport)
        )
    assert "99" in str(error.value) and "2026.1" in str(error.value)
    # Negative control: a valid value succeeds.
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", stage="2026.1",
        client=jira_api(jira_routes(CREATEMETA_APP)),
    )
    assert report["ok"] is True and report["role-fields"]["stage"]["id"] == STAGE_FIELD


def test_role_without_a_field_in_the_profile_names_the_key():
    """For a contour without a role field, the command must report which key to add."""
    contour = profiles.parse(
        {"name": "тест", "jira": {"base": "https://issues.example.com"}, "projects": {"APP": {"issue-type": "Задача"}}},
        source="тест",
    )
    with pytest.raises(ConfigError) as error:
        taskstart.issue_create(
            "Тема", profile=contour, project="APP", stage="2026.1",
            client=jira_api(jira_routes(CREATEMETA_APP)),
        )
    assert "stage-field" in str(error.value)


def test_dry_run_changes_nothing():
    transport = jira_routes(CREATEMETA_APP)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", estimate=2.5, client=jira_api(transport)
    )
    assert report["mode"] == "dry-run" and report["status"] == "planned"
    assert transport.made("POST", "/rest/api/2/issue") is False


def test_dry_run_report_is_saved_to_the_out_file(tmp_path):
    """Batch issue creation reads both modes the same way from the file; the execution mode is
    distinguished by the report's mode field.
    """
    saved = tmp_path / "report.json"
    transport = jira_routes(CREATEMETA_APP)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", out=str(saved), client=jira_api(transport)
    )
    assert report["out"] == str(saved)
    stored = json.loads(saved.read_text(encoding="utf-8"))
    assert stored["mode"] == "dry-run" and stored["status"] == "planned"


def test_refusal_report_is_saved_to_the_out_file_too(tmp_path):
    """Failure is a valid run outcome too: without the output file, a batch run cannot tell where
    it stopped.
    """
    saved = tmp_path / "report.json"
    transport = jira_routes(CREATEMETA_WEB)
    report = taskstart.issue_create(
        "Тема",
        profile=CONTOUR,
        project="WEB",
        type_name="Задача",
        out=str(saved),
        client=jira_api(transport),
    )
    assert report["ok"] is False and report["out"] == str(saved)
    stored = json.loads(saved.read_text(encoding="utf-8"))
    assert stored["ok"] is False and "--type-id" in stored["error"]


def test_apply_creates_the_issue_and_verifies_by_reading_it_back():
    created_back = {
        "key": "WEB-35",
        "fields": {
            "summary": "Тема",
            "issuetype": {"name": "Задача", "id": "10001"},
            STAGE_FIELD: [{"value": "2026.1"}],
            ESTIMATE_FIELD: 2.5,
        },
    }
    transport = jira_routes(CREATEMETA_APP, issue=created_back, created=CREATED_ISSUE)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", stage="2026.1", estimate=2.5, apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is True and report["verified"] is True
    # Store the key under BOTH names: automated consumers expect "key".
    assert report["issue"] == "WEB-35" and report["key"] == "WEB-35"
    assert report["url"] == "https://issues.example.com/browse/WEB-35"
    # The value was sent in the shape dictated by the field schema: a list for checkboxes.
    sent = [call for call in transport.calls if call["method"] == "POST"][0]["data"]
    assert b'"value": "2026.1"' in sent


def test_silently_dropped_field_is_caught_by_the_read_back():
    """This is the exact reason for the check: Jira returns 201 even when the field was not
    persisted.
    """
    without_stage = {
        "key": "WEB-35",
        "fields": {"summary": "Тема", "issuetype": {"name": "Задача", "id": "10001"}},
    }
    transport = jira_routes(CREATEMETA_APP, issue=without_stage, created=CREATED_ISSUE)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", stage="2026.1", apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is False and report["verified"] is False
    # Keep the created issue key in the report: the issue exists and must remain visible.
    assert report["issue"] == "WEB-35"
    assert "Этап" in report["error"]


def test_required_author_is_filled_with_the_running_user():
    """Reporter is required on WEB and APP screens; otherwise Jira returns 400 after submission."""
    transport = jira_routes(CREATEMETA_WEB, issue=ISSUE_NEW, created=CREATED_ISSUE)
    report = taskstart.issue_create(
        ISSUE_NEW["fields"]["summary"],
        profile=FULL_CONTOUR,
        project="WEB",
        apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is True and report["verified"] is True
    sent = [call for call in transport.calls if call["method"] == "POST"][0]["data"]
    assert b'"reporter": {"name": "alice"}' in sent


def test_required_field_the_tool_cannot_fill_stops_before_sending():
    """Fail before submission: a 400 referencing an unfamiliar field name does not explain what to
    fix.
    """
    meta = {
        "projects": [
            {
                "id": "10200",
                "key": "WEB",
                "name": "Сайт",
                "issuetypes": [
                    {
                        "id": "10001",
                        "name": "Задача",
                        "fields": {
                            "summary": {"name": "Тема", "required": True, "schema": {"type": "string"}},
                            "customfield_10009": {
                                "name": "Бизнес-ценность",
                                "required": True,
                                "schema": {"type": "number"},
                            },
                        },
                    }
                ],
            }
        ]
    }
    transport = jira_routes(meta)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="WEB", apply=True, client=jira_api(transport)
    )
    assert report["ok"] is False and "Бизнес-ценность" in report["error"]
    assert transport.made("POST", "/rest/api/2/issue") is False


def test_value_form_follows_the_field_schema():
    """The server schema determines the value shape, not the field name."""
    assert jira.field_value({"schema": {"type": "array", "items": "option"}}, "2026.1") == [{"value": "2026.1"}]
    assert jira.field_value({"schema": {"type": "option"}}, "2026.1") == {"value": "2026.1"}
    assert jira.field_value({"schema": {"type": "number"}}, "2.5") == 2.5
    assert jira.field_value({"schema": {"type": "string"}}, " ссылка ") == "ссылка"
    # Versions and components are objects, and Jira identifies them by name rather than a bare
    # string.
    assert jira.field_value(
        {"schema": {"type": "array", "items": "version"}}, "1.1.57"
    ) == [{"name": "1.1.57"}]
    assert jira.field_value(
        {"schema": {"type": "array", "items": "component"}}, ["Личный кабинет", "Вход"]
    ) == [{"name": "Личный кабинет"}, {"name": "Вход"}]
    assert jira.field_value({"schema": {"type": "version"}}, "1.1.57") == {"name": "1.1.57"}
    with pytest.raises(ConfigError):
        jira.field_value({"name": "Вложения", "schema": {"type": "array", "items": "attachment"}}, "x")
    # Multiple values for a single-value field must fail rather than taking the first one.
    with pytest.raises(ConfigError) as error:
        jira.field_value({"name": "Тема", "schema": {"type": "string"}}, ["одна", "другая"])
    assert "одно значение" in str(error.value)


# -- screen fields directly from the CLI -----------------------------------------


def test_screen_field_is_set_by_its_name_and_goes_into_the_body():
    """In APP, bugs require a version, which cannot have a dedicated role.

    The field is specified by its UI display name, and the field schema determines the value
    shape (a list of named objects).
    """
    created_back = {
        "key": "APP-18200",
        "fields": {
            "summary": "Тема",
            "issuetype": {"name": "Ошибка", "id": "1"},
            VERSIONS_FIELD: [{"name": "1.1.57"}],
        },
    }
    transport = jira_routes(CREATEMETA_APP_BUG, issue=created_back, created=CREATED_ISSUE)
    report = taskstart.issue_create(
        "Тема",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Ошибка",
        field_pairs="Затронуты версии=1.1.57",
        apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is True and report["verified"] is True
    assert report["screen-fields"] == [
        {"id": VERSIONS_FIELD, "name": "Затронуты версии", "value": "1.1.57"}
    ]
    sent = [call for call in transport.calls if call["method"] == "POST"][0]["data"]
    assert b'"versions": [{"id": "10502"}]' in sent


def test_screen_field_is_accepted_by_its_identifier_too():
    """A display name is more readable, but a field ID from a server error must also work."""
    report = taskstart.issue_create(
        "Тема",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Ошибка",
        field_pairs="versions=1.1.57",
        client=jira_api(jira_routes(CREATEMETA_APP_BUG)),
    )
    assert report["ok"] is True and report["status"] == "planned"
    assert report["screen-fields"][0]["id"] == VERSIONS_FIELD


def test_the_same_field_named_twice_gives_two_values():
    """The CLI definition does not accept repeatable options - repeating the field name replaces
    them.
    """
    transport = jira_routes(CREATEMETA_APP_BUG)
    report = taskstart.issue_create(
        "Тема",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Ошибка",
        field_pairs="Компоненты=Личный кабинет&Компоненты=Внешняя регистрация",
        client=jira_api(transport),
    )
    assert report["screen-fields"][0]["value"] == ["Личный кабинет", "Внешняя регистрация"]
    assert report["ok"] is True


def test_unknown_field_name_lists_what_the_screen_has():
    """Catch typos in field names upfront instead of hitting a 400 after submission."""
    transport = jira_routes(CREATEMETA_APP_BUG)
    with pytest.raises(ConfigError) as error:
        taskstart.issue_create(
            "Тема",
            profile=FULL_CONTOUR,
            project="APP",
            type_name="Ошибка",
            field_pairs="Затронутые версии=1.1.57",
            apply=True,
            client=jira_api(transport),
        )
    assert "Затронутые версии" in str(error.value)
    assert "Затронуты версии" in str(error.value) and VERSIONS_FIELD in str(error.value)
    assert transport.made("POST", "/rest/api/2/issue") is False


def test_field_that_exists_on_the_server_but_not_on_the_screen_says_so():
    """Two distinct errors: the field name does not exist at all vs. it exists but is not on this
    screen.
    """
    with pytest.raises(ConfigError) as error:
        taskstart.issue_create(
            "Тема",
            profile=FULL_CONTOUR,
            project="WEB",
            field_pairs="Проектный документ=https://wiki.example.com/pages/1",
            apply=True,
            client=jira_api(jira_routes(CREATEMETA_WEB)),
        )
    assert "администратор Jira" in str(error.value)
    assert DOCUMENT_FIELD in str(error.value)


def test_value_of_a_screen_field_is_checked_against_the_allowed_list():
    """Reject a misspelled version before submission and list the values the server accepts."""
    transport = jira_routes(CREATEMETA_APP_BUG)
    with pytest.raises(ConfigError) as error:
        taskstart.issue_create(
            "Тема",
            profile=FULL_CONTOUR,
            project="APP",
            type_name="Ошибка",
            field_pairs="Затронуты версии=1.1.99",
            apply=True,
            client=jira_api(transport),
        )
    assert "1.1.99" in str(error.value) and "1.1.57" in str(error.value)
    assert transport.made("POST", "/rest/api/2/issue") is False


def test_required_screen_field_is_named_with_its_allowed_values():
    """Dry run must name the missing field and suggest valid values - a 400 response does not."""
    strict = {
        "projects": [
            {
                "id": "10105",
                "key": "APP",
                "name": "Сервис Управления",
                "issuetypes": [
                    {
                        "id": "1",
                        "name": "Ошибка",
                        "fields": {**BUG_FIELDS, VERSIONS_FIELD: {**VERSIONS_META, "required": True}},
                    }
                ],
            }
        ]
    }
    transport = jira_routes(strict)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", type_name="Ошибка",
        client=jira_api(transport),
    )
    assert report["ok"] is False
    assert "Затронуты версии" in report["error"] and VERSIONS_FIELD in report["error"]
    assert "1.1.57" in report["error"] and "--fields" in report["error"]
    assert report["required-missing"][0]["allowed"] == ["1.1.55", "1.1.56", "1.1.57"]
    assert transport.made("POST", "/rest/api/2/issue") is False
    # Providing the field clears the error: the plan is built and shows the value.
    passed = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", type_name="Ошибка",
        field_pairs="Затронуты версии=1.1.57",
        client=jira_api(jira_routes(strict)),
    )
    assert passed["ok"] is True and passed["status"] == "planned"


def test_without_the_new_option_the_request_is_the_same():
    """Negative control: without --fields, nothing extra appears in the request body."""
    plain = {"key": "APP-18200", "fields": {"summary": "Тема", "issuetype": {"name": "Ошибка"}}}
    transport = jira_routes(CREATEMETA_APP_BUG, issue=plain, created=CREATED_ISSUE)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", type_name="Ошибка", apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is True and "screen-fields" not in report
    sent = [call for call in transport.calls if call["method"] == "POST"][0]["data"]
    assert b"versions" not in sent and b"components" not in sent


def test_the_refusal_of_the_server_offers_a_ready_option():
    """Workflow validator requirements are hidden before submission - a hint fills the gap.

    In APP, "Затронуты версии" is returned with required: false, yet creating a bug without
    a version fails on submit.
    """
    denial = {"errorMessages": [], "errors": {VERSIONS_FIELD: "Необходимо указать версию, в которой обнаружена ошибка"}}
    transport = jira_routes(CREATEMETA_APP_BUG)
    transport.add("POST", "/rest/api/2/issue", 400, denial)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", type_name="Ошибка", apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is False
    assert "Необходимо указать версию" in report["error"]
    assert "--fields \"versions=значение\"" in report["error"]


def test_field_is_resolved_by_name_or_by_identifier():
    """A profile may refer to a field by name - a raw numeric ID tells a reader nothing."""
    client = jira_api(RouteTransport().add("GET", "/field", 200, FIELDS_CATALOG))
    assert jira.resolve_field(client, "Этап релиза")["id"] == STAGE_FIELD
    assert jira.resolve_field(client, STAGE_FIELD)["name"] == "Этап релиза"
    with pytest.raises(ConfigError) as error:
        jira.resolve_field(client, "Плановая себестоимость")
    assert "Плановая себестоимость" in str(error.value)


# -- required fields hidden by the screen ----------------------------------------


def _app_with_validator():
    """Contour where APP bugs carry a validator requirement: versions is required."""
    return profiles.parse(
        {
            **BASE_CONTOUR,
            "projects": {"APP": {"issue-type": "Задача", "required-fields": {"Ошибка": ["versions"]}}},
        },
        source="тест",
    )


def test_a_validator_requirement_from_the_profile_is_named_in_the_dry_run():
    """The "Bug" type in APP requires "Affects Versions", which previously only surfaced as HTTP
    400 on --apply because createmeta reports required: false (even when filtered by type).
    With the requirement recorded in the profile, dry run reports the field and its allowed
    values upfront.
    """
    transport = jira_routes(CREATEMETA_APP_BUG)
    report = taskstart.issue_create(
        "Тема", profile=_app_with_validator(), project="APP", type_name="Ошибка",
        client=jira_api(transport),
    )
    assert report["ok"] is False
    assert VERSIONS_FIELD in report["error"] and "required-fields" in report["error"]
    assert "1.1.57" in report["error"]
    assert report["required-missing"][0]["source"].startswith("профиль")
    assert transport.made("POST", "/rest/api/2/issue") is False
    # Providing the field clears the error, and the report lists required fields with their
    # sources.
    passed = taskstart.issue_create(
        "Тема", profile=_app_with_validator(), project="APP", type_name="Ошибка",
        field_pairs="Затронуты версии=1.1.57", client=jira_api(jira_routes(CREATEMETA_APP_BUG)),
    )
    assert passed["ok"] is True and passed["status"] == "planned"
    by_id = {item["id"]: item for item in passed["required"]}
    assert by_id[VERSIONS_FIELD]["source"].startswith("профиль")
    assert by_id["summary"]["source"] == "экран создания"


def _web_of_the_default_profile():
    packaged = process.synthetic_contour()
    return dataclasses.replace(CONTOUR, projects={"WEB": packaged.projects["WEB"]})


def test_the_dry_run_names_the_versions_a_web_bug_needs_by_the_default_profile():
    """Dry run of issue-create for a WEB bug passed, while --apply failed with HTTP 400.
    The create screen for "Bug" (ID 1) reports "Affects Versions" as optional, so
    the built-in profile records this requirement and dry run surfaces the field upfront
    with live project versions.
    """
    transport = jira_routes(CREATEMETA_WEB_BUG)
    report = taskstart.issue_create(
        "Тема", profile=_web_of_the_default_profile(), project="WEB", type_name="Ошибка",
        client=jira_api(transport),
    )
    assert report["ok"] is False
    missing = report["required-missing"]
    assert [item["id"] for item in missing] == [VERSIONS_FIELD]
    assert missing[0]["source"] == "профиль: [projects.WEB] required-fields"
    assert "1.0.3-7" in missing[0]["allowed"]
    assert "Затронуты версии" in report["error"] and "--fields" in report["error"]
    assert transport.made("POST", "/rest/api/2/issue") is False
    passed = taskstart.issue_create(
        "Тема", profile=_web_of_the_default_profile(), project="WEB", type_name="Ошибка",
        field_pairs="Затронуты версии=1.0.3-7", client=jira_api(jira_routes(CREATEMETA_WEB_BUG)),
    )
    assert passed["ok"] is True and passed["status"] == "planned"
    assert passed["type"] == {"id": "1", "name": "Ошибка", "subtask": False}


def test_the_create_screen_is_asked_for_the_wanted_type_only():
    """Fetching createmeta for all of APP returns seven issue types with dozens of fields and
    thousands of versions each; only one type's fields are needed, so fetch just that one.

    Match the name against the fieldless issue-type list, then fetch fields by ID: filtering
    by name collapses duplicate type names into one (see createmeta_server).
    """
    transport = jira_routes(CREATEMETA_APP_BUG)
    taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", type_name="Ошибка", client=jira_api(transport)
    )
    queries = [
        urllib.parse.parse_qs(urllib.parse.urlparse(call["url"]).query)
        for call in transport.calls
        if "createmeta" in call["url"]
    ]
    assert len(queries) == 2, queries
    listing, screen = queries
    assert "expand" not in listing and "issuetypeNames" not in listing
    assert screen["issuetypeIds"] == ["1"]
    assert screen["expand"] == ["projects.issuetypes.fields"]
    # When the type ID comes from the profile (WEB), fetch its screen directly without listing
    # types.
    transport = jira_routes(CREATEMETA_WEB)
    taskstart.issue_create("Тема", profile=FULL_CONTOUR, project="WEB", client=jira_api(transport))
    urls = [call["url"] for call in transport.calls if "createmeta" in call["url"]]
    assert len(urls) == 1
    assert urllib.parse.parse_qs(urllib.parse.urlparse(urls[0]).query)["issuetypeIds"] == ["10001"]


def test_the_type_name_is_matched_regardless_of_case():
    """Jira's type-name filter is case-sensitive, whereas CLI input is not: match the name
    case-insensitively against the project's full issue-type list.
    """
    transport = jira_routes(CREATEMETA_APP_BUG)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", type_name="ошибка", client=jira_api(transport)
    )
    assert report["ok"] is True and report["type"]["name"] == "Ошибка"
    # Negative control: missing issue type fails and lists available names.
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", type_name="Эпопея",
        client=jira_api(jira_routes(CREATEMETA_APP_BUG)),
    )
    assert report["ok"] is False and "Ошибка" in report["error"]


# -- assignee ----------------------------------------------------------------------

ASSIGNEE_META = {
    "name": "Исполнитель",
    "required": False,
    "schema": {"type": "user", "system": "assignee"},
}


def _assigned(issue, login="alice"):
    return {
        **issue,
        "fields": {**issue["fields"], "assignee": {"name": login, "key": login, "displayName": "Кто-то"}},
    }


def test_update_assigns_through_the_dedicated_operation_not_the_field():
    """Generic PUT on assignee in APP returns 400 ("not on the appropriate screen"); assignee can
    only be set via PUT /rest/api/2/issue/<key>/assignee.
    """
    transport = _update_routes(ISSUE_NEW, _assigned(ISSUE_NEW))
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, assignee="alice", apply=True, client=jira_api(transport)
    )
    assert report["ok"] is True and report["status"] == "updated"
    # Field shape matches issue-create: login, assignment path, and re-read value. Mismatched
    # shapes (object vs. string) previously broke report parsing.
    assert report["assignee"] == {
        "login": "alice", "how": "assign-endpoint", "stored": "alice"
    }
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    assert [call["url"].rsplit("/", 1)[-1] for call in puts] == ["assignee"]
    assert json.loads(puts[0]["data"]) == {"name": "alice"}


def test_update_of_text_and_assignee_goes_in_two_requests(tmp_path):
    """Never include assignee in the generic PUT payload - APP rejects it with 400."""
    after = _assigned({**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"], "summary": "Новая тема"}})
    transport = _update_routes(ISSUE_NEW, after)
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, summary="Новая тема", assignee="alice", apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is True
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    assert [call["url"].rsplit("/", 1)[-1] for call in puts] == ["WEB-35", "assignee"]
    assert "assignee" not in json.loads(puts[0]["data"])["fields"]


def test_update_dry_run_names_the_assignee_and_writes_nothing():
    transport = _update_routes(ISSUE_NEW)
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, assignee="alice", client=jira_api(transport)
    )
    assert report["status"] == "planned" and report["changes"]["assignee"] == "alice"
    assert not any(call["method"] == "PUT" for call in transport.calls)


def test_the_assignee_field_has_one_shape_in_both_commands():
    """issue-create and issue-update reports use the same structure.

    Keys keep the same meaning: login is the requested user, how is the assignment path, and
    stored is the value read back from the issue.
    """
    updated = taskstart.issue_update(
        "WEB-35",
        profile=FULL_CONTOUR,
        assignee="alice",
        apply=True,
        client=jira_api(_update_routes(ISSUE_NEW, _assigned(ISSUE_NEW))),
    )
    screen = {
        "projects": [
            {
                **CREATEMETA_WEB["projects"][0],
                "issuetypes": [
                    {
                        **CREATEMETA_WEB["projects"][0]["issuetypes"][2],
                        "id": "10001",
                        "name": "Задача",
                        "fields": {
                            **CREATEMETA_WEB["projects"][0]["issuetypes"][2]["fields"],
                            "assignee": ASSIGNEE_META,
                        },
                    }
                ],
            }
        ]
    }
    created = taskstart.issue_create(
        ISSUE_NEW["fields"]["summary"],
        profile=FULL_CONTOUR,
        project="WEB",
        assignee="alice",
        apply=True,
        client=jira_api(
            jira_routes(screen, issue=_assigned(ISSUE_NEW), created=CREATED_ISSUE)
        ),
    )
    assert set(updated["assignee"]) == set(created["assignee"]) == {"login", "how", "stored"}
    assert updated["assignee"]["login"] == created["assignee"]["login"] == "alice"


def test_an_assignee_that_did_not_stick_is_a_mismatch():
    """204 proves nothing: verify assignee by re-reading the issue."""
    transport = _update_routes(ISSUE_NEW, ISSUE_NEW)  # re-read issue has no assignee
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, assignee="alice", apply=True, client=jira_api(transport)
    )
    assert report["ok"] is False and report["status"] == "mismatch"
    assert "assignee" in report["error"]


def test_an_assignee_the_server_rejects_is_explained_in_its_words():
    denial = {"errorMessages": [], "errors": {"assignee": "User 'nobody' does not exist."}}
    transport = _update_routes(ISSUE_NEW)
    transport.routes.insert(0, ["PUT", "/assignee", [(400, denial)]])
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, assignee="nobody", apply=True, client=jira_api(transport)
    )
    assert report["ok"] is False and "does not exist" in report["error"]


def test_create_puts_the_assignee_on_the_screen_when_the_screen_has_it():
    meta = {
        "projects": [
            {
                **CREATEMETA_WEB["projects"][0],
                "issuetypes": [
                    {"id": "10001", "name": "Задача", "subtask": False,
                     "fields": {**CREATEMETA_WEB["projects"][0]["issuetypes"][2]["fields"], "assignee": ASSIGNEE_META}}
                ],
            }
        ]
    }
    transport = jira_routes(meta, issue=_assigned(ISSUE_NEW), created=CREATED_ISSUE)
    report = taskstart.issue_create(
        ISSUE_NEW["fields"]["summary"], profile=FULL_CONTOUR, project="WEB", assignee="alice",
        apply=True, client=jira_api(transport),
    )
    assert report["ok"] is True and report["verified"] is True
    assert report["assignee"]["how"] == "screen-field"
    sent = [call for call in transport.calls if call["method"] == "POST"][0]["data"]
    assert b'"assignee": {"name": "alice"}' in sent
    assert not any(call["method"] == "PUT" for call in transport.calls)


def test_create_assigns_after_creation_when_the_screen_lacks_the_field():
    """In APP, no issue type includes assignee on the create screen: assign the issue in a separate
    call after creation.
    """
    created_back = _assigned(
        {"key": "WEB-35", "fields": {"summary": "Тема", "issuetype": {"name": "Ошибка", "id": "1"}}}
    )
    transport = jira_routes(CREATEMETA_APP_BUG, issue=created_back, created=CREATED_ISSUE)
    transport.add("PUT", "/assignee", 204, None)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", type_name="Ошибка", assignee="alice",
        apply=True, client=jira_api(transport),
    )
    assert report["ok"] is True and report["verified"] is True
    assert report["assignee"]["how"] == "assign-after-create"
    sent = [call for call in transport.calls if call["method"] == "POST"][0]["data"]
    assert b"assignee" not in sent
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    assert len(puts) == 1 and puts[0]["url"].endswith("/issue/WEB-35/assignee")
    assert json.loads(puts[0]["data"]) == {"name": "alice"}


def test_create_dry_run_says_how_the_assignee_will_be_set():
    transport = jira_routes(CREATEMETA_APP_BUG)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", type_name="Ошибка", assignee="alice",
        client=jira_api(transport),
    )
    assert report["status"] == "planned"
    assert report["assignee"] == {"login": "alice", "how": "assign-after-create"}
    assert "исполнител" in report["message"]
    assert transport.made("POST", "/rest/api/2/issue") is False


def test_an_assignee_refused_after_creation_keeps_the_created_key():
    """The issue is already created - keep its key in the report alongside the failure."""
    denial = {"errorMessages": [], "errors": {"assignee": "User 'nobody' does not exist."}}
    transport = jira_routes(CREATEMETA_APP_BUG, issue=ISSUE_NEW, created=CREATED_ISSUE)
    transport.add("PUT", "/assignee", 400, denial)
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", type_name="Ошибка", assignee="nobody",
        apply=True, client=jira_api(transport),
    )
    assert report["ok"] is False
    assert report["key"] == "WEB-35" and "does not exist" in report["error"]


def test_the_assignee_login_is_read_and_compared_like_a_login():
    assert jira.assignee_login(_assigned(ISSUE_NEW)) == "alice"
    assert jira.assignee_login(ISSUE_NEW) == ""
    assert jira.assignee_login(None) == ""
    assert jira.same_login("ALICE", r"ACME\alice") is True
    assert jira.same_login("alice", "другой") is False
    assert jira.same_login("", "alice") is False


# -- project document --------------------------------------------------------------


def doc_routes(*, issue=ISSUE_NEW, editmeta=EDITMETA_WITH_DOCUMENT, existing=(), created=None):
    """Stub both systems: issue with fields and Confluence pages."""
    transport = RouteTransport()
    transport.add("GET", "/rest/api/2/field", 200, FIELDS_CATALOG)
    transport.add("GET", "/editmeta", 200, editmeta)
    transport.add("GET", "content/200100", 200, TEMPLATE_PAGE)
    transport.add("GET", "content/200053", 200, STAGE_PAGE)
    transport.add("GET", "/rest/api/content?", 200, {**SEARCH_BASE, "results": list(existing)})
    if created is not None:
        transport.add("POST", "/rest/api/content", 200, created)
        transport.add("GET", f"content/{created['id']}", 200, created)
    transport.add("PUT", "/rest/api/2/issue/WEB-35", 204, None)
    # Re-read the issue AFTER writing the link, so there are two responses: before and after. An
    # empty 204 from Jira confirms nothing.
    linked = {**issue, "fields": {**issue["fields"], DOCUMENT_FIELD: DOC_URL}}
    transport.sequence("GET", "/rest/api/2/issue/", [(200, issue), (200, linked)])
    return transport


def doc_new(transport, **kwargs):
    return taskstart.doc_new(
        "WEB-35",
        profile=FULL_CONTOUR,
        jira_client=jira_api(transport),
        client=confluence_api(transport),
        **kwargs,
    )


def test_parent_comes_from_the_stage_table_of_the_profile():
    """WEB stage comes from the profile: the stage field is not on project screens."""
    report = doc_new(doc_routes())
    assert report["ok"] is True
    assert report["stage"] == "2026.1" and report["parent"] == "200053"
    assert "профиль" in report["stage-source"]
    assert report["title"] == "WEB-35 Переключатель языка в шапке сайта"
    assert report["page-status"] == "planned"


def test_stage_of_the_issue_wins_over_the_profile():
    """When the issue's stage field is populated, use it instead of the default."""
    report = doc_new(doc_routes(issue=ISSUE_WITH_STAGE))
    assert report["stage"] == "2026.2" and report["parent"] == "200200"
    assert report["stage-source"] == "поле задачи \"Этап релиза\""
    assert report["stage-candidates"] == [{"value": "2026.2", "closed": None}]


def test_the_last_open_stage_of_a_long_lived_issue_is_taken():
    """The stage field accumulates all issue stages, so picking the first one fails.

    Create the document under the LAST open stage: past stages are marked disabled by an
    admin and do not belong in the [stages] table.
    """
    report = doc_new(doc_routes(issue=ISSUE_LONG_LIVED))
    assert report["ok"] is True
    assert report["stage"] == "2026.2" and report["parent"] == "200200"
    assert report["stage-source"] == (
        "поле задачи \"Этап релиза\": последний незакрытый из 7"
    )
    candidates = report["stage-candidates"]
    assert [item["value"] for item in candidates] == ["2024.3", "2024.4", "2025.1", "2025.2", "2025.3", "2026.1", "2026.2"]
    assert [item["closed"] for item in candidates] == [True] * 5 + [False, False]


def test_released_and_archived_versions_count_as_closed():
    """Version-picker field: released or archived versions are closed; an open version wins even if
    not last.
    """
    versions = [
        {"id": "1", "name": "2026.1", "released": False, "archived": False},
        {"id": "2", "name": "2026.2", "released": True, "archived": False},
    ]
    issue = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"], STAGE_FIELD: versions}}
    report = doc_new(doc_routes(issue=issue))
    assert report["stage"] == "2026.1" and report["parent"] == "200053"
    assert "последний незакрытый из 2" in report["stage-source"]
    assert report["stage-candidates"] == [
        {"value": "2026.1", "closed": False},
        {"value": "2026.2", "closed": True},
    ]
    archived = [{"id": "1", "name": "2026.1", "released": False, "archived": True}, versions[0]]
    issue = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"], STAGE_FIELD: archived}}
    assert doc_new(doc_routes(issue=issue))["stage-candidates"][0]["closed"] is True


def test_when_every_stage_is_closed_the_last_one_is_taken():
    options = [{"value": "2026.1", "disabled": True}, {"value": "2026.2", "disabled": True}]
    issue = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"], STAGE_FIELD: options}}
    report = doc_new(doc_routes(issue=issue))
    assert report["stage"] == "2026.2" and report["parent"] == "200200"
    assert "последний из 2 (все закрыты)" in report["stage-source"]


def test_values_without_a_closed_flag_take_the_last_one():
    """Options without a closed flag (plain checkbox set) pick the last item in the list."""
    options = [{"value": "2026.1"}, {"value": "2026.2"}]
    issue = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"], STAGE_FIELD: options}}
    report = doc_new(doc_routes(issue=issue))
    assert report["stage"] == "2026.2" and report["parent"] == "200200"
    assert "последний из 2" in report["stage-source"]
    assert [item["closed"] for item in report["stage-candidates"]] == [None, None]


def test_unknown_stage_says_which_table_to_fill():
    contour = profiles.parse(
        {
            "name": "тест",
            "jira": {"base": "https://issues.example.com"},
            "confluence": {"base": "https://wiki.example.com", "space": "TEST"},
            "projects": {"WEB": {"stage": "77"}},
        },
        source="тест",
    )
    report = taskstart.doc_new(
        "WEB-35",
        profile=contour,
        jira_client=jira_api(doc_routes()),
        client=confluence_api(doc_routes()),
    )
    assert report["ok"] is False and "[stages]" in report["error"]


def test_template_is_not_published_without_force():
    """An unedited template copies someone else's text under the new issue's title."""
    transport = doc_routes()
    report = doc_new(transport, apply=True)
    assert report["ok"] is False and report["page-status"] == "blocked"
    assert "--force" in report["error"]
    assert transport.made("POST", "/rest/api/content") is False


def test_template_is_saved_as_a_draft_for_the_human(tmp_path):
    """Standard workflow: scaffold to a file, edit manually, then publish from the file."""
    draft = tmp_path / "web-35.xml"
    report = doc_new(doc_routes(), out=str(draft))
    assert draft.read_text(encoding="utf-8").startswith("<h1>")
    assert report["document"]["kind"] == "template"


# -- scaffold from space template --------------------------------------------------
#
# Scaffolds doc-new --out from the space template "Проектный документ" (templateId 10010)
# instead of copying an old project page. The command fills in the author, embeds the issue via
# a Jira macro, drops the tip callout, and adds the first changelog row.

USER_KEY = CONFLUENCE_USER["userKey"]


def space_routes(**kwargs):
    transport = doc_routes(**kwargs)
    transport.routes.insert(0, ["GET", "experimental/template/10010", [(200, SPACE_TEMPLATE_DOC)]])
    transport.routes.insert(0, ["GET", "rest/api/user/current", [(200, CONFLUENCE_USER)]])
    return transport


def space_doc(transport, contour=SPACE_TEMPLATE_CONTOUR, **kwargs):
    return taskstart.doc_new(
        "WEB-35",
        profile=contour,
        jira_client=jira_api(transport),
        client=confluence_api(transport),
        today="2026-09-27",
        **kwargs,
    )


def test_the_draft_is_built_from_the_space_template_of_the_project(tmp_path):
    draft = tmp_path / "web-35.xml"
    transport = space_routes()

    report = space_doc(transport, out=str(draft))

    assert report["ok"] is True, report
    assert report["document"]["kind"] == "space-template"
    assert (report["document"]["id"], report["document"]["title"]) == ("10010", "Проектный документ")
    assert report["author"] == {
        "login": "alice", "name": "Иванов Алексей", "userkey": USER_KEY,
        "source": "учётная запись прогона",
    }
    assert report["template-fill"] == [
        "в шапке: автор проекта",
        "в шапке: задача jira-макросом",
        "врезка-совет шаблона (tip) снята",
        "первая строка журнала: дата 2026-09-27, участник",
    ]
    assert "template-notes" not in report and "markup" not in report
    text = draft.read_text(encoding="utf-8")
    author = f"<ac:link><ri:user ri:userkey=\"{USER_KEY}\" /></ac:link>"
    assert f"<th>Автор проекта</th><td>{author}</td>" in text
    assert (
        "<th>Задача</th><td><div class=\"content-wrapper\"><p><ac:structured-macro "
        "ac:name=\"jira\" ac:schema-version=\"1\"><ac:parameter ac:name=\"server\">Acme Tracker"
        "</ac:parameter><ac:parameter ac:name=\"serverId\">00000000-0000-0000-0000-000000000001"
        "</ac:parameter><ac:parameter ac:name=\"key\">WEB-35</ac:parameter>"
        "</ac:structured-macro></p></div></td>"
    ) in text
    assert "ac:name=\"tip\"" not in text
    assert (
        "<td class=\"numberingColumn\">1</td><td><div class=\"content-wrapper\"><p>"
        "<time datetime=\"2026-09-27\" /></p></div></td><td><div class=\"content-wrapper\"><p>"
        f"{author}</p></div></td><td>Подготовил описание проекта.</td>"
    ) in text
    # Everything else stays from the template: approver, stage, section hints, and notices.
    assert "ri:userkey=\"4028ecfd4c312707014ebec23ef50010\"" in text
    assert text.startswith("<at:declarations />") and "Сбор требований" in text
    assert [item["section"] for item in report["placeholders"]] == [
        "Тема", "Требования", "Работа над проектом",
    ]
    assert report["page-status"] == "planned"
    # The previous project's page was not read at all.
    assert not transport.made("GET", "content/200100")


def test_an_explicit_template_key_still_takes_the_page_of_the_past_project():
    transport = space_routes()

    report = space_doc(transport, template="200100")

    assert report["document"]["kind"] == "template"
    assert not transport.made("GET", "experimental/template/10010")


def test_the_space_template_key_overrides_the_profile_and_names_the_author_by_login(tmp_path):
    transport = space_routes()
    transport.routes.insert(0, ["GET", "rest/api/user?username=ivanov", [(200, {
        "type": "known", "username": "ivanov", "userKey": "ffff0000", "displayName": "Иванов",
    })]])
    transport.routes.insert(0, ["GET", "experimental/template/555", [(200, SPACE_TEMPLATE_DOC)]])
    draft = tmp_path / "doc.xml"

    report = space_doc(
        transport, contour=FULL_CONTOUR, space_template="555", author="ivanov", out=str(draft)
    )

    assert report["document"]["id"] == "555"
    assert report["author"]["userkey"] == "ffff0000" and report["author"]["source"] == "ключ --author"
    assert "<ri:user ri:userkey=\"ffff0000\" />" in draft.read_text(encoding="utf-8")


def test_without_the_jira_link_in_the_profile_the_task_is_a_plain_link_with_a_note(tmp_path):
    """FULL_CONTOUR has no application link: render the issue as a link and report what to
    configure.
    """
    transport = space_routes()
    transport.routes.insert(0, ["GET", "experimental/template/555", [(200, SPACE_TEMPLATE_DOC)]])
    draft = tmp_path / "doc.xml"

    report = space_doc(transport, contour=FULL_CONTOUR, space_template="555", out=str(draft))

    assert (
        "<th>Задача</th><td><div class=\"content-wrapper\"><p>"
        "<a href=\"https://issues.example.com/browse/WEB-35\">WEB-35</a></p></div></td>"
    ) in draft.read_text(encoding="utf-8")
    assert any("jira-server" in note for note in report["template-notes"])
    assert "в шапке: задача ссылкой" in report["template-fill"]


def test_an_unknown_author_leaves_the_cell_and_says_why(tmp_path):
    transport = space_routes()
    transport.routes.insert(0, ["GET", "rest/api/user?username=nobody", [(404, {"message": "No user"})]])
    draft = tmp_path / "doc.xml"

    report = space_doc(transport, author="nobody", out=str(draft))

    assert report["ok"] is True and "author" not in report
    assert any("автор не подставлен" in note for note in report["template-notes"])
    assert "<th>Автор проекта</th><td><br /></td>" in draft.read_text(encoding="utf-8")


def test_the_unedited_space_template_is_not_published_without_force():
    transport = space_routes()

    report = space_doc(transport, apply=True)

    assert report["ok"] is False and report["page-status"] == "blocked"
    assert "подсказками шаблона" in report["error"] and "--force" in report["error"]
    assert transport.made("POST", "/rest/api/content") is False


def test_two_bases_at_once_are_refused_before_any_request():
    transport = space_routes()
    with pytest.raises(ConfigError) as error:
        space_doc(transport, template="200100", space_template="10010")
    assert "--template" in str(error.value) and "--space-template" in str(error.value)
    assert transport.calls == []


def test_a_file_whose_markup_is_broken_is_refused_before_publishing(tmp_path):
    """Confluence rejects such markup with 400 on submit without pointing to the error location."""
    source = tmp_path / "doc.xml"
    source.write_text("<h1>Тема</h1><p>текст &ndash; сломан</b>\n", encoding="utf-8")
    transport = doc_routes(created=DOC_PAGE)

    report = doc_new(transport, file=str(source), apply=True)

    assert report["ok"] is False and "не разбирается как XML" in report["error"]
    assert report["markup"].startswith("строка 1, позиция 39: mismatched tag")
    assert transport.made("POST", "/rest/api/content") is False


def test_the_placeholders_left_in_a_file_are_named_before_publishing(tmp_path):
    source = tmp_path / "doc.xml"
    source.write_text(
        "<h1>Тема</h1><p>Свой текст.</p><h1>Проект</h1><p><ac:placeholder>Описание."
        "</ac:placeholder></p>",
        encoding="utf-8",
    )

    report = doc_new(doc_routes(), file=str(source))

    assert report["ok"] is True
    assert report["placeholders"] == [{"section": "Проект", "count": 1}]


def test_a_journal_row_already_filled_is_left_alone():
    storage = SPACE_TEMPLATE_STORAGE.replace(
        "<td class=\"numberingColumn\">1</td><td><div class=\"content-wrapper\"><br /></div></td>",
        "<td class=\"numberingColumn\">1</td><td><time datetime=\"2026-09-01\" /></td>",
    )
    filled = confluence.fill_space_template(storage, today="2026-09-27")

    assert "<time datetime=\"2026-09-01\" />" in filled["storage"]
    assert "2026-09-27" not in filled["storage"]
    assert any("уже заполнена" in note for note in filled["notes"])


def test_prepared_file_is_published_and_verified(tmp_path):
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    transport = doc_routes(created=DOC_PAGE)
    report = doc_new(transport, file=str(source), apply=True)
    assert report["ok"] is True
    assert report["page-status"] == "ok" and report["page"]["id"] == "200700"
    assert report["document"]["kind"] == "file"
    assert report["link"]["status"] == "ok" and report["link"]["url"] == DOC_URL
    # Verify the link by re-reading the issue, not from the PUT status code.
    assert transport.made("PUT", "/rest/api/2/issue/WEB-35")


def test_macro_ids_of_confluence_do_not_break_the_document(tmp_path):
    """Publishing a document with macros succeeds: the server assigns ac:macro-id itself."""
    source = tmp_path / "doc.xml"
    source.write_text(MACRO_STORAGE, encoding="utf-8")
    saved = {**DOC_PAGE, "body": {"storage": {"value": MACRO_STORAGE_SAVED}}}
    report = doc_new(doc_routes(created=saved), file=str(source), apply=True)
    assert report["ok"] is True and report["page-status"] == "ok"
    assert "error" not in report
    assert "ac:macro-id" in report["page-note"]


def test_document_with_changed_text_is_still_reported(tmp_path):
    """Negative control: the report must flag substantive content mismatches."""
    source = tmp_path / "doc.xml"
    source.write_text(MACRO_STORAGE, encoding="utf-8")
    saved = {**DOC_PAGE, "body": {"storage": {"value": MACRO_STORAGE_EDITED}}}
    report = doc_new(doc_routes(created=saved), file=str(source), apply=True)
    assert report["ok"] is False and report["page-status"] == "mismatch"
    assert "по существу" in report["error"]


def test_existing_page_is_reused_instead_of_duplicated(tmp_path):
    """Re-running is normal: if the page already exists, do not create a duplicate."""
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    transport = doc_routes(existing=[DOC_PAGE_FOUND])
    report = doc_new(transport, file=str(source), apply=True)
    assert report["page-status"] == "done"
    assert transport.made("POST", "/rest/api/content") is False
    # Still write the link on re-run: that is often why the command is re-run.
    assert report["link"]["status"] == "ok"


def test_found_page_keeps_the_absolute_address(tmp_path):
    """Search returns the base URL in the ENVELOPE, not on each result item.

    Propagate it to the result; otherwise a broken relative link like
    "/pages/viewpage.action?pageId=..." would be written to the issue.
    """
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    transport = doc_routes(existing=[DOC_PAGE_FOUND])
    report = doc_new(transport, file=str(source), apply=True)
    assert report["page"]["url"] == DOC_URL
    assert report["link"]["url"] == DOC_URL


def test_relative_address_is_never_written_into_the_issue():
    """Guard against a missing base URL in the envelope too: never write a relative link."""
    outcome = taskstart._link_document(
        None,
        FULL_CONTOUR,
        issue="WEB-35",
        issue_data=ISSUE_NEW,
        page={"url": "/pages/viewpage.action?pageId=200700"},
        page_id="200700",
        link=True,
        apply=True,
        force=False,
    )
    assert outcome["status"] == "blocked" and "относительным" in outcome["message"]


def test_missing_field_on_the_screen_does_not_fail_the_publication(tmp_path):
    """WEB has no "Проектный документ" field - report this explicitly instead of staying silent,

    and do not treat it as a publish failure: the page was created and verified, and adding
    the field to the screen is a Jira admin contour setup step.
    """
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    transport = doc_routes(created=DOC_PAGE, editmeta=EDITMETA_WITHOUT_DOCUMENT)
    report = doc_new(transport, file=str(source), apply=True)
    assert report["link"]["status"] == "unavailable"
    assert "вручную" in report["link"]["message"]
    assert report["link-note"] == report["link"]["message"]
    assert report["page-status"] == "ok" and report["ok"] is True
    assert "error" not in report
    assert transport.made("PUT", "/rest/api/2/issue/WEB-35") is False


def test_a_real_link_failure_still_fails_the_run(tmp_path):
    """Negative control: a link failure not caused by contour setup must not report green."""
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    issue = {
        **ISSUE_NEW,
        "fields": {**ISSUE_NEW["fields"], DOCUMENT_FIELD: "https://wiki.example.com/pages/1"},
    }
    transport = doc_routes(issue=issue, existing=[DOC_PAGE_FOUND])
    report = doc_new(transport, file=str(source), apply=True)
    assert report["link"]["status"] == "blocked" and report["ok"] is False


def test_link_already_written_is_recognized(tmp_path):
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    issue = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"], DOCUMENT_FIELD: DOC_URL}}
    transport = doc_routes(issue=issue, existing=[DOC_PAGE_FOUND])
    report = doc_new(transport, file=str(source), apply=True)
    assert report["link"]["status"] == "done" and report["ok"] is True
    assert transport.made("PUT", "/rest/api/2/issue/WEB-35") is False


def test_rewriting_a_different_link_needs_force(tmp_path):
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    issue = {
        **ISSUE_NEW,
        "fields": {**ISSUE_NEW["fields"], DOCUMENT_FIELD: "https://wiki.example.com/pages/1"},
    }
    transport = doc_routes(issue=issue, existing=[DOC_PAGE_FOUND])
    report = doc_new(transport, file=str(source), apply=True)
    assert report["link"]["status"] == "blocked" and "--force" in report["link"]["message"]
    assert transport.made("PUT", "/rest/api/2/issue/WEB-35") is False


def test_typography_is_checked_before_publishing(tmp_path):
    """Confluence stores an em-dash as an HTML entity - it must not be present."""
    source = tmp_path / "doc.xml"
    source.write_text("<h1>Тема</h1><p>Длинное &mdash; тире</p>", encoding="utf-8")
    transport = doc_routes(created=DOC_PAGE)
    report = doc_new(transport, file=str(source), apply=True)
    assert report["ok"] is False and "&mdash;" in report["error"]
    assert transport.made("POST", "/rest/api/content") is False


def test_link_can_be_switched_off(tmp_path):
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    transport = doc_routes(created=DOC_PAGE)
    report = doc_new(transport, file=str(source), apply=True, link=False)
    assert report["link"]["status"] == "skip" and report["ok"] is True
    assert transport.made("PUT", "/rest/api/2/issue/WEB-35") is False


# -- link on the first line of description (project without document field) ------


def description_routes(*, description=None, created=DOC_PAGE):
    """Same as doc_routes, except the document field is absent while description is present.

    The re-read returns the written link: Jira's empty 204 proves nothing, so verification
    relies entirely on the second read.
    """
    before = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"], "description": description}}
    after = {
        **ISSUE_NEW,
        "fields": {
            **ISSUE_NEW["fields"],
            "description": DOC_URL + (f"\n\n{description}" if description else ""),
        },
    }
    transport = doc_routes(issue=before, editmeta=EDITMETA_WITHOUT_DOCUMENT, created=created)
    # Override the full issue-read route: doc_routes returns a document field in its second
    # response, which does not exist in this project.
    transport.routes = [route for route in transport.routes if route[1] != "/rest/api/2/issue/"]
    transport.sequence("GET", "/rest/api/2/issue/", [(200, before), (200, after)])
    return transport


def test_link_goes_into_the_description_when_the_field_is_absent(tmp_path):
    """This is why the flag exists: WEB lacks the document field, yet the link is still needed."""
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    transport = description_routes(description="Постановка задачи.")

    report = doc_new(transport, file=str(source), apply=True, link_in_description=True)

    assert report["ok"] is True
    assert report["link"]["status"] == "ok"
    assert report["link"]["target"] == "description"
    # Submitted description: link on the first line, user text underneath.
    written = [call for call in transport.calls if call["method"] == "PUT"][-1]
    sent = json.loads(written["data"].decode("utf-8"))["fields"]["description"]
    assert sent.splitlines()[0] == DOC_URL
    assert "Постановка задачи." in sent


def test_link_in_an_empty_description_is_the_whole_description(tmp_path):
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    transport = description_routes(description=None)

    report = doc_new(transport, file=str(source), apply=True, link_in_description=True)

    assert report["link"]["status"] == "ok"
    written = [call for call in transport.calls if call["method"] == "PUT"][-1]
    assert json.loads(written["data"].decode("utf-8"))["fields"]["description"] == DOC_URL


def test_the_same_link_in_the_description_is_not_written_twice(tmp_path):
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    transport = description_routes(description=f"{DOC_URL}\n\nПостановка задачи.")
    # Description already starts with our link - compare the value as-is.
    transport.routes = [route for route in transport.routes if route[1] != "/rest/api/2/issue/"]
    issue = {
        **ISSUE_NEW,
        "fields": {
            **ISSUE_NEW["fields"],
            "description": f"{DOC_URL}\n\nПостановка задачи.",
        },
    }
    transport.add("GET", "/rest/api/2/issue/", 200, issue)

    report = doc_new(transport, file=str(source), apply=True, link_in_description=True)

    assert report["link"]["status"] == "done"
    assert transport.made("PUT", "/rest/api/2/issue/WEB-35") is False


def test_a_foreign_link_in_the_description_is_not_replaced_without_force(tmp_path):
    """Description holds user-written text: do not overwrite an existing intentional URL."""
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    transport = description_routes(description="https://wiki.example.com/pages/1\n\nПостановка.")
    transport.routes = [route for route in transport.routes if route[1] != "/rest/api/2/issue/"]
    issue = {
        **ISSUE_NEW,
        "fields": {
            **ISSUE_NEW["fields"],
            "description": "https://wiki.example.com/pages/1\n\nПостановка.",
        },
    }
    transport.add("GET", "/rest/api/2/issue/", 200, issue)

    report = doc_new(transport, file=str(source), apply=True, link_in_description=True)

    assert report["link"]["status"] == "blocked"
    assert "--force" in report["link"]["message"]
    assert transport.made("PUT", "/rest/api/2/issue/WEB-35") is False


def test_a_dry_run_with_the_flag_writes_nothing(tmp_path):
    source = tmp_path / "doc.xml"
    source.write_text(DOC_STORAGE, encoding="utf-8")
    transport = description_routes(description="Постановка задачи.")

    report = doc_new(transport, file=str(source), link_in_description=True)

    assert report["link"]["status"] == "planned"
    assert transport.made("PUT", "/rest/api/2/issue/WEB-35") is False


# -- editing description -----------------------------------------------------------


def _update_routes(issue_before, issue_after=None, editmeta=None, transitions=None):
    """Jira stub for editing: issue read, editmeta screen, transitions, write, and re-read.
    transitions is the GET .../transitions response ("" omits the route so any status test
    that should not request it catches unexpected calls).
    """
    after = issue_after if issue_after is not None else issue_before
    # Route order matters: the stub matches the FIRST substring in the URL, and "/issue/WEB-35"
    # is a prefix of both the editmeta and transitions URLs, so specific routes must precede the
    # generic issue read route.
    transport = RouteTransport().add(
        "GET", "issue/WEB-35/editmeta", 200, editmeta or EDITMETA_WITH_DOCUMENT
    )
    if transitions is not None:
        transport.add("GET", "issue/WEB-35/transitions", 200, transitions)
    return (
        transport
        .sequence("GET", "/rest/api/2/issue/WEB-35",
                  [(200, issue_before), (200, after)])
        .add("PUT", "/rest/api/2/issue/WEB-35", 204, None)
    )


def test_update_without_anything_to_change_is_refused():
    """Reject an empty update call instead of overwriting the issue with blank fields."""
    with pytest.raises(ConfigError):
        taskstart.issue_update("WEB-35", profile=FULL_CONTOUR, client=jira_api(RouteTransport()))


def test_update_dry_run_names_the_changes_and_writes_nothing(tmp_path):
    text = tmp_path / "описание.md"
    text.write_text("Уточнённая постановка", encoding="utf-8")
    transport = _update_routes(ISSUE_NEW)
    report = taskstart.issue_update(
        "WEB-35",
        profile=FULL_CONTOUR,
        description_file=str(text),
        client=jira_api(transport),
    )
    assert report["ok"] is True and report["status"] == "planned"
    assert "description" in report["changes"]
    assert not transport.made("PUT", "/rest/api/2/issue/WEB-35")


def test_update_writes_and_confirms_by_reading_back(tmp_path):
    """Jira acknowledges writes with an empty 204; only a subsequent re-read verifies the result.
    """
    text = tmp_path / "описание.md"
    text.write_text("Уточнённая постановка", encoding="utf-8")
    after = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"],
                                     "description": "Уточнённая постановка"}}
    transport = _update_routes(ISSUE_NEW, after)
    report = taskstart.issue_update(
        "WEB-35",
        profile=FULL_CONTOUR,
        description_file=str(text),
        apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is True and report["status"] == "updated"
    assert transport.made("PUT", "/rest/api/2/issue/WEB-35")


@pytest.mark.parametrize("changed", ["none", "field", "status"])
def test_update_fields_without_transition(changed):
    editmeta = {"fields": {
        "customfield_10703": {"name": "Описание задачи", "schema": {"type": "string"},
                              "operations": ["set"]},
        "customfield_10700": {"name": "MR", "schema": {"type": "string"}, "operations": ["set"]},
    }}
    expected = {
        "customfield_10703": "https://wiki.example.com/task",
        "customfield_10700": "https://git.example.com/project/-/merge_requests/1",
    }
    stored = {**ISSUE_NEW["fields"], **expected}
    if changed == "field":
        stored["customfield_10700"] = "https://git.example.com/other"
    if changed == "status":
        stored["status"] = {"id": "987", "name": "Закрыт"}
    transport = _update_routes(ISSUE_NEW, {**ISSUE_NEW, "fields": stored}, editmeta=editmeta)
    report = taskstart.issue_update(
        "WEB-35",
        fields="Описание задачи=https://wiki.example.com/task&customfield_10700="
        "https://git.example.com/project/-/merge_requests/1",
        profile=FULL_CONTOUR, client=jira_api(transport), apply=True,
    )
    assert report["ok"] == (changed == "none")
    assert report["status"] == ("updated" if changed == "none" else "mismatch")
    [write] = [call for call in transport.calls if call["method"] == "PUT"]
    assert json.loads(write["data"]) == {"fields": expected}
    assert not transport.made("POST", "/transitions")
    query = urllib.parse.parse_qs(urllib.parse.urlparse(transport.calls[-1]["url"]).query)
    assert {*expected, "status"} <= set(query["fields"][0].split(","))


def test_update_rereads_the_written_fields_by_name(tmp_path):
    """Jira returns only requested fields, and the profile field list omits description.

    Re-reading without an explicit field list omits description from the response, causing
    verification to compare the written text against empty string and report a false
    mismatch even after a byte-exact write.
    """
    text = tmp_path / "описание.md"
    text.write_text("Уточнённая постановка", encoding="utf-8")
    after = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"],
                                     "description": "Уточнённая постановка"}}
    transport = _update_routes(ISSUE_NEW, after)
    taskstart.issue_update(
        "WEB-35",
        profile=FULL_CONTOUR,
        description_file=str(text),
        apply=True,
        client=jira_api(transport),
    )
    reads = [c["url"] for c in transport.calls
             if c["method"] == "GET" and "/rest/api/2/issue/WEB-35" in c["url"]
             and "editmeta" not in c["url"]]
    reread = urllib.parse.urlparse(reads[-1])
    requested = urllib.parse.parse_qs(reread.query).get("fields", [""])[0]
    assert "description" in requested.split(",")


def test_update_accepts_the_server_newline_flavor(tmp_path):
    """Line-ending style is a storage representation, not data: \\r\\n is not a mismatch."""
    text = tmp_path / "описание.md"
    text.write_text("Первая строка\nВторая строка", encoding="utf-8")
    after = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"],
                                     "description": "Первая строка\r\nВторая строка"}}
    transport = _update_routes(ISSUE_NEW, after)
    report = taskstart.issue_update(
        "WEB-35",
        profile=FULL_CONTOUR,
        description_file=str(text),
        apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is True and report["status"] == "updated"


def test_update_reports_a_mismatch_instead_of_trusting_the_204(tmp_path):
    text = tmp_path / "описание.md"
    text.write_text("Уточнённая постановка", encoding="utf-8")
    transport = _update_routes(ISSUE_NEW, ISSUE_NEW)  # server returned the previous description
    report = taskstart.issue_update(
        "WEB-35",
        profile=FULL_CONTOUR,
        description_file=str(text),
        apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is False and report["status"] == "mismatch"


def test_a_field_missing_from_the_edit_screen_is_named_before_sending():
    """Create and edit screens are configured independently: a field allowed on creation may be
    unavailable later. Fail before sending rather than getting a 400 after.
    """
    editmeta = {"fields": {"summary": {"name": "Тема", "schema": {"type": "string"}}}}
    transport = _update_routes(ISSUE_NEW, editmeta=editmeta)
    report = taskstart.issue_update(
        "WEB-35",
        profile=FULL_CONTOUR,
        summary="Новая тема",
        description_file=__file__,
        apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is False and "description" in report["error"]
    assert not transport.made("PUT", "/rest/api/2/issue/WEB-35")


def test_update_report_is_saved_to_the_out_file_at_any_outcome(tmp_path):
    """issue-create writes its report to a file on any outcome, whereas issue-update lacked --out,
    forcing batch update scripts to read the two commands differently.
    """
    text = tmp_path / "описание.md"
    text.write_text("Уточнённая постановка", encoding="utf-8")
    saved = tmp_path / "report.json"
    report = taskstart.issue_update(
        "WEB-35",
        profile=FULL_CONTOUR,
        description_file=str(text),
        out=str(saved),
        client=jira_api(_update_routes(ISSUE_NEW)),
    )
    assert report["out"] == str(saved)
    stored = json.loads(saved.read_text(encoding="utf-8"))
    assert stored["mode"] == "dry-run" and stored["status"] == "planned"

    refused = tmp_path / "refused.json"
    transport = RouteTransport().add(
        "GET", "/rest/api/2/issue/WEB-9999", 404, {"errorMessages": ["ЗАПРОС НЕ СУЩЕСТВУЕТ"]}
    )
    report = taskstart.issue_update(
        "WEB-9999", profile=FULL_CONTOUR, summary="Тема", out=str(refused),
        client=jira_api(transport),
    )
    assert report["ok"] is False
    assert json.loads(refused.read_text(encoding="utf-8"))["ok"] is False


# -- status ---------------------------------------------------------------------
#
# Previously only task-close's jira step could change status (and only to a closing status),
# forcing intermediate transitions onto ad-hoc urllib scripts. The transition is matched by
# target status NAME via jira.transitions_to, as in task-close.


def test_update_status_dry_run_names_the_transition_and_writes_nothing():
    transport = _update_routes(ISSUE_NEW, transitions=TRANSITIONS)
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="В работе", client=jira_api(transport)
    )
    assert report["ok"] is True and report["status"] == "planned"
    assert report["transition"]["id"] == "21"
    assert "В работе" in report["message"]
    assert not any(call["method"] in ("PUT", "POST") for call in transport.calls)


def test_update_moves_the_status_and_rereads():
    moved = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"], "status": {"name": "В работе", "id": "3"}}}
    transport = _update_routes(ISSUE_NEW, moved, transitions=TRANSITIONS)
    transport.add("POST", "issue/WEB-35/transitions", 204, None)
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="В работе", apply=True, client=jira_api(transport)
    )
    assert report["ok"] is True and report["status"] == "updated"
    assert report["status-change"] == {"from": "Сделать", "to": "В работе", "already": False}
    posts = [call for call in transport.calls if call["method"] == "POST"]
    assert len(posts) == 1 and posts[0]["url"].endswith("/transitions")
    assert json.loads(posts[0]["data"]) == {"transition": {"id": "21"}}


def test_update_status_already_there_succeeds_without_apply():
    """Nothing to change: succeeds regardless of --apply, like "already closed" in task-close.

    No transitions route is configured on the stub, so if the code still queried transitions
    the stub would reject the unexpected request.
    """
    transport = _update_routes(ISSUE_NEW)
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="сделать", client=jira_api(transport)
    )
    assert report["ok"] is True and report["status"] == "skip"
    assert "уже" in report["message"]
    assert not any(call["method"] in ("PUT", "POST") for call in transport.calls)


def test_update_status_with_no_matching_transition_names_available_ones():
    transport = _update_routes(ISSUE_NEW, transitions=TRANSITIONS)
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="Закрыто", client=jira_api(transport)
    )
    assert report["ok"] is False
    assert "Закрыто" in report["error"]
    assert "Сделать" in report["error"]
    assert "В работе" in report["error"] and "Готово" in report["error"]
    assert not any(call["method"] in ("PUT", "POST") for call in transport.calls)


def test_update_status_transition_requiring_screen_fields_is_explained():
    denial = {"errorMessages": [], "errors": {"resolution": "Field 'resolution' is required."}}
    transport = _update_routes(ISSUE_NEW, transitions=TRANSITIONS)
    transport.add("POST", "issue/WEB-35/transitions", 400, denial)
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="Готово", apply=True, client=jira_api(transport)
    )
    assert report["ok"] is False
    assert "resolution" in report["error"]


def test_update_status_ambiguous_transition_is_refused():
    """Two transitions lead to the same status - a human must choose, not the code."""
    double_trans = {
        "transitions": [
            {"id": "31", "name": "Выполнено", "to": {"name": "Готово"}},
            {"id": "41", "name": "Принято", "to": {"name": "Готово"}},
        ]
    }
    transport = _update_routes(ISSUE_NEW, transitions=double_trans)
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="Готово", client=jira_api(transport)
    )
    assert report["ok"] is False
    assert "31" in report["error"] and "41" in report["error"]
    assert not any(call["method"] in ("PUT", "POST") for call in transport.calls)


def test_update_status_and_summary_together():
    """Updating summary and transitioning status in one call: two write requests, one verification
    read.
    """
    moved = {
        **ISSUE_NEW,
        "fields": {**ISSUE_NEW["fields"], "summary": "Новая тема", "status": {"name": "В работе", "id": "3"}},
    }
    transport = _update_routes(ISSUE_NEW, moved, transitions=TRANSITIONS)
    transport.add("POST", "issue/WEB-35/transitions", 204, None)
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, summary="Новая тема", status="В работе", apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is True and report["status"] == "updated"
    assert report["status-change"]["to"] == "В работе"
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    posts = [call for call in transport.calls if call["method"] == "POST"]
    assert len(puts) == 1 and len(posts) == 1


# -- transition by name and resolution ------------------------------------------
#
# In the legacy "Standard Development" workflow, two transitions lead to "Закрыт" - 171
# ("Закрыть") and 181 ("Прекратить"), where the first requires a resolution. Supporting
# --transition and --resolution replaces manual REST calls with fields.resolution.


def _old_update(before, after=None):
    return _update_routes(before, after, transitions=TRANSITIONS_OLD_PROCESS)


def test_update_two_transitions_into_one_status_are_refused_with_the_list_and_the_key():
    transport = _old_update(old_process_issue("WEB-35"))
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="Закрыт", client=jira_api(transport)
    )
    assert report["ok"] is False
    assert "171 Закрыть → Закрыт" in report["error"] and "181 Прекратить → Закрыт" in report["error"]
    assert "--transition" in report["error"]
    assert not any(call["method"] in ("PUT", "POST") for call in transport.calls)


def test_update_transition_by_name_carries_the_resolution_by_number():
    closed = old_process_issue("WEB-35", "Закрыт", {"id": "10602", "name": "Готово"})
    transport = _old_update(old_process_issue("WEB-35"), closed)
    transport.add("POST", "issue/WEB-35/transitions", 204, None)
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="Закрыт", transition="закрыть",
        resolution="10602", apply=True, client=jira_api(transport),
    )
    assert report["ok"] is True and report["status"] == "updated", report
    posts = [call for call in transport.calls if call["method"] == "POST"]
    assert json.loads(posts[0]["data"]) == {
        "transition": {"id": "171"},
        "fields": {"resolution": {"id": "10602"}},
    }
    assert report["resolution"] == {"sent": "10602 Готово", "stored": "10602 Готово", "kept": True}
    assert "warning" not in report
    # Fetch transition screens with fields expanded so resolution can be validated before
    # sending.
    asked = [
        call["url"] for call in transport.calls
        if call["method"] == "GET" and "/transitions" in call["url"]
    ]
    assert asked and all("expand=transitions.fields" in url for url in asked)


def test_update_resolution_by_a_shared_name_is_refused_with_the_numbers():
    transport = _old_update(old_process_issue("WEB-35"))
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="Закрыт", transition="171",
        resolution="Готово", client=jira_api(transport),
    )
    assert report["ok"] is False
    assert "1 Готово" in report["error"] and "10602 Готово" in report["error"]
    assert "номер" in report["error"]
    assert not any(call["method"] in ("PUT", "POST") for call in transport.calls)


def test_update_resolution_the_process_wiped_is_a_warning_not_a_mismatch():
    """Transition 171 in the legacy workflow clears resolution via a post-function
    ("Готово" -> None in history): the target status is applied, while fixing the post-function is up to
    the Jira admin.
    """
    wiped = old_process_issue("WEB-35", "Закрыт", None)
    transport = _old_update(old_process_issue("WEB-35"), wiped)
    transport.add("POST", "issue/WEB-35/transitions", 204, None)
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, transition="Закрыть", resolution="10602",
        apply=True, client=jira_api(transport),
    )
    assert report["ok"] is True and report["status"] == "updated"
    assert report["resolution"]["kept"] is False and report["resolution"]["stored"] is None
    assert "постфункция" in report["warning"] and "администратора Jira" in report["warning"]
    assert "ВНИМАНИЕ" in report["message"]


def test_update_resolution_alone_is_refused_before_any_request():
    with pytest.raises(ConfigError) as error:
        taskstart.issue_update(
            "WEB-35", profile=FULL_CONTOUR, resolution="10602",
            client=jira_api(RouteTransport()),
        )
    assert "--status" in str(error.value) and "--transition" in str(error.value)


def test_update_transition_without_status_goes_where_the_transition_leads():
    transport = _old_update(old_process_issue("WEB-35"))
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, transition="181", client=jira_api(transport)
    )
    assert report["ok"] is True and report["status"] == "planned"
    assert report["transition"] == {"id": "181", "name": "Прекратить", "to": "Закрыт"}
    assert "\"Новый\" → \"Закрыт\" переходом 181" in report["message"]


def test_update_transition_that_leads_elsewhere_is_refused():
    transport = _old_update(old_process_issue("WEB-35"))
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="Закрыт", transition="В работу",
        client=jira_api(transport),
    )
    assert report["ok"] is False
    assert "ведёт не в статус Закрыт" in report["error"] and "11 В работу → Проект" in report["error"]


def test_update_resolution_on_a_transition_without_it_is_refused():
    transport = _old_update(old_process_issue("WEB-35"))
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, transition="Прекратить", resolution="10602",
        client=jira_api(transport),
    )
    assert report["ok"] is False
    assert "нет решения" in report["error"] and "181" in report["error"]


def test_update_plan_names_what_the_transition_screen_requires():
    """Screen 171 marks resolution as required: without --resolution the dry-run plan reports it
    upfront instead of failing on the server after --apply.
    """
    transport = _old_update(old_process_issue("WEB-35"))
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, transition="Закрыть", client=jira_api(transport)
    )
    assert report["status"] == "planned"
    assert report["transition-required"] == ["Решение"]
    assert "обязательными: Решение" in report["message"]


# -- transition screen fields ---------------------------------------------------
#
# issue-update previously added --transition and --resolution, while other screen fields (such
# as "Порядок выкладки" on 121 "На аудит") required task-close --fields or raw REST.
# issue-update now supports --fields via workflow.Walk.prepare, tested against a stub with
# screens captured from live Jira (jira_process).

MR_URL = "https://git.example.com/acme/web/-/merge_requests/62"


def in_development(**fields):
    """Issue in the "Standard Workflow" workflow with status "Разработка"."""
    return process.issue("WEB-400", process.TASK, "Разработка", **fields)


def process_update(jira_stub, **kwargs):
    return taskstart.issue_update(
        "WEB-400", profile=FULL_CONTOUR, client=jira_api(jira_stub), **kwargs
    )


def test_update_plans_the_fields_of_the_transition_screen():
    stub = process.ProcessJira(in_development())

    report = process_update(
        stub, status="Аудит",
        fields=f"Порядок выкладки=Не требуется&Ссылка на merge request={MR_URL}",
    )

    assert report["ok"] is True and report["status"] == "planned", report
    assert report["transition"]["id"] == "121"
    assert report["transition-fields"] == [
        {"id": "customfield_10900", "name": "Порядок выкладки", "sent": "11002 Не требуется"},
        {"id": "customfield_10700", "name": "Ссылка на merge request", "sent": MR_URL},
    ]
    assert (
        "переходом 121, поля перехода: Порядок выкладки = 11002 Не требуется; "
        f"Ссылка на merge request = {MR_URL}"
    ) in report["message"]
    assert not stub.made("POST", "/transitions")


def test_update_sends_the_fields_with_the_transition_and_reads_them_back():
    """Transition validator for "Аудит" requires both fields; omitting --fields returned 400 from
    the server.
    """
    stub = process.ProcessJira(in_development())

    report = process_update(
        stub, status="Аудит", apply=True,
        fields=f"Порядок выкладки=11002&Ссылка на merge request={MR_URL}",
    )

    assert report["ok"] is True and report["status"] == "updated", report
    assert report["status-change"] == {"from": "Разработка", "to": "Аудит", "already": False}
    assert stub.moves("WEB-400") == [(
        "WEB-400", "121",
        {"customfield_10900": {"id": "11002"}, "customfield_10700": MR_URL},
    )]
    assert [item["kept"] for item in report["transition-fields"]] == [True, True]
    assert "warning" not in report


def test_without_the_fields_the_validator_refuses_and_the_error_says_so():
    """Negative control: screen marks fields optional while validator requires them; on HTTP 400,
    failure hints name, id, allowed values, and --fields.
    """
    stub = process.ProcessJira(in_development())

    report = process_update(stub, status="Аудит", apply=True)

    assert report["ok"] is False and "статус не изменён" in report["error"]
    assert "customfield_10900" in report["error"]
    assert "Порядок выкладки" in report["error"]
    assert "11002 Не требуется" in report["error"]
    assert "--fields \"Порядок выкладки=<значение>\"" in report["error"]
    assert report["transition-required"] == ["Порядок выкладки"]
    assert report["missing-fields"][0]["id"] == "customfield_10900"
    assert report["rerun-keys"] == "--fields \"Порядок выкладки=<значение>\""
    assert stub.status("WEB-400") == "Разработка"


def test_update_dry_run_hints_profile_required_fields_for_transition():
    """With a workflow.required profile, dry-run hints validator fields up front."""
    contour = process.synthetic_contour()
    stub = process.ProcessJira(process.issue("WEB-400", process.TASK, "Проект"))
    report = taskstart.issue_update(
        "WEB-400", profile=contour, status="Разработка", client=jira_api(stub)
    )

    assert report["ok"] is True and report["status"] == "planned"
    assert report["transition-required"] == ["Автотесты"]
    assert report["missing-fields"][0]["id"] == "customfield_11300"
    assert "Автотесты (customfield_11300)" in report["message"]
    assert '--fields "Автотесты=<значение>"' in report["message"]
    assert not stub.made("POST", "/transitions")


def test_update_hints_open_subtasks_in_dry_run_and_on_transition_refusal():
    """Open subtasks are shown in dry-run and when a transition is rejected."""
    parent = process.issue("WEB-400", process.TASK, "Аудит")
    sub_open = process.issue(
        "WEB-401", process.FAST, "В работе", kind=("5", "Подзадача"),
        summary="Аудит: Список пользователей админки", parent="WEB-400",
    )
    sub_closed = process.issue(
        "WEB-402", process.FAST, "Закрыт", kind=("5", "Подзадача"),
        summary="Закрытая подзадача", parent="WEB-400",
    )
    stub = process.ProcessJira(parent, sub_open, sub_closed)

    planned = process_update(
        stub, status="Проверка",
        fields="Исправить в версиях=1.0.3-7&Описание задачи=https://conf/1",
    )
    assert planned["ok"] is True and planned["status"] == "planned"
    assert planned["open-subtasks"] == [
        {"key": "WEB-401", "summary": "Аудит: Список пользователей админки", "status": "В работе"},
    ]
    assert "открытые подзадачи (1): WEB-401" in planned["message"]
    assert "WEB-402" not in planned["message"]

    failed = process_update(
        stub, status="Проверка", apply=True,
        fields="Исправить в версиях=1.0.3-7&Описание задачи=https://conf/1",
    )
    assert failed["ok"] is False
    assert failed["open-subtasks"] == [
        {"key": "WEB-401", "summary": "Аудит: Список пользователей админки", "status": "В работе"},
    ]
    assert "открытые подзадачи: WEB-401" in failed["error"]
    assert "Аудит: Список пользователей админки" in failed["error"]


def test_a_field_that_is_not_on_the_transition_screen_is_refused_before_sending():
    stub = process.ProcessJira(in_development())

    report = process_update(stub, status="Аудит", apply=True, fields="Автотесты=Нет")

    assert report["ok"] is False
    assert "у перехода 121 \"На аудит\" на экране нет поля \"Автотесты\"" in report["error"]
    assert "Порядок выкладки" in report["error"] and "Ссылка на merge request" in report["error"]
    assert not stub.made("POST", "/transitions")


def test_a_value_outside_the_allowed_list_is_refused_with_the_list():
    stub = process.ProcessJira(in_development())

    report = process_update(stub, status="Аудит", fields="Порядок выкладки=Когда-нибудь")

    assert report["ok"] is False
    assert "не принимает значение \"Когда-нибудь\"" in report["error"]
    assert "11002 Не требуется" in report["error"]


@pytest.mark.parametrize("field,operations", [
    ("customfield_10700", ["add"]), ("status", ["set"]), ("resolution", ["set"]),
])
def test_edit_fields_refuses_unsupported_writes_before_put(field, operations):
    editmeta = {"fields": {
        field: {"name": field, "schema": {"type": "string"}, "operations": operations},
    }}
    transport = _update_routes(ISSUE_NEW, editmeta=editmeta)
    with pytest.raises(ConfigError, match=field):
        taskstart.issue_update(
            "WEB-35", fields=f"{field}=значение", apply=True,
            profile=FULL_CONTOUR, client=jira_api(transport),
        )
    assert not transport.made("PUT", "/issue/")


def test_edit_fields_missing_field_on_server_lists_edit_screen_and_server_note():
    """If a field exists on the server (e.g. timetracking) but is missing from the edit screen, the
    error explains this and lists available edit-screen fields.
    """
    editmeta = {"fields": {
        "customfield_10072": {
            "name": "Плановые трудозатраты, дни",
            "schema": {"type": "number"},
            "operations": ["set"],
        },
        "summary": {"name": "Тема", "schema": {"type": "string"}, "operations": ["set"]},
    }}
    catalog = [
        {"id": "timetracking", "name": "Отслеживание времени"},
        {"id": "customfield_10072", "name": "Плановые трудозатраты, дни"},
    ]
    transport = _update_routes(ISSUE_NEW, editmeta=editmeta).add(
        "GET", "/rest/api/2/field", 200, catalog
    )
    with pytest.raises(ConfigError) as exc_info:
        taskstart.issue_update(
            "WEB-35", fields="timetracking=5d", apply=False,
            profile=FULL_CONTOUR, client=jira_api(transport),
        )
    msg = str(exc_info.value)
    assert 'на экране редактирования задачи WEB-35 нет поля "timetracking"' in msg
    assert 'на сервере это "Отслеживание времени" (timetracking)' in msg
    assert "администратор Jira" in msg
    assert "доступные поля экрана:" in msg
    assert '"Плановые трудозатраты, дни" (customfield_10072)' in msg
    assert '"Тема" (summary)' in msg
    assert not transport.made("PUT", "/issue/")


def test_edit_fields_typo_suggests_close_matches_and_lists_screen_fields():
    """A typo in an edit-screen field name or key suggests the closest matches via difflib and
    lists all fields on the screen.
    """
    editmeta = {"fields": {
        "customfield_10072": {
            "name": "Плановые трудозатраты, дни",
            "schema": {"type": "number"},
            "operations": ["set"],
        },
        "customfield_10703": {
            "name": "Проектный документ",
            "schema": {"type": "string"},
            "operations": ["set"],
        },
        "summary": {"name": "Тема", "schema": {"type": "string"}, "operations": ["set"]},
    }}
    transport = _update_routes(ISSUE_NEW, editmeta=editmeta).add(
        "GET", "/rest/api/2/field", 200, []
    )
    with pytest.raises(ConfigError) as typo_name:
        taskstart.issue_update(
            "WEB-35", fields="Плановые трудозатраты=5", apply=False,
            profile=FULL_CONTOUR, client=jira_api(transport),
        )
    msg = str(typo_name.value)
    assert 'возможно, имелось в виду: "Плановые трудозатраты, дни" (customfield_10072)' in msg
    assert "доступные поля экрана:" in msg
    assert '"Проектный документ" (customfield_10703)' in msg

    with pytest.raises(ConfigError) as typo_id:
        taskstart.issue_update(
            "WEB-35", fields="customfield_10709=5", apply=False,
            profile=FULL_CONTOUR, client=jira_api(transport),
        )
    assert "возможно, имелось в виду:" in str(typo_id.value)
    assert "customfield_10072" in str(typo_id.value)


def test_edit_fields_empty_screen_gives_clear_message():
    transport = _update_routes(ISSUE_NEW, editmeta={"fields": {}}).add(
        "GET", "/rest/api/2/field", 200, []
    )
    with pytest.raises(ConfigError) as exc_info:
        taskstart.issue_update(
            "WEB-35", fields="customfield_10072=5", apply=False,
            profile=FULL_CONTOUR, client=jira_api(transport),
        )
    msg = str(exc_info.value)
    assert 'на экране редактирования задачи WEB-35 нет поля "customfield_10072"' in msg
    assert "нет доступных полей" in msg


def test_fields_for_a_task_already_in_the_status_are_named_as_not_sent():
    stub = process.ProcessJira(process.issue("WEB-400", process.TASK, "Аудит"))

    report = process_update(stub, status="Аудит", fields="Порядок выкладки=Не требуется")

    assert report["ok"] is True and report["status"] == "skip"
    assert "не отправлены" in report["warning"]


def test_a_required_screen_field_left_empty_is_named_with_the_key_to_pass_it():
    """Screen marking a field as required: the dry-run plan names the field and prints a ready
    --fields flag.
    """
    screen = {
        "transitions": [{
            "id": "121", "name": "На аудит", "to": {"name": "Аудит", "id": "10102"},
            "fields": {"customfield_10900": {**process.ROLLOUT, "required": True}},
        }]
    }
    transport = _update_routes(ISSUE_NEW, transitions=screen)

    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="Аудит", client=jira_api(transport)
    )

    assert report["status"] == "planned"
    assert report["transition-required"] == ["Порядок выкладки"]
    assert report["rerun-keys"] == "--fields \"Порядок выкладки=<значение>\""
    assert "назвать значения – --fields \"Порядок выкладки=<значение>\"" in report["message"]


def test_a_field_the_transition_wiped_is_a_warning_not_a_mismatch():
    moved = {
        **ISSUE_NEW,
        "fields": {**ISSUE_NEW["fields"], "status": {"name": "Аудит", "id": "10102"},
                   "customfield_10900": None},
    }
    screen = {
        "transitions": [{
            "id": "121", "name": "На аудит", "to": {"name": "Аудит", "id": "10102"},
            "fields": {"customfield_10900": process.ROLLOUT},
        }]
    }
    transport = _update_routes(ISSUE_NEW, moved, transitions=screen)
    transport.add("POST", "issue/WEB-35/transitions", 204, None)

    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="Аудит", fields="Порядок выкладки=Не требуется",
        apply=True, client=jira_api(transport),
    )

    assert report["ok"] is True and report["status"] == "updated"
    assert report["transition-fields"][0]["kept"] is False
    assert "пусты поля экрана: Порядок выкладки" in report["warning"]
    reread = [call["url"] for call in transport.calls if call["method"] == "GET"][-1]
    assert "customfield_10900" in urllib.parse.unquote(reread)


def test_the_cli_takes_the_fields_of_issue_update():
    from devflowctl import cli

    parsed = cli.build_parser().parse_args(
        ["issue-update", "--issue", "WEB-311", "--status", "Аудит", "--fields", "Порядок выкладки=Нет"]
    )
    assert parsed.fields == ["Порядок выкладки=Нет"]


# -- duplicate allowed values: resolution "Готово" -------------------------------
#
# issue-update --resolution "Готово" on transition 181 ("Успешно запущена") used to fail because
# resolutions 1 and 10602 share the name "Готово". Duplicates are disambiguated using the
# workflow's values in the profile (1 for "Standard Workflow").

CHOSEN_BY_THE_PROCESS = {
    "name": "Готово",
    "namesakes": ["1", "10602"],
    "chosen": "1",
    "source": "values процесса \"Standard Workflow\"",
}


def web_of_the_packaged_profile(**values):
    web_proj = process.synthetic_contour().projects["WEB"]
    if values:
        flow = web_proj.workflow["Standard Workflow"]
        flows = {**web_proj.workflow, flow.name: dataclasses.replace(flow, values=values)}
        web_proj = dataclasses.replace(web_proj, workflow=flows)
    return dataclasses.replace(FULL_CONTOUR, projects={**FULL_CONTOUR.projects, "WEB": web_proj})


def in_production():
    """Issue in "Standard Workflow" at status "Продуктив": next is 181 with a resolution."""
    return process.issue("WEB-400", process.TASK, "Продуктив")


def test_update_resolution_by_a_shared_name_takes_the_number_of_the_task_process():
    stub = process.ProcessJira(in_production())

    report = taskstart.issue_update(
        "WEB-400", profile=web_of_the_packaged_profile(), status="На закрытие",
        resolution="Готово", client=jira_api(stub),
    )

    assert report["ok"] is True and report["status"] == "planned", report
    assert report["transition"]["id"] == "181"
    assert report["resolution"] == {"sent": "1 Готово", "picked": [CHOSEN_BY_THE_PROCESS]}
    assert (
        "с решением 1 Готово (имя \"Готово\" носят 1 и 10602 – взят 1 из values процесса "
        "\"Standard Workflow\")"
    ) in report["message"]
    assert not stub.made("POST", "/transitions")


def test_update_sends_the_resolution_the_process_chose_and_reads_it_back():
    stub = process.ProcessJira(in_production())

    report = taskstart.issue_update(
        "WEB-400", profile=web_of_the_packaged_profile(), transition="Успешно запущена",
        resolution="готово", apply=True, client=jira_api(stub),
    )

    assert report["ok"] is True and report["status"] == "updated", report
    assert stub.moves() == [("WEB-400", "181", {"resolution": {"id": "1"}})]
    assert report["resolution"] == {
        "sent": "1 Готово", "picked": [CHOSEN_BY_THE_PROCESS], "stored": "1 Готово", "kept": True,
    }
    assert stub.status("WEB-400") == "На закрытие"


def test_update_resolution_takes_the_single_one_the_transition_screen_offers():
    """Allowed values come from the transition screen: only one "Готово" (10602) is present there,
    so it is selected without consulting the profile ID.
    """
    single = {
        **process.RESOLUTION_META,
        "allowedValues": [item for item in process.RESOLUTIONS if item["id"] != "1"],
    }
    screen = {"transitions": [{
        "id": "181", "name": "Успешно запущена", "to": {"name": "На закрытие", "id": "10602"},
        "fields": {"resolution": single},
    }]}
    before = {"key": "WEB-35", "fields": {
        "summary": "Тема", "status": {"name": "Продуктив", "id": "10303"},
        "issuetype": {"id": "10001", "name": "Задача"}, "resolution": None,
    }}
    transport = _update_routes(before, transitions=screen)

    report = taskstart.issue_update(
        "WEB-35", profile=web_of_the_packaged_profile(), status="На закрытие",
        resolution="Готово", client=jira_api(transport),
    )

    assert report["ok"] is True and report["status"] == "planned", report
    assert report["resolution"] == {"sent": "10602 Готово"}


def test_update_resolution_the_process_value_cannot_tell_apart_is_refused_with_the_reason():
    stub = process.ProcessJira(in_production())

    report = taskstart.issue_update(
        "WEB-400", profile=web_of_the_packaged_profile(resolution="3"), status="На закрытие",
        resolution="Готово", client=jira_api(stub),
    )

    assert report["ok"] is False
    assert "носят несколько вариантов: 1 Готово, 10602 Готово – назовите номер" in report["error"]
    assert (
        "значение \"3\" из values процесса \"Standard Workflow\" профиля не из их числа"
        in report["error"]
    )
    assert not stub.made("POST", "/transitions")


def test_update_resolution_without_a_value_in_the_process_says_where_it_would_go():
    stub = process.ProcessJira(in_production())

    report = taskstart.issue_update(
        "WEB-400", profile=web_of_the_packaged_profile(**{"Автотесты": "Нет"}),
        status="На закрытие", resolution="Готово", client=jira_api(stub),
    )

    assert report["ok"] is False
    assert "значения поля \"Решение\" в values процесса \"Standard Workflow\"" in report["error"]


# -- reading an issue -----------------------------------------------------------
#
# Issue creation and editing already existed, whereas reading summary, description, and assignee
# still required ad-hoc REST scripts.


def _reading_routes(issue=ISSUE_FULL, remote=(200, REMOTE_LINKS)):
    """Read stub: remote-link routes come FIRST because the issue URL is a prefix of theirs."""
    return (
        RouteTransport()
        .add("GET", "/rest/api/2/issue/WEB-236/remotelink", remote[0], remote[1])
        .add("GET", "/rest/api/2/issue/WEB-236", 200, issue)
    )


def test_issue_get_reads_the_statement_the_people_and_the_links(tmp_path):
    transport = _reading_routes()
    target = tmp_path / "описание.txt"

    report = taskstart.issue_get("web-236", out=str(target), client=jira_api(transport))

    assert report["ok"] is True, report
    assert (report["issue"], report["summary"], report["status"], report["type"]) == (
        "WEB-236", "Разнесение объектов сайта по пакетам подсистем", "Готово", "Задача"
    )
    assert report["url"] == "https://issues.example.com/browse/WEB-236"
    assert report["status-category"] == "done" and report["resolution"] == "Готово"
    # Include login and name, omit email: it is not needed when reading an issue.
    assert report["assignee"] == {"login": "tester", "name": "Тестов Тест"}
    assert report["reporter"] == {"login": "author", "name": "Авторов Автор"}
    assert report["components"] == ["Сайт"] and report["labels"] == ["пакеты"]
    assert report["links"] == [
        {
            "type": "Relates",
            "relation": "относится к",
            "direction": "outward",
            "key": "WEB-235",
            "summary": "Снять капс смыслового ударения",
            "status": "В работе",
            "url": "https://issues.example.com/browse/WEB-235",
        },
        {
            "type": "Blocks",
            "relation": "блокируется",
            "direction": "inward",
            "key": "WEB-230",
            "summary": "Разметка вставок файлами ресурсов",
            "status": "Готово",
            "url": "https://issues.example.com/browse/WEB-230",
        },
    ]
    assert report["remote-links"] == [
        {
            "title": "Page",
            "url": "https://wiki.example.com/pages/viewpage.action?pageId=200236",
            "relationship": "mentioned in",
            "application": "Confluence",
        },
        {
            "title": "WEB-236 Разнесение объектов сайта по пакетам подсистем (!463)",
            "url": "https://git.example.com/acme/web/-/merge_requests/463",
            "relationship": "mentioned on",
            "application": None,
        },
    ]
    # Description is written to the file verbatim with Jira line endings and omitted from the
    # stdout output, matching storage handling in confluence-get --out.
    assert target.read_bytes().decode("utf-8") == ISSUE_DESCRIPTION
    assert report["description-length"] == len(ISSUE_DESCRIPTION) and "description" not in report
    # Reads all fields (including customfield_* and attachment) without comments or worklog,
    # plus expand=names.
    asked = urllib.parse.parse_qs(urllib.parse.urlsplit(transport.calls[0]["url"]).query)
    asked_fields = set(asked["fields"][0].split(","))
    assert {"*all", "-comment", "-worklog"} <= asked_fields
    assert "-attachment" not in asked_fields
    assert asked.get("expand") == ["names"]
    # Read-only.
    assert {call["method"] for call in transport.calls} == {"GET"}


def test_issue_get_gives_the_start_of_the_description_and_the_whole_on_body():
    preview = taskstart.issue_get("WEB-236", client=jira_api(_reading_routes()))
    assert preview["description"] == ISSUE_DESCRIPTION[: taskstart.DESCRIPTION_PREVIEW]
    assert preview["description-truncated"] is True
    whole = taskstart.issue_get("WEB-236", body=True, client=jira_api(_reading_routes()))
    assert whole["description"] == ISSUE_DESCRIPTION and whole["description-truncated"] is False


def test_unreadable_remote_links_do_not_cancel_the_issue():
    transport = _reading_routes(remote=(403, {"errorMessages": ["нет прав"]}))
    report = taskstart.issue_get("WEB-236", client=jira_api(transport))
    assert report["ok"] is True and report["remote-links"] == []
    assert report["remote-links-error"] == "внешние ссылки не прочитаны: HTTP 403"


def test_issue_get_of_a_missing_issue_is_a_refusal_in_its_own_words():
    transport = RouteTransport().add(
        "GET", "/rest/api/2/issue/WEB-9999", 404, {"errorMessages": ["ЗАПРОС НЕ СУЩЕСТВУЕТ"]}
    )
    report = taskstart.issue_get("WEB-9999", client=jira_api(transport))
    assert report["ok"] is False and report["http-status"] == 404
    assert "нет в Jira" in report["error"]
    # Issue status and response status code are distinct fields: status on the read issue is its
    # workflow status.
    assert "status" not in report
    # Do not fetch remote links for a nonexistent issue.
    assert len(transport.calls) == 1


def test_issue_get_needs_a_key():
    with pytest.raises(ConfigError):
        taskstart.issue_get("  ", client=jira_api(RouteTransport()))
    with pytest.raises(ConfigError):
        taskstart.issue_get(key="  ", client=jira_api(RouteTransport()))


def test_issue_get_accepts_key_alias_and_rejects_conflicting_keys():
    by_key = taskstart.issue_get(key="web-236", client=jira_api(_reading_routes()))
    by_issue = taskstart.issue_get("WEB-236", client=jira_api(_reading_routes()))
    same = taskstart.issue_get("web-236", key="WEB-236", client=jira_api(_reading_routes()))
    assert by_key == by_issue == same
    with pytest.raises(ConfigError, match="два разных ключа задачи"):
        taskstart.issue_get("WEB-236", key="WEB-237", client=jira_api(RouteTransport()))


def test_issue_get_returns_non_empty_custom_fields_with_names():
    issue_with_custom = {
        **ISSUE_FULL,
        "fields": {
            **ISSUE_FULL["fields"],
            "customfield_10072": 5.0,
            "customfield_10021": {"value": "Портал Acme", "id": "123"},
            "customfield_10071": [{"value": "2026.2", "disabled": False}],
            "customfield_10999": None,
            "customfield_10998": "",
        },
        "names": {
            "customfield_10072": "Плановые трудозатраты, дни",
            "customfield_10021": "Команда",
            "customfield_10071": "Этап релиза",
            "customfield_10999": "Пустое поле",
        },
    }
    transport = _reading_routes(issue=issue_with_custom)
    report = taskstart.issue_get("WEB-236", client=jira_api(transport))
    assert report["ok"] is True
    assert report["custom-fields"] == {
        "customfield_10021": {"name": "Команда", "value": "Портал Acme"},
        "customfield_10071": {"name": "Этап релиза", "value": ["2026.2"]},
        "customfield_10072": {"name": "Плановые трудозатраты, дни", "value": 5.0},
    }


def test_issue_get_omits_empty_custom_fields_unless_explicitly_requested():
    report_default = taskstart.issue_get("WEB-236", client=jira_api(_reading_routes()))
    assert "custom-fields" not in report_default
    report_requested = taskstart.issue_get(
        "WEB-236", custom_fields=True, client=jira_api(_reading_routes())
    )
    assert report_requested["custom-fields"] == {}


def test_issue_get_editmeta_flag_reads_compact_edit_screen_and_tolerates_failure():
    editmeta_payload = {
        "fields": {
            "customfield_10072": {
                "name": "Плановые трудозатраты, дни",
                "required": False,
                "operations": ["set"],
                "schema": {"type": "number"},
            },
            "components": {
                "name": "Компоненты",
                "required": False,
                "operations": ["add", "set", "remove"],
                "schema": {"type": "array", "items": "component"},
                "allowedValues": [{"id": "1", "name": "Ядро"}],
            },
        }
    }
    transport = (
        RouteTransport()
        .add("GET", "/rest/api/2/issue/WEB-236/editmeta", 200, editmeta_payload)
        .add("GET", "/rest/api/2/issue/WEB-236/remotelink", 200, REMOTE_LINKS)
        .add("GET", "/rest/api/2/issue/WEB-236", 200, ISSUE_FULL)
    )
    report = taskstart.issue_get("WEB-236", editmeta=True, client=jira_api(transport))
    assert report["ok"] is True
    assert report["editmeta"] == [
        {
            "id": "components",
            "name": "Компоненты",
            "required": False,
            "settable": True,
            "operations": ["add", "set", "remove"],
            "type": "array",
            "items": "component",
            "allowed-count": 1,
        },
        {
            "id": "customfield_10072",
            "name": "Плановые трудозатраты, дни",
            "required": False,
            "settable": True,
            "operations": ["set"],
            "type": "number",
            "allowed-count": 0,
        },
    ]
    assert "editmeta-error" not in report

    # Skip the /editmeta request unless --editmeta is passed.
    plain_transport = _reading_routes()
    plain = taskstart.issue_get("WEB-236", client=jira_api(plain_transport))
    assert "editmeta" not in plain
    assert not plain_transport.made("GET", "/editmeta")

    # A 403 error from /editmeta does not fail the issue read.
    denied = (
        RouteTransport()
        .add("GET", "/rest/api/2/issue/WEB-236/editmeta", 403, {"errorMessages": ["нет прав"]})
        .add("GET", "/rest/api/2/issue/WEB-236/remotelink", 200, REMOTE_LINKS)
        .add("GET", "/rest/api/2/issue/WEB-236", 200, ISSUE_FULL)
    )
    degraded = taskstart.issue_get("WEB-236", editmeta=True, client=jira_api(denied))
    assert degraded["ok"] is True
    assert degraded["editmeta"] == []
    assert degraded["editmeta-error"] == "экран редактирования не прочитан: HTTP 403"


# -- issue comments -------------------------------------------------------------
#
# Issue creation, updates, and reads were supported, while posting comments still required
# ad-hoc REST scripts. Live Jira returns comments in a single response, oldest first, with
# bodies stored using \r\n line endings.

COMMENT_TEXT = "Вопрос по постановке: какой раздел брать за образец?\nВторая строка."
STORED_COMMENT = {
    "id": "50040",
    "body": COMMENT_TEXT.replace("\n", "\r\n"),
    "author": {"name": "alice", "displayName": "Иванов Алексей"},
    "created": "2026-09-19T12:00:00.000+0000",
    "self": "https://issues.example.com/rest/api/2/issue/78901/comment/50040",
}
OTHER_COMMENT = {**STORED_COMMENT, "id": "50036", "body": "Старый комментарий."}


def _comment_routes(existing=(OTHER_COMMENT,), stored=STORED_COMMENT, issue=(200, ISSUE_NEW)):
    """Jira stub for comments: issue, its existing comments, write, and re-read."""
    listing = {"startAt": 0, "maxResults": 1048576, "total": len(existing), "comments": list(existing)}
    return (
        RouteTransport()
        .add("GET", "/issue/WEB-35/comment/50040", 200, stored)
        .add("POST", "/issue/WEB-35/comment", 201, stored)
        .add("GET", "/issue/WEB-35/comment", 200, listing)
        .add("GET", "/issue/WEB-35?", *issue)
    )


def _comment_file(tmp_path, text=COMMENT_TEXT):
    path = tmp_path / "комментарий.txt"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_comment_dry_run_reads_the_issue_and_writes_nothing(tmp_path):
    transport = _comment_routes()
    report = taskstart.issue_comment(
        "web-35", profile=FULL_CONTOUR, body_file=_comment_file(tmp_path),
        client=jira_api(transport),
    )
    assert report["ok"] is True and report["mode"] == "dry-run"
    assert report["status"] == "planned" and report["needs"] == "--apply"
    assert report["issue"] == "WEB-35" and report["current"]["key"] == "WEB-35"
    assert report["length"] == len(COMMENT_TEXT) and report["comments-before"] == 1
    assert "WEB-35" in report["message"]
    assert transport.made("POST", "/comment") is False


def test_comment_is_added_and_confirmed_by_reading_it_back(tmp_path):
    """The write response alone is not trusted: the comment is re-read by ID and compared with the
    input file. Jira \\r\\n line endings are a storage detail, not a mismatch.
    """
    transport = _comment_routes()
    report = taskstart.issue_comment(
        "WEB-35", profile=FULL_CONTOUR, body_file=_comment_file(tmp_path), apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is True, report
    assert report["status"] == "added" and report["verified"] is True
    posts = [call for call in transport.calls if call["method"] == "POST"]
    assert len(posts) == 1 and json.loads(posts[0]["data"]) == {"body": COMMENT_TEXT}
    assert transport.made("GET", "/issue/WEB-35/comment/50040")
    card = report["comment"]
    assert card["id"] == "50040" and card["author"] == "alice"
    assert card["url"] == (
        "https://issues.example.com/browse/WEB-35?focusedCommentId=50040&page=com.atlassian.jira."
        "plugin.system.issuetabpanels%3Acomment-tabpanel#comment-50040"
    )
    assert card["url"] in report["message"]


def test_the_same_comment_is_not_added_twice(tmp_path):
    """Re-running after an interruption does not post a duplicate comment, even with --apply."""
    transport = _comment_routes(existing=(OTHER_COMMENT, STORED_COMMENT))
    report = taskstart.issue_comment(
        "WEB-35", profile=FULL_CONTOUR, body_file=_comment_file(tmp_path), apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is True and report["status"] == "skip"
    assert report["already"] is True and report["comment"]["id"] == "50040"
    assert transport.made("POST", "/comment") is False


def test_a_comment_stored_differently_is_a_mismatch(tmp_path):
    stored = {**STORED_COMMENT, "body": "Совсем другой текст"}
    transport = _comment_routes(stored=stored)
    report = taskstart.issue_comment(
        "WEB-35", profile=FULL_CONTOUR, body_file=_comment_file(tmp_path), apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is False and report["status"] == "mismatch"
    assert report["comment"]["id"] == "50040" and "50040" in report["error"]


def test_a_comment_to_a_missing_issue_is_explained(tmp_path):
    transport = _comment_routes(issue=(404, {"errorMessages": ["ЗАПРОС НЕ СУЩЕСТВУЕТ"]}))
    report = taskstart.issue_comment(
        "WEB-35", profile=FULL_CONTOUR, body_file=_comment_file(tmp_path), apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is False and "нет в Jira" in report["error"]
    assert transport.made("POST", "/comment") is False


def test_a_comment_the_server_refused_is_explained_in_its_words(tmp_path):
    transport = _comment_routes()
    transport.routes.insert(
        0, ["POST", "/comment", [(400, {"errorMessages": [], "errors": {"comment": "Слишком длинно"}})]]
    )
    report = taskstart.issue_comment(
        "WEB-35", profile=FULL_CONTOUR, body_file=_comment_file(tmp_path), apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is False and "Слишком длинно" in report["error"]


def test_an_empty_comment_file_is_refused_before_any_request(tmp_path):
    transport = RouteTransport()
    with pytest.raises(ConfigError) as error:
        taskstart.issue_comment(
            "WEB-35", profile=FULL_CONTOUR, body_file=_comment_file(tmp_path, " \n\n"),
            client=jira_api(transport),
        )
    assert "пуст" in str(error.value)
    assert transport.calls == []


def test_comment_inline_body_dry_run_and_apply_with_utf8_and_readback():
    """--body works in both dry-run and apply modes with UTF-8, normalization, and re-read
    verification.
    """
    dry_transport = _comment_routes()
    planned = taskstart.issue_comment(
        "web-35", profile=FULL_CONTOUR, body=COMMENT_TEXT,
        client=jira_api(dry_transport),
    )
    assert planned["ok"] is True and planned["mode"] == "dry-run"
    assert planned["status"] == "planned" and planned["needs"] == "--apply"
    assert planned["body-source"] == "параметр --body"
    assert "body-file" not in planned
    assert planned["length"] == len(COMMENT_TEXT)
    assert dry_transport.made("POST", "/comment") is False

    apply_transport = _comment_routes()
    added = taskstart.issue_comment(
        "WEB-35", profile=FULL_CONTOUR, body=COMMENT_TEXT, apply=True,
        client=jira_api(apply_transport),
    )
    assert added["ok"] is True and added["status"] == "added" and added["verified"] is True
    assert added["body-source"] == "параметр --body"
    assert "body-file" not in added
    posts = [call for call in apply_transport.calls if call["method"] == "POST"]
    assert len(posts) == 1 and json.loads(posts[0]["data"]) == {"body": COMMENT_TEXT}
    assert apply_transport.made("GET", "/issue/WEB-35/comment/50040")


def test_comment_inline_body_is_idempotent_and_detects_mismatch():
    dup_transport = _comment_routes(existing=(OTHER_COMMENT, STORED_COMMENT))
    skipped = taskstart.issue_comment(
        "WEB-35", profile=FULL_CONTOUR, body=COMMENT_TEXT, apply=True,
        client=jira_api(dup_transport),
    )
    assert skipped["ok"] is True and skipped["status"] == "skip" and skipped["already"] is True
    assert dup_transport.made("POST", "/comment") is False

    mismatch_transport = _comment_routes(stored={**STORED_COMMENT, "body": "Другой текст"})
    mismatch = taskstart.issue_comment(
        "WEB-35", profile=FULL_CONTOUR, body=COMMENT_TEXT, apply=True,
        client=jira_api(mismatch_transport),
    )
    assert mismatch["ok"] is False and mismatch["status"] == "mismatch"
    assert "отправленным текстом" in mismatch["error"]


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({}, "--body"),
        ({"body": ""}, "--body"),
        ({"body": "   \n\t "}, "пуст"),
        ({"body": "текст", "body_file": "file.txt"}, "не оба сразу"),
        ({"body": "   ", "body_file": "file.txt"}, "не оба сразу"),
    ],
)
def test_comment_body_and_body_file_validation_before_network(kwargs, needle):
    transport = RouteTransport()
    with pytest.raises(ConfigError) as error:
        taskstart.issue_comment(
            "WEB-35", profile=FULL_CONTOUR, client=jira_api(transport), **kwargs
        )
    assert needle in str(error.value)
    assert transport.calls == []


def _createmeta_many_components():
    components = [
        {"id": "10001", "name": "Подсистема отчетов"},
        {"id": "10002", "name": "Администрирование"},
        {"id": "10003", "name": "Технический долг"},
        {"id": "10004", "name": "Техническая поддержка"},
        {"id": "10005", "name": "Сервис, биллинг"},
        *[
            {"id": str(10100 + idx), "name": f"Компонент {idx:02d}"}
            for idx in range(1, 43)
        ],
    ]
    meta = {
        **BUG_FIELDS["components"],
        "allowedValues": components,
    }
    return {
        "projects": [
            {
                "id": "10105",
                "key": "APP",
                "name": "Сервис Управления",
                "issuetypes": [
                    {
                        "id": "1",
                        "name": "Ошибка",
                        "subtask": False,
                        "fields": {**BUG_FIELDS, "components": meta},
                    }
                ],
            }
        ]
    }


def test_components_comma_separated_valid_values_are_expanded_and_verified():
    """"A,B" in a list field with allowed values expands when both parts exactly match allowed
    entries (and verifies cleanly after creation).
    """
    meta = _createmeta_many_components()
    created_back = {
        "key": "WEB-35",
        "fields": {
            "summary": "Тема",
            "issuetype": {"id": "1", "name": "Ошибка"},
            "versions": [{"id": "10502", "name": "1.1.57"}],
            "components": [
                {"id": "10001", "name": "Подсистема отчетов"},
                {"id": "10003", "name": "Технический долг"},
            ],
        },
    }
    transport = jira_routes(meta, issue=created_back, created=CREATED_ISSUE)
    report = taskstart.issue_create(
        "Тема",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Ошибка",
        field_pairs="Затронуты версии=1.1.57&Компоненты=Подсистема отчетов,Технический долг",
        apply=True,
        client=jira_api(transport),
    )
    assert report["ok"] is True, report
    assert report["verified"] is True
    comp_entry = next(f for f in report["screen-fields"] if f["id"] == "components")
    assert comp_entry["value"] == ["Подсистема отчетов", "Технический долг"]
    posts = [call for call in transport.calls if call["method"] == "POST"]
    sent = json.loads(posts[0]["data"])["fields"]["components"]
    assert sent == [{"id": "10001"}, {"id": "10003"}]


def test_component_name_containing_literal_comma_is_not_split():
    """A component whose own name contains a comma is never split."""
    report = taskstart.issue_create(
        "Тема",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Ошибка",
        field_pairs="Затронуты версии=1.1.57&Компоненты=Сервис, биллинг",
        client=jira_api(jira_routes(_createmeta_many_components())),
    )
    assert report["ok"] is True, report
    comp_entry = next(f for f in report["screen-fields"] if f["id"] == "components")
    assert comp_entry["value"] == "Сервис, биллинг"


def test_components_invalid_comma_list_explains_ampersand_and_shows_close_matches():
    """On an invalid list element, the error suggests '&' syntax and closest matching components out
    of 47 instead of blindly showing the last 8.
    """
    with pytest.raises(ConfigError) as error:
        taskstart.issue_create(
            "Тема",
            profile=FULL_CONTOUR,
            project="APP",
            type_name="Ошибка",
            field_pairs="Затронуты версии=1.1.57&Компоненты=Подсистема отчетов,Техдолг",
            client=jira_api(jira_routes(_createmeta_many_components())),
        )
    message = str(error.value)
    assert "не найдено: \"Техдолг\"" in message
    assert "повторяйте имя через \"&\"" in message
    assert "Компоненты=Подсистема отчетов&Компоненты=<значение>" in message
    assert "Технический долг" in message
    assert "последние 8 из 47" not in message


def test_components_typo_and_substring_suggest_closest_matches_in_issue_update():
    """Both issue_update (editmeta) and issue_create suggest closest matching values instead of the
    tail of the list.
    """
    meta = _createmeta_many_components()["projects"][0]["issuetypes"][0]["fields"]["components"]
    editmeta = {
        "fields": {
            "components": {**meta, "operations": ["set"]},
            "summary": {"name": "Тема", "schema": {"type": "string"}, "operations": ["set"]},
        }
    }
    transport = _update_routes(ISSUE_NEW, editmeta=editmeta)
    with pytest.raises(ConfigError) as error:
        taskstart.issue_update(
            "WEB-35",
            fields="Компоненты=Подсистема",
            profile=FULL_CONTOUR,
            client=jira_api(transport),
        )
    message = str(error.value)
    assert "Подсистема отчетов" in message
    assert "похожие допустимые (из 47)" in message

    # A completely unrelated value falls back cleanly to the tail of the list.
    with pytest.raises(ConfigError) as fallback:
        taskstart.issue_create(
            "Тема",
            profile=FULL_CONTOUR,
            project="APP",
            type_name="Ошибка",
            field_pairs="Затронуты версии=1.1.57&Компоненты=zzzzzzzz",
            client=jira_api(jira_routes(_createmeta_many_components())),
        )
    assert "допустимые (последние 8 из 47)" in str(fallback.value)


def test_issue_get_lists_compact_attachments_and_omits_when_absent():
    without = taskstart.issue_get("WEB-236", client=jira_api(_reading_routes()))
    assert without["ok"] is True
    assert "attachments" not in without

    issue_with_atts = {
        **ISSUE_FULL,
        "fields": {
            **ISSUE_FULL["fields"],
            "attachment": [
                {
                    "id": "501",
                    "filename": "screen.png",
                    "size": 1234,
                    "created": "2026-12-01T10:00:00.000+0300",
                    "mimeType": "image/png",
                    "content": "https://issues.example.com/secure/attachment/501/screen.png",
                    "thumbnail": "https://issues.example.com/secure/thumbnail/501/screen.png",
                },
                {
                    "id": "502",
                    "filename": "log.txt",
                    "size": 42,
                    "created": "2026-12-01T10:05:00.000+0300",
                    "mimeType": "text/plain",
                    "content": "https://issues.example.com/secure/attachment/502/log.txt",
                },
            ],
        },
    }
    report = taskstart.issue_get("WEB-236", client=jira_api(_reading_routes(issue=issue_with_atts)))
    assert report["ok"] is True
    assert report["attachments"] == [
        {
            "id": "501",
            "filename": "screen.png",
            "size": 1234,
            "created": "2026-12-01T10:00:00.000+0300",
            "mime-type": "image/png",
        },
        {
            "id": "502",
            "filename": "log.txt",
            "size": 42,
            "created": "2026-12-01T10:05:00.000+0300",
            "mime-type": "text/plain",
        },
    ]


def test_issue_get_downloads_attachments_safely_with_filter_and_traversal_guard(tmp_path):
    from pathlib import Path

    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    txt_bytes = "строка кириллицей\n".encode("utf-8")
    dup_bytes = b"second-copy"
    issue_with_atts = {
        **ISSUE_FULL,
        "fields": {
            **ISSUE_FULL["fields"],
            "attachment": [
                {
                    "id": "601",
                    "filename": "../../evil/../../screen.png",
                    "size": len(png_bytes),
                    "created": "2026-12-01T10:00:00.000+0300",
                    "mimeType": "image/png",
                    "content": "https://issues.example.com/secure/attachment/601/screen.png",
                },
                {
                    "id": "602",
                    "filename": "screen.png",
                    "size": len(dup_bytes),
                    "created": "2026-12-01T10:01:00.000+0300",
                    "mimeType": "image/png",
                    "content": "https://issues.example.com/secure/attachment/602/screen.png",
                },
                {
                    "id": "603",
                    "filename": "report.txt",
                    "size": len(txt_bytes),
                    "created": "2026-12-01T10:02:00.000+0300",
                    "mimeType": "text/plain",
                    "content": "https://issues.example.com/secure/attachment/603/report.txt",
                },
            ],
        },
    }
    transport = (
        _reading_routes(issue=issue_with_atts)
        .add("GET", "/secure/attachment/601/screen.png", 200, png_bytes)
        .add("GET", "/secure/attachment/602/screen.png", 200, dup_bytes)
        .add("GET", "/secure/attachment/603/report.txt", 200, txt_bytes)
    )
    out_dir = tmp_path / "dl"
    report = taskstart.issue_get(
        "WEB-236",
        download_attachments=str(out_dir),
        client=jira_api(transport),
    )
    assert report["ok"] is True, report
    saved = report["downloaded-attachments"]
    assert len(saved) == 3
    for item in saved:
        saved_path = Path(item["path"]).resolve()
        assert saved_path.parent == out_dir.resolve()
    assert Path(saved[0]["path"]).read_bytes() == png_bytes
    assert saved[0]["saved-as"] == "screen.png"
    assert Path(saved[1]["path"]).read_bytes() == dup_bytes
    assert saved[1]["saved-as"] == "screen-602.png"
    assert Path(saved[2]["path"]).read_bytes() == txt_bytes
    # Authorization and Accept headers are passed through the Jira JsonApi client.
    dl_calls = [c for c in transport.calls if "/secure/attachment/" in c["url"]]
    assert len(dl_calls) == 3
    assert all(c["headers"].get("Accept") == "*/*" for c in dl_calls)

    # Selective download by name/id + rejection when --attachment is passed without
    # --download-attachments.
    with pytest.raises(ConfigError, match="--download-attachments"):
        taskstart.issue_get("WEB-236", attachment=["report.txt"], client=jira_api(RouteTransport()))

    sel_dir = tmp_path / "sel"
    sel_transport = _reading_routes(issue=issue_with_atts).add(
        "GET", "/secure/attachment/603/report.txt", 200, txt_bytes
    )
    sel_report = taskstart.issue_get(
        "WEB-236",
        download_attachments=str(sel_dir),
        attachment=["603"],
        client=jira_api(sel_transport),
    )
    assert sel_report["ok"] is True
    assert len(sel_report["downloaded-attachments"]) == 1
    assert sel_report["downloaded-attachments"][0]["filename"] == "report.txt"

    # Unknown attachment or external host -> ok=False, and the external host is never called.
    foreign_issue = {
        **ISSUE_FULL,
        "fields": {
            **ISSUE_FULL["fields"],
            "attachment": [
                {
                    "id": "701",
                    "filename": "evil.bin",
                    "size": 10,
                    "content": "https://evil.example/secure/attachment/701/evil.bin",
                }
            ],
        },
    }
    foreign_transport = _reading_routes(issue=foreign_issue)
    foreign_rep = taskstart.issue_get(
        "WEB-236",
        download_attachments=str(tmp_path / "foreign"),
        client=jira_api(foreign_transport),
    )
    assert foreign_rep["ok"] is False
    assert "сторонний хост" in foreign_rep["attachments-error"]
    assert not any("evil.example" in c["url"] for c in foreign_transport.calls)


def test_attachment_filename_escapes_windows_reserved_multi_dot_and_spaces():
    """Windows reserved names with multiple dots and trailing spaces before a dot are escaped."""
    used: set[str] = set()
    assert taskstart._safe_attachment_filename("CON.tar.gz", "1", used) == "_CON.tar.gz"
    assert taskstart._safe_attachment_filename("NUL.1.2", "2", used) == "_NUL.1.2"
    assert taskstart._safe_attachment_filename("COM1 .txt", "3", used) == "_COM1 .txt"
    assert taskstart._safe_attachment_filename("CON.tar.gz", "4", used) == "_CON.tar-4.gz"


def test_normalize_attachment_filters_accepts_scalars_and_collections():
    """Attachment filter safely accepts scalars (int/str/bytes/bool/None) and lists."""
    assert taskstart._normalize_attachment_filters(None) == []
    assert taskstart._normalize_attachment_filters("") == []
    assert taskstart._normalize_attachment_filters(False) == []
    assert taskstart._normalize_attachment_filters(True) == []
    assert taskstart._normalize_attachment_filters(603) == ["603"]
    assert taskstart._normalize_attachment_filters("report.txt") == ["report.txt"]
    assert taskstart._normalize_attachment_filters(b"log.txt") == ["log.txt"]
    assert taskstart._normalize_attachment_filters([603, " report.txt ", None, ""]) == [
        "603",
        "report.txt",
    ]


def test_issue_get_attachment_save_oserror_records_failure_and_keeps_going(tmp_path, monkeypatch):
    """Disk write failure (OSError) is recorded in attachments-failed (ok=False) without crashing.
    """
    from pathlib import Path

    issue_two = {
        **ISSUE_FULL,
        "fields": {
            **ISSUE_FULL["fields"],
            "attachment": [
                {
                    "id": "801",
                    "filename": "broken.bin",
                    "size": 4,
                    "content": "https://issues.example.com/secure/attachment/801/broken.bin",
                },
                {
                    "id": "802",
                    "filename": "ok.txt",
                    "size": 2,
                    "content": "https://issues.example.com/secure/attachment/802/ok.txt",
                },
            ],
        },
    }
    transport = (
        _reading_routes(issue=issue_two)
        .add("GET", "/secure/attachment/801/broken.bin", 200, b"data")
        .add("GET", "/secure/attachment/802/ok.txt", 200, b"ok")
    )
    real_save = taskstart.save_bytes

    def flaky_save(path, body):
        if Path(path).name == "broken.bin":
            raise PermissionError("access denied")
        return real_save(path, body)

    monkeypatch.setattr(taskstart, "save_bytes", flaky_save)

    report = taskstart.issue_get(
        "WEB-236",
        download_attachments=str(tmp_path / "dl"),
        client=jira_api(transport),
    )
    assert report["ok"] is False
    assert len(report["downloaded-attachments"]) == 1
    assert report["downloaded-attachments"][0]["filename"] == "ok.txt"
    assert len(report["attachments-failed"]) == 1
    assert report["attachments-failed"][0]["filename"] == "broken.bin"
    assert "access denied" in report["attachments-failed"][0]["error"]


def test_issue_create_dry_run_and_http_400_include_allowed_values_preview():
    """Reference fields passed in --fields, required in createmeta, or rejected by Jira HTTP 400
    surface a concise allowedValues preview (last 10 entries when the list is long).
    """
    from devflowctl import brief

    many_versions = [
        {"id": str(1000 + i), "name": f"1.0.{i}"}
        for i in range(1, 16)
    ]
    meta_many = {
        "projects": [
            {
                "id": "10105",
                "key": "APP",
                "name": "Сервис Управления",
                "issuetypes": [
                    {
                        "id": "1",
                        "name": "Ошибка",
                        "fields": {
                            **BUG_FIELDS,
                            VERSIONS_FIELD: {
                                **VERSIONS_META,
                                "required": False,
                                "allowedValues": many_versions,
                            },
                        },
                    }
                ],
            }
        ]
    }

    # 1. Dry-run when a reference field is passed in --fields includes last 10 allowed values.
    planned = taskstart.issue_create(
        "Тема",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Ошибка",
        field_pairs="versions=1.0.15",
        client=jira_api(jira_routes(meta_many)),
    )
    assert planned["ok"] is True and planned["status"] == "planned"
    preview = planned["allowed-values"][VERSIONS_FIELD]
    assert preview["name"] == "Затронуты версии"
    assert preview["allowed"] == [f"1.0.{i}" for i in range(6, 16)]
    assert preview["total"] == 15
    compact = brief.create_answer(planned, "issue-create")
    assert compact["allowed-values"] == planned["allowed-values"]

    # 2. HTTP 400 on apply for a validator-required reference field includes allowedValues in error and payload.
    denial = {"errorMessages": [], "errors": {VERSIONS_FIELD: "Необходимо указать версию"}}
    transport = jira_routes(meta_many).add("POST", "/rest/api/2/issue", 400, denial)
    refused = taskstart.issue_create(
        "Тема",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Ошибка",
        apply=True,
        client=jira_api(transport),
    )
    assert refused["ok"] is False
    assert "Необходимо указать версию" in refused["error"]
    assert '--fields "versions=значение"' in refused["error"]
    assert "1.0.15" in refused["error"] and "последние 10 из 15" in refused["error"]
    assert refused["allowed-values"][VERSIONS_FIELD]["allowed"] == [f"1.0.{i}" for i in range(6, 16)]
    assert refused["allowed-values"][VERSIONS_FIELD]["total"] == 15

    # 3. Dry-run when a reference field is marked required in createmeta (and filled) lists all values if <= 10.
    strict = {
        "projects": [
            {
                "id": "10105",
                "key": "APP",
                "name": "Сервис Управления",
                "issuetypes": [
                    {
                        "id": "1",
                        "name": "Ошибка",
                        "fields": {
                            **BUG_FIELDS,
                            VERSIONS_FIELD: {**VERSIONS_META, "required": True},
                        },
                    }
                ],
            }
        ]
    }
    strict_plan = taskstart.issue_create(
        "Тема",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Ошибка",
        field_pairs="versions=1.1.57",
        client=jira_api(jira_routes(strict)),
    )
    assert strict_plan["ok"] is True
    assert strict_plan["allowed-values"][VERSIONS_FIELD] == {
        "name": "Затронуты версии",
        "allowed": ["1.1.55", "1.1.56", "1.1.57"],
    }


def test_issue_get_comments_option_and_compact_truncation():
    """issue-get --comments fetches paginated comments, truncates long bodies in compact MCP
    output unless --body is set, and reports comment fetch errors non-fatally.
    """
    long_body = "строка комментария\n" * 60
    comments_p1 = {
        "total": 2,
        "comments": [
            {
                "id": "501",
                "author": {"name": "alice", "displayName": "Алиса"},
                "created": "2026-12-01T10:00:00.000+0300",
                "updated": "2026-12-01T10:00:00.000+0300",
                "body": long_body,
            }
        ],
    }
    comments_p2 = {
        "total": 2,
        "comments": [
            {
                "id": "502",
                "author": {"name": "bob", "displayName": "Боб"},
                "created": "2026-12-02T11:00:00.000+0300",
                "updated": "2026-12-02T11:05:00.000+0300",
                "body": "Принято",
            }
        ],
    }
    transport = (
        RouteTransport()
        .add("GET", "/rest/api/2/issue/WEB-35/remotelink", 200, [])
        .sequence("GET", "/rest/api/2/issue/WEB-35/comment", [(200, comments_p1), (200, comments_p2)])
        .add("GET", "/rest/api/2/issue/WEB-35", 200, ISSUE_NEW)
    )
    report = taskstart.issue_get("WEB-35", profile=FULL_CONTOUR, comments=True, client=jira_api(transport))
    assert report["ok"] is True
    assert report["comments-total"] == 2
    assert [item["id"] for item in report["comments"]] == ["501", "502"]
    assert report["comments"][0]["body"] == long_body

    from devflowctl import brief

    compact = brief.issue_answer(report, "issue-get")
    assert compact["comments"][0]["body-truncated"] is True
    assert len(compact["comments"][0]["body"]) <= brief.ISSUE_COMMENT_BODY_LIMIT
    assert "comments-full-body" not in compact

    transport_body = (
        RouteTransport()
        .add("GET", "/rest/api/2/issue/WEB-35/remotelink", 200, [])
        .sequence("GET", "/rest/api/2/issue/WEB-35/comment", [(200, comments_p1), (200, comments_p2)])
        .add("GET", "/rest/api/2/issue/WEB-35", 200, ISSUE_NEW)
    )
    report_body = taskstart.issue_get(
        "WEB-35", profile=FULL_CONTOUR, comments=True, body=True, client=jira_api(transport_body)
    )
    compact_body = brief.issue_answer(report_body, "issue-get")
    assert compact_body["comments"][0]["body"] == long_body
    assert "body-truncated" not in compact_body["comments"][0]
    assert "комментарии: 2" in brief.text(report, "issue-get")

    transport_err = (
        RouteTransport()
        .add("GET", "/rest/api/2/issue/WEB-35/remotelink", 200, [])
        .add("GET", "/rest/api/2/issue/WEB-35/comment", 403, {"errorMessages": ["Forbidden"]})
        .add("GET", "/rest/api/2/issue/WEB-35", 200, ISSUE_NEW)
    )
    report_err = taskstart.issue_get("WEB-35", profile=FULL_CONTOUR, comments=True, client=jira_api(transport_err))
    assert report_err["ok"] is True
    assert report_err["comments"] == []
    assert "HTTP 403" in report_err["comments-error"]


def test_update_failed_transition_resolves_offscreen_field_via_editmeta_and_fields():
    """When Jira HTTP 400 reports a required field absent from the transition screen,
    issue-update resolves its human-readable name, allowed values, and edit hint via editmeta
    (or /field fallback).
    """
    screen = {
        "transitions": [{
            "id": "121", "name": "На аудит", "to": {"name": "Аудит", "id": "10102"},
            "fields": {},
        }]
    }
    editmeta = {
        "fields": {
            "customfield_10900": {
                "name": "Порядок выкладки",
                "operations": ["set"],
                "allowedValues": [
                    {"id": "11002", "value": "Не требуется"},
                    {"id": "11000", "value": "Сразу после обновления"},
                ],
            }
        }
    }
    denial = {
        "errorMessages": [],
        "errors": {
            "customfield_10900": "Обязательно заполнить",
            "customfield_19999": "Требуется поле",
        },
    }
    transport = (
        _update_routes(ISSUE_NEW, editmeta=editmeta, transitions=screen)
        .add("POST", "issue/WEB-35/transitions", 400, denial)
        .add("GET", "/rest/api/2/field", 200, [{"id": "customfield_19999", "name": "Связанный релиз"}])
    )

    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, status="Аудит", apply=True, client=jira_api(transport)
    )

    assert report["ok"] is False
    assert report["transition-required"] == ["Порядок выкладки", "Связанный релиз"]
    by_id = {item["id"]: item for item in report["missing-fields"]}
    assert by_id["customfield_10900"]["name"] == "Порядок выкладки"
    assert by_id["customfield_10900"]["on-screen"] is False
    assert "11002 Не требуется" in by_id["customfield_10900"]["allowed"]
    assert '--fields "Порядок выкладки=<значение>" --apply' in by_id["customfield_10900"]["reason"]
    assert by_id["customfield_19999"]["name"] == "Связанный релиз"
    assert by_id["customfield_19999"]["on-screen"] is False
    assert "Порядок выкладки" in report["error"] and "Связанный релиз" in report["error"]
    assert "11002 Не требуется" in report["error"]


def _createmeta_with_localized_priority():
    priority_meta = {
        "name": "Приоритет",
        "required": False,
        "schema": {"type": "priority", "system": "priority"},
        "allowedValues": [
            {"id": "1", "name": "Блокирующий"},
            {"id": "3", "name": "Основной"},
            {"id": "4", "name": "Незначительный"},
        ],
    }
    return {
        "projects": [
            {
                "id": "10105",
                "key": "APP",
                "name": "Сервис Управления",
                "issuetypes": [
                    {
                        "id": "1",
                        "name": "Ошибка",
                        "subtask": False,
                        "fields": {**BUG_FIELDS, "priority": priority_meta},
                    }
                ],
            }
        ]
    }


def test_issue_create_localized_priority_sends_id_and_verifies_by_name_and_id():
    """Jira Server/DC createmeta returns localized priority names in allowedValues while rejecting
    {"name": "<localized>"} on POST /issue; issue_create sends {"id": "..."} and verifies read-back
    for exact name, case-insensitive name, and direct ID inputs.
    """
    meta = _createmeta_with_localized_priority()
    planned = taskstart.issue_create(
        "Тема",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Ошибка",
        field_pairs="versions=1.1.57&priority=Основной",
        client=jira_api(jira_routes(meta)),
    )
    assert planned["ok"] is True and planned["status"] == "planned"
    assert planned["allowed-values"]["priority"]["allowed"] == [
        "Блокирующий",
        "Основной",
        "Незначительный",
    ]
    prio_plan = next(f for f in planned["screen-fields"] if f["id"] == "priority")
    assert prio_plan == {"id": "priority", "name": "Приоритет", "value": "Основной"}

    created_back = {
        "key": "WEB-35",
        "fields": {
            "summary": "Тема",
            "issuetype": {"id": "1", "name": "Ошибка"},
            "versions": [{"id": "10502", "name": "1.1.57"}],
            "priority": {"id": "3", "name": "Основной"},
        },
    }
    for given_spec in ("priority=Основной", "priority=основной", "Приоритет=3"):
        transport = jira_routes(meta, issue=created_back, created=CREATED_ISSUE)
        report = taskstart.issue_create(
            "Тема",
            profile=FULL_CONTOUR,
            project="APP",
            type_name="Ошибка",
            field_pairs=f"versions=1.1.57&{given_spec}",
            apply=True,
            client=jira_api(transport),
        )
        assert report["ok"] is True and report["verified"] is True, report
        assert report["fields"]["Приоритет"] == "Основной"
        prio_entry = next(f for f in report["screen-fields"] if f["id"] == "priority")
        assert prio_entry == {"id": "priority", "name": "Приоритет", "value": "Основной"}
        posts = [call for call in transport.calls if call["method"] == "POST"]
        payload = json.loads(posts[0]["data"])["fields"]
        assert payload["priority"] == {"id": "3"}

    # Negative control: read-back still catches when Jira stored a different priority.
    wrong_back = {
        **created_back,
        "fields": {**created_back["fields"], "priority": {"id": "4", "name": "Незначительный"}},
    }
    mismatch_transport = jira_routes(meta, issue=wrong_back, created=CREATED_ISSUE)
    mismatch = taskstart.issue_create(
        "Тема",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Ошибка",
        field_pairs="versions=1.1.57&priority=3",
        apply=True,
        client=jira_api(mismatch_transport),
    )
    assert mismatch["ok"] is False and mismatch["verified"] is False
    assert "Приоритет" in mismatch["error"] and "Основной" in mismatch["error"]


def test_issue_update_localized_priority_by_name_and_id_sends_id_and_verifies():
    """issue_update resolves localized editmeta allowedValues to {"id": ...} on PUT /issue/<key>
    and verifies the re-read object cleanly.
    """
    editmeta = {
        "fields": {
            "priority": {
                "name": "Приоритет",
                "operations": ["set"],
                "schema": {"type": "priority", "system": "priority"},
                "allowedValues": [
                    {"id": "2", "name": "Критический"},
                    {"id": "3", "name": "Основной"},
                ],
            }
        }
    }
    after = {
        **ISSUE_NEW,
        "fields": {**ISSUE_NEW["fields"], "priority": {"id": "3", "name": "Основной"}},
    }
    for given_spec in ("Приоритет=Основной", "priority=3"):
        transport = _update_routes(ISSUE_NEW, after, editmeta=editmeta)
        report = taskstart.issue_update(
            "WEB-35",
            fields=given_spec,
            profile=FULL_CONTOUR,
            apply=True,
            client=jira_api(transport),
        )
        assert report["ok"] is True and report["status"] == "updated", report
        [write] = [call for call in transport.calls if call["method"] == "PUT"]
        assert json.loads(write["data"]) == {"fields": {"priority": {"id": "3"}}}

    wrong_after = {
        **ISSUE_NEW,
        "fields": {**ISSUE_NEW["fields"], "priority": {"id": "4", "name": "Незначительный"}},
    }
    bad_transport = _update_routes(ISSUE_NEW, wrong_after, editmeta=editmeta)
    bad_report = taskstart.issue_update(
        "WEB-35",
        fields="priority=3",
        profile=FULL_CONTOUR,
        apply=True,
        client=jira_api(bad_transport),
    )
    assert bad_report["ok"] is False and bad_report["status"] == "mismatch"


def _createmeta_with_subtasks():
    """Project createmeta containing both a regular task type and subtask types with a required
    `parent` field of schema type `issuelink`, mirroring Jira Server/DC.
    """
    parent_meta = {
        "name": "Родительский",
        "required": True,
        "fieldId": "parent",
        "operations": ["set"],
        "schema": {"type": "issuelink", "system": "parent"},
    }
    return {
        "projects": [
            {
                "id": "10105",
                "key": "APP",
                "name": "Сервис Управления",
                "issuetypes": [
                    {
                        "id": "10001",
                        "name": "Задача",
                        "subtask": False,
                        "fields": {
                            "summary": {"name": "Тема", "required": True, "schema": {"type": "string"}},
                            "reporter": {"name": "Автор", "required": True, "schema": {"type": "user"}},
                        },
                    },
                    {
                        "id": "10100",
                        "name": "Дефект",
                        "subtask": True,
                        "fields": {
                            "summary": {"name": "Тема", "required": True, "schema": {"type": "string"}},
                            "reporter": {"name": "Автор", "required": True, "schema": {"type": "user"}},
                            "parent": parent_meta,
                        },
                    },
                    {
                        "id": "5",
                        "name": "Подзадача",
                        "subtask": True,
                        "fields": {
                            "summary": {"name": "Тема", "required": True, "schema": {"type": "string"}},
                            "reporter": {"name": "Автор", "required": True, "schema": {"type": "user"}},
                            "parent": parent_meta,
                        },
                    },
                    {
                        "id": "10200",
                        "name": "История",
                        "subtask": False,
                        "fields": {
                            "summary": {"name": "Тема", "required": True, "schema": {"type": "string"}},
                            "reporter": {"name": "Автор", "required": True, "schema": {"type": "user"}},
                            "parent": {**parent_meta, "required": False},
                        },
                    },
                ],
            }
        ]
    }


def test_issue_create_subtask_with_parent_dry_run_apply_and_readback():
    """Subtask creation accepts --parent (normalized to uppercase), sends parent.key on POST,
    verifies created.parent.key on read-back, and catches read-back mismatches.
    """
    meta = _createmeta_with_subtasks()
    dry_transport = jira_routes(meta)
    planned = taskstart.issue_create(
        "Дефект в форме",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Дефект",
        parent="  app-100  ",
        client=jira_api(dry_transport),
    )
    assert planned["ok"] is True and planned["status"] == "planned", planned
    assert planned["parent"] == "APP-100"
    assert planned["fields"]["parent"] == "APP-100"
    assert "подзадачу" in planned["message"] and "под APP-100" in planned["message"]
    assert dry_transport.made("POST", "/rest/api/2/issue") is False

    created_back = {
        "id": "64181",
        "key": "APP-101",
        "fields": {
            "summary": "Дефект в форме",
            "status": {"id": "1", "name": "Открыт"},
            "issuetype": {"id": "10100", "name": "Дефект", "subtask": True},
            "parent": {
                "id": "64128",
                "key": "APP-100",
                "fields": {"summary": "Основная задача", "status": {"name": "В работе"}},
            },
        },
    }
    apply_transport = jira_routes(meta, issue=created_back, created={"id": "64181", "key": "APP-101"})
    report = taskstart.issue_create(
        "Дефект в форме",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Дефект",
        parent="app-100",
        apply=True,
        client=jira_api(apply_transport),
    )
    assert report["ok"] is True and report["verified"] is True, report
    assert report["key"] == "APP-101" and report["parent"] == "APP-100"
    assert report["created"]["parent"]["key"] == "APP-100"
    [post] = [call for call in apply_transport.calls if call["method"] == "POST"]
    assert json.loads(post["data"])["fields"]["parent"] == {"key": "APP-100"}
    [reread] = [call for call in apply_transport.calls if "/rest/api/2/issue/APP-101" in call["url"]]
    assert "parent" in urllib.parse.parse_qs(urllib.parse.urlparse(reread["url"]).query)["fields"][0].split(",")

    # Negative control: read-back mismatch if Jira drops or stores another parent.
    wrong_back = {
        **created_back,
        "fields": {**created_back["fields"], "parent": {"id": "1", "key": "APP-999"}},
    }
    mismatch = taskstart.issue_create(
        "Дефект в форме",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="Дефект",
        parent="APP-100",
        apply=True,
        client=jira_api(jira_routes(meta, issue=wrong_back, created={"id": "64181", "key": "APP-101"})),
    )
    assert mismatch["ok"] is False and mismatch["verified"] is False
    assert "APP-100" in mismatch["error"] and "APP-999" in mismatch["error"]


def test_issue_create_subtask_via_fields_and_parent_conflict_rules():
    """Passing parent via --fields works (by id or localized name), matching --parent + --fields
    deduplicates cleanly, and conflicting values fail before POST.
    """
    meta = _createmeta_with_subtasks()
    created_back = {
        "id": "64181",
        "key": "APP-101",
        "fields": {
            "summary": "Дефект",
            "status": {"id": "1", "name": "Открыт"},
            "issuetype": {"id": "10100", "name": "Дефект", "subtask": True},
            "parent": {"id": "64128", "key": "APP-100"},
        },
    }
    for pairs, parent_arg in (
        ("parent=app-100", ""),
        ("Родительский=app-100", ""),
        ("parent=APP-100", "app-100"),
    ):
        transport = jira_routes(meta, issue=created_back, created={"id": "64181", "key": "APP-101"})
        report = taskstart.issue_create(
            "Дефект",
            profile=FULL_CONTOUR,
            project="APP",
            type_name="Дефект",
            parent=parent_arg,
            field_pairs=pairs,
            apply=True,
            client=jira_api(transport),
        )
        assert report["ok"] is True and report["verified"] is True, (pairs, parent_arg, report)
        assert report["parent"] == "APP-100"
        assert report["created"]["parent"]["key"] == "APP-100"
        [post] = [call for call in transport.calls if call["method"] == "POST"]
        assert json.loads(post["data"])["fields"]["parent"] == {"key": "APP-100"}
        [reread] = [call for call in transport.calls if "/rest/api/2/issue/APP-101" in call["url"]]
        requested = urllib.parse.parse_qs(urllib.parse.urlparse(reread["url"]).query)["fields"][0].split(",")
        assert requested.count("parent") == 1

    # Conflicting --parent and --fields parent fail before POST.
    conflict_transport = jira_routes(meta)
    with pytest.raises(ConfigError) as exc:
        taskstart.issue_create(
            "Дефект",
            profile=FULL_CONTOUR,
            project="APP",
            type_name="Дефект",
            parent="APP-100",
            field_pairs="parent=APP-102",
            apply=True,
            client=jira_api(conflict_transport),
        )
    assert "APP-100" in str(exc.value) and "APP-102" in str(exc.value)
    assert conflict_transport.made("POST", "/rest/api/2/issue") is False


def test_issue_create_parent_validation_for_subtask_and_non_subtask_types():
    """Subtask types require --parent before POST, non-subtask types without parent reject
    --parent before POST, invalid parent key fails before any network call, and non-subtask
    types with an optional parent screen field accept both with and without --parent.
    """
    meta = _createmeta_with_subtasks()

    # 1. Invalid parent key format fails before any HTTP request.
    empty_transport = RouteTransport()
    with pytest.raises(ConfigError):
        taskstart.issue_create(
            "Дефект",
            profile=FULL_CONTOUR,
            project="APP",
            type_name="Дефект",
            parent="bad-key",
            client=jira_api(empty_transport),
        )
    assert empty_transport.calls == []

    # 2. Subtask type without --parent fails cleanly in both dry-run and apply.
    for apply_flag in (False, True):
        transport = jira_routes(meta)
        refused = taskstart.issue_create(
            "Дефект",
            profile=FULL_CONTOUR,
            project="APP",
            type_name="Дефект",
            apply=apply_flag,
            client=jira_api(transport),
        )
        assert refused["ok"] is False
        assert "--parent" in refused["error"] and "Дефект" in refused["error"]
        assert transport.made("POST", "/rest/api/2/issue") is False

    # 3. Non-subtask type without parent field rejects --parent and hints subtask types.
    for apply_flag in (False, True):
        transport = jira_routes(meta)
        refused = taskstart.issue_create(
            "Обычная задача",
            profile=FULL_CONTOUR,
            project="APP",
            type_name="Задача",
            parent="APP-100",
            apply=apply_flag,
            client=jira_api(transport),
        )
        assert refused["ok"] is False
        assert "--parent" in refused["error"] and "Дефект" in refused["error"]
        assert transport.made("POST", "/rest/api/2/issue") is False

    # 4. Non-subtask type with optional parent field on screen works with and without --parent.
    without_parent = taskstart.issue_create(
        "История",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="История",
        client=jira_api(jira_routes(meta)),
    )
    assert without_parent["ok"] is True and "parent" not in without_parent
    with_parent = taskstart.issue_create(
        "История",
        profile=FULL_CONTOUR,
        project="APP",
        type_name="История",
        parent="APP-100",
        client=jira_api(jira_routes(meta)),
    )
    assert with_parent["ok"] is True and with_parent["parent"] == "APP-100"
    assert "под APP-100" in with_parent["message"]

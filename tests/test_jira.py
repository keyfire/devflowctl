"""Parsing Jira responses: issue status, transitions, and refusal reasons.

Key invariant: an available transition does NOT mean the issue is open - transition 31 remains
listed on closed issues. Closed state is determined strictly by status name.
"""

from __future__ import annotations

import pytest

from devflowctl import jira
from devflowctl.errors import ConfigError
from devflowctl.httpjson import JsonApi

from fixtures import (
    ISSUE_DONE,
    ISSUE_NOT_FOUND,
    ISSUE_TODO,
    REMOTE_LINKS,
    TRANSITIONS,
    RouteTransport,
)


def client(transport):
    return JsonApi(base="https://issues.example.com/rest/api/2", transport=transport)


def test_issue_card_holds_what_the_procedure_needs():
    card = jira.issue_card(ISSUE_DONE)
    assert card["key"] == "WEB-33"
    assert card["status"] == "Готово"
    assert card["summary"].startswith("Тёмная схема")


def test_done_is_recognized_by_status_name():
    """Target status name comes from the environment profile and is passed explicitly."""
    assert jira.is_done(ISSUE_DONE, "Готово") is True
    assert jira.is_done(ISSUE_TODO, "Готово") is False


def test_done_check_ignores_letter_case():
    data = {"fields": {"status": {"name": "готово"}}}
    assert jira.is_done(data, "Готово") is True


def test_done_check_respects_another_expected_status():
    """Negative control: a different expected status produces a different result."""
    assert jira.is_done(ISSUE_DONE, "Закрыто") is False


def test_transition_is_found_by_id_given_as_number_or_string():
    assert jira.find_transition(TRANSITIONS["transitions"], 31)["name"] == "Выполнено"
    assert jira.find_transition(TRANSITIONS["transitions"], "31")["name"] == "Выполнено"
    assert jira.find_transition(TRANSITIONS["transitions"], 99) is None


def test_transition_card_shows_where_it_leads():
    """Transition target status matters more than transition name: "Выполнено" leads to "Готово".
    """
    card = jira.transition_card(jira.find_transition(TRANSITIONS["transitions"], 31))
    assert card["name"] == "Выполнено"
    assert card["to"] == "Готово"


def test_missing_issue_is_a_404_answer_with_its_own_words():
    transport = RouteTransport().add("GET", "/issue/WEB-9999", 404, ISSUE_NOT_FOUND)
    data, reply = jira.issue(client(transport), "WEB-9999")
    assert data is None
    message = jira.explain(reply, "WEB-9999")
    assert "WEB-9999" in message and "нет в Jira" in message
    # Negative control: field validation rejection produces a different message.
    other = RouteTransport().add("GET", "/issue/WEB-33", 401, None)
    _, unauthorized = jira.issue(client(other), "WEB-33")
    assert jira.explain(unauthorized, "WEB-33") != message
    assert "пароль" in jira.explain(unauthorized, "WEB-33").lower()


def test_bad_credentials_warn_about_account_lockout():
    transport = RouteTransport().add("GET", "/issue/WEB-33", 401, None)
    _, reply = jira.issue(client(transport), "WEB-33")
    assert "блокирует" in jira.explain(reply, "WEB-33")


def test_transition_is_found_by_target_status_not_by_number():
    """Transition ID belongs to a workflow scheme, and a project may use multiple schemes."""
    found = jira.transitions_to(TRANSITIONS["transitions"], ["Готово"])
    assert [item["id"] for item in found] == ["31"]
    # Case-insensitive; status name is checked rather than transition name ("Выполнено").
    assert jira.transitions_to(TRANSITIONS["transitions"], ["готово"])[0]["id"] == "31"
    assert jira.transitions_to(TRANSITIONS["transitions"], ["Выполнено"]) == []


def test_several_closing_statuses_are_accepted():
    """Bugs and tasks have different workflows, so their closed status names may differ."""
    found = jira.transitions_to(TRANSITIONS["transitions"], ["Закрыто", "Готово"])
    assert [item["id"] for item in found] == ["31"]
    assert jira.is_done(ISSUE_DONE, ["Закрыто", "Готово"]) is True
    assert jira.is_done(ISSUE_TODO, ["Закрыто", "Готово"]) is False


def test_transition_call_sends_the_id_in_the_body():
    transport = RouteTransport().add("POST", "/transitions", 204, None)
    reply = jira.do_transition(client(transport), "WEB-33", 31)
    assert reply.ok
    assert b'"31"' in transport.calls[-1]["data"]


# -- remote link type ----------------------------------------------------------


def test_remote_link_kind_recognizes_mr_and_confluence_by_address():
    """REMOTE_LINKS mirrors a live response: Confluence pages include `application.name`, whereas
    GitLab MRs omit `application` and are identified by `/merge_requests/` in the URL.
    """
    confluence_card = jira.remote_link_card(REMOTE_LINKS[0])
    mr_card = jira.remote_link_card(REMOTE_LINKS[1])
    assert jira.remote_link_kind(confluence_card) == "confluence"
    assert jira.remote_link_kind(mr_card) == "mr"


def test_remote_link_kind_falls_back_to_other_for_commits_and_the_rest():
    """A commit is also a GitLab link, not an MR: an issue with two MRs can accumulate a dozen
    commit links, which must not be reported as MRs in brief output.
    """
    commit = jira.remote_link_card(
        {"object": {
            "url": "https://git.example.com/acme/web/-/commit/4f59c76c1234",
            "title": "4f59c76c",
        }}
    )
    assert jira.remote_link_kind(commit) == "other"
    assert jira.remote_link_kind({}) == "other"
    assert jira.remote_link_kind({"url": None}) == "other"


# -- custom fields and edit screen ---------------------------------------------


def test_custom_field_value_formats_scalars_dicts_and_lists():
    assert jira.custom_field_value(None) is None
    assert jira.custom_field_value("   ") is None
    assert jira.custom_field_value("  https://conf/page \r\n") == "https://conf/page"
    assert jira.custom_field_value(5.0) == 5.0
    assert jira.custom_field_value(0) == 0
    assert jira.custom_field_value(False) is False
    assert jira.custom_field_value({"value": "2026.2", "id": "101", "disabled": False}) == "2026.2"
    assert jira.custom_field_value(
        {"value": "Платформа", "child": {"value": "Acme Runtime"}}
    ) == "Платформа / Acme Runtime"
    assert jira.custom_field_value(
        {"name": "alice", "displayName": "Иванов Алексей", "emailAddress": "alice@example.com"}
    ) == "Иванов Алексей (alice)"
    assert jira.custom_field_value({"name": "1.0.2", "id": "202"}) == "1.0.2"
    assert jira.custom_field_value(
        [{"value": "2026.1"}, {"value": "2026.2"}, {"value": None}, ""]
    ) == ["2026.1", "2026.2"]
    assert jira.custom_field_value([None, "  ", {}]) is None


def test_custom_fields_keeps_only_non_empty_customfield_entries_with_human_names():
    data = {
        "fields": {
            "summary": "Обычное поле",
            "customfield_10072": 3.5,
            "customfield_10021": {"value": "Портал Acme", "id": "901"},
            "customfield_10071": [{"value": "2026.1"}, {"value": "2026.2"}],
            "customfield_10999": None,
            "customfield_10998": "   ",
            "customfield_10997": [],
            "customfield_10800": "без имени в names",
        },
        "names": {
            "customfield_10072": "Плановые трудозатраты, дни",
            "customfield_10021": "Команда",
            "customfield_10071": "Этап релиза",
        },
    }
    found = jira.custom_fields(data)
    assert list(found) == [
        "customfield_10021",
        "customfield_10071",
        "customfield_10072",
        "customfield_10800",
    ]
    assert found["customfield_10072"] == {"name": "Плановые трудозатраты, дни", "value": 3.5}
    assert found["customfield_10021"] == {"name": "Команда", "value": "Портал Acme"}
    assert found["customfield_10071"] == {"name": "Этап релиза", "value": ["2026.1", "2026.2"]}
    assert found["customfield_10800"] == {"name": "customfield_10800", "value": "без имени в names"}


def test_editmeta_fields_builds_compact_sorted_descriptors():
    raw = {
        "customfield_10072": {
            "name": "Плановые трудозатраты, дни",
            "required": False,
            "operations": ["set"],
            "schema": {"type": "number"},
        },
        "components": {
            "name": "Компоненты",
            "required": True,
            "operations": ["add", "set", "remove"],
            "schema": {"type": "array", "items": "component"},
            "allowedValues": [{"id": "1", "name": "Ядро"}, {"id": "2", "name": "Сайт"}],
        },
        "comment": {
            "name": "Комментарий",
            "required": False,
            "operations": ["add"],
            "schema": {"type": "comments-page"},
        },
    }
    rows = jira.editmeta_fields(raw)
    assert [row["id"] for row in rows] == ["comment", "components", "customfield_10072"]
    assert rows[0] == {
        "id": "comment",
        "name": "Комментарий",
        "required": False,
        "settable": False,
        "operations": ["add"],
        "type": "comments-page",
        "allowed-count": 0,
    }
    assert rows[1] == {
        "id": "components",
        "name": "Компоненты",
        "required": True,
        "settable": True,
        "operations": ["add", "set", "remove"],
        "type": "array",
        "items": "component",
        "allowed-count": 2,
    }
    assert rows[2] == {
        "id": "customfield_10072",
        "name": "Плановые трудозатраты, дни",
        "required": False,
        "settable": True,
        "operations": ["set"],
        "type": "number",
        "allowed-count": 0,
    }


def test_field_choice_expands_valid_comma_list_and_suggests_close_matches():
    meta = {
        "name": "Компоненты",
        "schema": {"type": "array", "items": "component"},
        "allowedValues": [
            {"id": "101", "name": "Подсистема отчетов"},
            {"id": "102", "name": "Технический долг"},
            {"id": "103", "name": "Сервис, биллинг"},
            *[{"id": str(200 + i), "name": f"Компонент {i:02d}"} for i in range(1, 20)],
        ],
    }
    sent, label, refusal = jira.field_choice(meta, ["Подсистема отчетов; Технический долг"])
    assert refusal == ""
    assert sent == [{"id": "101"}, {"id": "102"}]
    assert "101 Подсистема отчетов" in label and "102 Технический долг" in label

    # A value containing an embedded comma is not split.
    sent_comma, _, refusal_comma = jira.field_choice(meta, ["Сервис, биллинг"])
    assert refusal_comma == "" and sent_comma == [{"id": "103"}]

    # On typo or invalid value, suggest close valid options with IDs and an '&' separator hint.
    sent_bad, _, refusal_bad = jira.field_choice(meta, ["Подсистема отчетов,Техдолг"])
    assert sent_bad is None
    assert "не найдено: \"Техдолг\"" in refusal_bad
    assert "повторяйте имя через \"&\"" in refusal_bad
    assert "102 Технический долг" in refusal_bad
    assert "последние 8 из 22" not in refusal_bad


def test_field_value_prefers_allowed_values_id_for_by_name_kinds():
    """Localized allowedValues entries resolve to {"id": ...} across BY_NAME_KINDS while falling
    back to {"name": ...} when allowedValues is absent or lacks an ID.
    """
    priority_meta = {
        "name": "Приоритет",
        "schema": {"type": "priority", "system": "priority"},
        "allowedValues": [
            {"id": "1", "name": "Блокирующий"},
            {"id": "3", "name": "Основной"},
            {"id": "4", "name": "Незначительный"},
        ],
    }
    assert jira.field_value(priority_meta, "Основной") == {"id": "3"}
    assert jira.field_value(priority_meta, "  Основной  ") == {"id": "3"}
    assert jira.field_value(priority_meta, "основной") == {"id": "3"}
    assert jira.field_value(priority_meta, "3") == {"id": "3"}
    assert jira.field_value(priority_meta, 3) == {"id": "3"}

    security_meta = {
        "name": "Уровень безопасности",
        "schema": {"type": "securitylevel"},
        "allowedValues": [{"id": "10200", "value": "Внутренний"}],
    }
    assert jira.field_value(security_meta, "внутренний") == {"id": "10200"}

    components_meta = {
        "name": "Компоненты",
        "schema": {"type": "array", "items": "component"},
        "allowedValues": [
            {"id": "10001", "name": "Подсистема отчетов"},
            {"id": "10003", "name": "Технический долг"},
            {"id": "10005", "name": "Сервис, биллинг"},
        ],
    }
    assert jira.field_value(
        components_meta, ["Подсистема отчетов", "10003", "сервис, биллинг"]
    ) == [{"id": "10001"}, {"id": "10003"}, {"id": "10005"}]

    # Fallbacks: no allowedValues, empty allowedValues, or matched entry without "id".
    assert jira.field_value({"schema": {"type": "priority"}}, "Major") == {"name": "Major"}
    assert jira.field_value(
        {"schema": {"type": "priority"}, "allowedValues": []}, "Major"
    ) == {"name": "Major"}
    assert jira.field_value(
        {"schema": {"type": "priority"}, "allowedValues": [{"name": "Основной"}]}, "Основной"
    ) == {"name": "Основной"}

    # Exact case wins over case-insensitive collision; ambiguous casefold falls back safely.
    colliding_meta = {
        "name": "Версия",
        "schema": {"type": "version"},
        "allowedValues": [
            {"id": "10", "name": "Alpha"},
            {"id": "11", "name": "ALPHA"},
        ],
    }
    assert jira.field_value(colliding_meta, "Alpha") == {"id": "10"}
    assert jira.field_value(colliding_meta, "ALPHA") == {"id": "11"}
    assert jira.field_value(colliding_meta, "alpha") == {"name": "alpha"}


def test_normalize_issue_key_and_parent_field_value_and_card():
    """Parent issuelink fields accept normalized issue keys and dict specs, reject non-parent
    issuelinks and malformed keys, and display/read back by parent key rather than numeric id.
    """
    assert jira.normalize_issue_key("  app-100  ") == "APP-100"
    assert jira.normalize_issue_key({"key": "web-42"}) == "WEB-42"
    for bad in ("", "   ", "APP", "APP-", "-123", "123", "APP-abc", "APP 123", "A-1"):
        with pytest.raises(ConfigError):
            jira.normalize_issue_key(bad)

    parent_meta = {
        "name": "Родительский",
        "required": True,
        "schema": {"type": "issuelink", "system": "parent"},
    }
    assert jira.field_value(parent_meta, "  app-100 ") == {"key": "APP-100"}
    assert jira.field_value(parent_meta, {"key": "web-42"}) == {"key": "WEB-42"}
    assert jira.field_value(parent_meta, {"id": "64128"}) == {"id": "64128"}
    assert jira.field_value({"name": "Parent", "schema": {"type": "issuelink"}}, "app-7") == {
        "key": "APP-7"
    }

    with pytest.raises(ConfigError):
        jira.field_value(parent_meta, "not-a-key")
    with pytest.raises(ConfigError):
        jira.field_value(parent_meta, ["APP-1", "APP-2"])
    with pytest.raises(ConfigError):
        jira.field_value(parent_meta, {"id": "bad"})
    with pytest.raises(ConfigError):
        jira.field_value(
            {"name": "Связи", "schema": {"type": "issuelink", "system": "issuelinks"}},
            "APP-1",
        )

    subtask_data = {
        "id": "64181",
        "key": "APP-101",
        "fields": {
            "summary": "Подзадача",
            "status": {"id": "1", "name": "Открыт"},
            "issuetype": {"id": "10100", "name": "Дефект", "subtask": True},
            "parent": {
                "id": "64128",
                "key": "APP-100",
                "fields": {
                    "summary": "Родительская задача",
                    "status": {"name": "В работе"},
                },
            },
        },
    }
    assert jira.field_display(subtask_data, "parent") == "APP-100"
    assert jira.parent_key(subtask_data) == "APP-100"
    assert jira.parent_key(ISSUE_DONE) == ""
    card = jira.issue_card(subtask_data)
    assert card["parent"] == {
        "key": "APP-100",
        "summary": "Родительская задача",
        "status": "В работе",
    }
    assert "parent" not in jira.issue_card(ISSUE_DONE)

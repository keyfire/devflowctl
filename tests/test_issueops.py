"""Jira CLI commands and HTTP client tests with a mocked transport."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from devflowctl import brief, cli, jira
from devflowctl.errors import TransportError
from devflowctl.httpjson import HttpResponse, JsonApi


LINK_TYPE = {"id": "10000", "name": "Блокировка", "inward": "заблокирована", "outward": "блокирует"}
RELATES_TYPE = {"id": "10003", "name": "Связь", "inward": "связана с", "outward": "связана с"}
OPTIONS = [{"id": str(n), "name": f"1.0.{n}"} for n in range(310)]


class JiraTransport:
    def __init__(self):
        self.comment = None
        self.comments = []
        self.comments_page_size = None
        self.comments_status = 200
        self.comment_puts = []
        self.attachments = []
        self.links = []
        self.subtasks = []
        self.status_name = "В работе"
        self.issue_type = {"id": "10001", "name": "Задача"}
        self.transitions_payload = None
        self.link_types = [LINK_TYPE, RELATES_TYPE]
        self.posts = []
        self.deletes = []
        self.post_routes = []
        self.delete_routes = []
        self.fallback_only = False
        self.lose_reply = False
        self.keep_link_on_delete = False
        self.reverse = False
        self.size = 3

    def request(self, method, url, *, headers, data, timeout):
        parts = urlsplit(url)
        path = parts.path.removeprefix("/rest/api/2/")
        if method == "POST":
            self.post_routes.append((parts.hostname, headers.get("Host")))
        if method == "DELETE":
            self.delete_routes.append((parts.hostname, headers.get("Host")))
        if self.fallback_only and parts.hostname == "issues.example.com":
            raise TransportError("имя основного хоста не разрешилось")
        if method == "DELETE":
            assert path.startswith("issueLink/")
            link_id = path.removeprefix("issueLink/")
            self.deletes.append(link_id)
            if not self.keep_link_on_delete:
                self.links = [item for item in self.links if str(item.get("id")) != link_id]
            if self.lose_reply:
                raise TransportError("соединение оборвалось после удаления")
            return self.reply(204)
        if method == "POST":
            self.posts.append((path, headers, data))
            if path == "issue/TEST-1/attachments":
                item = {"id": "41", "filename": "Проект.docx", "size": self.size}
                self.attachments.append(item)
                response = self.reply(200, [item])
            else:
                assert path == "issueLink"
                assert json.loads(data) == {
                    "inwardIssue": {"key": "TEST-1"}, "outwardIssue": {"key": "TEST-2"},
                    "type": {"name": "Блокировка"},
                }
                end = "inwardIssue" if self.reverse else "outwardIssue"
                self.links.append({"id": "72", "type": LINK_TYPE, end: {"key": "TEST-2"}})
                response = self.reply(201)
            if self.lose_reply:
                raise TransportError("соединение оборвалось после записи")
            return response
        if path == "issue/TEST-1/comment":
            assert method == "GET"
            if self.comments_status != 200:
                return self.reply(self.comments_status, {"errorMessages": ["Нет доступа"]})
            start_at = int(parse_qs(parts.query).get("startAt", ["0"])[0])
            if self.comments_page_size:
                batch = self.comments[start_at : start_at + self.comments_page_size]
            else:
                batch = self.comments[start_at:]
            return self.reply(200, {
                "startAt": start_at,
                "maxResults": self.comments_page_size or len(self.comments),
                "total": len(self.comments),
                "comments": batch,
            })
        if path == "issue/TEST-1/comment/42":
            if method == "PUT":
                self.comment_puts.append(json.loads(data))
                self.comment.update(json.loads(data))
                if self.lose_reply:
                    raise TransportError("соединение оборвалось после записи")
            return self.reply(200, self.comment)
        assert method == "GET"
        if path == "issue/TEST-1":
            fields_q = parse_qs(parts.query).get("fields", [""])[0]
            assert fields_q in ("attachment", "issuelinks", "summary,status,issuetype,subtasks")
            return self.reply(200, {
                "key": "TEST-1",
                "fields": {
                    "summary": "Тестовая задача",
                    "status": {"name": self.status_name, "id": "3"},
                    "issuetype": self.issue_type,
                    "attachment": self.attachments,
                    "issuelinks": self.links,
                    "subtasks": self.subtasks,
                },
            })
        if path == "issue/TEST-2":
            return self.reply(200, {"key": "TEST-2", "fields": {}})
        if path == "issueLinkType":
            return self.reply(200, {"issueLinkTypes": list(self.link_types)})
        if path == "issue/TEST-1/transitions":
            assert parse_qs(parts.query) == {"expand": ["transitions.fields"]}
            if self.transitions_payload is not None:
                return self.reply(200, {"transitions": self.transitions_payload})
            return self.reply(200, {"transitions": [{
                "id": "131", "name": "На аудит", "to": {"name": "Аудит", "id": "4"},
                "fields": {
                    "fixVersions": {
                        "name": "Исправлено в версиях", "required": True,
                        "schema": {"type": "array", "items": "version"},
                        "allowedValues": OPTIONS,
                    },
                    "resolution": {
                        "name": "Решение", "required": False,
                        "schema": {"type": "resolution"},
                        "allowedValues": [{"id": "1", "name": "Готово"}],
                    },
                },
            }]})
        raise AssertionError((method, url))

    @staticmethod
    def reply(status, data=None):
        body = b"" if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
        return HttpResponse(status, {"Content-Type": "application/json"}, body)


@pytest.fixture
def run(monkeypatch, capsys):
    transport = JiraTransport()
    client = JsonApi(
        base="https://issues.example.com/rest/api/2", transport=transport,
        fallback_host="192.0.2.1", sleep=lambda _: None,
    )
    monkeypatch.setattr(jira, "api", lambda *_a, **_kw: client)

    def invoke(*argv, code=0):
        assert cli.main(list(argv)) == code
        return json.loads(capsys.readouterr().out)

    return invoke, transport


@pytest.mark.parametrize("changed_by,expected_code", [
    ("", 0), ("lost-reply", 0), ("author", 1), ("body", 1),
])
def test_comment_edit_preserves_other_text_and_visibility(run, tmp_path, changed_by, expected_code):
    invoke, server = run
    original = " Старый.png в тексте!\r\nСкриншот! !Старый.png|width=720! [Файл|^Старый.png] !Другой.png!\r\n"
    server.comment = {
        "id": "42", "body": original, "author": {"name": "editor"},
        "visibility": {"type": "role", "value": "Developers"},
    }
    server.attachments = [{"id": "9", "filename": "Новый.png"}]
    out = tmp_path / "comment.txt"
    args = ("issue-comment-edit", "--issue", "TEST-1", "--comment-id", "42")
    current = invoke(*args, "--out", str(out))["comment"]
    normalized = original.replace("\r\n", "\n")
    assert out.read_text(encoding="utf-8") == normalized
    assert current["author"] == "editor"
    assert not server.comment_puts
    if changed_by == "author":
        server.comment["author"] = {"name": "another"}
    if changed_by == "body":
        server.comment["body"] += "Дописано"
    server.lose_reply = changed_by == "lost-reply"
    report = invoke(
        *args, "--replace-attachment", "Старый.png=Новый.png", "--expected-author", current["author"],
        "--expected-sha256", current["sha256"], "--apply", code=expected_code,
    )
    if expected_code:
        assert not server.comment_puts
        return
    assert report["verified"] and report["status"] == "updated"
    assert server.comment_puts == [{
        "body": " Старый.png в тексте!\nСкриншот! !Новый.png|width=720! [Файл|^Новый.png] !Другой.png!\n",
        "visibility": {"type": "role", "value": "Developers"},
    }]


@pytest.fixture
def attach_args(tmp_path):
    path = tmp_path / "Проект.docx"
    path.write_bytes(b"abc")
    return ("issue-attach", "--issue", "TEST-1", "--file", str(path))


def test_attach_is_read_only_by_default(run, attach_args):
    invoke, server = run
    report = invoke(*attach_args)
    assert report["status"] == "planned"
    assert server.posts == []


@pytest.mark.parametrize("lose_reply", [False, True])
def test_attachment_uses_utf8_and_does_not_post_twice(run, attach_args, lose_reply):
    invoke, server = run
    server.lose_reply = lose_reply
    report = invoke(*attach_args, "--apply")
    assert report["verified"] is True
    assert report["attachment"] == {"id": "41", "filename": "Проект.docx", "size": 3}
    [(_, headers, body)] = server.posts
    assert headers["X-Atlassian-Token"] == "nocheck"
    assert headers["Content-Type"].startswith("multipart/form-data; boundary=")
    assert 'name="file"; filename="Проект.docx"'.encode("utf-8") in body
    assert b"filename*=" not in body
    assert b"\r\n\r\nabc\r\n" in body
    assert invoke(*attach_args, "--apply")["status"] == "skip"
    assert len(server.posts) == 1


def test_attachment_checks_reread_size(run, attach_args):
    invoke, server = run
    server.size = 4
    report = invoke(*attach_args, "--apply", code=1)
    assert report["verified"] is False
    assert len(server.posts) == 1


LINK_ARGS = ("issue-link", "--from", "test-1", "--to", "TEST-2")


@pytest.mark.parametrize("lose_reply", [False, True])
def test_link_resolves_type_and_checks_direction(run, lose_reply):
    invoke, server = run
    server.lose_reply = lose_reply
    assert invoke(*LINK_ARGS, "--type", "блокировка")["status"] == "planned"
    assert server.posts == []
    report = invoke(*LINK_ARGS, "--type", "10000", "--apply")
    assert report["verified"] is True
    assert report["link"]["id"] == "72"
    assert report["link"]["relationship"] == "блокирует"
    assert invoke(*LINK_ARGS, "--type", "Блокировка", "--apply")["status"] == "skip"
    assert len(server.posts) == 1


def test_reverse_link_fails_verification(run):
    invoke, server = run
    server.reverse = True
    report = invoke(*LINK_ARGS, "--type", "10000", "--apply", code=1)
    assert report["verified"] is False
    assert len(server.posts) == 1


def test_transitions_count_options_and_expand_only_selected_field(run):
    invoke, server = run
    report = invoke("issue-transitions", "--issue", "TEST-1")
    [row] = report["transitions"]
    assert (row["id"], row["name"], row["to"]) == ("131", "На аудит", "Аудит")
    assert row["fields"] == {
        "fixVersions": {
            "name": "Исправлено в версиях",
            "required": True,
            "type": "array",
            "items": "version",
            "countAllowed": 310,
        },
        "resolution": {
            "name": "Решение",
            "required": False,
            "type": "resolution",
            "countAllowed": 1,
            "allowed": ["1 Готово"],
        },
    }
    assert len(row["required-fields"]) == 1
    req = row["required-fields"][0]
    assert req["id"] == "fixVersions" and req["name"] == "Исправлено в версиях"
    assert req["required"] is True and req["type"] == "array" and req["items"] == "version"
    assert req["allowed-total"] == 310 and len(req["allowed"]) == 8
    assert "open-subtasks" not in report

    [row] = invoke("issue-transitions", "--issue", "TEST-1", "--field", "решение")["transitions"]
    assert row["fields"]["resolution"]["allowedValues"] == [{"id": "1", "name": "Готово"}]
    assert "allowedValues" not in row["fields"]["fixVersions"]
    [row_by_key] = invoke("issue-transitions", "--key", "TEST-1")["transitions"]
    assert row_by_key["id"] == "131"
    assert server.posts == []


def test_transitions_report_required_fields_compact_allowed_and_open_subtasks(run):
    """Screen required fields (including profile), schema, compact values, and open subtasks."""
    invoke, server = run
    server.subtasks = [
        {
            "key": "TEST-10",
            "fields": {
                "summary": "Аудит: проверить правки",
                "status": {"name": "В работе", "statusCategory": {"key": "indeterminate"}},
            },
        },
        {
            "key": "TEST-11",
            "fields": {
                "summary": "Тестирование: пройдено",
                "status": {"name": "Закрыт", "statusCategory": {"key": "done"}},
            },
        },
    ]
    server.transitions_payload = [
        {
            "id": "121",
            "name": "На аудит",
            "to": {"name": "Аудит", "id": "10102", "statusCategory": {"key": "indeterminate"}},
            "fields": {
                "customfield_10900": {
                    "name": "Порядок выкладки",
                    "required": True,
                    "schema": {"type": "option"},
                    "allowedValues": [
                        {"id": "11002", "value": "Не требуется"},
                        {"id": "12602", "value": "До обновления"},
                    ],
                },
            },
        },
        {
            "id": "181",
            "name": "Закрыть",
            "to": {"name": "Закрыт", "id": "6", "statusCategory": {"key": "done"}},
            "fields": {
                "resolution": {
                    "name": "Решение",
                    "required": True,
                    "schema": {"type": "resolution"},
                    "allowedValues": [{"id": "1", "name": "Готово"}, {"id": "3", "name": "Дубль"}],
                },
            },
        },
    ]

    report = invoke("issue-transitions", "--issue", "TEST-1")
    assert report["ok"] is True
    assert report["status"] == "В работе"
    assert report["open-subtasks"] == [
        {"key": "TEST-10", "summary": "Аудит: проверить правки", "status": "В работе"},
    ]
    audit, close = report["transitions"]
    assert "closing" not in audit
    assert audit["required-fields"] == [{
        "id": "customfield_10900",
        "name": "Порядок выкладки",
        "required": True,
        "type": "option",
        "allowed": ["11002 Не требуется", "12602 До обновления"],
    }]
    assert close["closing"] is True
    assert close["open-subtasks"] == ["TEST-10"]
    assert close["required-fields"][0]["id"] == "resolution"
    assert close["required-fields"][0]["allowed"] == ["1 Готово", "3 Дубль"]


def test_transitions_include_profile_workflow_required_fields():
    """Validator fields from workflow.required (required: false on screen) are included in
    required-fields.
    """
    from devflowctl import issueops
    import jira_process as process

    contour = process.synthetic_contour()
    stub = process.ProcessJira(process.issue("WEB-400", process.TASK, "Разработка"))
    client = JsonApi(base="https://issues.example.com/rest/api/2", transport=stub)
    report = issueops.issue_transitions(client, "WEB-400", profile=contour)

    assert report["ok"] is True
    audit = next(tr for tr in report["transitions"] if tr["id"] == "121")
    req_by_id = {item["id"]: item for item in audit["required-fields"]}
    assert {"customfield_10900", "customfield_10700"} <= set(req_by_id)
    assert req_by_id["customfield_10900"]["name"] == "Порядок выкладки"
    assert req_by_id["customfield_10900"]["source"] == "profile"
    assert req_by_id["customfield_10900"]["type"] == "option"
    assert "11002 Не требуется" in req_by_id["customfield_10900"]["allowed"]
    assert audit["fields"]["customfield_10900"]["required"] is True
    assert audit["fields"]["customfield_10900"]["required-source"] == "profile"


def test_transitions_validates_issue_and_key_conflict_before_network(run):
    from devflowctl import issueops
    from devflowctl.errors import ConfigError

    class FailingClient:
        def get(self, *args, **kwargs):
            pytest.fail("сетевой запрос не должен выполняться при конфликте issue/key")

    with pytest.raises(ConfigError, match="два разных ключа задачи"):
        issueops.issue_transitions(FailingClient(), issue="TEST-1", key="TEST-2")
    with pytest.raises(ConfigError, match="укажите ключ задачи"):
        issueops.issue_transitions(FailingClient())
    assert issueops.resolve_issue_key("test-1", "TEST-1") == "TEST-1"


def test_utf8_jira_error_survives_http_json_and_explanation():
    class BadRequest:
        def request(self, method, url, **_):
            return HttpResponse(
                400, {"Content-Type": "application/json;charset=UTF-8"},
                '{"errors":{"fixVersions":"Укажите версию исправления"}}'.encode("utf-8"),
            )

    client = JsonApi(base="https://issues.example.com/rest/api/2", transport=BadRequest())
    reply = client.post("issue/TEST-1/transitions", payload={"transition": {"id": "131"}})
    assert "Укажите версию исправления" in jira.explain(reply, "TEST-1")
    assert "\ufffd" not in reply.text


@pytest.mark.parametrize("command", ["attach", "link", "unlink"])
def test_write_reuses_the_fallback_that_answered_preflight(run, attach_args, command):
    invoke, server = run
    server.fallback_only = True
    server.lose_reply = True
    if command == "attach":
        argv = attach_args
    elif command == "link":
        argv = (*LINK_ARGS, "--type", "10000")
    else:
        server.links.append({"id": "72", "type": LINK_TYPE, "outwardIssue": {"key": "TEST-2"}})
        argv = UNLINK_ARGS
    assert invoke(*argv, "--apply")["verified"] is True
    routes = server.delete_routes if command == "unlink" else server.post_routes
    assert routes == [("192.0.2.1", "issues.example.com")]


UNLINK_ARGS = ("issue-unlink", "--from", "test-1", "--to", "TEST-2")


@pytest.mark.parametrize("end,direction,relationship", [
    ("outwardIssue", "outward", "блокирует"),
    ("inwardIssue", "inward", "заблокирована"),
])
@pytest.mark.parametrize("lose_reply", [False, True])
def test_unlink_plans_deletes_verifies_and_is_idempotent(run, end, direction, relationship, lose_reply):
    invoke, server = run
    server.links.append({"id": "72", "type": LINK_TYPE, end: {"key": "TEST-2"}})
    server.lose_reply = lose_reply

    plan = invoke(*UNLINK_ARGS)
    assert plan["ok"] is True
    assert plan["status"] == "planned"
    assert plan["needs"] == "--apply"
    assert plan["link"] == {"id": "72", "direction": direction, "relationship": relationship}
    assert plan["type"]["name"] == "Блокировка"
    assert server.deletes == []

    report = invoke(*UNLINK_ARGS, "--apply")
    assert report["ok"] is True
    assert report["status"] == "removed"
    assert report["verified"] is True
    assert report["link"] == {"id": "72", "direction": direction, "relationship": relationship}
    assert server.deletes == ["72"]
    if lose_reply:
        assert "write-error" in report

    second = invoke(*UNLINK_ARGS, "--apply")
    assert second["ok"] is True
    assert second["status"] == "absent"
    assert second["already"] is True
    assert server.deletes == ["72"]


def test_unlink_refuses_ambiguous_types_until_type_is_specified(run):
    invoke, server = run
    server.links.extend([
        {"id": "72", "type": LINK_TYPE, "outwardIssue": {"key": "TEST-2"}},
        {"id": "73", "type": RELATES_TYPE, "inwardIssue": {"key": "TEST-2"}},
    ])
    refused = invoke(*UNLINK_ARGS, "--apply", code=1)
    assert refused["ok"] is False
    assert "--type" in refused["error"]
    assert {item["name"] for item in refused["types"]} == {"Блокировка", "Связь"}
    assert len(refused["links"]) == 2
    assert server.deletes == []

    report = invoke(*UNLINK_ARGS, "--type", "связь", "--apply")
    assert report["ok"] is True
    assert report["status"] == "removed"
    assert report["verified"] is True
    assert report["link"]["id"] == "73"
    assert server.deletes == ["73"]
    assert [item["id"] for item in server.links] == ["72"]


def test_unlink_refuses_two_links_of_same_type(run):
    invoke, server = run
    server.links.extend([
        {"id": "72", "type": LINK_TYPE, "outwardIssue": {"key": "TEST-2"}},
        {"id": "74", "type": LINK_TYPE, "inwardIssue": {"key": "TEST-2"}},
    ])
    refused = invoke(*UNLINK_ARGS, "--type", "10000", "--apply", code=1)
    assert refused["ok"] is False
    assert len(refused["links"]) == 2
    assert server.deletes == []


def test_unlink_fails_verification_if_link_remains(run):
    invoke, server = run
    server.links.append({"id": "72", "type": LINK_TYPE, "outwardIssue": {"key": "TEST-2"}})
    server.keep_link_on_delete = True
    report = invoke(*UNLINK_ARGS, "--apply", code=1)
    assert report["ok"] is False
    assert report["verified"] is False
    assert report["status"] == "mismatch"
    assert server.deletes == ["72"]


def test_unlink_same_issue_rejected(run):
    invoke, server = run
    assert cli.main(["issue-unlink", "--from", "TEST-1", "--to", "TEST-1"]) == 1
    assert server.deletes == []


def test_issue_comments_reads_paginates_filters_and_orders(run, tmp_path):
    invoke, server = run
    server.comments = [
        {
            "id": "101",
            "author": {"name": "alice", "displayName": "Алиса"},
            "created": "2026-10-01T10:00:00.000+0300",
            "updated": "2026-10-01T10:00:00.000+0300",
            "body": "Первый комментарий\r\nстрока 2",
        },
        {
            "id": "102",
            "author": {"name": "bob", "displayName": "Боб Иванов"},
            "created": "2026-10-05T12:00:00.000+0300",
            "updated": "2026-10-05T12:30:00.000+0300",
            "body": "Возврат с проверки",
            "visibility": {"type": "role", "value": "Developers"},
        },
        {
            "id": "103",
            "author": {"name": "alice", "displayName": "Алиса"},
            "created": "2026-11-10T15:00:00.000+0300",
            "updated": "2026-11-10T15:00:00.000+0300",
            "body": "Подтверждено в 1.1.62",
        },
    ]
    server.comments_page_size = 2

    out_file = tmp_path / "comments.json"
    report = invoke("issue-comments", "TEST-1", "--limit", "2", "--out", str(out_file))
    assert report["ok"] is True
    assert (report["total"], report["matched"], report["shown"], report["truncated"], report["omitted"]) == (
        3, 3, 2, True, 1,
    )
    assert [item["id"] for item in report["comments"]] == ["102", "103"]
    assert report["comments"][0]["visibility"] == {"type": "role", "value": "Developers"}
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert [item["id"] for item in saved["comments"]] == ["102", "103"]

    desc = invoke("issue-comments", "--key", "TEST-1", "--order", "desc", "--limit", "2")
    assert [item["id"] for item in desc["comments"]] == ["103", "102"]

    by_login = invoke("issue-comments", "--issue", "TEST-1", "--author", "ALICE")
    assert (by_login["total"], by_login["matched"], by_login["shown"]) == (3, 2, 2)
    assert [item["id"] for item in by_login["comments"]] == ["101", "103"]
    assert by_login["comments"][0]["body"] == "Первый комментарий\nстрока 2"

    by_name = invoke("issue-comments", "TEST-1", "--author", "иванов")
    assert [item["id"] for item in by_name["comments"]] == ["102"]

    all_items = invoke("issue-comments", "TEST-1", "--limit", "0")
    assert [item["id"] for item in all_items["comments"]] == ["101", "102", "103"]
    assert all_items["truncated"] is False


def test_issue_comments_compact_mcp_truncates_unless_body_requested(run):
    invoke, server = run
    long_text = "строка\n" * 150
    server.comments = [
        {
            "id": "201",
            "author": {"name": "osha", "displayName": "Олег"},
            "created": "2026-11-10T12:00:00.000+0300",
            "updated": "2026-11-10T12:00:00.000+0300",
            "body": long_text,
        },
    ]

    report = invoke("issue-comments", "TEST-1")
    compact = brief.issue_comments_answer(report, "issue-comments")
    assert compact["comments"][0]["body-truncated"] is True
    assert compact["comments"][0]["body-length"] == len(long_text)
    assert len(compact["comments"][0]["body"]) <= brief.ISSUE_COMMENT_BODY_LIMIT
    assert "updated" not in compact["comments"][0]

    report_full = invoke("issue-comments", "TEST-1", "--body")
    compact_full = brief.issue_comments_answer(report_full, "issue-comments")
    assert compact_full["comments"][0]["body"] == long_text
    assert "body-truncated" not in compact_full["comments"][0]

    summary = brief.text(report, "issue-comments")
    assert "issue-comments · ok · TEST-1 · показано: 1 из 1" in summary
    assert "#201 · osha (Олег)" in summary


def test_issue_comments_handles_http_error_and_bad_args(run):
    invoke, server = run
    server.comments_status = 403
    err = invoke("issue-comments", "TEST-1", code=1)
    assert err["ok"] is False and err["http-status"] == 403

    assert cli.main(["issue-comments", "TEST-1", "--limit", "-1"]) == 1


def test_link_unknown_and_ambiguous_type_returns_available_types(run):
    invoke, server = run
    missing = invoke(*LINK_ARGS, "--type", "Несуществующий", code=1)
    assert missing["ok"] is False
    assert missing["type-ids"] == []
    assert [item["name"] for item in missing["available-types"]] == ["Блокировка", "Связь"]
    assert missing["available-types"][0]["outward"] == "блокирует"
    assert missing["available-types"][0]["inward"] == "заблокирована"
    assert "Доступные типы связей" in missing["error"]
    assert "Блокировка" in missing["error"] and "блокирует" in missing["error"]

    server.link_types.append(
        {"id": "10002", "name": "Блокировка", "inward": "зависит от", "outward": "держит"}
    )
    ambiguous = invoke(*LINK_ARGS, "--type", "Блокировка", code=1)
    assert ambiguous["ok"] is False
    assert ambiguous["type-ids"] == ["10000", "10002"]
    assert len(ambiguous["matched-types"]) == 2
    assert len(ambiguous["available-types"]) == 3
    assert "10000" in ambiguous["error"] and "10002" in ambiguous["error"]
    assert "держит" in ambiguous["error"]

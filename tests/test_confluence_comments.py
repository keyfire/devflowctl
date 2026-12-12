"""Confluence: reading and resolving inline and footer comments."""

from __future__ import annotations

import importlib
import json
import sys
import types
from urllib.parse import parse_qs, urlsplit

import pytest

from devflowctl import brief, cli, commands, confluence, taskclose
from devflowctl.errors import ConfigError
from devflowctl.httpjson import HttpResponse, JsonApi

PAGE_ID = "150612516"


def _json_response(payload, status: int = 200) -> HttpResponse:
    body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return HttpResponse(status, {"Content-Type": "application/json"}, body)


class CommentServer:
    """Controllable Confluence mock server for testing inlinecomments/1.0 and child/comment."""

    def __init__(
        self,
        *,
        inline=None,
        replies=None,
        footer_pages=None,
        child_reply_pages=None,
        fail_resolve=None,
        ignore_resolve=None,
    ):
        self.inline = [dict(item) for item in (inline if inline is not None else _sample_inline())]
        self.replies = dict(replies if replies is not None else _sample_replies())
        self.footer_pages = list(footer_pages or [])
        self.child_reply_pages = dict(child_reply_pages or {})
        self.fail_resolve = dict(fail_resolve or {})
        self.ignore_resolve = set(ignore_resolve or ())
        self.calls: list[tuple[str, str, dict, bytes | None]] = []

    def request(self, method, url, *, headers=None, data=None, timeout=60.0):
        self.calls.append((method, url, dict(headers or {}), data))
        parsed = urlsplit(url)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if method == "GET" and path == f"/rest/api/content/{PAGE_ID}":
            return _json_response({
                "id": PAGE_ID,
                "title": "APP-18738 Проектный документ",
                "space": {"key": "ACME"},
                "version": {"number": 5, "by": {"username": "alice"}},
                "_links": {
                    "base": "https://wiki.example.com",
                    "webui": f"/pages/viewpage.action?pageId={PAGE_ID}",
                },
            })

        if method == "GET" and path == "/rest/inlinecomments/1.0/comments":
            if qs.get("containerId") == [PAGE_ID]:
                return _json_response(self.inline)
            return _json_response({"message": "not found"}, status=404)

        if method == "GET" and path.startswith("/rest/inlinecomments/1.0/comments/") and path.endswith("/replies"):
            cid = path.split("/")[-2]
            return _json_response(self.replies.get(cid, []))

        if method == "PUT" and path.startswith("/rest/inlinecomments/1.0/comments/") and "/resolve/" in path:
            ctype = (headers or {}).get("Content-Type", "")
            if ctype != "application/json":
                return _json_response({"message": "Unsupported Media Type"}, status=415)
            parts = path.strip("/").split("/")
            # rest / inlinecomments / 1.0 / comments / <id> / resolve / <bool> / dangling / <bool>
            cid, state_str, dangling_str = parts[4], parts[6], parts[8]
            if cid in self.fail_resolve:
                status, msg = self.fail_resolve[cid]
                return _json_response({"message": msg}, status=status)
            if cid not in self.ignore_resolve:
                for item in self.inline:
                    if str(item["id"]) == cid:
                        resolved = state_str == "true"
                        item["resolveProperties"] = {
                            "resolved": resolved,
                            "resolvedUser": "Иванов А." if resolved else "",
                            "resolvedTime": 1700000999000 if resolved else 0,
                            "resolvedByDangling": dangling_str == "true",
                        }
                        break
            return _json_response({"id": cid, "resolved": state_str == "true"})

        if method == "GET" and path == f"/rest/api/content/{PAGE_ID}/child/comment":
            start = int(qs.get("start", ["0"])[0])
            for page_start, payload in self.footer_pages:
                if page_start == start:
                    return _json_response(payload)
            return _json_response({"results": [], "_links": {}})

        if method == "GET" and path.startswith("/rest/api/content/") and path.endswith("/child/comment"):
            cid = path.split("/")[-3]
            start = int(qs.get("start", ["0"])[0])
            for page_start, payload in self.child_reply_pages.get(cid, []):
                if page_start == start:
                    return _json_response(payload)
            return _json_response({"results": [], "_links": {}})

        return _json_response({"message": f"unexpected {method} {path}"}, status=404)


def _sample_inline():
    return [
        {
            "id": 101,
            "body": "<p>Уточнить <code>таймаут</code> &ndash; почему 30 с?</p>",
            "originalSelection": "таймаут ожидания 30 с",
            "markerRef": "ref-101",
            "authorDisplayName": "Иванов И.",
            "authorUserName": "ivanov",
            "resolveProperties": {
                "resolved": False,
                "resolvedUser": "",
                "resolvedTime": 0,
                "resolvedByDangling": False,
            },
        },
        {
            "id": 102,
            "body": "<p>Поправлено в разделе <strong>Анализ</strong>.</p>",
            "originalSelection": "схема миграции",
            "markerRef": "ref-102",
            "authorDisplayName": "Петров П.",
            "authorUserName": "petrov",
            "resolveProperties": {
                "resolved": True,
                "resolvedUser": {"displayName": "Иванов А.", "username": "alice"},
                "resolvedTime": 1700000123000,
                "resolvedByDangling": False,
            },
        },
        {
            "id": 103,
            "body": "<p>Текст удален при правке</p>",
            "originalSelection": "старый абзац",
            "markerRef": "ref-103",
            "authorUserName": "sidorov",
            "resolveProperties": {
                "resolved": True,
                "resolvedUser": "Сидоров С.",
                "resolvedTime": 1700000222000,
                "resolvedByDangling": True,
            },
        },
    ]


def _sample_replies():
    return {
        "101": [
            {
                "id": 201,
                "body": "<p>Добавил обоснование и ссылку на <b>замер</b>.</p>",
                "authorDisplayName": "Иванов А.",
                "authorUserName": "alice",
                "createTime": "2026-11-30T09:00:00Z",
            }
        ],
        "102": [],
        "103": [],
    }


def _client(server):
    return JsonApi(base="https://wiki.example.com/rest/api", transport=server)


# -- reading and filtering ------------------------------------------------------


def test_read_inline_comments_default_open_and_counts():
    server = CommentServer()
    report = taskclose.page_comments(PAGE_ID, client=_client(server))

    assert report["ok"] is True
    assert report["status"] == "open"
    assert report["location"] == "inline"
    assert report["counts"] == {
        "total": 3, "open": 1, "resolved": 2, "inline": 3, "footer": 0, "replies": 1, "shown": 1,
    }
    assert len(report["comments"]) == 1
    first = report["comments"][0]
    assert first["id"] == "101"
    assert first["location"] == "inline"
    assert first["status"] == "open"
    assert first["author"] == "Иванов И."
    assert first["selection"] == "таймаут ожидания 30 с"
    assert first["marker_ref"] == "ref-101"
    assert first["body"] == "Уточнить таймаут – почему 30 с?"
    assert first["resolved_by"] == ""
    assert first["dangling"] is False
    assert first["replies"] == [
        {
            "id": "201",
            "author": "Иванов А.",
            "body": "Добавил обоснование и ссылку на замер.",
            "created": "2026-11-30T09:00:00Z",
        }
    ]
    # Fetch page metadata without body.storage to avoid pulling full markup.
    page_call = server.calls[0]
    assert "body.storage" not in page_call[1]


def test_read_inline_comments_resolved_and_all_filters():
    server = CommentServer()
    resolved = taskclose.page_comments(PAGE_ID, status="resolved", client=_client(server))
    assert [c["id"] for c in resolved["comments"]] == ["102", "103"]
    assert resolved["comments"][0]["resolved_by"] == "Иванов А."
    assert resolved["comments"][0]["dangling"] is False
    assert resolved["comments"][1]["author"] == "sidorov"
    assert resolved["comments"][1]["resolved_by"] == "Сидоров С."
    assert resolved["comments"][1]["dangling"] is True

    everything = taskclose.page_comments(PAGE_ID, status="all", client=_client(server))
    assert [c["id"] for c in everything["comments"]] == ["101", "102", "103"]
    assert everything["counts"]["shown"] == 3


def test_footer_comments_pagination_and_nested_replies():
    page_1 = {
        "results": [
            {
                "id": "301",
                "body": {"storage": {"value": "<p>Общий вопрос по разделу.</p>"}},
                "history": {"createdBy": {"displayName": "Автор 1"}, "createdDate": "2026-11-29T10:00:00Z"},
                "children": {
                    "comment": {
                        "results": [],
                        "_links": {"next": "/rest/api/content/301/child/comment?start=0"},
                    }
                },
            }
        ],
        "_links": {"next": f"/rest/api/content/{PAGE_ID}/child/comment?start=1"},
    }
    page_2 = {
        "results": [
            {
                "id": "302",
                "body": {"storage": {"value": "<p>Второй подвальный комментарий.</p>"}},
                "version": {"by": {"username": "reviewer"}, "when": "2026-11-30T08:00:00Z"},
                "children": {
                    "comment": {
                        "results": [
                            {
                                "id": "303",
                                "body": {"storage": {"value": "<p>Вложенный ответ.</p>"}},
                                "history": {"createdBy": {"displayName": "Иванов А."}},
                            }
                        ]
                    }
                },
            }
        ],
        "_links": {},
    }
    replies_301 = [
        (0, {
            "results": [
                {
                    "id": "311",
                    "body": {"storage": {"value": "<p>Ответ 1</p>"}},
                    "history": {"createdBy": {"displayName": "Ответивший 1"}},
                }
            ],
            "_links": {"next": "/rest/api/content/301/child/comment?start=1"},
        }),
        (1, {
            "results": [
                {
                    "id": "312",
                    "body": {"storage": {"value": "<p>Ответ 2</p>"}},
                    "history": {"createdBy": {"displayName": "Ответивший 2"}},
                }
            ],
            "_links": {},
        }),
    ]
    server = CommentServer(
        footer_pages=[(0, page_1), (1, page_2)],
        child_reply_pages={"301": replies_301},
    )

    footer_only = taskclose.page_comments(
        PAGE_ID, status="all", location="footer", client=_client(server)
    )
    assert footer_only["ok"] is True
    assert footer_only["counts"] == {
        "total": 2, "open": 2, "resolved": 0, "inline": 0, "footer": 2, "replies": 3, "shown": 2,
    }
    assert [c["id"] for c in footer_only["comments"]] == ["301", "302"]
    assert [r["id"] for r in footer_only["comments"][0]["replies"]] == ["311", "312"]
    assert [r["id"] for r in footer_only["comments"][1]["replies"]] == ["303"]

    both = taskclose.page_comments(
        PAGE_ID, status="all", location="all", client=_client(server)
    )
    assert both["counts"] == {
        "total": 5, "open": 3, "resolved": 2, "inline": 3, "footer": 2, "replies": 4, "shown": 5,
    }
    assert [c["location"] for c in both["comments"]] == ["inline", "inline", "inline", "footer", "footer"]


def test_read_comments_validation_and_out_file(tmp_path):
    with pytest.raises(ConfigError):
        taskclose.page_comments("", client=_client(CommentServer()))

    bad = taskclose.page_comments(PAGE_ID, status="wrong", client=_client(CommentServer()))
    assert bad["ok"] is False and "статуса" in bad["error"]

    out = tmp_path / "comments.json"
    ok = taskclose.page_comments(PAGE_ID, status="all", out=str(out), client=_client(CommentServer()))
    assert ok["ok"] is True and out.is_file()
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["counts"]["total"] == 3


# -- resolving and reopening ----------------------------------------------------


def test_resolve_dry_run_and_apply_by_id_uses_strict_inline_endpoint():
    server = CommentServer()
    plan = taskclose.comment_resolve(PAGE_ID, ids=["101,102"], client=_client(server))
    assert plan["ok"] is True
    assert plan["mode"] == "dry-run"
    assert plan["status"] == "planned"
    assert plan["needs"] == "--apply"
    assert [c["id"] for c in plan["changes"]] == ["101"]
    assert [c["id"] for c in plan["unchanged"]] == ["102"]
    assert not any(m == "PUT" for m, _, _, _ in server.calls)

    done = taskclose.comment_resolve(PAGE_ID, ids=["101", "102"], apply=True, client=_client(server))
    assert done["ok"] is True
    assert done["mode"] == "apply"
    assert done["status"] == "done"
    assert done["verified"] is True
    assert [c["id"] for c in done["changed"]] == ["101"]
    assert done["changed"][0]["resolved_by"] == "Иванов А."
    assert done["counts-after"]["open"] == 0
    assert done["counts-after"]["resolved"] == 3

    puts = [(url, headers, data) for m, url, headers, data in server.calls if m == "PUT"]
    assert len(puts) == 1
    url, headers, data = puts[0]
    assert url == "https://wiki.example.com/rest/inlinecomments/1.0/comments/101/resolve/true/dangling/false"
    assert headers.get("Content-Type") == "application/json"
    assert headers.get("X-Atlassian-Token") == "no-check"
    assert data == b""
    # Must not send any PUT to /rest/api/content/.
    assert not any(m == "PUT" and "/rest/api/content/" in u for m, u, _, _ in server.calls)


def test_resolve_all_open_and_nothing_when_already_resolved():
    server = CommentServer()
    plan = taskclose.comment_resolve(PAGE_ID, all_open=True, client=_client(server))
    assert plan["ok"] is True and plan["status"] == "planned"
    assert [c["id"] for c in plan["changes"]] == ["101"]

    done = taskclose.comment_resolve(PAGE_ID, all_open=True, apply=True, client=_client(server))
    assert done["ok"] is True and done["status"] == "done" and done["verified"] is True

    again = taskclose.comment_resolve(PAGE_ID, all_open=True, apply=True, client=_client(server))
    assert again["ok"] is True and again["status"] == "nothing"


def test_reopen_inline_comment_dry_run_and_apply():
    server = CommentServer()
    plan = taskclose.comment_resolve(PAGE_ID, ids=["102"], reopen=True, client=_client(server))
    assert plan["ok"] is True and plan["action"] == "reopen" and plan["target-status"] == "open"
    assert [c["id"] for c in plan["changes"]] == ["102"]

    done = taskclose.comment_resolve(
        PAGE_ID, ids=["102"], reopen=True, apply=True, client=_client(server)
    )
    assert done["ok"] is True and done["status"] == "done" and done["verified"] is True
    puts = [url for m, url, _, _ in server.calls if m == "PUT"]
    assert puts == [
        "https://wiki.example.com/rest/inlinecomments/1.0/comments/102/resolve/false/dangling/false"
    ]


def test_resolve_without_page_by_id_only():
    server = CommentServer()
    plan = taskclose.comment_resolve("", ids=["101"], client=_client(server))
    assert plan["ok"] is True and plan["status"] == "planned" and "note" in plan
    assert server.calls == []

    done = taskclose.comment_resolve("", ids=["101"], apply=True, client=_client(server))
    assert done["ok"] is True and done["status"] == "done"
    assert done["verified"] is None
    assert len([1 for m, _, _, _ in server.calls if m == "PUT"]) == 1


def test_resolve_validation_and_error_cases():
    server = CommentServer()
    assert taskclose.comment_resolve(PAGE_ID, client=_client(server))["ok"] is False
    assert taskclose.comment_resolve(PAGE_ID, ids=["101"], all_open=True, client=_client(server))["ok"] is False
    assert taskclose.comment_resolve(PAGE_ID, all_open=True, reopen=True, client=_client(server))["ok"] is False
    assert taskclose.comment_resolve("", all_open=True, client=_client(server))["ok"] is False

    unknown = taskclose.comment_resolve(PAGE_ID, ids=["999"], client=_client(server))
    assert unknown["ok"] is False and unknown["unknown-ids"] == ["999"]

    failing = CommentServer(fail_resolve={"101": (500, "boom")})
    res_fail = taskclose.comment_resolve(PAGE_ID, ids=["101"], apply=True, client=_client(failing))
    assert res_fail["ok"] is False and res_fail["status"] == "failed" and len(res_fail["failed"]) == 1

    silent = CommentServer(ignore_resolve={"101"})
    res_unverified = taskclose.comment_resolve(PAGE_ID, ids=["101"], apply=True, client=_client(silent))
    assert res_unverified["ok"] is False and res_unverified["verified"] is False
    assert any("101" in p for p in res_unverified["problems"])


# -- summary (--brief), compact output for MCP, CLI, and elemctl_ext ------------


def test_brief_text_and_compact_answers():
    server = CommentServer()
    report = taskclose.page_comments(PAGE_ID, status="all", client=_client(server))
    text = brief.text(report, "confluence-comments")
    assert "confluence-comments · ok" in text
    assert "#101 (inline)" in text and "↳ #201 · Иванов А." in text
    assert "показано: 3, всего: 3" in text

    short = brief.comments_answer(report, "confluence-comments")
    assert short["ok"] is True and short["count"] == 3 and len(short["comments"]) == 3
    assert "space" not in short

    plan = taskclose.comment_resolve(PAGE_ID, all_open=True, client=_client(server))
    plan_text = brief.text(plan, "confluence-comment-resolve")
    assert "confluence-comment-resolve · ok · сухой прогон · разрешение" in plan_text
    assert "решить #101" in plan_text

    plan_short = brief.comment_resolve_answer(plan, "confluence-comment-resolve")
    assert plan_short["ok"] is True and plan_short["needs"] == "--apply"


def test_cli_and_elemctl_registration(monkeypatch):
    parser = cli.build_parser()
    args = parser.parse_args([
        "confluence-comments", "--page", PAGE_ID, "--status", "all", "--location", "all",
    ])
    assert (args.page, args.status, args.location) == (PAGE_ID, "all", "all")

    rargs = parser.parse_args([
        "confluence-comment-resolve", PAGE_ID, "--id", "101", "--id", "102", "--reopen", "--apply",
    ])
    assert (rargs.page, rargs.id, rargs.reopen, rargs.apply) == (PAGE_ID, ["101", "102"], True, True)

    from devflowctl import mcp_server

    names = {spec.name for spec in commands.specs(mcp_only=True)}
    assert {"confluence-comments", "confluence-comment-resolve"} <= names
    assert callable(mcp_server._build_spec_tool(commands.CONFLUENCE_COMMENTS))

"""Reading GitLab MR discussions: mr-discussions command.

Offline tests using recorded fixtures shaped like live GitLab responses.
"""

from __future__ import annotations

import importlib
import json
import sys
import types

import pytest

from devflowctl import brief, cli, commands, gitlab, mrdiscussions
from devflowctl.errors import GitLabRefusal
from devflowctl.httpjson import HttpResponse, JsonApi

from fixtures import BRANCH, CONTOUR, MR_OPEN, RouteTransport

PROJECT = "acme/web"
MR_CARD = {
    **MR_OPEN,
    "author": {"username": "author", "name": "Авторов Автор"},
}


def _sample_discussions():
    return [
        # 1. Open diff discussion with rename, reply, and nested system note.
        {
            "id": "aaa11111bbbb2222",
            "individual_note": False,
            "notes": [
                {
                    "id": 1001,
                    "type": "DiffNote",
                    "body": "Нужно проверить обработку пустого ответа.",
                    "author": {"username": "reviewer", "name": "Ревьюер Р."},
                    "created_at": "2026-10-01T10:00:00.000Z",
                    "updated_at": "2026-10-01T10:05:00.000Z",
                    "system": False,
                    "resolvable": True,
                    "resolved": False,
                    "resolved_by": None,
                    "position": {
                        "old_path": "devflow/old_name.py",
                        "new_path": "devflow/new_name.py",
                        "old_line": None,
                        "new_line": 42,
                    },
                },
                {
                    "id": 1002,
                    "type": "DiffNote",
                    "body": "Согласен, поправлю в следующем коммите.",
                    "author": {"username": "author", "name": "Авторов Автор"},
                    "created_at": "2026-10-01T10:15:00.000Z",
                    "updated_at": "2026-10-01T10:15:00.000Z",
                    "system": False,
                    "resolvable": True,
                    "resolved": False,
                    "resolved_by": None,
                },
                {
                    "id": 1003,
                    "type": None,
                    "body": "changed this line in version 2 of the diff",
                    "author": {"username": "author", "name": "Авторов Автор"},
                    "created_at": "2026-10-01T10:20:00.000Z",
                    "updated_at": "2026-10-01T10:20:00.000Z",
                    "system": True,
                    "resolvable": False,
                    "resolved": False,
                    "resolved_by": None,
                },
            ],
        },
        # 2. Resolved diff discussion (unchanged file path).
        {
            "id": "bbb22222cccc3333",
            "individual_note": False,
            "notes": [
                {
                    "id": 2001,
                    "type": "DiffNote",
                    "body": "Убрать лишний импорт.",
                    "author": {"username": "reviewer", "name": "Ревьюер Р."},
                    "created_at": "2026-10-01T09:00:00.000Z",
                    "updated_at": "2026-10-01T09:30:00.000Z",
                    "system": False,
                    "resolvable": True,
                    "resolved": True,
                    "resolved_by": {"username": "author", "name": "Авторов Автор"},
                    "position": {
                        "old_path": "devflow/mrdiscussions.py",
                        "new_path": "devflow/mrdiscussions.py",
                        "old_line": 12,
                        "new_line": None,
                    },
                }
            ],
        },
        # 3. General comment without resolution (review summary).
        {
            "id": "ccc33333dddd4444",
            "individual_note": True,
            "notes": [
                {
                    "id": 3001,
                    "type": None,
                    "body": "В целом выглядит чисто, осталось поправить одно замечание.",
                    "author": {"username": "lead", "name": "Лид Л."},
                    "created_at": "2026-10-01T11:00:00.000Z",
                    "updated_at": "2026-10-01T11:00:00.000Z",
                    "system": False,
                    "resolvable": False,
                    "resolved": False,
                    "resolved_by": None,
                }
            ],
        },
        # 4. System-only GitLab event.
        {
            "id": "ddd44444eeee5555",
            "individual_note": True,
            "notes": [
                {
                    "id": 4001,
                    "type": None,
                    "body": "added 2 commits",
                    "author": {"username": "author", "name": "Авторов Автор"},
                    "created_at": "2026-10-01T08:00:00.000Z",
                    "updated_at": "2026-10-01T08:00:00.000Z",
                    "system": True,
                    "resolvable": False,
                    "resolved": False,
                    "resolved_by": None,
                }
            ],
        },
    ]


def reading(transport, tmp_path, **kwargs):
    kwargs.setdefault("project", PROJECT)
    kwargs.setdefault("repo", str(tmp_path / "нет-такого-каталога"))
    return mrdiscussions.mr_discussions(
        profile=CONTOUR,
        client=JsonApi(base="https://git.example.com/api/v4", transport=transport),
        **kwargs,
    )


def _transport_with_sample():
    return (
        RouteTransport()
        .add("GET", "/merge_requests/62/discussions", 200, _sample_discussions())
        .add("GET", "/merge_requests/62", 200, MR_CARD)
    )


def test_default_open_returns_open_and_notes_excluding_resolved_and_system(tmp_path):
    """Default open filter keeps unresolved discussions and general notes (so review summaries are
    not lost); resolved and system entries are hidden but included in counts.
    """
    transport = _transport_with_sample()

    report = reading(transport, tmp_path, mr="!62")

    assert report["ok"] is True, report
    assert report["status"] == "open"
    assert report["include-system"] is False
    assert report["complete"] is True
    assert report["mr-source"] == "аргумент --mr"
    assert report["url"] == MR_CARD["web_url"]
    assert report["merge-request"] == {
        "iid": 62,
        "title": MR_CARD["title"],
        "state": "opened",
        "url": MR_CARD["web_url"],
        "source-branch": BRANCH,
        "target-branch": "master",
        "author": "author",
    }
    assert report["counts"] == {"total": 4, "open": 1, "resolved": 1, "notes": 1, "system": 1}
    assert report["count"] == 2
    assert [d["id"] for d in report["discussions"]] == ["aaa11111bbbb2222", "ccc33333dddd4444"]

    first = report["discussions"][0]
    assert first["status"] == "open"
    assert first["resolvable"] is True and first["resolved"] is False
    assert first["individual-note"] is False
    assert first["position"] == {
        "path": "devflow/new_name.py",
        "old-path": "devflow/old_name.py",
        "new-line": 42,
    }
    # Nested system note 1003 is filtered out unless --include-system is passed.
    assert [n["id"] for n in first["notes"]] == [1001, 1002]
    assert first["notes"][0] == {
        "id": 1001,
        "author": "reviewer",
        "author-name": "Ревьюер Р.",
        "created-at": "2026-10-01T10:00:00.000Z",
        "updated-at": "2026-10-01T10:05:00.000Z",
        "resolvable": True,
        "resolved": False,
        "resolved-by": "",
        "system": False,
        "body": "Нужно проверить обработку пустого ответа.",
    }

    second = report["discussions"][1]
    assert second["status"] == "note"
    assert second["resolvable"] is False and second["resolved"] is False
    assert second["individual-note"] is True
    assert "position" not in second
    assert [call["method"] for call in transport.calls] == ["GET", "GET"]


def test_resolved_and_all_filters(tmp_path):
    resolved = reading(_transport_with_sample(), tmp_path, mr="62", status="resolved")
    assert resolved["ok"] is True
    assert resolved["status"] == "resolved"
    assert resolved["count"] == 1
    assert resolved["counts"] == {"total": 4, "open": 1, "resolved": 1, "notes": 1, "system": 1}
    item = resolved["discussions"][0]
    assert item["id"] == "bbb22222cccc3333"
    assert item["status"] == "resolved"
    assert item["resolvable"] is True and item["resolved"] is True
    assert item["position"] == {"path": "devflow/mrdiscussions.py", "old-line": 12}
    assert item["notes"][0]["resolved-by"] == "author"

    everything = reading(_transport_with_sample(), tmp_path, mr="62", status="all")
    assert everything["ok"] is True
    assert everything["count"] == 3
    assert [d["id"] for d in everything["discussions"]] == [
        "aaa11111bbbb2222",
        "bbb22222cccc3333",
        "ccc33333dddd4444",
    ]


def test_include_system_keeps_system_discussions_and_nested_system_notes(tmp_path):
    report = reading(
        _transport_with_sample(), tmp_path, mr="62", status="all", include_system=True
    )
    assert report["ok"] is True
    assert report["include-system"] is True
    assert report["count"] == 4
    assert report["counts"] == {"total": 4, "open": 1, "resolved": 1, "notes": 1, "system": 1}
    assert [n["id"] for n in report["discussions"][0]["notes"]] == [1001, 1002, 1003]
    assert report["discussions"][0]["notes"][2]["system"] is True
    sys_item = report["discussions"][3]
    assert sys_item["id"] == "ddd44444eeee5555"
    assert sys_item["status"] == "note"
    assert sys_item["notes"][0]["system"] is True


def test_discussions_pagination_across_pages(tmp_path):
    """Paginated discussion reading via X-Next-Page header."""
    sample = _sample_discussions()
    page1 = json.dumps(sample[:2], ensure_ascii=False).encode("utf-8")
    page2 = json.dumps(sample[2:], ensure_ascii=False).encode("utf-8")
    mr_body = json.dumps(MR_CARD, ensure_ascii=False).encode("utf-8")

    class PagedTransport:
        def __init__(self):
            self.urls = []

        def request(self, method, url, *, headers=None, data=None, timeout=60.0):
            self.urls.append(url)
            if "/discussions" in url:
                if "page=2" in url:
                    return HttpResponse(200, {"X-Next-Page": ""}, page2)
                return HttpResponse(200, {"X-Next-Page": "2"}, page1)
            return HttpResponse(200, {}, mr_body)

    transport = PagedTransport()
    report = reading(transport, tmp_path, mr="62", status="all")

    assert report["ok"] is True
    assert report["complete"] is True
    assert report["counts"] == {"total": 4, "open": 1, "resolved": 1, "notes": 1, "system": 1}
    assert report["count"] == 3
    assert any("page=2" in url for url in transport.urls)


def test_find_mr_by_source_branch_and_save_out_file(tmp_path):
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests/62/discussions", 200, _sample_discussions())
        .add("GET", "merge_requests?source_branch=", 200, [MR_CARD])
        .add("GET", "/merge_requests/62", 200, MR_CARD)
    )
    target = tmp_path / "out" / "discussions.json"

    report = reading(transport, tmp_path, source=BRANCH, out=str(target))

    assert report["ok"] is True
    assert report["mr-source"] == f"MR ветки {BRANCH}"
    assert report["out"] == str(target.resolve())
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    assert saved["count"] == 2
    assert saved["merge-request"]["iid"] == 62


def test_refusals_and_strict_helper(tmp_path):
    # 1. MR not found
    t404 = RouteTransport().add("GET", "/merge_requests/999", 404, {"message": "404 Not found"})
    out_err = tmp_path / "err.json"
    rep404 = reading(t404, tmp_path, mr="999", out=str(out_err))
    assert rep404["ok"] is False and "MR !999" in rep404["error"]
    assert json.loads(out_err.read_text(encoding="utf-8"))["ok"] is False

    # 2. Permission denied reading discussions (403)
    t403 = (
        RouteTransport()
        .add("GET", "/merge_requests/62/discussions", 403, {"message": "403 Forbidden"})
        .add("GET", "/merge_requests/62", 200, MR_CARD)
    )
    rep403 = reading(t403, tmp_path, mr="62")
    assert rep403["ok"] is False and "403" in rep403["error"]
    assert rep403["merge-request"]["iid"] == 62

    # 3. Invalid status filter
    bad_status = reading(RouteTransport(), tmp_path, mr="62", status="closed")
    assert bad_status["ok"] is False and "closed" in bad_status["error"]

    # 4. Multiple MR IIDs
    multi = reading(RouteTransport(), tmp_path, mr="62,63")
    assert multi["ok"] is False and "mr-ready" in multi["error"]

    # 5. strict=True on gitlab.merge_request_discussions
    client = JsonApi(base="https://git.example.com/api/v4", transport=t403)
    with pytest.raises(GitLabRefusal):
        gitlab.merge_request_discussions(client, PROJECT, 62, strict=True)


def test_brief_text_and_mcp_compact_answer(tmp_path):
    long_body = "А" * 620
    sample = _sample_discussions()
    sample[0]["notes"][0]["body"] = long_body
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests/62/discussions", 200, sample)
        .add("GET", "/merge_requests/62", 200, MR_CARD)
    )

    report = reading(transport, tmp_path, mr="62", status="all")

    # --brief in CLI
    rendered = brief.text(report, "mr-discussions")
    assert "mr-discussions · ok · !62" in rendered
    assert "[open] aaa11111 · devflow/new_name.py:42 · reviewer" in rendered
    assert "↳ #1002 · author: Согласен, поправлю" in rendered
    assert "[resolved] bbb22222 · devflow/mrdiscussions.py:12 · reviewer · решил: author" in rendered
    assert "[note] ccc33333 · lead" in rendered
    assert "показано: 3, всего: 4 (open 1, resolved 1, notes 1, system 1)" in rendered

    # Empty list after filtering and truncated list
    empty_report = {**report, "count": 0, "discussions": [], "complete": False}
    empty_text = brief.text(empty_report, "mr-discussions")
    assert "обсуждений по фильтру нет" in empty_text
    assert "перечень неполный" in empty_text

    # Compact MCP response
    compact = brief.mr_discussions_answer(report, "mr-discussions")
    assert compact["ok"] is True
    assert compact["status"] == "all"
    assert compact["complete"] is True
    assert compact["count"] == 3
    assert compact["counts"] == report["counts"]
    assert compact["url"] == MR_CARD["web_url"]
    assert compact["merge-request"]["iid"] == 62
    short_body = compact["discussions"][0]["notes"][0]["body"]
    assert len(short_body) <= brief.MR_DISCUSSION_ANSWER_BODY_LIMIT
    assert short_body.endswith("...")
    # Full report preserves untruncated text
    assert report["discussions"][0]["notes"][0]["body"] == long_body
    # Position and resolved-by are preserved
    assert compact["discussions"][0]["position"]["path"] == "devflow/new_name.py"
    assert compact["discussions"][1]["notes"][0]["resolved-by"] == "author"
    # Error response is returned as-is
    refusal = {"ok": False, "error": "MR !999 не найден"}
    assert brief.mr_discussions_answer(refusal, "mr-discussions") == refusal


def test_cli_and_elemctl_surface(monkeypatch, tmp_path):
    names = [spec.name for spec in commands.specs(mcp_only=True)]
    assert "mr-discussions" in names
    assert names[names.index("mr-get") + 1] == "mr-discussions"

    parser = cli.build_parser()
    assert parser.parse_args(["mr-discussions", "581"]).mr == "581"
    assert parser.parse_args(["mr-discussions", "--mr", "!581"]).mr == "!581"
    assert parser.parse_args(["mr-discussions", "--iid", "581"]).mr == "581"
    parsed = parser.parse_args([
        "mr-discussions", "--source", "feature/x", "--status", "resolved", "--include-system"
    ])
    assert parsed.source == "feature/x"
    assert parsed.status == "resolved"
    assert parsed.include_system is True
    assert "--apply" not in {option.name for option in commands.MR_DISCUSSIONS.arguments}
    with pytest.raises(SystemExit):
        parser.parse_args(["mr-discussions", "581", "--mr", "582"])
    with pytest.raises(SystemExit):
        parser.parse_args(["mr-discussions", "581", "--iid", "582"])
    with pytest.raises(commands.ConfigError):
        mrdiscussions.mr_discussions(mr="581", iid="582", profile=CONTOUR, project=PROJECT)

    # Verify MCP tool surface (compact response by default and full=True).
    from devflowctl import mcp_server

    full_report = reading(_transport_with_sample(), tmp_path, mr="62", status="all")
    full_report["discussions"][0]["notes"][0]["body"] = "Б" * 700
    monkeypatch.setattr(
        commands.mrdiscussions, "mr_discussions", lambda **k: dict(full_report)
    )
    tool_fn = mcp_server._build_spec_tool(commands.MR_DISCUSSIONS)
    short = tool_fn(mr="62", status="all")
    assert len(short["discussions"][0]["notes"][0]["body"]) <= brief.MR_DISCUSSION_ANSWER_BODY_LIMIT
    full_out = dict(tool_fn(mr="62", status="all", full=True))
    assert isinstance(full_out.pop("log", None), list)
    assert full_out == full_report

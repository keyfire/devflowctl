"""Posting, replying to, and resolving GitLab MR discussions: mr-comment and mr-discussion-resolve.
"""

from __future__ import annotations

import importlib
import json
import sys
import types

import pytest

from devflowctl import brief, cli, commands, mrdiscussions
from devflowctl.errors import ConfigError
from devflowctl.httpjson import HttpResponse, JsonApi

from fixtures import CONTOUR, MR_OPEN, RouteTransport

PROJECT = "acme/web"
MR_WITH_REFS = {
    **MR_OPEN,
    "author": {"username": "author", "name": "Авторов Автор"},
    "diff_refs": {
        "base_sha": "1111111base",
        "start_sha": "2222222start",
        "head_sha": "3333333head",
    },
}


def _json_resp(status: int, data, headers=None) -> HttpResponse:
    body = b"" if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
    return HttpResponse(status, headers or {}, body)


class _Req:
    def __init__(self, method: str, url: str, data, headers):
        self.method = method
        self.url = url
        self.raw_data = data
        self.payload = json.loads(data.decode("utf-8")) if data else None
        self.headers = dict(headers or {})


class _FnTransport:
    def __init__(self, handler):
        self.handler = handler
        self.seen: list[_Req] = []

    def request(self, method, url, *, headers=None, data=None, timeout=60.0):
        req = _Req(method, url, data, headers)
        self.seen.append(req)
        return self.handler(req)


def _client(transport):
    if callable(transport):
        transport = _FnTransport(transport)
    return JsonApi("https://git.example.com/api/v4", headers={"PRIVATE-TOKEN": "t"}, transport=transport)


def _disc(did: str, *, resolvable: bool = True, resolved: bool = False, body: str = "Замечание", path: str = ""):
    note = {
        "id": 900 + len(did),
        "body": body,
        "author": {"username": "reviewer", "name": "Ревьюер Р."},
        "created_at": "2026-12-06T09:00:00.000Z",
        "updated_at": "2026-12-06T09:00:00.000Z",
        "system": False,
        "resolvable": resolvable,
        "resolved": resolved,
        "resolved_by": {"username": "reviewer"} if resolved else None,
    }
    if path:
        note["position"] = {"old_path": path, "new_path": path, "new_line": 10}
    return {"id": did, "individual_note": not resolvable, "notes": [note]}


# -- mr-comment: pre-network validation ----------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"body": ""},
        {"body": "   "},
        {"body": "a", "body_file": "x.md"},
        {"mr": "10", "iid": "11", "body": "ok"},
        {"body": "ok", "reply_to": "d1", "file": "a.py", "line": 5},
        {"body": "ok", "resolve": True},
        {"body": "ok", "old_path": "old.py"},
        {"body": "ok", "line": 10},
        {"body": "ok", "old_line": 10},
        {"body": "ok", "file": "a.py"},
        {"body": "ok", "no_fallback": True},
        {"body": "ok", "file": "a.py", "line": 0},
        {"body": "ok", "file": "a.py", "old_line": -1},
    ],
)
def test_mr_comment_validation_errors_before_network(kwargs):
    called = []

    def fail_transport(req):
        called.append(req)
        raise AssertionError("network must not be called")

    with pytest.raises(ConfigError):
        mrdiscussions.mr_comment(
            profile=CONTOUR,
            project=PROJECT,
            client=_client(fail_transport),
            **kwargs,
        )
    assert called == []


def test_mr_comment_body_file_missing_and_empty(tmp_path):
    with pytest.raises(ConfigError):
        mrdiscussions.mr_comment(
            mr="62", body_file=str(tmp_path / "missing.md"), profile=CONTOUR, project=PROJECT
        )
    empty = tmp_path / "empty.md"
    empty.write_text("  \n\t ", encoding="utf-8")
    with pytest.raises(ConfigError):
        mrdiscussions.mr_comment(
            mr="62", body_file=str(empty), profile=CONTOUR, project=PROJECT
        )


# -- mr-comment: dry-run and apply ---------------------------------------------


def test_mr_comment_general_dry_run_and_apply(tmp_path):
    note_file = tmp_path / "note.md"
    note_file.write_text("[Major] Проверить обработку пустого ответа.", encoding="utf-8")

    def _handler(req):
        if req.method == "GET" and req.url.endswith("/merge_requests/62"):
            return _json_resp(200, MR_WITH_REFS)
        if req.method == "POST" and req.url.endswith("/merge_requests/62/discussions"):
            return _json_resp(201, {"id": "disc_gen_1", "notes": [{"id": 501, "body": req.payload["body"]}]})
        return _json_resp(404, {})

    transport = _FnTransport(_handler)

    plan = mrdiscussions.mr_comment(
        mr="62", body_file=str(note_file), profile=CONTOUR, project=PROJECT, client=_client(transport)
    )
    assert plan["ok"] is True
    assert plan["mode"] == "dry-run"
    assert plan["status"] == "planned"
    assert plan["action"] == "discussion"
    assert plan["body-length"] == len("[Major] Проверить обработку пустого ответа.")
    assert all(req.method == "GET" for req in transport.seen)

    out_file = tmp_path / "comment_out.json"
    posted = mrdiscussions.mr_comment(
        iid="62",
        body_file=str(note_file),
        apply=True,
        out=str(out_file),
        profile=CONTOUR,
        project=PROJECT,
        client=_client(transport),
    )
    assert posted["ok"] is True
    assert posted["mode"] == "apply"
    assert posted["status"] == "posted"
    assert posted["placement"] == "general"
    assert posted["discussion-id"] == "disc_gen_1"
    assert posted["note-id"] == 501
    assert posted["url"] == f"{MR_WITH_REFS['web_url']}#note_501"
    assert json.loads(out_file.read_text(encoding="utf-8"))["discussion-id"] == "disc_gen_1"

    post_reqs = [req for req in transport.seen if req.method == "POST"]
    assert len(post_reqs) == 1
    assert post_reqs[0].payload == {"body": "[Major] Проверить обработку пустого ответа."}


def test_mr_comment_inline_and_fallback(tmp_path):
    # 1. Successful inline comment (with Windows path separators and file rename)
    def _ok_inline(req):
        if req.method == "GET":
            return _json_resp(200, MR_WITH_REFS)
        return _json_resp(201, {"id": "disc_inl_1", "notes": [{"id": 601, "body": "Поправить"}]})

    transport = _FnTransport(_ok_inline)
    res = mrdiscussions.mr_comment(
        mr="62",
        body="Поправить",
        file=r"src\app\module.py",
        old_path=r"src\app\old_module.py",
        line=42,
        apply=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(transport),
    )
    assert res["ok"] is True
    assert res["placement"] == "inline"
    post_payload = [req for req in transport.seen if req.method == "POST"][0].payload
    assert post_payload["position"] == {
        "position_type": "text",
        "base_sha": "1111111base",
        "start_sha": "2222222start",
        "head_sha": "3333333head",
        "old_path": "src/app/old_module.py",
        "new_path": "src/app/module.py",
        "new_line": 42,
    }

    # 2. HTTP 400 on inline -> automatic fallback to general discussion
    fb_posts = []

    def fb_handler(req):
        if req.method == "GET":
            return _json_resp(200, MR_WITH_REFS)
        fb_posts.append(req.payload)
        if "position" in req.payload:
            return _json_resp(400, {"message": "line_code must be a valid line code"})
        return _json_resp(201, {"id": "disc_fb_1", "notes": [{"id": 602}]})

    fb = mrdiscussions.mr_comment(
        mr="62",
        body="Комментарий вне hunk",
        file="src/app/module.py",
        line=999,
        apply=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(fb_handler),
    )
    assert fb["ok"] is True
    assert fb["placement"] == "fallback-general"
    assert fb["discussion-id"] == "disc_fb_1"
    assert "line_code" in fb["fallback-reason"]
    assert "warning" in fb
    assert len(fb_posts) == 2
    assert fb_posts[1]["body"].startswith("**`src/app/module.py:999`**\n\n")

    # 3. HTTP 400 with --no-fallback -> refused without a second POST
    nf_posts = []

    def nf_handler(req):
        if req.method == "GET":
            return _json_resp(200, MR_WITH_REFS)
        nf_posts.append(req.payload)
        return _json_resp(400, {"message": "invalid position"})

    nf = mrdiscussions.mr_comment(
        mr="62",
        body="Комментарий",
        file="src/app/module.py",
        line=999,
        no_fallback=True,
        apply=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(nf_handler),
    )
    assert nf["ok"] is False
    assert len(nf_posts) == 1


def test_mr_comment_inline_missing_diff_refs():
    mr_no_refs = {**MR_OPEN}
    mr_no_refs.pop("diff_refs", None)
    transport = _FnTransport(lambda req: _json_resp(200, mr_no_refs))
    res = mrdiscussions.mr_comment(
        mr="62",
        body="Замечание",
        file="a.py",
        line=1,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(transport),
    )
    assert res["ok"] is False
    assert "diff_refs" in res["error"]


def test_mr_comment_reply_and_resolve():
    state = {"resolved": False}

    def handler(req):
        if req.method == "GET" and req.url.endswith("/merge_requests/62"):
            return _json_resp(200, MR_WITH_REFS)
        if req.method == "GET" and "/discussions/d_open" in req.url:
            return _json_resp(200, _disc("d_open", resolvable=True, resolved=state["resolved"]))
        if req.method == "GET" and "/discussions/d_note" in req.url:
            return _json_resp(200, _disc("d_note", resolvable=False, resolved=False))
        if req.method == "POST" and "/discussions/d_open/notes" in req.url:
            return _json_resp(201, {"id": 701, "body": req.payload["body"]})
        if req.method == "PUT" and "/discussions/d_open" in req.url:
            state["resolved"] = bool(req.payload["resolved"])
            return _json_resp(200, _disc("d_open", resolvable=True, resolved=state["resolved"]))
        return _json_resp(404, {"message": "not found"})

    # dry-run on non-resolvable discussion with --resolve -> refused before write
    bad = mrdiscussions.mr_comment(
        mr="62",
        body="Ответ",
        reply_to="d_note",
        resolve=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(handler),
    )
    assert bad["ok"] is False
    assert "resolvable" in bad["error"]

    # dry-run on open discussion with --resolve -> planned
    plan = mrdiscussions.mr_comment(
        mr="62",
        body="Исправлено в коммите",
        reply_to="d_open",
        resolve=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(handler),
    )
    assert plan["ok"] is True
    assert plan["status"] == "planned"
    assert plan["will-resolve"] is True
    assert state["resolved"] is False

    # apply -> POST + PUT + re-read (verified: True)
    done = mrdiscussions.mr_comment(
        mr="62",
        body="Исправлено в коммите",
        reply_to="d_open",
        resolve=True,
        apply=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(handler),
    )
    assert done["ok"] is True
    assert done["placement"] == "reply"
    assert done["note-id"] == 701
    assert done["resolved"] is True
    assert done["verified"] is True
    assert state["resolved"] is True


def test_mr_comment_reply_resolve_partial_failure():
    def handler(req):
        if req.method == "GET" and req.url.endswith("/merge_requests/62"):
            return _json_resp(200, MR_WITH_REFS)
        if req.method == "GET" and "/discussions/d_open" in req.url:
            return _json_resp(200, _disc("d_open", resolvable=True, resolved=False))
        if req.method == "POST" and "/discussions/d_open/notes" in req.url:
            return _json_resp(201, {"id": 702, "body": req.payload["body"]})
        if req.method == "PUT" and "/discussions/d_open" in req.url:
            return _json_resp(500, {"message": "boom"})
        return _json_resp(404, {})

    res = mrdiscussions.mr_comment(
        mr="62",
        body="Ответ",
        reply_to="d_open",
        resolve=True,
        apply=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(handler),
    )
    assert res["ok"] is False
    assert res["status"] == "partial"
    assert res["note-id"] == 702
    assert res["verified"] is False


# -- mr-discussion-resolve -------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"ids": ["d1"], "all_open": True},
        {"all_open": True, "reopen": True},
        {"mr": "10", "iid": "11", "all_open": True},
    ],
)
def test_mr_discussion_resolve_validation_before_network(kwargs):
    with pytest.raises(ConfigError):
        mrdiscussions.mr_discussion_resolve(profile=CONTOUR, project=PROJECT, **kwargs)


def test_mr_discussion_resolve_dry_run_apply_reopen_and_all_open():
    store = {
        "d_open1": _disc("d_open1", resolvable=True, resolved=False, body="Первое", path="a.py"),
        "d_open2": _disc("d_open2", resolvable=True, resolved=False, body="Второе", path="b.py"),
        "d_done": _disc("d_done", resolvable=True, resolved=True, body="Уже решено"),
        "d_note": _disc("d_note", resolvable=False, resolved=False, body="Общий итог"),
    }
    puts = []

    def handler(req):
        if req.method == "GET" and req.url.endswith("/merge_requests/62"):
            return _json_resp(200, MR_WITH_REFS)
        if req.method == "GET" and "/merge_requests/62/discussions" in req.url:
            return _json_resp(200, list(store.values()), headers={"X-Next-Page": ""})
        if req.method == "PUT" and "/merge_requests/62/discussions/" in req.url:
            did = req.url.rsplit("/", 1)[-1]
            puts.append((did, req.payload))
            store[did]["notes"][0]["resolved"] = bool(req.payload["resolved"])
            return _json_resp(200, store[did])
        return _json_resp(404, {})

    # 1. dry-run with unknown ID and plain note -> refused
    bad = mrdiscussions.mr_discussion_resolve(
        mr="62",
        ids=["d_open1", "d_note", "d_missing"],
        profile=CONTOUR,
        project=PROJECT,
        client=_client(handler),
    )
    assert bad["ok"] is False
    assert bad["status"] == "refused"
    assert bad["unknown-ids"] == ["d_missing"]
    assert len(bad["problems"]) == 2
    assert puts == []

    # 2. dry-run --all-open -> selects only the 2 open discussions, writes nothing
    plan = mrdiscussions.mr_discussion_resolve(
        mr="62",
        all_open=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(handler),
    )
    assert plan["ok"] is True
    assert plan["status"] == "planned"
    assert {item["id"] for item in plan["changes"]} == {"d_open1", "d_open2"}
    assert puts == []

    # 3. apply --all-open -> PUT + re-read (verified: True)
    applied = mrdiscussions.mr_discussion_resolve(
        mr="62",
        all_open=True,
        apply=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(handler),
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["verified"] is True
    assert {item["id"] for item in applied["changed"]} == {"d_open1", "d_open2"}
    assert applied["counts-after"]["open"] == 0
    assert applied["counts-after"]["resolved"] == 3

    # 4. Idempotent repeat -> unchanged, no extra PUTs
    puts.clear()
    again = mrdiscussions.mr_discussion_resolve(
        mr="62",
        ids="d_open1, d_done",
        apply=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(handler),
    )
    assert again["ok"] is True
    assert again["status"] == "unchanged"
    assert len(again["unchanged"]) == 2
    assert puts == []

    # 5. --reopen -> reopens d_open1
    reopened = mrdiscussions.mr_discussion_resolve(
        iid="62",
        ids=["d_open1"],
        reopen=True,
        apply=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(handler),
    )
    assert reopened["ok"] is True
    assert reopened["action"] == "reopen"
    assert reopened["verified"] is True
    assert reopened["counts-after"]["open"] == 1
    assert puts == [("d_open1", {"resolved": False})]


def test_mr_discussion_resolve_verification_mismatch_and_brief():
    # Server returns 200 on PUT, but status remains unchanged on re-read
    def handler(req):
        if req.method == "GET" and req.url.endswith("/merge_requests/62"):
            return _json_resp(200, MR_WITH_REFS)
        if req.method == "GET" and "/discussions" in req.url:
            return _json_resp(200, [_disc("d1", resolvable=True, resolved=False)], headers={"X-Next-Page": ""})
        if req.method == "PUT":
            return _json_resp(200, _disc("d1", resolvable=True, resolved=True))
        return _json_resp(404, {})

    res = mrdiscussions.mr_discussion_resolve(
        mr="62",
        ids=["d1"],
        apply=True,
        profile=CONTOUR,
        project=PROJECT,
        client=_client(handler),
    )
    assert res["ok"] is False
    assert res["verified"] is False
    assert res["status"] == "partial"

    rendered = brief.text(res, "mr-discussion-resolve")
    assert "mr-discussion-resolve" in rendered
    assert "проблема:" in rendered

    compact = brief.mr_discussion_resolve_answer(res, "mr-discussion-resolve")
    assert compact["verified"] is False
    assert compact["changed"][0]["id"] == "d1"


def test_cli_and_elemctl_surface_for_comment_and_resolve(monkeypatch):
    names = [spec.name for spec in commands.specs(mcp_only=True)]
    assert "mr-comment" in names
    assert "mr-discussion-resolve" in names

    parser = cli.build_parser()
    parsed_c = parser.parse_args([
        "mr-comment", "--iid", "5241", "--file", "a.py", "--line", "12", "--body", "text", "--apply"
    ])
    assert parsed_c.mr == "5241"
    assert parsed_c.file == "a.py"
    assert parsed_c.line == 12
    assert parsed_c.apply is True

    parsed_r = parser.parse_args([
        "mr-discussion-resolve", "5241", "--id", "d1", "--id", "d2", "--reopen", "--apply"
    ])
    assert parsed_r.mr == "5241"
    assert parsed_r.id == ["d1", "d2"]
    assert parsed_r.reopen is True
    assert parsed_r.apply is True

    # Verify MCP tool surface (compact response by default and full=True).
    from devflowctl import mcp_server

    fake_comment = {
        "ok": True,
        "mode": "apply",
        "action": "inline-discussion",
        "status": "posted",
        "placement": "inline",
        "discussion-id": "d_new",
        "note-id": 999,
        "url": "https://git.example.com/mr/62#note_999",
        "merge-request": {"iid": 62, "title": "T", "state": "opened", "url": "https://git.example.com/mr/62"},
        "body-source": "параметр --body",
        "body-preview": "Текст",
    }
    monkeypatch.setattr(commands.mrdiscussions, "mr_comment", lambda **k: dict(fake_comment))
    tool_fn = mcp_server._build_spec_tool(commands.MR_COMMENT)
    short = tool_fn(iid="62", body="Текст", apply=True)
    assert short["discussion-id"] == "d_new"
    assert "body-preview" not in short
    full_out = dict(tool_fn(iid="62", body="Текст", apply=True, full=True))
    full_out.pop("log", None)
    assert full_out == fake_comment

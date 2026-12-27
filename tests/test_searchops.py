"""Tests for search, reviewers, skip-ci, unassign, view, and download."""

from __future__ import annotations

import hashlib
import json
import subprocess
import urllib.parse

import pytest

from devflowctl import brief, cli, confluence, gitlab, jira, mrupdate, searchops, taskclose, taskstart
from devflowctl.errors import ConfigError
from devflowctl.httpjson import HttpResponse, JsonApi
from fixtures import (
    CONTOUR,
    FULL_CONTOUR,
    HEAD_SHA,
    ISSUE_FULL,
    ISSUE_NEW,
    MR_OPEN,
    MR_MERGED,
    PIPELINE_SUCCESS,
    JOB_OK,
    RouteTransport,
)


def make_repo(tmp_path, branch="feat/demo"):
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "master", str(origin)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    for key, value in (("user.name", "Tester"), ("user.email", "tester@example.test")):
        subprocess.run(["git", "-C", str(work), "config", key, value], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "base.txt"], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "master"], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    subprocess.run(["git", "-C", str(work), "checkout", "-b", branch], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    (work / "change.txt").write_text("change\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "change.txt"], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "work"], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    return work


def gitlab_api(transport):
    return JsonApi(base="https://git.example.com/api/v4", transport=transport)


def jira_api(transport):
    return JsonApi(base="https://issues.example.com/rest/api/2", transport=transport)


def conf_api(transport):
    return JsonApi(base="https://wiki.example.com/rest/api", transport=transport)


# -- mr-list -------------------------------------------------------


def test_mr_list_filters_and_compact_brief():
    raw_mrs = [
        {
            "iid": 601,
            "title": "Draft: WEB-401 Поиск MR",
            "state": "opened",
            "draft": True,
            "author": {"username": "alice", "name": "Иванов А."},
            "source_branch": "feat/mr-list",
            "target_branch": "master",
            "updated_at": "2026-12-10T10:00:00Z",
            "web_url": "https://git.example.com/acme/web/-/merge_requests/601",
        }
    ]
    transport = RouteTransport().add("GET", "/projects/acme%2Fweb/merge_requests", 200, raw_mrs)
    report = searchops.mr_list(
        state="opened",
        author="@alice",
        reviewer="alice",
        source_branch="feat/mr-list",
        target_branch="master",
        search="Поиск",
        draft="yes",
        limit=15,
        profile=CONTOUR,
        project="acme/web",
        client=gitlab_api(transport),
    )

    assert report["ok"] is True
    assert report["count"] == 1
    assert report["merge-requests"] == [
        {
            "iid": 601,
            "title": "Draft: WEB-401 Поиск MR",
            "state": "opened",
            "draft": True,
            "author": "alice",
            "source-branch": "feat/mr-list",
            "target-branch": "master",
            "updated-at": "2026-12-10T10:00:00Z",
            "web-url": "https://git.example.com/acme/web/-/merge_requests/601",
        }
    ]
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(transport.calls[0]["url"]).query)
    assert query["state"] == ["opened"]
    assert query["author_username"] == ["alice"]
    assert query["reviewer_username"] == ["alice"]
    assert query["source_branch"] == ["feat/mr-list"]
    assert query["target_branch"] == ["master"]
    assert query["search"] == ["Поиск"]
    assert query["wip"] == ["yes"]
    assert query["per_page"] == ["15"]

    summary_text = brief.text(report, "mr-list")
    assert "mr-list · ok" in summary_text and "!601 [opened] (Draft)" in summary_text
    compact = brief.mr_list_answer(report, "mr-list")
    assert compact["count"] == 1 and "project-source" not in compact


def test_mr_list_validates_arguments_before_network():
    with pytest.raises(ConfigError, match="--state"):
        searchops.mr_list(state="unknown", profile=CONTOUR, project="acme/web")
    with pytest.raises(ConfigError, match="--draft"):
        searchops.mr_list(draft="maybe", profile=CONTOUR, project="acme/web")
    with pytest.raises(ConfigError, match="--limit"):
        searchops.mr_list(limit=0, profile=CONTOUR, project="acme/web")


# -- --reviewer in mr-create and mr-update ----------------------------


def test_gitlab_resolve_user_handles_not_found_and_ambiguous():
    empty = RouteTransport().add("GET", "/users", 200, [])
    user, err = gitlab.resolve_user(gitlab_api(empty), "ghost")
    assert user is None and "не найден" in err

    ambig = RouteTransport().add(
        "GET", "/users", 200, [{"id": 1, "username": "alice"}, {"id": 2, "username": "ALICE"}]
    )
    user, err = gitlab.resolve_user(gitlab_api(ambig), "alice")
    assert user is None and "неоднозначен" in err


def test_mr_update_reviewer_dry_run_apply_and_verify():
    mr_before = {**MR_OPEN, "iid": 502, "reviewers": []}
    mr_after = {**MR_OPEN, "iid": 502, "reviewers": [{"id": 77, "username": "alice", "name": "Alice"}]}
    users_reply = [{"id": 77, "username": "alice", "name": "Alice"}]

    dry_transport = (
        RouteTransport()
        .add("GET", "/users", 200, users_reply)
        .add("GET", "/merge_requests/502", 200, mr_before)
    )
    dry = mrupdate.mr_update(
        profile=CONTOUR, project="4242", mr="502", reviewer="alice", client=gitlab_api(dry_transport)
    )
    assert dry["ok"] is True and dry["status"] == "planned"
    assert dry["reviewers"] == [{"id": 77, "username": "alice", "name": "Alice"}]
    assert dry["reviewer-change"] == {"from": [], "to": ["alice"]}
    assert not dry_transport.made("PUT", "")

    apply_transport = RouteTransport()
    apply_transport.add("GET", "/users", 200, users_reply)
    apply_transport.add("PUT", "/merge_requests/502", 200, mr_after)
    apply_transport.routes.append(["GET", "/merge_requests/502", [(200, mr_before), (200, mr_after)]])
    done = mrupdate.mr_update(
        profile=CONTOUR, project="4242", mr="502", reviewer="alice", apply=True, client=gitlab_api(apply_transport)
    )
    assert done["ok"] is True and done["status"] == "updated" and done["verified"] is True
    sent = json.loads([c for c in apply_transport.calls if c["method"] == "PUT" and "/merge_requests/502" in c["url"]][0]["data"])
    assert sent == {"reviewer_ids": [77]}
    compact = brief.mr_update_answer(done, "mr-update")
    assert compact["reviewer-change"] == {"from": [], "to": ["alice"]}


def test_mr_update_reviewer_detects_reread_mismatch():
    mr_before = {**MR_OPEN, "iid": 502, "reviewers": []}
    transport = (
        RouteTransport()
        .add("GET", "/users", 200, [{"id": 77, "username": "alice", "name": "Alice"}])
        .add("PUT", "/merge_requests/502", 200, mr_before)
        .add("GET", "/merge_requests/502", 200, mr_before)
    )
    res = mrupdate.mr_update(
        profile=CONTOUR, project="4242", mr="502", reviewer="alice", apply=True, client=gitlab_api(transport)
    )
    assert res["ok"] is False and res["status"] == "mismatch" and res["verified"] is False


def test_mr_create_with_reviewer_dry_run_and_apply(tmp_path):
    repo = make_repo(tmp_path, branch="feat/rev-test")
    created_mr = {
        **MR_OPEN,
        "iid": 610,
        "source_branch": "feat/rev-test",
        "target_branch": "master",
        "title": "Новая ветка",
        "reviewers": [{"id": 77, "username": "alice", "name": "Alice"}],
    }
    dry_transport = (
        RouteTransport()
        .add("GET", "/users", 200, [{"id": 77, "username": "alice", "name": "Alice"}])
        .add("GET", "/merge_requests", 200, [])
    )
    dry = taskclose.mr_create(
        "feat/rev-test",
        profile=CONTOUR,
        repo=str(repo),
        project="4242",
        target="master",
        title="Новая ветка",
        reviewer="alice",
        step="mr",
        gitlab_client=gitlab_api(dry_transport),
    )
    assert dry["ok"] is True
    mr_dry = next(s for s in dry["steps"] if s["step"] == "mr")
    assert mr_dry["reviewers"] == [{"id": 77, "username": "alice", "name": "Alice"}]
    assert "alice" in mr_dry["message"]

    apply_transport = (
        RouteTransport()
        .add("GET", "/users", 200, [{"id": 77, "username": "alice", "name": "Alice"}])
        .add("GET", "/merge_requests/610", 200, created_mr)
        .add("GET", "/merge_requests", 200, [])
        .add("POST", "/merge_requests", 201, created_mr)
    )
    applied = taskclose.mr_create(
        "feat/rev-test",
        profile=CONTOUR,
        repo=str(repo),
        project="4242",
        target="master",
        title="Новая ветка",
        reviewer="alice",
        step="mr",
        apply=True,
        gitlab_client=gitlab_api(apply_transport),
    )
    mr_done = next(s for s in applied["steps"] if s["step"] == "mr")
    assert applied["ok"] is True and mr_done["verified"] is True
    sent = json.loads([c for c in apply_transport.calls if c["method"] == "POST" and "/merge_requests" in c["url"]][0]["data"])
    assert sent["reviewer_ids"] == [77]


# -- --skip-ci when merging an MR -------------------------------------


def test_skip_ci_merge_message_is_idempotent():
    msg = gitlab.skip_ci_merge_message({"iid": 12, "source_branch": "feat/a", "target_branch": "master", "title": "Fix"})
    assert msg.endswith("[skip ci]")
    assert gitlab.skip_ci_merge_message(None, msg) == msg
    assert gitlab.skip_ci_merge_message(None, "Merge [ci skip]") == "Merge [ci skip]"


def test_mr_merge_skip_ci_in_dry_run_and_apply(tmp_path):
    repo = make_repo(tmp_path, branch="feat/skip-test")
    head_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    , stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, encoding="utf-8").strip()
    mr_ready = {
        **MR_OPEN,
        "iid": 620,
        "source_branch": "feat/skip-test",
        "target_branch": "master",
        "sha": head_sha,
        "detailed_merge_status": "mergeable",
        "head_pipeline": {**PIPELINE_SUCCESS, "sha": head_sha},
    }
    mr_merged = {**MR_MERGED, "iid": 620, "merge_commit_sha": head_sha}

    pid = PIPELINE_SUCCESS["id"]
    dry_transport = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Fskip-test", 200, {"commit": {"id": head_sha}})
        .add("GET", "/merge_requests/620", 200, mr_ready)
        .add("GET", "/merge_requests", 200, [mr_ready])
        .add("GET", f"/pipelines/{pid}/jobs", 200, [JOB_OK])
    )
    dry = taskclose.mr_create(
        "feat/skip-test",
        profile=CONTOUR,
        repo=str(repo),
        project="4242",
        target="master",
        step="merge",
        merge=True,
        skip_ci=True,
        gitlab_client=gitlab_api(dry_transport),
    )
    step = next(s for s in dry["steps"] if s["step"] == "merge")
    assert step["skip-ci"] is True
    assert step["merge-commit-message"].endswith("[skip ci]")
    assert "[skip ci]" in step["message"]

    # Simulate origin/master already containing the commit to test skipping the target-pipeline
    # wait
    subprocess.run(["git", "-C", str(repo), "push", "origin", "HEAD:master"], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    apply_transport = (
        RouteTransport()
        .add("GET", "/repository/branches/feat%2Fskip-test", 200, {"commit": {"id": head_sha}})
        .add("GET", "/merge_requests/620", 200, mr_ready)
        .add("GET", "/merge_requests", 200, [mr_ready])
        .add("GET", f"/pipelines/{pid}/jobs", 200, [JOB_OK])
        .add("PUT", "/merge_requests/620/merge", 200, mr_merged)
    )
    applied = taskclose.mr_create(
        "feat/skip-test",
        profile=CONTOUR,
        repo=str(repo),
        project="4242",
        target="master",
        step="merge",
        merge=True,
        apply=True,
        force=True,
        skip_ci=True,
        gitlab_client=gitlab_api(apply_transport),
    )
    merge_step = next(s for s in applied["steps"] if s["step"] == "merge")
    assert merge_step["skip-ci"] is True
    assert merge_step["status"] == "ok"
    assert merge_step["post-check"] == {"ok": True, "skipped": "skip-ci"}
    puts = [c for c in apply_transport.calls if c["method"] == "PUT" and "/merge" in c["url"]]
    assert len(puts) == 1
    sent_payload = json.loads(puts[0]["data"])
    assert sent_payload["merge_commit_message"].endswith("[skip ci]")
    assert "[skip ci]" in merge_step["message"]
    assert "[skip ci]" in brief.text(applied, "mr-create")


# -- issue-search, --unassign, issue.id --------------------------


def test_issue_search_jql_pagination_and_brief():
    payload = {
        "startAt": 0,
        "maxResults": 20,
        "total": 42,
        "issues": [
            {
                "id": "10501",
                "key": "WEB-401",
                "fields": {
                    "summary": "Поиск по JQL",
                    "status": {"name": "В работе"},
                    "issuetype": {"name": "Задача"},
                    "assignee": {"name": "alice", "displayName": "Иванов А."},
                    "priority": {"name": "Средний"},
                    "updated": "2026-12-10T09:00:00.000+0300",
                },
            }
        ],
    }
    transport = RouteTransport().add("GET", "/rest/api/2/search", 200, payload)
    report = searchops.issue_search(
        "project = WEB ORDER BY updated DESC",
        limit=20,
        start=0,
        client=jira_api(transport),
    )

    assert report["ok"] is True
    assert report["total"] == 42 and report["shown"] == 1 and report["truncated"] is True
    assert report["issues"][0]["id"] == "10501"
    assert report["issues"][0]["key"] == "WEB-401"
    assert report["issues"][0]["assignee"] == "alice"
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(transport.calls[0]["url"]).query)
    assert query["jql"] == ["project = WEB ORDER BY updated DESC"]
    assert query["maxResults"] == ["20"] and query["startAt"] == ["0"]
    assert query["fields"] == [jira.SEARCH_FIELDS]

    text = brief.text(report, "issue-search")
    assert "показано 1 из 42" in text and "WEB-401 [В работе]" in text
    compact = brief.issue_search_answer(report, "issue-search")
    assert compact["total"] == 42 and compact["issues"][0]["id"] == "10501"


def test_issue_search_validates_jql_before_network():
    with pytest.raises(ConfigError, match="--jql"):
        searchops.issue_search("   ")
    with pytest.raises(ConfigError, match="--limit"):
        searchops.issue_search("project = WEB", limit=0)
    with pytest.raises(ConfigError, match="--max-results"):
        searchops.issue_search("project = WEB", max_results=0)
    with pytest.raises(ConfigError, match="max_results=5"):
        searchops.issue_search("project = WEB", limit=20, max_results=5)
    with pytest.raises(ConfigError, match="--start"):
        searchops.issue_search("project = WEB", start=-1)

    transport = RouteTransport().add(
        "GET", "/rest/api/2/search", 200, {"startAt": 0, "maxResults": 5, "total": 0, "issues": []}
    )
    report = searchops.issue_search("project = WEB", max_results=5, client=jira_api(transport))
    assert report["ok"] is True
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(transport.calls[0]["url"]).query)
    assert query["maxResults"] == ["5"]


def test_issue_update_unassign_dry_run_apply_and_validation():
    with pytest.raises(ConfigError, match="--unassign"):
        taskstart.issue_update("WEB-35", assignee="alice", unassign=True)

    assigned = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"], "assignee": {"name": "alice"}}}
    unassigned = {**ISSUE_NEW, "fields": {**ISSUE_NEW["fields"], "assignee": None}}

    dry_transport = (
        RouteTransport()
        .add("GET", "/editmeta", 200, {"fields": {}})
        .add("GET", "/issue/WEB-35", 200, assigned)
    )
    dry = taskstart.issue_update("WEB-35", profile=FULL_CONTOUR, unassign=True, client=jira_api(dry_transport))
    assert dry["ok"] is True and dry["status"] == "planned"
    assert dry["changes"] == {"assignee": None}
    assert not dry_transport.made("PUT", "")

    apply_transport = RouteTransport()
    apply_transport.add("GET", "/editmeta", 200, {"fields": {}})
    apply_transport.add("PUT", "/issue/WEB-35/assignee", 204, None)
    apply_transport.routes.append(["GET", "/issue/WEB-35", [(200, assigned), (200, unassigned)]])
    done = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, unassign=True, apply=True, client=jira_api(apply_transport)
    )
    assert done["ok"] is True and done["status"] == "updated"
    assert done["assignee"] == {"login": None, "how": "assign-endpoint", "stored": None}
    puts = [c for c in apply_transport.calls if c["method"] == "PUT" and "/assignee" in c["url"]]
    assert len(puts) == 1 and json.loads(puts[0]["data"]) == {"name": None}


def test_issue_get_and_issue_card_include_numeric_id():
    with_id = {**ISSUE_FULL, "id": "198765"}
    assert jira.issue_card(with_id)["id"] == "198765"
    transport = (
        RouteTransport()
        .add("GET", "/rest/api/2/issue/WEB-236/remotelink", 200, [])
        .add("GET", "/rest/api/2/issue/WEB-236", 200, with_id)
    )
    report = taskstart.issue_get("WEB-236", client=jira_api(transport))
    assert report["ok"] is True and report["id"] == "198765"
    assert brief.issue_answer(report, "issue-get")["id"] == "198765"


# -- confluence-search, --view, --download -----------------------


def test_confluence_build_cql_and_search_brief():
    built = confluence.build_cql(title='Отчет "2.0"', text="path\\to", space="DOCS")
    assert built == 'type = "page" AND space = "DOCS" AND title ~ "Отчет \\"2.0\\"" AND text ~ "path\\\\to"'
    with pytest.raises(ConfigError, match="не задан фильтр"):
        confluence.build_cql()
    with pytest.raises(ConfigError, match="не одновременно"):
        confluence.build_cql(cql='space = "A"', title="B")

    payload = {
        "start": 0,
        "limit": 20,
        "size": 1,
        "totalSize": 3,
        "_links": {"base": "https://wiki.example.com"},
        "results": [
            {
                "id": "200055",
                "type": "page",
                "title": "Релиз 2026.3",
                "space": {"key": "DOCS"},
                "version": {"number": 3},
                "_links": {"webui": "/pages/viewpage.action?pageId=200055"},
            }
        ],
    }
    transport = RouteTransport().add("GET", "/rest/api/content/search", 200, payload)
    report = searchops.confluence_search(title="Релиз", space="DOCS", client=conf_api(transport))
    assert report["ok"] is True and report["total"] == 3 and report["shown"] == 1 and report["truncated"] is True
    assert report["results"] == [
        {
            "id": "200055",
            "title": "Релиз 2026.3",
            "space": "DOCS",
            "type": "page",
            "version": 3,
            "url": "https://wiki.example.com/pages/viewpage.action?pageId=200055",
        }
    ]
    text = brief.text(report, "confluence-search")
    assert "показано 1 из 3" in text and "200055 [DOCS] Релиз 2026.3 (v3)" in text
    assert brief.confluence_search_answer(report, "confluence-search")["shown"] == 1


def test_confluence_get_view_requests_body_view_and_saves(tmp_path):
    html_view = "<h1>Диаграмма</h1><p><img src=\"diagram.svg\" /></p>" + ("x" * 1200)
    page_data = {
        "id": "200055",
        "title": "Релиз 2026.3",
        "space": {"key": "DOCS"},
        "version": {"number": 3},
        "ancestors": [{"id": "200010"}],
        "body": {"view": {"value": html_view, "representation": "view"}},
        "_links": {"base": "https://wiki.example.com", "webui": "/pages/viewpage.action?pageId=200055"},
    }
    transport = RouteTransport().add("GET", "/rest/api/content/200055", 200, page_data)
    report = taskclose.page_export("200055", view=True, client=conf_api(transport))
    assert report["ok"] is True and report["representation"] == "view"
    assert report["view-truncated"] is True and len(report["view"]) == 1000
    assert report["headings"] == [{"level": 1, "text": "Диаграмма"}]
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(transport.calls[0]["url"]).query)
    assert "body.view" in query["expand"][0]
    compact = brief.page_answer(report, "confluence-get")
    assert compact["representation"] == "view" and compact["view-truncated"] is True

    out_file = tmp_path / "page.html"
    report_out = taskclose.page_export("200055", view=True, out=str(out_file), client=conf_api(transport))
    assert out_file.read_text(encoding="utf-8") == html_view
    assert "view" not in report_out and report_out["out"] == str(out_file.resolve())


def test_confluence_attach_download_single_all_and_path_traversal(tmp_path):
    png_bytes = b"\x89PNG\r\n\x1a\nfake-image"
    svg_bytes = b"<svg>ok</svg>"

    class BinaryRouteTransport(RouteTransport):
        def request(self, method, url, headers=None, data=None, timeout=None):
            if "/download/attachments/150/schema.svg" in url:
                self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "data": data})
                return HttpResponse(200, {}, svg_bytes)
            if "/download/attachments/150/screen.png" in url:
                self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "data": data})
                return HttpResponse(200, {}, png_bytes)
            return super().request(method, url, headers=headers, data=data, timeout=timeout)

    page_payload = {
        "id": "150",
        "title": "Документ",
        "space": {"key": "DOCS"},
        "version": {"number": 2},
        "_links": {"base": "https://wiki.example.com", "webui": "/pages/viewpage.action?pageId=150"},
    }
    attachments_payload = {
        "_links": {"base": "https://wiki.example.com"},
        "results": [
            {
                "id": "att1",
                "title": "screen.png",
                "version": {"number": 2},
                "extensions": {"fileSize": len(png_bytes), "mediaType": "image/png"},
                "_links": {"download": "/download/attachments/150/screen.png?version=2"},
            },
            {
                "id": "att2",
                "title": "schema.svg",
                "version": {"number": 1},
                "extensions": {"fileSize": len(svg_bytes), "mediaType": "image/svg+xml"},
                "_links": {"download": "/download/attachments/150/schema.svg?version=1"},
            },
        ],
    }
    transport = (
        BinaryRouteTransport()
        .add("GET", "/content/150/child/attachment", 200, attachments_payload)
        .add("GET", "/content/150", 200, page_payload)
    )

    # Download a single file by name without --apply
    single_out = tmp_path / "downloaded.png"
    res = taskclose.page_attach(
        "150", download=["screen.png"], out=str(single_out), profile=CONTOUR, client=conf_api(transport)
    )
    assert res["ok"] is True and res["action"] == "download" and res["apply"] is False
    assert single_out.read_bytes() == png_bytes
    assert res["downloaded"][0]["size"] == len(png_bytes)
    assert res["downloaded"][0]["sha256"] == hashlib.sha256(png_bytes).hexdigest()
    assert "скачивание" in brief.text(res, "confluence-attach")
    assert brief.attach_answer(res, "confluence-attach")["downloaded"][0]["sha256"] == res["downloaded"][0]["sha256"]

    # Download all attachments into a directory
    all_dir = tmp_path / "all_att"
    res_all = taskclose.page_attach(
        "150", download_all=True, out=str(all_dir), profile=CONTOUR, client=conf_api(transport)
    )
    assert res_all["ok"] is True and len(res_all["downloaded"]) == 2
    assert (all_dir / "screen.png").read_bytes() == png_bytes
    assert (all_dir / "schema.svg").read_bytes() == svg_bytes

    # Path traversal protection in attachment filenames
    evil_payload = {
        "_links": {"base": "https://wiki.example.com"},
        "results": [
            {
                "id": "att_evil",
                "title": "../evil.txt",
                "version": {"number": 1},
                "extensions": {"fileSize": 5},
                "_links": {"download": "/download/attachments/150/evil"},
            }
        ],
    }
    evil_transport = (
        BinaryRouteTransport()
        .add("GET", "/content/150/child/attachment", 200, evil_payload)
        .add("GET", "/content/150", 200, page_payload)
    )
    evil_dir = tmp_path / "safe_dir"
    evil_res = taskclose.page_attach(
        "150", download_all=True, out=str(evil_dir), profile=CONTOUR, client=conf_api(evil_transport)
    )
    assert evil_res["ok"] is False and evil_res["failed"]
    assert "path traversal" in evil_res["failed"][0]["error"]
    assert not (tmp_path / "evil.txt").exists()


def test_cli_confluence_attach_download_routes_out_without_overwriting_file(monkeypatch, tmp_path, capsys):
    seen = {}

    def fake_attach(page_id, **kwargs):
        seen.update({"page_id": page_id, **kwargs})
        return {"ok": True, "action": "download", "page": page_id, "downloaded": []}

    monkeypatch.setattr(taskclose, "page_attach", fake_attach)
    dest = tmp_path / "img.png"
    rep = tmp_path / "report.json"
    code = cli.main([
        "confluence-attach", "150", "--download", "img.png", "--out", str(dest), "--report", str(rep), "--quiet"
    ])
    assert code == 0
    assert seen["out"] == str(dest) and seen["download"] == ["img.png"]
    assert not dest.exists()
    assert json.loads(rep.read_text(encoding="utf-8"))["ok"] is True


# -- Regression tests from code review ---------------------------------------------


def test_safe_attachment_filename_windows_reserved_and_forbidden_chars():
    assert searchops._safe_attachment_filename("CON") == "_CON"
    assert searchops._safe_attachment_filename("NUL.txt") == "_NUL.txt"
    assert searchops._safe_attachment_filename("CON.tar.gz") == "_CON.tar.gz"
    assert searchops._safe_attachment_filename("COM1 .txt") == "_COM1 .txt"
    assert searchops._safe_attachment_filename("lpt9.png") == "_lpt9.png"
    assert searchops._safe_attachment_filename("normal.png") == "normal.png"
    for bad in ('a<b.txt', 'a>b.txt', 'a"b.txt', 'a|b.txt', 'a?b.txt', 'a*b.txt'):
        with pytest.raises(ConfigError, match="запрещенные символы"):
            searchops._safe_attachment_filename(bad)


def test_download_page_attachments_catches_write_oserror_and_continues(tmp_path, monkeypatch):
    from pathlib import Path

    page_payload = {
        "id": "150",
        "title": "Документ",
        "space": {"key": "DOCS"},
        "version": {"number": 1},
        "_links": {"base": "https://wiki.example.com", "webui": "/pages/viewpage.action?pageId=150"},
    }
    attachments_payload = {
        "_links": {"base": "https://wiki.example.com"},
        "results": [
            {
                "id": "att1",
                "title": "fail.bin",
                "version": {"number": 1},
                "extensions": {"fileSize": 3},
                "_links": {"download": "/download/attachments/150/fail.bin"},
            },
            {
                "id": "att2",
                "title": "NUL.txt",
                "version": {"number": 1},
                "extensions": {"fileSize": 2},
                "_links": {"download": "/download/attachments/150/NUL.txt"},
            },
        ],
    }

    class BinTransport(RouteTransport):
        def request(self, method, url, headers=None, data=None, timeout=None):
            if "/download/attachments/150/" in url:
                return HttpResponse(200, {}, b"ok")
            return super().request(method, url, headers=headers, data=data, timeout=timeout)

    transport = (
        BinTransport()
        .add("GET", "/content/150/child/attachment", 200, attachments_payload)
        .add("GET", "/content/150", 200, page_payload)
    )
    orig_write = Path.write_bytes

    def flaky_write(self, data):
        if self.name == "fail.bin":
            raise PermissionError("disk read-only")
        return orig_write(self, data)

    monkeypatch.setattr(Path, "write_bytes", flaky_write)
    out_dir = tmp_path / "dl"
    res = taskclose.page_attach(
        "150", download_all=True, out=str(out_dir), profile=CONTOUR, client=conf_api(transport)
    )
    assert res["ok"] is False
    assert len(res["failed"]) == 1 and res["failed"][0]["name"] == "fail.bin"
    assert "disk read-only" in res["failed"][0]["error"]
    assert len(res["downloaded"]) == 1 and res["downloaded"][0]["name"] == "NUL.txt"
    assert (out_dir / "_NUL.txt").read_bytes() == b"ok"


def test_confluence_download_attachment_scheme_netloc_and_context_path():
    calls = []

    class CaptureTransport(RouteTransport):
        def request(self, method, url, headers=None, data=None, timeout=None):
            calls.append(url)
            return HttpResponse(200, {}, b"data")

    client = JsonApi(base="https://wiki.example.com/wiki/rest/api", transport=CaptureTransport())
    # Host case change + /wiki context path must not duplicate /wiki
    body, reply = confluence.download_attachment(
        client,
        "150",
        {"title": "a.png", "url": "https://WIKI.EXAMPLE.COM/wiki/download/attachments/150/a.png?v=1"},
    )
    assert body == b"data" and reply.ok
    assert calls[-1] == "https://wiki.example.com/wiki/download/attachments/150/a.png?v=1"

    # https -> http scheme downgrade and file:// are rejected before making a request
    with pytest.raises(ConfigError, match="другой сервер"):
        confluence.download_attachment(
            client, "150", {"title": "a.png", "url": "http://wiki.example.com/wiki/download/a.png"}
        )
    with pytest.raises(ConfigError, match="другой сервер"):
        confluence.download_attachment(
            client, "150", {"title": "a.png", "url": "file:///etc/passwd"}
        )


def test_merge_already_merged_skip_ci_skips_target_pipeline(tmp_path):
    repo = make_repo(tmp_path, branch="feat/merged-skip")
    head_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    , stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, encoding="utf-8").strip()
    subprocess.run(["git", "-C", str(repo), "push", "origin", "HEAD:master"], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    mr_done = {
        **MR_MERGED,
        "iid": 621,
        "source_branch": "feat/merged-skip",
        "target_branch": "master",
        "sha": head_sha,
        "merge_commit_sha": head_sha,
    }
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests/621", 200, mr_done)
        .add("GET", "/merge_requests", 200, [mr_done])
    )
    applied = taskclose.mr_create(
        "feat/merged-skip",
        profile=CONTOUR,
        repo=str(repo),
        project="4242",
        target="master",
        step="merge",
        merge=True,
        apply=True,
        force=True,
        skip_ci=True,
        gitlab_client=gitlab_api(transport),
    )
    merge_step = next(s for s in applied["steps"] if s["step"] == "merge")
    assert merge_step["status"] == "done"
    assert merge_step["post-check"] == {"ok": True, "skipped": "skip-ci"}
    assert not any("/pipelines" in c["url"] for c in transport.calls)


def test_merge_draft_with_skip_ci_recomputes_message_after_undraft(tmp_path):
    repo = make_repo(tmp_path, branch="feat/draft-skip")
    head_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    , stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, encoding="utf-8").strip()
    subprocess.run(["git", "-C", str(repo), "push", "origin", "HEAD:master"], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    mr_draft = {
        **MR_OPEN,
        "iid": 622,
        "title": "Draft: WEB-10 Чистый заголовок",
        "draft": True,
        "source_branch": "feat/draft-skip",
        "target_branch": "master",
        "sha": head_sha,
        "detailed_merge_status": "draft_status",
        "head_pipeline": {**PIPELINE_SUCCESS, "sha": head_sha},
    }
    mr_undrafted = {
        **mr_draft,
        "title": "WEB-10 Чистый заголовок",
        "draft": False,
        "detailed_merge_status": "mergeable",
    }
    mr_merged = {**MR_MERGED, "iid": 622, "title": "WEB-10 Чистый заголовок", "merge_commit_sha": head_sha}
    pid = PIPELINE_SUCCESS["id"]
    state = {"undrafted": False}

    class DraftTransport(RouteTransport):
        def request(self, method, url, headers=None, data=None, timeout=None):
            if method == "PUT" and url.endswith("/merge_requests/622"):
                self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "data": data})
                state["undrafted"] = True
                return HttpResponse(200, {}, json.dumps(mr_undrafted).encode("utf-8"))
            if method == "GET" and url.endswith("/merge_requests/622"):
                self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "data": data})
                current = mr_undrafted if state["undrafted"] else mr_draft
                return HttpResponse(200, {}, json.dumps(current).encode("utf-8"))
            return super().request(method, url, headers=headers, data=data, timeout=timeout)

    transport = (
        DraftTransport()
        .add("GET", "/repository/branches/feat%2Fdraft-skip", 200, {"commit": {"id": head_sha}})
        .add("GET", "/merge_requests", 200, [mr_draft])
        .add("GET", f"/pipelines/{pid}/jobs", 200, [JOB_OK])
        .add("PUT", "/merge_requests/622/merge", 200, mr_merged)
    )
    applied = taskclose.mr_create(
        "feat/draft-skip",
        profile=CONTOUR,
        repo=str(repo),
        project="4242",
        target="master",
        step="merge",
        merge=True,
        ready=True,
        apply=True,
        force=True,
        skip_ci=True,
        gitlab_client=gitlab_api(transport),
    )
    merge_step = next(s for s in applied["steps"] if s["step"] == "merge")
    assert merge_step["status"] == "ok"
    assert "Draft:" not in merge_step["merge-commit-message"]
    assert merge_step["merge-commit-message"].endswith("[skip ci]")
    puts = [c for c in transport.calls if c["method"] == "PUT" and "/merge_requests/622/merge" in c["url"]]
    assert "Draft:" not in json.loads(puts[0]["data"])["merge_commit_message"]


def test_resolve_reviewers_rejects_punctuation_only_spec():
    client = gitlab_api(RouteTransport())
    assert gitlab.resolve_reviewers(client, "") == ([], "")
    assert gitlab.resolve_reviewers(client, "   ") == ([], "")
    for bad in (",", "@", " , @ ; "):
        users, err = gitlab.resolve_reviewers(client, bad)
        assert users == [] and err


def test_cli_confluence_attach_blank_download_and_empty_out_keeps_explicit_report(monkeypatch, tmp_path):
    seen = {}

    def fake_attach(page_id, **kwargs):
        seen.clear()
        seen.update({"page_id": page_id, **kwargs})
        return {"ok": True, "action": "download", "page": page_id, "downloaded": []}

    monkeypatch.setattr(taskclose, "page_attach", fake_attach)
    # --download "   " does not hijack --out (it remains an alias for --report)
    rep1 = tmp_path / "rep1.json"
    assert cli.main(["confluence-attach", "150", "--download", "   ", "--out", str(rep1), "--quiet"]) == 0
    assert seen["out"] == "" and rep1.exists()

    # --download img.png --report rep2 --out "" saves _explicit_report in rep2
    rep2 = tmp_path / "rep2.json"
    assert cli.main([
        "confluence-attach", "150", "--download", "img.png", "--report", str(rep2), "--out", "", "--quiet"
    ]) == 0
    assert seen["out"] == "" and json.loads(rep2.read_text(encoding="utf-8"))["ok"] is True


def test_confluence_get_view_conflicts_with_format_and_diff_version():
    client = conf_api(RouteTransport())
    with pytest.raises(ConfigError, match="--view"):
        taskclose.page_export("150", view=True, format="markdown", client=client)
    with pytest.raises(ConfigError, match="--view"):
        taskclose.page_export("150", view=True, diff_version=1, client=client)


def test_mr_update_title_and_reviewer_together():
    alice = {"id": 42, "username": "alice", "name": "Alice"}
    mr_before = {
        **MR_OPEN,
        "iid": 540,
        "title": "WEB-10 Старый",
        "draft": False,
        "reviewers": [],
        "source_branch": "feat/WEB-10",
    }
    mr_after = {**mr_before, "title": "WEB-10 Новый", "reviewers": [alice]}
    state = {"updated": False}

    class UpdateTransport(RouteTransport):
        def request(self, method, url, headers=None, data=None, timeout=None):
            if method == "PUT" and url.endswith("/merge_requests/540"):
                self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "data": data})
                state["updated"] = True
                return HttpResponse(200, {}, json.dumps(mr_after).encode("utf-8"))
            if method == "GET" and url.endswith("/merge_requests/540"):
                self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "data": data})
                return HttpResponse(200, {}, json.dumps(mr_after if state["updated"] else mr_before).encode("utf-8"))
            return super().request(method, url, headers=headers, data=data, timeout=timeout)

    transport = UpdateTransport().add("GET", "/users", 200, [alice])
    res = mrupdate.mr_update(
        profile=CONTOUR,
        mr="540",
        title="WEB-10 Новый",
        reviewer="alice",
        apply=True,
        project="4242",
        client=gitlab_api(transport),
    )
    assert res["ok"] is True and res["verified"] is True
    assert res["title-change"] == {"from": "WEB-10 Старый", "to": "WEB-10 Новый"}
    assert res["reviewer-change"] == {"from": [], "to": ["alice"]}
    compact = brief.mr_update_answer(res, "mr-update")
    assert compact["title-change"] == res["title-change"]
    assert compact["reviewer-change"] == res["reviewer-change"]

"""Editing an existing MR via mr-update.

Unlike mr-create's mr step (which requires a local checkout, merges the target branch, and
pushes), mr-update directly sends PUT merge_requests/<iid> and re-reads the MR to verify,
without touching git. It also handles clearing draft status (--ready) the same way.

Runs offline against recorded responses.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from devflowctl import mrupdate
from devflowctl.errors import ConfigError
from devflowctl.httpjson import JsonApi

from fixtures import BRANCH, CONTOUR, MR_MERGED, MR_OPEN, RouteTransport

PROJECT = "acme/web"
OLD_TEXT = "Что сделано.\r\n\r\nПодпись инструмента со ссылкой\r\n"
NEW_TEXT = "Что сделано.\n"
MERGED_OLD = {**MR_MERGED, "description": OLD_TEXT}
MERGED_NEW = {**MR_MERGED, "description": "Что сделано."}


def client(transport):
    return JsonApi(base="https://git.example.com/api/v4", transport=transport)


def update(transport, tmp_path, text=NEW_TEXT, **kwargs):
    """Command with stubbed GitLab: project is passed explicitly with no default clone directory.
    """
    path = tmp_path / "описание.md"
    path.write_text(text, encoding="utf-8")
    kwargs.setdefault("project", PROJECT)
    kwargs.setdefault("repo", str(tmp_path / "нет-такого-каталога"))
    return mrupdate.mr_update(
        profile=CONTOUR, client=client(transport), description_file=str(path), **kwargs
    )


def card_routes(before=MERGED_OLD, after=MERGED_NEW, put=(200, MERGED_NEW)):
    return (
        RouteTransport()
        .add("PUT", "/merge_requests/62", *put)
        .sequence("GET", "/merge_requests/62", [(200, before), (200, after)])
    )


def test_the_description_of_a_merged_mr_is_replaced_and_read_back(tmp_path):
    """MR is already merged, whereas the mr step leaves merged MRs untouched."""
    transport = card_routes()
    report = update(transport, tmp_path, mr="!62", apply=True)

    assert report["ok"] is True, report
    assert report["status"] == "updated" and report["verified"] is True
    assert report["merge-request"]["state"] == "merged"
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    assert len(puts) == 1
    # Only the description is sent; PUT does not overwrite title or other fields.
    assert json.loads(puts[0]["data"]) == {"description": NEW_TEXT}
    # Result reflects a fresh read: the MR was fetched twice, before and after writing.
    assert len([call for call in transport.calls if call["method"] == "GET"]) == 2
    assert MR_MERGED["web_url"] in report["message"]


def test_the_answer_names_the_title_and_the_project_of_the_mr(tmp_path):
    """MR IIDs can collide across projects, and omitting --project infers the project from the
    working directory. Reporting both title and project even in dry run catches running from
    the wrong directory before overwriting another project's MR.
    """
    planned = update(card_routes(), tmp_path, mr="62")
    done = update(card_routes(), tmp_path, mr="62", apply=True)

    for report in (planned, done):
        assert MR_MERGED["title"] in report["message"], report["message"]
        assert PROJECT in report["message"], report["message"]


def test_dry_run_names_the_change_and_writes_nothing(tmp_path):
    transport = card_routes()
    report = update(transport, tmp_path, mr="62")

    assert report["ok"] is True and report["mode"] == "dry-run"
    assert report["status"] == "planned" and report["needs"] == "--apply"
    assert "!62" in report["message"]
    # Shows the first changed hunk upfront so the user can verify the right file was picked.
    assert report["difference"] == {
        "line": 2, "was": ["", "Подпись инструмента со ссылкой"], "will-be": []
    }
    assert not transport.made("PUT", "/merge_requests/62")


def test_the_same_description_is_left_alone(tmp_path):
    """GitLab normalizes line endings to \\r\\n on storage: identical text is not rewritten."""
    same = {**MR_OPEN, "description": "Что сделано.\r\n"}
    transport = card_routes(before=same)
    report = update(transport, tmp_path, mr="62", apply=True)

    assert report["ok"] is True and report["status"] == "skip"
    assert not transport.made("PUT", "/merge_requests/62")


def test_a_description_stored_differently_is_a_mismatch(tmp_path):
    transport = card_routes(after=MERGED_OLD)
    report = update(transport, tmp_path, mr="62", apply=True)

    assert report["ok"] is False and report["status"] == "mismatch"
    assert report["verified"] is False and "!62" in report["error"]


def test_a_refused_write_is_explained(tmp_path):
    transport = card_routes(put=(403, {"message": "403 Forbidden"}))
    report = update(transport, tmp_path, mr="62", apply=True)

    assert report["ok"] is False and "403" in report["error"]


def test_the_mr_of_a_named_branch_is_found_without_a_number(tmp_path):
    """When a branch has both a merged MR and a new open MR, the open one is selected."""
    earlier = {**MERGED_OLD, "iid": 41}
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [earlier, {**MR_OPEN, "description": OLD_TEXT}])
        .add("GET", "/merge_requests/62", 200, {**MR_OPEN, "description": OLD_TEXT})
    )
    report = update(transport, tmp_path, source=BRANCH)

    assert report["ok"] is True and report["merge-request"]["iid"] == 62
    assert report["mr-source"] == f"MR ветки {BRANCH}"
    listing = [call["url"] for call in transport.calls if "/merge_requests?" in call["url"]][0]
    assert "target_branch" not in listing


def test_the_current_branch_of_the_clone_is_the_default(tmp_path):
    clone = tmp_path / "клон"
    subprocess.run(["git", "init", "-q", "-b", BRANCH, str(clone)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    subprocess.run(
        ["git", "-C", str(clone), "remote", "add", "origin", f"https://git.example.com/{PROJECT}.git"],
        check=True, capture_output=True,
     stdin=subprocess.DEVNULL)
    transport = (
        RouteTransport()
        .add("GET", "/merge_requests?", 200, [{**MR_OPEN, "description": OLD_TEXT}])
        .add("GET", "/merge_requests/62", 200, {**MR_OPEN, "description": OLD_TEXT})
    )
    report = update(transport, tmp_path, project="", repo=str(clone))

    assert report["ok"] is True and report["merge-request"]["iid"] == 62
    assert BRANCH in report["mr-source"] and "текущая ветка" in report["mr-source"]


def test_without_a_number_and_a_branch_the_command_asks_for_them(tmp_path):
    report = update(RouteTransport(), tmp_path)
    assert report["ok"] is False
    assert "--mr" in report["error"] and "--source" in report["error"]


def test_a_missing_mr_is_explained(tmp_path):
    transport = RouteTransport().add("GET", "/merge_requests/999", 404, {"message": "404 Not found"})
    report = update(transport, tmp_path, mr="999", apply=True)
    assert report["ok"] is False and "!999" in report["error"]
    assert not transport.made("PUT", "/merge_requests/999")


def test_one_description_goes_to_one_mr(tmp_path):
    report = update(RouteTransport(), tmp_path, mr="62,63")
    assert report["ok"] is False and "один MR" in report["error"]


def test_an_empty_file_is_refused_before_any_request(tmp_path):
    transport = RouteTransport()
    with pytest.raises(ConfigError) as error:
        update(transport, tmp_path, text="\n  \n", mr="62")
    assert "пуст" in str(error.value)
    assert transport.calls == []


# -- clear draft status without touching the branch ----------------------------
#
# When a draft MR passes its pipeline, mr-update --ready clears the draft flag via a direct PUT
# on the title without merging master or pushing a merge commit that would retrigger the
# pipeline.

TITLE = MR_OPEN["title"]
DRAFT = {**MR_OPEN, "title": f"Draft: {TITLE}", "draft": True, "detailed_merge_status": "draft_status"}
READY = {**MR_OPEN, "draft": False}


def undraft(transport, tmp_path, **kwargs):
    """mr-update --ready without a description file requires neither git nor a clone directory."""
    kwargs.setdefault("project", PROJECT)
    kwargs.setdefault("repo", str(tmp_path / "нет-такого-каталога"))
    return mrupdate.mr_update(profile=CONTOUR, client=client(transport), ready=True, **kwargs)


def draft_routes(before=DRAFT, after=READY, put=None):
    return (
        RouteTransport()
        .add("PUT", "/merge_requests/62", *(put or (200, after)))
        .sequence("GET", "/merge_requests/62", [(200, before), (200, after)])
    )


def test_ready_removes_only_the_draft_mark_and_touches_nothing_else(tmp_path):
    transport = draft_routes()
    report = undraft(transport, tmp_path, mr="62", apply=True)

    assert report["ok"] is True and report["status"] == "updated", report
    assert report["verified"] is True
    assert report["draft-change"] == {"from": True, "to": False}
    assert report["title-change"] == {"from": f"Draft: {TITLE}", "to": TITLE}
    assert report["merge-request"]["draft"] is False
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    # Only the title is sent without any marker: no description, merge, or anything else.
    assert len(puts) == 1 and json.loads(puts[0]["data"]) == {"title": TITLE}
    assert [call["method"] for call in transport.calls] == ["GET", "PUT", "GET"]
    assert "ветка не тронута" in report["message"] and "конвейер не перезапускался" in report["message"]


def test_a_dry_run_of_ready_names_the_new_title_and_writes_nothing(tmp_path):
    transport = draft_routes()
    report = undraft(transport, tmp_path, mr="!62")

    assert report["status"] == "planned" and report["needs"] == "--apply"
    assert f"\"Draft: {TITLE}\" -> \"{TITLE}\"" in report["message"]
    assert "ветку не трогает" in report["message"]
    assert not transport.made("PUT", "/merge_requests/62")


def test_ready_on_a_mr_that_is_no_draft_writes_nothing(tmp_path):
    transport = draft_routes(before=READY)
    report = undraft(transport, tmp_path, mr="62", apply=True)

    assert report["ok"] is True and report["status"] == "skip"
    assert "и так не черновик" in report["message"]
    assert not transport.made("PUT", "/merge_requests/62")


def test_ready_is_refused_for_a_merged_mr(tmp_path):
    transport = draft_routes(before={**MR_MERGED, "draft": True})
    report = undraft(transport, tmp_path, mr="62", apply=True)

    assert report["ok"] is False and "только у открытого" in report["error"]
    assert not transport.made("PUT", "/merge_requests/62")


def test_ready_and_a_description_go_in_one_write(tmp_path):
    transport = draft_routes(after={**READY, "description": "Что сделано."})
    report = update(transport, tmp_path, mr="62", ready=True, apply=True)

    assert report["status"] == "updated" and report["verified"] is True, report
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    assert len(puts) == 1
    assert json.loads(puts[0]["data"]) == {"title": TITLE, "description": NEW_TEXT}
    assert "пометка черновика снята и описание" in report["message"]


def test_a_server_that_keeps_the_mark_is_a_mismatch(tmp_path):
    stubborn = {**DRAFT, "title": TITLE}
    report = undraft(draft_routes(after=stubborn), tmp_path, mr="62", apply=True)

    assert report["ok"] is False and report["status"] == "mismatch"
    assert report["verified"] is False and "черновиком" in report["error"]


def test_a_title_that_is_nothing_but_the_mark_is_refused(tmp_path):
    transport = draft_routes(before={**DRAFT, "title": "Draft:"})
    report = undraft(transport, tmp_path, mr="62", apply=True)

    assert report["ok"] is False and "ничего не остаётся" in report["error"]
    assert not transport.made("PUT", "/merge_requests/62")


def test_without_a_file_and_without_ready_there_is_nothing_to_change(tmp_path):
    transport = RouteTransport()
    with pytest.raises(ConfigError) as error:
        mrupdate.mr_update(profile=CONTOUR, client=client(transport), mr="62", project=PROJECT)
    assert "--description-file" in str(error.value) and "--ready" in str(error.value)
    assert "--title" in str(error.value)
    assert transport.calls == []


# -- Changing MR title (--title) -----------------------------------------------------


def rename(transport, tmp_path, *, title, **kwargs):
    kwargs.setdefault("project", PROJECT)
    kwargs.setdefault("repo", str(tmp_path / "нет-такого-каталога"))
    return mrupdate.mr_update(profile=CONTOUR, client=client(transport), title=title, **kwargs)


@pytest.mark.parametrize("bad_title", ["", "   ", "\t\n"])
def test_empty_or_whitespace_title_is_refused_before_network(tmp_path, bad_title):
    transport = RouteTransport()
    with pytest.raises(ConfigError, match="--title"):
        rename(transport, tmp_path, mr="62", title=bad_title)
    assert transport.calls == []


def test_multiline_title_is_refused_before_network(tmp_path):
    transport = RouteTransport()
    with pytest.raises(ConfigError, match="одной строкой"):
        rename(transport, tmp_path, mr="62", title="Первая строка\nВторая строка")
    assert transport.calls == []


@pytest.mark.parametrize("draft_title", ["Draft: WEB-33 Тема", "[Draft] WEB-33 Тема", "(draft) WEB-33 Тема"])
def test_title_with_draft_prefix_and_ready_conflict_is_refused_before_network(tmp_path, draft_title):
    transport = RouteTransport()
    with pytest.raises(ConfigError, match="конфликт параметров"):
        rename(transport, tmp_path, mr="62", title=draft_title, ready=True)
    assert transport.calls == []


def test_title_dry_run_plans_change_and_writes_nothing(tmp_path):
    new_title = "WEB-33 Новый заголовок"
    transport = draft_routes(before=READY, after={**READY, "title": new_title})
    report = rename(transport, tmp_path, mr="62", title=new_title)

    assert report["ok"] is True and report["status"] == "planned"
    assert report["needs"] == "--apply"
    assert report["title-change"] == {"from": TITLE, "to": new_title}
    assert f"\"{TITLE}\" -> \"{new_title}\"" in report["message"]
    assert "ветку не трогает" in report["message"]
    assert not transport.made("PUT", "/merge_requests/62")


def test_title_apply_sends_put_and_verifies_by_reread(tmp_path):
    new_title = "WEB-33 Новый заголовок"
    after = {**MERGED_OLD, "title": new_title}
    transport = card_routes(before=MERGED_OLD, after=after, put=(200, after))
    report = rename(transport, tmp_path, mr="62", title=new_title, apply=True)

    assert report["ok"] is True and report["status"] == "updated" and report["verified"] is True
    assert report["title-change"] == {"from": MERGED_OLD["title"], "to": new_title}
    assert report["merge-request"]["title"] == new_title
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    assert len(puts) == 1 and json.loads(puts[0]["data"]) == {"title": new_title}
    assert [call["method"] for call in transport.calls] == ["GET", "PUT", "GET"]


def test_title_mismatch_on_reread_is_reported(tmp_path):
    new_title = "WEB-33 Новый заголовок"
    transport = draft_routes(before=READY, after=READY, put=(200, {**READY, "title": new_title}))
    report = rename(transport, tmp_path, mr="62", title=new_title, apply=True)

    assert report["ok"] is False and report["status"] == "mismatch"
    assert report["verified"] is False and "разошёлся" in report["error"]


def test_same_title_is_skipped_without_put(tmp_path):
    transport = draft_routes(before=READY)
    report = rename(transport, tmp_path, mr="62", title=TITLE, apply=True)

    assert report["ok"] is True and report["status"] == "skip"
    assert "уже совпадает" in report["message"]
    assert not transport.made("PUT", "/merge_requests/62")


def test_title_and_ready_together_rename_and_undraft_in_one_put(tmp_path):
    new_title = "WEB-33 Исправленный заголовок"
    after = {**READY, "title": new_title, "draft": False}
    transport = draft_routes(before=DRAFT, after=after, put=(200, after))
    report = rename(transport, tmp_path, mr="62", title=new_title, ready=True, apply=True)

    assert report["ok"] is True and report["status"] == "updated" and report["verified"] is True
    assert report["draft-change"] == {"from": True, "to": False}
    assert report["title-change"] == {"from": f"Draft: {TITLE}", "to": new_title}
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    assert len(puts) == 1 and json.loads(puts[0]["data"]) == {"title": new_title}


def test_title_and_ready_on_non_draft_still_renames_and_notes_ready_skip(tmp_path):
    new_title = "WEB-33 Новый заголовок"
    after = {**READY, "title": new_title, "draft": False}
    transport = draft_routes(before=READY, after=after, put=(200, after))
    report = rename(transport, tmp_path, mr="62", title=new_title, ready=True, apply=True)

    assert report["ok"] is True and report["status"] == "updated" and report["verified"] is True
    assert "draft-change" not in report
    assert report["title-change"] == {"from": TITLE, "to": new_title}
    assert "и так не черновик" in report["message"]


def test_title_and_description_go_in_one_put(tmp_path):
    new_title = "WEB-33 Новый заголовок"
    after = {**READY, "title": new_title, "description": "Что сделано."}
    transport = draft_routes(before={**READY, "description": OLD_TEXT}, after=after, put=(200, after))
    report = update(transport, tmp_path, mr="62", title=new_title, apply=True)

    assert report["ok"] is True and report["status"] == "updated" and report["verified"] is True
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    assert len(puts) == 1 and json.loads(puts[0]["data"]) == {
        "title": new_title,
        "description": NEW_TEXT,
    }


def test_cli_mr_update_without_title_updates_ready_and_reviewer_and_rejects_blank_title(
    tmp_path, monkeypatch, capsys
):
    """CLI mr-update passes title=None when --title is omitted, while rejecting explicit blank --title."""
    from devflowctl import cli, gitlab

    prof = tmp_path / "devflowctl.toml"
    prof.write_text(
        '[jira]\nbase = "https://issues.example.com"\n'
        '[gitlab]\nbase = "https://git.example.com"\n'
        '[confluence]\nbase = "https://wiki.example.com"\nspace = "DOCS"\n',
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setenv("GITLAB_TOKEN", "dummy-token")

    reviewer = {"id": 77, "username": "galr", "name": "Reviewer"}
    after = {**READY, "reviewers": [reviewer]}
    transport = (
        RouteTransport()
        .add("GET", "/users?username=galr", 200, [reviewer])
        .add("PUT", "/merge_requests/62", 200, after)
        .sequence("GET", "/merge_requests/62", [(200, DRAFT), (200, after)])
    )
    real_api = gitlab.api
    monkeypatch.setattr(
        gitlab,
        "api",
        lambda profile, base="", **kw: real_api(profile, base, transport=transport, **kw),
    )

    rc = cli.main([
        "mr-update",
        "62",
        "--profile", str(prof),
        "--project", PROJECT,
        "--ready",
        "--reviewer", "galr",
        "--apply",
        "--quiet",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["status"] == "updated"
    assert payload["draft-change"] == {"from": True, "to": False}
    assert payload["reviewer-change"] == {"from": [], "to": ["galr"]}
    puts = [call for call in transport.calls if call["method"] == "PUT"]
    assert len(puts) == 1
    assert json.loads(puts[0]["data"]) == {"title": TITLE, "reviewer_ids": [77]}

    for bad_title in ("", "   "):
        rc_bad = cli.main([
            "mr-update",
            "62",
            "--profile", str(prof),
            "--project", PROJECT,
            "--ready",
            "--title", bad_title,
            "--quiet",
        ])
        assert rc_bad == 1
        err_payload = json.loads(capsys.readouterr().err)
        assert err_payload["ok"] is False
        assert "новый заголовок MR пуст (--title)" in err_payload["error"]

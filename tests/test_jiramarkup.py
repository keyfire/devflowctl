"""Tests for Markdown to Jira Wiki Markup normalization and renderedFields checks."""

from __future__ import annotations

import json
import urllib.parse

import pytest

from devflowctl import brief, issueops, jira, jiramarkup, taskstart
from devflowctl.httpjson import JsonApi
from fixtures import (
    CREATEMETA_APP,
    CREATED_ISSUE,
    EDITMETA_WITH_DOCUMENT,
    FULL_CONTOUR,
    ISSUE_NEW,
    RouteTransport,
)


def _jira_client(transport, login="alice"):
    client = JsonApi(base="https://issues.example.com/rest/api/2", transport=transport)
    client.login = login
    return client


MIXED_MARKUP_SAMPLE = (
    "h3. 4. Классификация ошибок\n\n"
    "На прогоне вызов `PUT /a/adm/hs/dt/upload/{id}` получил `HTTP 404`.\n\n"
    "* В `HttpUploadClient` исправлена классификация:\n"
    "** любая ошибка на шаге `PUT` (включая `404`, `401`) считается временной;\n"
    "** на шаге `file_token/upload` ошибки повторяются.\n\n"
    "h3. 5. Уточнения\n\n"
    "* На nginx для `location ^~ /a/<имя>` обязательно `proxy_intercept_errors off;`.\n"
    "* Включены регламентные задания (`--scheduled-jobs-deny=off`).\n"
)


def test_mixed_markup_converts_and_escapes_inline_code():
    rep = jiramarkup.normalize_report(MIXED_MARKUP_SAMPLE)
    norm = rep["text"]
    assert rep["changed"] is True
    assert "`" not in norm
    assert "h3. 4. Классификация ошибок" in norm
    assert "{{PUT /a/adm/hs/dt/upload/&#123;id&#125;}}" in norm
    assert "{{HTTP 404}}" in norm
    assert "* В {{HttpUploadClient}} исправлена классификация:" in norm
    assert "** любая ошибка на шаге {{PUT}}" in norm
    assert "{{location &#94;&#126; /a/<имя>}}" in norm
    assert "{{&#45;&#45;scheduled-jobs-deny=off}}" in norm
    assert jiramarkup.normalize(norm) == norm


def test_fenced_and_jira_code_blocks_preserve_inner_content_and_map_languages():
    src = (
        "```json\n"
        "{\"url\": \"/upload/{id}\", \"--flag\": true, \"list\": [0]}\n"
        "```\n\n"
        "```toml\n"
        "name = \"example\"\n"
        "# *не жирный* `и не код`\n"
        "```\n\n"
        "```shell\n"
        "echo $HOME\n"
        "```\n\n"
        "```\n"
        "plain block with --flag and {id}\n"
        "```\n\n"
        "{code:toml|title=Пример}\n"
        "enabled = true\n"
        "{code}\n\n"
        "{noformat}\n"
        "PUT /a/adm/hs/dt/upload/{id} --scheduled-jobs-deny=off\n"
        "{noformat}\n"
    )
    out = jiramarkup.normalize(src)
    assert "{code:json}\n{\"url\": \"/upload/{id}\", \"--flag\": true, \"list\": [0]}\n{code}" in out
    assert "{code:none}\nname = \"example\"\n# *не жирный* `и не код`\n{code}" in out
    assert "{code:bash}\necho $HOME\n{code}" in out
    assert "{code}\nplain block with --flag and {id}\n{code}" in out
    assert "{code:none|title=Пример}\nenabled = true\n{code}" in out
    assert "{noformat}\nPUT /a/adm/hs/dt/upload/{id} --scheduled-jobs-deny=off\n{noformat}" in out
    assert jiramarkup.normalize(out) == out


def test_inline_code_protects_both_backticks_and_existing_jira_tt():
    src = (
        "1: `a[0]` 2: `a | b` 3: `*.py` 4: `_italic_` 5: `auto_audit` "
        "6: `+plus+` 7: `1.2.3+19` 8: `??cite??` 9: `!important!` 10: `(i)` "
        "11: `C:\\Users\\me` 12: `\\\\srv\\share` 13: ``a ` b`` "
        "14: {{PUT /a/adm/hs/dt/upload/{id}}} 15: {{PUT /a/adm/hs/dt/upload/\\{id\\}}} "
        "16: {{--scheduled-jobs-deny=off}} 17: {{ {spaced} }}"
    )
    out = jiramarkup.normalize(src)
    assert "{{a&#91;0&#93;}}" in out
    assert "{{a &#124; b}}" in out
    assert "{{&#42;.py}}" in out
    assert "{{&#95;italic&#95;}}" in out
    assert "{{auto_audit}}" in out
    assert "{{&#43;plus&#43;}}" in out
    assert "{{1.2.3+19}}" in out
    assert "{{&#63;&#63;cite&#63;&#63;}}" in out
    assert "{{&#33;important&#33;}}" in out
    assert "{{&#40;i&#41;}}" in out
    assert "{{C:\\Users\\me}}" in out
    assert "{{&#92;&#92;srv\\share}}" in out
    assert "{{a &#96; b}}" in out
    assert out.count("{{PUT /a/adm/hs/dt/upload/&#123;id&#125;}}") == 2
    assert "{{&#45;&#45;scheduled-jobs-deny=off}}" in out
    assert "{{&#32;&#123;spaced&#125;&#32;}}" in out
    assert jiramarkup.normalize(out) == out


def test_headings_vs_jira_numbered_lists():
    src = (
        "# Заголовок 1\n\n"
        "Текст.\n\n"
        "## Заголовок 2 с `кодом`\n\n"
        "### Заголовок 3\n\n"
        "# Первый шаг\n"
        "# Второй шаг\n"
        "## Подшаг 2.1\n"
        "# Третий шаг\n"
    )
    out = jiramarkup.normalize(src)
    assert "h1. Заголовок 1\n" in out
    assert "h2. Заголовок 2 с {{кодом}}\n" in out
    assert "h3. Заголовок 3\n" in out
    assert "# Первый шаг\n# Второй шаг\n## Подшаг 2.1\n# Третий шаг" in out
    assert jiramarkup.normalize(out) == out


def test_jira_hash_list_with_nested_bullets_indented_subitems_and_code_blocks():
    # Jira `# ` items followed by `** ` sub-bullets (common manual mistake instead of `#* `),
    # indented Markdown sub-bullets, or inline `{code}` blocks must stay numbered lists (`#` / `#*`)
    # instead of turning into `h1.` headings with orphan `**` bullets.
    src = (
        "h4. Как проверить исправления\n\n"
        "# *Автоматическая проверка:*\n"
        "** убедиться, что конвейер зеленый;\n"
        "*** проверить `--dry-run`;\n"
        "# *Раздел отчетов:*\n"
        "  - сформировать отчет 1;\n"
        "  - сформировать отчет 2;\n"
        "# *Запрос:*\n"
        "{code:sql}\n"
        "SELECT 1\n"
        "{code}\n"
        "# *Финал:*\n"
        "## Подшаг 4.1\n"
        "*** Вложенный маркер третьего уровня\n\n"
        "# Пример TOML\n"
        "```toml\n"
        "# комментарий внутри блока кода не делает заголовок списком\n"
        "enabled = true\n"
        "```\n\n"
        "# Раздел А\n"
        "Обычный абзац без пустой строки.\n"
        "# Раздел Б\n"
    )
    rep = jiramarkup.normalize_report(src)
    out = rep["text"]
    assert "h1." not in out.split("h1. Пример TOML")[0]
    assert (
        "# *Автоматическая проверка:*\n"
        "#* убедиться, что конвейер зеленый;\n"
        "#** проверить {{&#45;&#45;dry-run}};\n"
        "# *Раздел отчетов:*\n"
        "#* сформировать отчет 1;\n"
        "#* сформировать отчет 2;\n"
        "# *Запрос:*\n"
        "{code:sql}\n"
        "SELECT 1\n"
        "{code}\n"
        "# *Финал:*\n"
        "## Подшаг 4.1\n"
        "##* Вложенный маркер третьего уровня"
    ) in out
    assert "h1. Пример TOML\n{code:none}\n# комментарий внутри блока кода" in out
    assert "h1. Раздел А\nОбычный абзац без пустой строки.\nh1. Раздел Б" in out
    assert jiramarkup.normalize(out) == out


def test_links_bullets_ordered_lists_bold_quotes_and_prose_braces():
    src = (
        "**Заголовок:** текст **в середине** и [ссылка `foo` | v1](https://example.test/a_(b)).\n\n"
        "- **Пункт 1** с `PUT /x/{id}`\n"
        "  - Подпункт 1.1\n"
        "    - Под-подпункт 1.1.1\n"
        "- [x] Чекбокс\n\n"
        "* Существующий пункт\n"
        "** Существующий подпункт **жирный**\n\n"
        "1. Первый\n"
        "  - Вложенный\n"
        "2. Второй\n\n"
        "2026. Год без списка.\n\n"
        "> Одна цитата\n\n"
        "> Строка 1\n"
        "> Строка 2\n\n"
        "Поле {id} в прозе и {info}макрос{info} и [DOC-3467|https://issues.example.com/browse/DOC-3467].\n"
    )
    out = jiramarkup.normalize(src)
    assert "*Заголовок:* текст *в середине* и [ссылка {{foo}} &#124; v1|https://example.test/a_(b)]." in out
    assert "* *Пункт 1* с {{PUT /x/&#123;id&#125;}}\n** Подпункт 1.1\n*** Под-подпункт 1.1.1\n* &#91;x&#93; Чекбокс" in out
    assert "* Существующий пункт\n** Существующий подпункт *жирный*" in out
    assert "# Первый\n#* Вложенный\n# Второй" in out
    assert "2026. Год без списка." in out
    assert "bq. Одна цитата" in out
    assert "{quote}\nСтрока 1\nСтрока 2\n{quote}" in out
    assert r"\{id\} в прозе и {info}макрос{info} и [DOC-3467|https://issues.example.com/browse/DOC-3467]." in out
    assert jiramarkup.normalize(out) == out


def test_check_rendered_html_detects_errors_del_in_tt_and_raw_backticks():
    clean = (
        '<h3>Заголовок</h3><ul><li>Метод <tt>PUT /upload/&#123;id&#125;</tt> '
        '(<tt><a href="https://issues.example.com/browse/WEB-1" class="issue-link" '
        'data-issue-key="WEB-1"><del>WEB-1</del></a></tt>)</li></ul>'
        '<pre>raw `inside` pre</pre><tt>raw `inside` tt</tt>'
        '<a href="https://issues.example.com/browse/X-1" title="Тема с `кавычкой`">X-1</a>'
    )
    assert jiramarkup.check_rendered_html(clean) == {"ok": True, "problems": []}

    with_error = '<p>Текст <span class="error">Unable to render embedded object</span></p>'
    assert jiramarkup.check_rendered_html(with_error)["ok"] is False

    with_macro_msg = "<p>Unknown macro: {id}</p>"
    assert jiramarkup.check_rendered_html(with_macro_msg)["ok"] is False

    with_ru_macro_msg = "<p>Неизвестный макрос: {id}</p>"
    assert jiramarkup.check_rendered_html(with_ru_macro_msg)["ok"] is False

    with_del_in_tt = "<p>Флаг <tt>-<del>scheduled-jobs-deny=off</tt></p>"
    res_del = jiramarkup.check_rendered_html(with_del_in_tt)
    assert res_del["ok"] is False and "<del>" in res_del["problems"][0]

    with_backtick = "<p>Вызов `PUT /a/adm` сломан</p>"
    res_bt = jiramarkup.check_rendered_html(with_backtick)
    assert res_bt["ok"] is False and "`" in res_bt["problems"][0]

    with_braces = "<p>слово{{foo}}слово</p>"
    res_br = jiramarkup.check_rendered_html(with_braces)
    assert res_br["ok"] is False and "{{" in res_br["problems"][0]


def test_jira_render_markup_calls_api_10_render_endpoint():
    transport = RouteTransport().add(
        "POST", "/rest/api/1.0/render", 200, b"<p><tt>ok</tt></p>",
        headers={"Content-Type": "text/html;charset=UTF-8"},
    )
    html, reply = jira.render_markup(_jira_client(transport), "{{ok}}", issue_key="WEB-35")
    assert reply.ok and html == "<p><tt>ok</tt></p>"
    call = transport.calls[0]
    assert call["headers"]["Accept"] == "*/*"
    assert json.loads(call["data"]) == {
        "rendererType": "atlassian-wiki-renderer",
        "unrenderedMarkup": "{{ok}}",
        "issueKey": "WEB-35",
    }


def test_issue_create_normalizes_markdown_and_checks_rendered_fields(tmp_path):
    md = tmp_path / "desc.md"
    md.write_text("## Раздел\n\nВызов `PUT /upload/{id}` и `--flag`.", encoding="utf-8")
    expected = "h2. Раздел\n\nВызов {{PUT /upload/&#123;id&#125;}} и {{&#45;&#45;flag}}."

    dry_transport = RouteTransport().serve(
        "issue/createmeta", lambda *_a: (200, json.dumps(CREATEMETA_APP).encode("utf-8"), {}),
    )
    dry = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", description_file=str(md),
        client=_jira_client(dry_transport),
    )
    assert dry["ok"] is True and dry["markup"]["normalized"] is True
    assert expected in dry["markup"]["preview"]

    created_back = {
        "key": "WEB-35",
        "fields": {
            "summary": "Тема",
            "issuetype": {"name": "Задача", "id": "10001"},
            "description": expected,
        },
        "renderedFields": {
            "description": "<h2>Раздел</h2><p>Вызов <tt>PUT /upload/&#123;id&#125;</tt> и <tt>&#45;&#45;flag</tt>.</p>",
        },
    }
    apply_transport = (
        RouteTransport()
        .serve("issue/createmeta", lambda *_a: (200, json.dumps(CREATEMETA_APP).encode("utf-8"), {}))
        .add("POST", "/rest/api/2/issue", 201, CREATED_ISSUE)
        .add("GET", "/rest/api/2/issue/", 200, created_back)
    )
    report = taskstart.issue_create(
        "Тема", profile=FULL_CONTOUR, project="APP", description_file=str(md), apply=True,
        client=_jira_client(apply_transport),
    )
    assert report["ok"] is True and report["verified"] is True
    assert report["render-check"] == {"checked": True, "source": "renderedFields", "ok": True, "problems": []}
    post = next(c for c in apply_transport.calls if c["method"] == "POST")
    assert json.loads(post["data"])["fields"]["description"] == expected
    reread = [c["url"] for c in apply_transport.calls if c["method"] == "GET" and "issue/WEB-35" in c["url"]][-1]
    assert "renderedFields" in urllib.parse.parse_qs(urllib.parse.urlsplit(reread).query).get("expand", [])


@pytest.mark.parametrize("bad_html,marker", [
    ('<p><span class="error">Unknown macro: {id}</span></p>', "class=\"error\""),
    ("<p><tt>-<del>flag</tt></p>", "<del>"),
    ("<p>сырой `код` тут</p>", "`"),
])
def test_issue_update_fails_on_broken_rendered_fields(tmp_path, bad_html, marker):
    md = tmp_path / "desc.md"
    md.write_text("Текст `PUT /upload/{id}`", encoding="utf-8")
    expected = "Текст {{PUT /upload/&#123;id&#125;}}"
    after = {
        **ISSUE_NEW,
        "fields": {**ISSUE_NEW["fields"], "description": expected},
        "renderedFields": {"description": bad_html},
    }
    transport = (
        RouteTransport()
        .add("GET", "issue/WEB-35/editmeta", 200, EDITMETA_WITH_DOCUMENT)
        .sequence("GET", "/rest/api/2/issue/WEB-35", [(200, ISSUE_NEW), (200, after)])
        .add("PUT", "/rest/api/2/issue/WEB-35", 204, None)
    )
    report = taskstart.issue_update(
        "WEB-35", profile=FULL_CONTOUR, description_file=str(md), apply=True,
        client=_jira_client(transport),
    )
    assert report["ok"] is False and report["status"] == "render-error"
    assert report["verified"] is False
    assert report["render-check"]["ok"] is False
    assert marker in report["error"]


def test_issue_comment_and_comment_edit_normalize_and_check_rendered_body(tmp_path):
    body_file = tmp_path / "comment.md"
    body_file.write_text("Проверка `--flag` и `{id}`", encoding="utf-8")
    expected = "Проверка {{&#45;&#45;flag}} и {{&#123;id&#125;}}"
    stored_comment = {
        "id": "50040",
        "body": expected,
        "renderedBody": "<p>Проверка <tt>&#45;&#45;flag</tt> и <tt>&#123;id&#125;</tt></p>",
        "author": {"name": "alice", "displayName": "Иванов Алексей"},
        "created": "2026-11-30T10:00:00.000+0000",
    }
    transport = (
        RouteTransport()
        .add("GET", "/issue/WEB-35/comment/50040", 200, stored_comment)
        .add("POST", "/issue/WEB-35/comment", 201, stored_comment)
        .add("GET", "/issue/WEB-35/comment", 200, {"comments": []})
        .add("GET", "/issue/WEB-35?", 200, ISSUE_NEW)
    )
    added = taskstart.issue_comment(
        "WEB-35", profile=FULL_CONTOUR, body_file=str(body_file), apply=True,
        client=_jira_client(transport),
    )
    assert added["ok"] is True and added["verified"] is True
    assert added["render-check"] == {"checked": True, "source": "renderedBody", "ok": True, "problems": []}
    post = next(c for c in transport.calls if c["method"] == "POST")
    assert json.loads(post["data"]) == {"body": expected}

    # Deduplication compares already normalized text.
    dedup_transport = (
        RouteTransport()
        .add("GET", "/issue/WEB-35/comment", 200, {"comments": [stored_comment]})
        .add("GET", "/issue/WEB-35?", 200, ISSUE_NEW)
    )
    skipped = taskstart.issue_comment(
        "WEB-35", profile=FULL_CONTOUR, body_file=str(body_file), apply=True,
        client=_jira_client(dedup_transport),
    )
    assert skipped["status"] == "skip" and skipped["already"] is True

    # issue_comment_edit with --body-file validates renderedBody and fails on render error.
    edit_file = tmp_path / "edit.md"
    edit_file.write_text("Новый текст `PUT /x/{id}`", encoding="utf-8")
    before = {
        "id": "42",
        "body": "Старый текст",
        "author": {"name": "alice"},
        "visibility": None,
        "updated": "2026-11-30T09:00:00.000+0000",
    }
    bad_after = {
        **before,
        "body": "Новый текст {{PUT /x/&#123;id&#125;}}",
        "renderedBody": '<p><span class="error">Unknown macro</span></p>',
    }
    edit_transport = (
        RouteTransport()
        .sequence("GET", "/issue/WEB-35/comment/42", [(200, before), (200, before), (200, bad_after)])
        .add("PUT", "/issue/WEB-35/comment/42", 200, bad_after)
    )
    before_card = issueops.issue_comment_edit(
        _jira_client(edit_transport), "WEB-35", "42",
    )["comment"]
    edit_transport = (
        RouteTransport()
        .sequence("GET", "/issue/WEB-35/comment/42", [(200, before), (200, before), (200, bad_after)])
        .add("PUT", "/issue/WEB-35/comment/42", 200, bad_after)
    )
    edited = issueops.issue_comment_edit(
        _jira_client(edit_transport), "WEB-35", "42",
        body_file=str(edit_file),
        expected_author=before_card["author"],
        expected_sha256=before_card["sha256"],
        apply=True,
    )
    assert edited["ok"] is False and edited["verified"] is False
    assert edited["render-check"]["ok"] is False
    assert "class=\"error\"" in edited["error"]


def test_brief_answers_surface_markup_and_render_check_when_present():
    report = {
        "ok": True,
        "mode": "apply",
        "issue": "WEB-35",
        "status": "updated",
        "changes": {"description": "10 символов"},
        "markup": {"normalized": True, "changes": ["inline-code"], "raw-length": 10, "length": 12},
        "render-check": {"checked": True, "source": "renderedFields", "ok": True, "problems": []},
    }
    answer = brief.update_answer(report, "issue-update")
    assert answer["markup"] == report["markup"]
    assert answer["render-check"] == report["render-check"]


def test_bare_square_brackets_escaped_and_valid_jira_links_preserved():
    """Bare non-link [...] fragments outside code are escaped, while valid Jira links and
    already-escaped brackets stay intact.
    """
    preserved = (
        "Ссылка [DOC-42|https://issues.example.com/browse/DOC-42], "
        "HTTP [http://example.test/a], HTTPS [https://example.test/b?x=1], "
        "почта [mailto:ops@example.test], автор [~alice], якорь [#sec-1], "
        "вложение [^report.pdf], миниатюра [!shot.png!], "
        "уже экранировано \\[7 -> 0] и \\[WIP\\]."
    )
    rep_preserved = jiramarkup.normalize_report(preserved)
    assert rep_preserved["text"] == preserved
    assert rep_preserved["changed"] is False
    assert "bare-bracket-escape" not in rep_preserved["changes"]

    bare = (
        "Счетчик [7 -> 0], диапазон [0..15], метка [WIP], массив a[0][1], "
        "жирный **[WIP]**, с кодом [префикс `a[0]`], перенос \\\\[WIP].\n"
        "- [7 -> 0] пункт списка\n"
        "{code}\n[7 -> 0] и [0..15]\n{code}\n"
        "{noformat}\n[WIP]\n{noformat}\n"
        "Код {{[0..15]}} и `[7 -> 0]`.\n"
    )
    rep = jiramarkup.normalize_report(bare)
    out = rep["text"]
    assert rep["changed"] is True
    assert "bare-bracket-escape" in rep["changes"]
    assert r"Счетчик \[7 -> 0\], диапазон \[0..15\], метка \[WIP\], массив a\[0\]\[1\]" in out
    assert r"жирный *\[WIP\]*" in out
    assert r"с кодом \[префикс {{a&#91;0&#93;}}\]" in out
    assert r"перенос \\\[WIP\]" in out
    assert r"* \[7 -> 0\] пункт списка" in out
    assert "{code}\n[7 -> 0] и [0..15]\n{code}" in out
    assert "{noformat}\n[WIP]\n{noformat}" in out
    assert "Код {{&#91;0..15&#93;}} и {{&#91;7 &#45;> 0&#93;}}." in out
    # Normalization is idempotent on already-escaped brackets.
    rep_again = jiramarkup.normalize_report(out)
    assert rep_again["text"] == out
    assert rep_again["changed"] is False
    assert "bare-bracket-escape" not in rep_again["changes"]

    # Code-only input with bare brackets never triggers bare-bracket-escape.
    code_only = "{code}\n[7 -> 0]\n{code}\n{noformat}\n[0..15]\n{noformat}\n{{[WIP]}}\n"
    rep_code = jiramarkup.normalize_report(code_only)
    assert "bare-bracket-escape" not in rep_code["changes"]
    assert "{code}\n[7 -> 0]\n{code}" in rep_code["text"]
    assert "{noformat}\n[0..15]\n{noformat}" in rep_code["text"]
    assert "{{&#91;WIP&#93;}}" in rep_code["text"]

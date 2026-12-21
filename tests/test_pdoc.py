"""Confluence design documents from Markdown dialect and section-level editing.

Verifies round-trip macro conversion (`status`, `jira`, `plantuml`, `expand`, `@login`,
checklists, images, emoticons, pipe tables), the `doc-pull` -> single-section edit ->
`confluence-publish --section --from-md` cycle with byte-exact preservation of sibling sections,
`ac:task-id`, `ac:inline-comment-marker`, and the log, as well as `doc-journal`, `doc-cp`,
`doc-check`, and offline word-budget prechecks.
"""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

import pytest

from devflowctl import brief, cli, commands, confluence, pdoc, taskclose, taskstart
from devflowctl.errors import ConfigError
from devflowctl.httpjson import JsonApi

from fixtures import (
    CONFLUENCE_USER,
    FIELDS_CATALOG,
    ISSUE_DONE,
    SPACE_TEMPLATE_CONTOUR,
    SPACE_TEMPLATE_DOC,
    RouteTransport,
)

REVIEWER_USER = {
    "type": "known",
    "username": "reviewer",
    "userKey": "4028ecfd4c312707014ebec23ef50010",
    "displayName": "Ревьюеров Роман",
}

SAMPLE_DOC_PREAMBLE = (
    '<at:declarations /><table class="wrapped"><tbody>'
    '<tr><th>Автор проекта</th><td><div class="content-wrapper"><ac:link>'
    '<ri:user ri:userkey="4028ecfd4c312707014c60945cc50006" /></ac:link></div></td></tr>'
    '<tr><th>Задача</th><td><ac:structured-macro ac:name="jira" ac:schema-version="1" '
    'ac:macro-id="11111111-2222-3333-4444-555555555555">'
    '<ac:parameter ac:name="server">Acme Tracker</ac:parameter>'
    '<ac:parameter ac:name="serverId">00000000-0000-0000-0000-000000000001</ac:parameter>'
    '<ac:parameter ac:name="key">WEB-33</ac:parameter></ac:structured-macro></td></tr>'
    '<tr><th>Согласовать</th><td><div class="content-wrapper"><ac:link>'
    '<ri:user ri:userkey="4028ecfd4c312707014ebec23ef50010" /></ac:link></div></td></tr>'
    '<tr><th>Стадия разработки</th><td><div class="content-wrapper">'
    '<ac:structured-macro ac:name="status" ac:schema-version="1" ac:macro-id="st-1">'
    '<ac:parameter ac:name="colour">Yellow</ac:parameter>'
    '<ac:parameter ac:name="title">Сбор требований</ac:parameter>'
    '<ac:parameter ac:name="" /></ac:structured-macro> &rarr; КТ1 &rarr; '
    '<ac:structured-macro ac:name="status" ac:schema-version="1" ac:macro-id="st-2">'
    '<ac:parameter ac:name="title">Анализ</ac:parameter>'
    '<ac:parameter ac:name="" /></ac:structured-macro> &rarr; КТ2 &rarr; '
    '<ac:structured-macro ac:name="status" ac:schema-version="1" ac:macro-id="st-3">'
    '<ac:parameter ac:name="title">Проектирование</ac:parameter>'
    '<ac:parameter ac:name="" /></ac:structured-macro></div></td></tr>'
    "</tbody></table>"
    "<p><strong>Контрольные точки проекта</strong></p>"
    "<table><tbody>"
    "<tr><td>КТ1</td><td>Согласование требований</td><td>1</td>"
    "<td><ac:task-list><ac:task><ac:task-id>1</ac:task-id>"
    "<ac:task-status>incomplete</ac:task-status><ac:task-body>&nbsp;</ac:task-body>"
    "</ac:task></ac:task-list></td><td><br /></td></tr>"
    "<tr><td>КТ2</td><td>Согласование архитектуры</td><td><br /></td>"
    "<td><ac:task-list><ac:task><ac:task-id>2</ac:task-id>"
    "<ac:task-status>incomplete</ac:task-status><ac:task-body>&nbsp;</ac:task-body>"
    "</ac:task></ac:task-list></td><td><br /></td></tr>"
    "</tbody></table>"
)

SAMPLE_DOC_TOC = '<h1>Оглавление</h1><p><ac:structured-macro ac:name="toc" ac:schema-version="1" /></p>'
SAMPLE_DOC_TEMA = "<h1>Тема</h1><p>Перевести сборку проектных документов на диалект Markdown.<br />Убрать одноразовые скрипты.</p>"
SAMPLE_DOC_TREB = (
    "<h1>Требования</h1>"
    '<p>Сохранять <ac:inline-comment-marker ac:ref="ref-neighbor">соседние разделы и комментарии</ac:inline-comment-marker> без пересборки.</p>'
)
SAMPLE_DOC_CUR = (
    "<h1>Текущее положение</h1>"
    "<p>Сборка шла через скрипт рядом с задачей "
    '<ac:structured-macro ac:name="jira" ac:schema-version="1">'
    '<ac:parameter ac:name="server">Acme Tracker</ac:parameter>'
    '<ac:parameter ac:name="serverId">00000000-0000-0000-0000-000000000001</ac:parameter>'
    '<ac:parameter ac:name="key">APP-18768</ac:parameter></ac:structured-macro>.</p>'
    '<ac:structured-macro ac:name="plantuml" ac:schema-version="1">'
    "<ac:plain-text-body><![CDATA[@startuml\nA -> B : XML\n@enduml]]></ac:plain-text-body>"
    "</ac:structured-macro>"
    '<ac:structured-macro ac:name="expand" ac:schema-version="1">'
    '<ac:parameter ac:name="title">Подробности текущего контура</ac:parameter>'
    "<ac:rich-text-body><p>Скрытый текст подробностей.</p></ac:rich-text-body>"
    "</ac:structured-macro>"
)
SAMPLE_DOC_ANALIZ = (
    "<h1>Анализ</h1>"
    '<p>Решение обсуждается с <ac:link><ri:user ri:userkey="4028ecfd4c312707014c60945cc50006" /></ac:link>, '
    '<ac:inline-comment-marker ac:ref="ref-kept">этот абзац остается неизменным</ac:inline-comment-marker> при правке раздела.</p>'
    "<h2>1. Выбор способа сборки</h2>"
    "<table><tbody><tr><th>Вариант</th><th>Оценка</th></tr>"
    '<tr><td><ac:structured-macro ac:name="status" ac:schema-version="1">'
    '<ac:parameter ac:name="colour">Green</ac:parameter>'
    '<ac:parameter ac:name="title">ВЫБРАН</ac:parameter>'
    '<ac:parameter ac:name="" /></ac:structured-macro> Встроить в devflow</td>'
    '<td><ac:emoticon ac:name="plus" /> Один инструмент<br /><ac:emoticon ac:name="warning" /> Нужны тесты</td></tr>'
    "</tbody></table>"
    "<ac:task-list><ac:task><ac:task-id>11</ac:task-id><ac:task-status>complete</ac:task-status>"
    "<ac:task-body>Согласовать диалект</ac:task-body></ac:task></ac:task-list>"
)
SAMPLE_DOC_JOURNAL = (
    "<h1>Работа над проектом</h1>"
    '<table class="wrapped"><tbody>'
    '<tr><th class="numberingColumn">№</th><th>Дата</th><th>Участники</th><th>Результат</th></tr>'
    '<tr><td class="numberingColumn">1</td>'
    '<td><div class="content-wrapper"><p><time datetime="2026-11-28" /></p></div></td>'
    '<td><div class="content-wrapper"><p><ac:link><ri:user ri:userkey="4028ecfd4c312707014c60945cc50006" /></ac:link></p></div></td>'
    "<td>Подготовил первый раунд документа.</td></tr>"
    '<tr><td class="numberingColumn">2</td><td><br /></td><td><br /></td>'
    "<td><p>Согласование:</p><ul><li>КТ1, КТ2</li></ul></td></tr>"
    "</tbody></table>"
)

SAMPLE_DOC_STORAGE = (
    SAMPLE_DOC_PREAMBLE + SAMPLE_DOC_TOC + SAMPLE_DOC_TEMA + SAMPLE_DOC_TREB + SAMPLE_DOC_CUR + SAMPLE_DOC_ANALIZ + SAMPLE_DOC_JOURNAL
)


def _page_envelope(storage: str, *, page_id: str = "200300", version: int = 5, title: str = "WEB-33 Документ") -> dict:
    return {
        "id": page_id,
        "type": "page",
        "title": title,
        "space": {"key": "DOCS"},
        "version": {"number": version, "by": {"username": "alice"}},
        "ancestors": [{"id": "200053"}],
        "body": {"storage": {"value": storage, "representation": "storage"}},
        "_links": {"base": "https://wiki.example.com", "webui": f"/pages/viewpage.action?pageId={page_id}"},
    }


def _register_users(transport: RouteTransport) -> RouteTransport:
    users = {u["username"]: u for u in (CONFLUENCE_USER, REVIEWER_USER)}
    by_key = {u["userKey"]: u for u in (CONFLUENCE_USER, REVIEWER_USER)}

    def handle_user(method, url, headers):
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        if "key" in qs:
            found = by_key.get(qs["key"][0])
        elif "username" in qs:
            found = users.get(qs["username"][0])
        else:
            found = CONFLUENCE_USER
        if not found:
            return 404, b'{"message":"not found"}', {}
        return 200, json.dumps(found, ensure_ascii=False).encode("utf-8"), {}

    transport.serve("/user/current", lambda m, u, h: (200, json.dumps(CONFLUENCE_USER).encode("utf-8"), {}))
    transport.serve("/user", handle_user)
    return transport


def _make_stateful_page(initial_storage: str, *, page_id: str = "200300", version: int = 5, title: str = "WEB-33 Документ", attachments=()):
    state = {"storage": initial_storage, "version": version, "title": title, "puts": [], "attachments": list(attachments)}
    transport = _register_users(RouteTransport())

    def handle_attachments(method, url, headers):
        results = [{"id": f"att-{i}", "title": name, "extensions": {"fileSize": 100}, "version": {"number": 1}} for i, name in enumerate(state["attachments"], 1)]
        return 200, json.dumps({"results": results}, ensure_ascii=False).encode("utf-8"), {}

    def handle_content(method, url, headers):
        if method == "PUT":
            raw = transport.calls[-1]["data"]
            payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            state["puts"].append(payload)
            state["storage"] = payload["body"]["storage"]["value"]
            state["version"] = payload["version"]["number"]
            state["title"] = payload.get("title") or state["title"]
        env = _page_envelope(state["storage"], page_id=page_id, version=state["version"], title=state["title"])
        return 200, json.dumps(env, ensure_ascii=False).encode("utf-8"), {}

    transport.serve(f"/content/{page_id}/child/attachment", handle_attachments)
    transport.serve(f"/content/{page_id}", handle_content)
    return state, transport, _conf_client(transport)


def _conf_client(transport: RouteTransport) -> JsonApi:
    api = JsonApi(base="https://wiki.example.com/rest/api", transport=transport)
    api.login = "alice"
    return api


def test_markdown_dialect_roundtrip_for_all_template_macros():
    ctx = pdoc.RenderContext(
        jira_server="Acme Tracker",
        jira_server_id="00000000-0000-0000-0000-000000000001",
        user_map={"alice": CONFLUENCE_USER["userKey"]},
    )
    source_md = (
        "## Анализ\n\n"
        "Согласует @alice задачу [jira:APP-18768] со статусом [status:ПРЕДЛОЖЕН|Yellow] и [status:Черновик].\n"
        "Второе предложение того же абзаца.\n\n"
        '![Схема "входа" в контур](flow-auth.png){width=790}\n\n'
        "```plantuml\n"
        "@startuml\n"
        "Alice -> Bob : [status:OK]\n"
        "@enduml\n"
        "```\n\n"
        "| Вариант | Аргументы |\n"
        "|---|---|\n"
        "| [status:Вариант 1|Blue] `a | b` | ✚ Быстро<br />⛔ Дорого<br />⚠ Риск |\n\n"
        ":::expand Выкладки и трассы\n\n"
        "Текст под катом.\n\n"
        ":::\n\n"
        "- [x] Проверить XML <!-- task-id:7 -->\n"
        "- [ ] Загрузить картинку\n"
    )
    xml = pdoc.md_to_storage(source_md, heading_shift=-1, ctx=ctx)
    assert confluence.markup_problem(xml) == ""
    assert "<h1>Анализ</h1>" in xml
    assert f'ri:userkey="{CONFLUENCE_USER["userKey"]}"' in xml
    assert '<ac:parameter ac:name="server">Acme Tracker</ac:parameter>' in xml
    assert '<ac:parameter ac:name="key">APP-18768</ac:parameter>' in xml
    assert '<ac:parameter ac:name="colour">Yellow</ac:parameter>' in xml
    assert '<ac:parameter ac:name="title">Черновик</ac:parameter>' in xml
    assert "<br />Второе предложение того же абзаца.</p>" in xml
    assert 'ac:alt="Схема &quot;входа&quot; в контур"' in xml
    assert 'ac:width="790"' in xml
    assert '<ri:attachment ri:filename="flow-auth.png" />' in xml
    assert "flow-auth.png" in ctx.attachments
    assert "<![CDATA[@startuml\nAlice -> Bob : [status:OK]\n@enduml]]>" in xml
    assert "<code>a | b</code>" in xml
    assert '<ac:emoticon ac:name="plus" />' in xml
    assert '<ac:emoticon ac:name="minus" />' in xml
    assert '<ac:emoticon ac:name="warning" />' in xml
    assert '<ac:structured-macro ac:name="expand"' in xml
    assert "<ac:task-id>7</ac:task-id>" in xml

    pulled_md = pdoc.storage_to_md(xml, heading_shift=1, users_by_key={CONFLUENCE_USER["userKey"]: "alice"})
    assert "@alice" in pulled_md
    assert "[jira:APP-18768]" in pulled_md
    assert "[status:ПРЕДЛОЖЕН|Yellow]" in pulled_md
    assert "[status:Черновик]" in pulled_md
    assert '![Схема "входа" в контур](flow-auth.png){width=790}' in pulled_md
    assert "```plantuml\n@startuml\nAlice -> Bob : [status:OK]\n@enduml\n```" in pulled_md
    assert "[status:Вариант 1|Blue]" in pulled_md
    assert "`a | b`" in pulled_md
    assert ":::expand Выкладки и трассы" in pulled_md
    assert "- [x] Проверить XML <!-- task-id:7 -->" in pulled_md


def test_doc_pull_edit_one_section_and_publish_preserves_neighbors_tasks_comments_and_journal(tmp_path):
    state, _transport, api = _make_stateful_page(SAMPLE_DOC_STORAGE, version=5)

    pull_dir = tmp_path / "pulled"
    pulled = pdoc.doc_pull("200300", directory=str(pull_dir), profile=SPACE_TEMPLATE_CONTOUR, client=api)
    assert pulled["ok"] is True
    assert pulled["base-version"] == 5
    files = [s["file"] for s in pulled["sections"]]
    assert files == [
        "01-тема.md",
        "02-требования.md",
        "03-текущее-положение.md",
        "04-анализ.md",
        "05-работа-над-проектом.md",
    ]
    manifest = json.loads((pull_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["users"]["alice"] == CONFLUENCE_USER["userKey"]
    assert manifest["users"]["reviewer"] == REVIEWER_USER["userKey"]

    analiz_file = pull_dir / "04-анализ.md"
    analiz_md = analiz_file.read_text(encoding="utf-8")
    assert "@alice" in analiz_md
    assert "[status:ВЫБРАН|Green]" in analiz_md
    # Strip the explicit comment marker from edited Markdown without changing paragraph text:
    # `preserve_inline_comments` must keep `ac:inline-comment-marker` on the matched paragraph.
    cleaned_md = analiz_md.replace("[comment:ref-kept]этот абзац остается неизменным[/comment]", "этот абзац остается неизменным")
    edited_md = cleaned_md.replace("Встроить в devflow", "Встроить прямо в плагин devflow") + "\n- [ ] Проверить дифф раздела\n"
    analiz_file.write_text(edited_md, encoding="utf-8")

    dry = taskclose.page_publish(
        from_md=str(analiz_file),
        section="Анализ",
        page_id="200300",
        issue="WEB-33",
        base_version="5",
        apply=False,
        profile=SPACE_TEMPLATE_CONTOUR,
        client=api,
    )
    assert dry["ok"] is True and dry["status"] == "planned"
    assert dry["section"] == "Анализ"
    assert dry["section-diff"]["changed"] is True
    diff_text = "\n".join(dry["section-diff"]["lines"])
    assert "Встроить прямо в плагин devflow" in diff_text
    assert "Требования" not in diff_text
    assert state["puts"] == []

    applied = taskclose.page_publish(
        from_md=str(analiz_file),
        section="Анализ",
        page_id="200300",
        issue="WEB-33",
        base_version="5",
        apply=True,
        profile=SPACE_TEMPLATE_CONTOUR,
        client=api,
    )
    assert applied["ok"] is True and applied["result"]["version"] == 6
    saved_xml = state["storage"]

    # Byte-exact preservation of the header (with "КТ1"/"КТ2" `ac:task-id`), sibling sections,
    # and log.
    assert saved_xml.startswith(SAMPLE_DOC_PREAMBLE + SAMPLE_DOC_TOC + SAMPLE_DOC_TEMA + SAMPLE_DOC_TREB + SAMPLE_DOC_CUR)
    assert saved_xml.endswith(SAMPLE_DOC_JOURNAL)
    assert '<ac:inline-comment-marker ac:ref="ref-neighbor">соседние разделы и комментарии</ac:inline-comment-marker>' in saved_xml
    assert '<ac:inline-comment-marker ac:ref="ref-kept">этот абзац остается неизменным</ac:inline-comment-marker>' in saved_xml
    assert "<ac:task-id>11</ac:task-id>" in saved_xml
    assert "<ac:task-id>12</ac:task-id>" in saved_xml
    assert "Встроить прямо в плагин devflow" in saved_xml


def test_doc_new_from_md_fills_space_template_without_python_scripts(tmp_path):
    md_file = tmp_path / "WEB-33-design.md"
    md_file.write_text(
        "# WEB-33 Проектный документ\n\n"
        "## Тема\n\n"
        "Собрать первый раунд проектного документа напрямую из Markdown.\n\n"
        "## Требования\n\n"
        "1. Поддержать плашки [status:ОБЯЗАТЕЛЬНО|Green] и упоминания @alice.\n"
        "2. Связать с задачей [jira:WEB-33].\n",
        encoding="utf-8",
    )

    jira_tr = RouteTransport().add("GET", "/issue/WEB-33", 200, ISSUE_DONE).add("GET", "/field", 200, FIELDS_CATALOG)
    jira_api = JsonApi(base="https://issues.example.com/rest/api/2", transport=jira_tr)

    created_box = {}
    conf_tr = _register_users(RouteTransport())
    conf_tr.add("GET", "/experimental/template/10010", 200, SPACE_TEMPLATE_DOC)
    conf_tr.add("GET", "title=", 200, {"results": []})
    conf_tr.add("GET", "/content/200053", 200, {"id": "200053", "title": "Релиз 2026.1"})

    def handle_create_or_read(method, url, headers):
        if method == "POST":
            raw = conf_tr.calls[-1]["data"]
            payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            created_box["storage"] = payload["body"]["storage"]["value"]
            created_box["title"] = payload["title"]
            env = _page_envelope(created_box["storage"], page_id="200999", version=1, title=created_box["title"])
            return 200, json.dumps(env, ensure_ascii=False).encode("utf-8"), {}
        env = _page_envelope(created_box["storage"], page_id="200999", version=1, title=created_box["title"])
        return 200, json.dumps(env, ensure_ascii=False).encode("utf-8"), {}

    conf_tr.serve("/content", handle_create_or_read)
    conf_api = _conf_client(conf_tr)

    report = taskstart.doc_new(
        "WEB-33",
        from_md=str(md_file),
        today="2026-11-29",
        apply=True,
        link=False,
        profile=SPACE_TEMPLATE_CONTOUR,
        jira_client=jira_api,
        client=conf_api,
    )
    assert report["ok"] is True
    assert report["updated-sections"] == ["Тема", "Требования"]
    built = created_box["storage"]
    assert "Собрать первый раунд проектного документа напрямую из Markdown." in built
    assert '<ac:parameter ac:name="title">ОБЯЗАТЕЛЬНО</ac:parameter>' in built
    assert '<ac:parameter ac:name="key">WEB-33</ac:parameter>' in built
    assert "<ac:task-id>1</ac:task-id>" in built
    assert 'datetime="2026-11-29"' in built


def test_doc_new_and_publish_refuse_budget_excess_before_any_network_request(tmp_path):
    over_md = tmp_path / "over.md"
    over_md.write_text("## Тема\n\n" + ("слово " * 115) + "\n", encoding="utf-8")

    # Transport with no registered routes: any HTTP request fails the test with
    # `AssertionError`.
    empty_tr = RouteTransport()
    jira_api = JsonApi(base="https://issues.example.com/rest/api/2", transport=empty_tr)
    conf_api = _conf_client(empty_tr)

    r_new = taskstart.doc_new(
        "WEB-33",
        from_md=str(over_md),
        apply=True,
        profile=SPACE_TEMPLATE_CONTOUR,
        jira_client=jira_api,
        client=conf_api,
    )
    assert r_new["ok"] is False
    assert "превышен бюджет слов" in r_new["error"]
    assert "--force" in r_new.get("hint", "") and "--budget" in r_new.get("hint", "")
    assert r_new["doc-check"]["sections"][0] == {
        "section": "Тема",
        "words": 115,
        "words-with-expand": 115,
        "budget": 100,
        "over-budget": True,
    }
    assert empty_tr.calls == []

    r_pub = taskclose.page_publish(
        from_md=str(over_md),
        section="Тема",
        page_id="200300",
        issue="WEB-33",
        apply=True,
        profile=SPACE_TEMPLATE_CONTOUR,
        client=conf_api,
    )
    assert r_pub["ok"] is False
    assert "115 слов без expand при бюджете 100" in r_pub["error"]
    assert "--force" in r_pub.get("hint", "") and "expand" in r_pub.get("hint", "") and "--budget" in r_pub.get("hint", "")
    assert empty_tr.calls == []


def test_doc_journal_inserts_before_unfilled_kt_row_and_renumbers_and_appends_today():
    state, _tr, api = _make_stateful_page(SAMPLE_DOC_STORAGE, version=5)

    res1 = pdoc.doc_journal(
        "200300",
        text="Прошел обсуждение вариантов с @reviewer по [jira:WEB-33].",
        today="2026-11-29",
        issue="WEB-33",
        apply=True,
        profile=SPACE_TEMPLATE_CONTOUR,
        client=api,
    )
    assert res1["ok"] is True and res1["how"] == "inserted" and res1["row"] == 2
    # Empty row "Согласование: КТ1, КТ2" shifted to index 3, while earlier sections remain
    # untouched.
    assert state["storage"].startswith(SAMPLE_DOC_PREAMBLE + SAMPLE_DOC_TOC + SAMPLE_DOC_TEMA + SAMPLE_DOC_TREB + SAMPLE_DOC_CUR + SAMPLE_DOC_ANALIZ)
    j_span = pdoc.find_section(state["storage"], "Работа над проектом")
    j_xml = state["storage"][j_span.body_start : j_span.end]
    rows = list(confluence.TABLE_ROW.finditer(j_xml))
    assert len(rows) == 4  # header + 2 entries + empty "Согласование" row
    assert '<td class="numberingColumn">2</td>' in rows[2].group(0)
    assert 'datetime="2026-11-29"' in rows[2].group(0)
    assert f'ri:userkey="{REVIEWER_USER["userKey"]}"' in rows[2].group(0)
    assert '<td class="numberingColumn">3</td>' in rows[3].group(0)
    assert "Согласование:" in rows[3].group(0)

    # Appending to an existing row for the same date (`--append-today`): row count stays the
    # same.
    res2 = pdoc.doc_journal(
        "200300",
        text="Зафиксировал решение по КТ1.",
        append_today=True,
        today="2026-11-29",
        issue="WEB-33",
        apply=True,
        profile=SPACE_TEMPLATE_CONTOUR,
        client=api,
    )
    assert res2["ok"] is True and res2["how"] == "appended" and res2["row"] == 2
    j_span2 = pdoc.find_section(state["storage"], "Работа над проектом")
    rows2 = list(confluence.TABLE_ROW.finditer(state["storage"][j_span2.body_start : j_span2.end]))
    assert len(rows2) == 4
    assert "Зафиксировал решение по КТ1." in rows2[2].group(0)


def test_doc_cp_marks_checkpoint_updates_date_attempts_and_stage_lozenges():
    state, _tr, api = _make_stateful_page(SAMPLE_DOC_STORAGE, version=5)
    body_tail = SAMPLE_DOC_TOC + SAMPLE_DOC_TEMA + SAMPLE_DOC_TREB + SAMPLE_DOC_CUR + SAMPLE_DOC_ANALIZ + SAMPLE_DOC_JOURNAL

    res = pdoc.doc_cp(
        "200300",
        cp=[1],
        status="ПРОЙДЕНА",
        attempts="+1",
        today="2026-11-29",
        issue="WEB-33",
        apply=True,
        profile=SPACE_TEMPLATE_CONTOUR,
        client=api,
    )
    assert res["ok"] is True
    updated = state["storage"]
    # All sections from `<h1>Оглавление</h1>` to the end of the log remain byte-identical.
    assert updated.endswith(body_tail)
    assert "<ac:task-id>1</ac:task-id><ac:task-status>complete</ac:task-status>" in updated
    assert "<ac:task-id>2</ac:task-id><ac:task-status>incomplete</ac:task-status>" in updated
    assert '<td>2</td>' in updated  # attempt was 1, incremented to 2 (+1)
    assert '<time datetime="2026-11-29" />' in updated
    # Stage lozenges advanced: "Сбор требований" -> Green, "Анализ" -> Yellow, with
    # `ac:macro-id` preserved.
    assert 'ac:macro-id="st-1"><ac:parameter ac:name="colour">Green</ac:parameter><ac:parameter ac:name="title">Сбор требований</ac:parameter>' in updated
    assert 'ac:macro-id="st-2"><ac:parameter ac:name="colour">Yellow</ac:parameter><ac:parameter ac:name="title">Анализ</ac:parameter>' in updated
    assert '<ac:parameter ac:name="" />' in updated


def test_doc_check_word_budgets_with_and_without_expand_and_overrides(tmp_path):
    # "Анализ": 650 visible words (<= 700) + 1100 words inside `:::expand` (total 1750 <= 1900)
    # -> passes.
    ok_md = tmp_path / "ok-expand.md"
    ok_md.write_text(
        "## Анализ\n\n"
        + ("слово " * 650)
        + "\n\n:::expand Трассы и схемы\n\n"
        + ("деталь " * 1100)
        + "\n\n:::\n",
        encoding="utf-8",
    )
    res_ok = pdoc.doc_check(file=str(ok_md), profile=SPACE_TEMPLATE_CONTOUR)
    assert res_ok["ok"] is True and res_ok["budget-ok"] is True
    assert res_ok["sections"][0]["words"] == 650
    assert res_ok["sections"][0]["words-with-expand"] == 1753  # +3 words from the expand header

    # "Анализ": 800 visible words without expand (> 700) -> rejected by default, passes with
    # `--budget "Анализ=1900"`.
    wide_md = tmp_path / "wide.md"
    wide_md.write_text("## Анализ\n\n" + ("вариант " * 800) + "\n", encoding="utf-8")
    res_fail = pdoc.doc_check(file=str(wide_md), profile=SPACE_TEMPLATE_CONTOUR)
    assert res_fail["ok"] is False
    assert "800 слов без expand при бюджете 700" in res_fail["error"]

    res_override = pdoc.doc_check(
        file=str(wide_md), budgets=["Анализ=1900"], profile=SPACE_TEMPLATE_CONTOUR
    )
    assert res_override["ok"] is True and res_override["sections"][0]["budget"] == 1900

    # "Анализ": 600 visible + 1400 in expand (total > 1900) -> rejected by the expand ceiling.
    huge_md = tmp_path / "huge.md"
    huge_md.write_text(
        "## Анализ\n\n"
        + ("слово " * 600)
        + "\n\n:::expand Выкладки\n\n"
        + ("деталь " * 1400)
        + "\n\n:::\n",
        encoding="utf-8",
    )
    res_huge = pdoc.doc_check(file=str(huge_md), profile=SPACE_TEMPLATE_CONTOUR)
    assert res_huge["ok"] is False
    assert "при бюджете 1900" in res_huge["error"]


def test_doc_check_catches_typography_entities_and_missing_page_attachments(tmp_path):
    bad_typo = tmp_path / "bad.md"
    bad_typo.write_text("## Тема\n\nДлинное тире \u2014 елочки \u00abПример\u00bb и многоточие\u2026\n", encoding="utf-8")
    r_typo = pdoc.doc_check(file=str(bad_typo), profile=SPACE_TEMPLATE_CONTOUR)
    assert r_typo["ok"] is False
    assert len(r_typo["typography"]["problems"]) == 4

    bad_xml = tmp_path / "bad.xml"
    bad_xml.write_text("<h1>Тема</h1><p>Договор &numero; 5</p>", encoding="utf-8")
    r_ent = pdoc.doc_check(file=str(bad_xml), profile=SPACE_TEMPLATE_CONTOUR)
    assert r_ent["ok"] is False
    assert "numero" in r_ent["error"]

    # Reference to an unattached image is caught before sending the section update PUT.
    with_img = tmp_path / "sec.md"
    with_img.write_text("## Тема\n\nОписание схемы.\n\n![Схема](missing.png)\n", encoding="utf-8")
    state, _tr, api = _make_stateful_page(SAMPLE_DOC_STORAGE, version=5, attachments=["other.png"])

    r_pub_miss = taskclose.page_publish(
        from_md=str(with_img),
        section="Тема",
        page_id="200300",
        issue="WEB-33",
        apply=True,
        profile=SPACE_TEMPLATE_CONTOUR,
        client=api,
    )
    assert r_pub_miss["ok"] is False
    assert r_pub_miss["missing-attachments"] == ["missing.png"]
    assert state["puts"] == []

    # Publishing succeeds after uploading the attachment.
    state["attachments"].append("missing.png")
    r_pub_ok = taskclose.page_publish(
        from_md=str(with_img),
        section="Тема",
        page_id="200300",
        issue="WEB-33",
        apply=True,
        profile=SPACE_TEMPLATE_CONTOUR,
        client=api,
    )
    assert r_pub_ok["ok"] is True and len(state["puts"]) == 1


def test_cli_and_brief_summaries_for_new_pdoc_commands(tmp_path, capsys):
    valid_md = tmp_path / "ok.md"
    valid_md.write_text("## Тема\n\nКороткая формулировка задачи в бюджете.\n", encoding="utf-8")

    code = cli.main(["--quiet", "--brief", "doc-check", str(valid_md)])
    out = capsys.readouterr().out
    assert code == 0
    assert "doc-check · ok" in out
    assert "Тема: 5 слов / 100" in out

    # Parsing `confluence-publish` flags without a positional storage file (via `--from-md` and
    # `--section`).
    parsed = cli.build_parser().parse_args([
        "confluence-publish", "--page", "200300", "--section", "Анализ",
        "--from-md", str(valid_md), "--budget", "Анализ=1900",
    ])
    assert parsed.page == "200300" and parsed.section == "Анализ"
    assert parsed.from_md == str(valid_md) and parsed.budget == ["Анализ=1900"]

    chk_ans = brief.doc_check_answer(pdoc.doc_check(file=str(valid_md)))
    assert chk_ans["ok"] is True and "typography" not in chk_ans


def test_directory_publish_updates_only_modified_section_files(tmp_path):
    state, _tr, api = _make_stateful_page(SAMPLE_DOC_STORAGE, version=5)
    pull_dir = tmp_path / "dir-edit"
    pdoc.doc_pull("200300", directory=str(pull_dir), profile=SPACE_TEMPLATE_CONTOUR, client=api)

    # Edit only `01-тема.md`; the remaining sections are unchanged by sha256.
    tema_path = pull_dir / "01-тема.md"
    tema_path.write_text("## Тема\n\nОбновленная формулировка темы без правок соседей.\n", encoding="utf-8")

    res = taskclose.page_publish(
        from_md=str(pull_dir),
        page_id="200300",
        issue="WEB-33",
        apply=True,
        profile=SPACE_TEMPLATE_CONTOUR,
        client=api,
    )
    assert res["ok"] is True
    assert res["updated-sections"] == ["Тема"]
    assert state["storage"].endswith(SAMPLE_DOC_TREB + SAMPLE_DOC_CUR + SAMPLE_DOC_ANALIZ + SAMPLE_DOC_JOURNAL)


def test_h2_sections_and_custom_status_lozenge_cp_header():
    custom_storage = (
        '<table><tbody><tr><th>Стадия разработки</th><td>'
        '<ac:structured-macro ac:name="status" ac:schema-version="1" ac:macro-id="m-cp1">'
        '<ac:parameter ac:name="colour">Yellow</ac:parameter>'
        '<ac:parameter ac:name="title">CP1: IN REVIEW</ac:parameter>'
        "</ac:structured-macro></td></tr></tbody></table>"
        "<h2>Тема</h2><p>Разделы второго уровня.</p>"
        "<h2>Анализ</h2><h3>1. Варианты</h3><p>Текст.</p>"
    )
    patched = pdoc.update_cp_header(custom_storage, cp_numbers=[1], status="PASSED", auto_stages=False)
    assert 'ac:macro-id="m-cp1"' in patched["storage"]
    assert '<ac:parameter ac:name="colour">Green</ac:parameter>' in patched["storage"]
    assert '<ac:parameter ac:name="title">CP1: PASSED</ac:parameter>' in patched["storage"]

    spans = pdoc.scan_sections(patched["storage"])
    assert [(s.level, s.title) for s in spans] == [(2, "Тема"), (2, "Анализ"), (3, "1. Варианты")]
    sub = pdoc.find_section(patched["storage"], "1. Варианты")
    new_sub = pdoc.compile_section_md("### 1. Варианты\n\nОбновленный подпункт.\n", sub)
    assert new_sub == "<h3>1. Варианты</h3><p>Обновленный подпункт.</p>"


def test_security_guards_reject_manifest_traversal_bad_date_attempts_and_cdata_breakout(tmp_path):
    # Path traversal in `manifest.json` must not read files outside the `doc-pull` directory.
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    pull_dir = tmp_path / "doc"
    pull_dir.mkdir()
    (pull_dir / "manifest.json").write_text(
        json.dumps({"sections": [{"title": "Тема", "file": "../secret.txt"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="выходит за пределы каталога"):
        pdoc.apply_md_onto_storage(SAMPLE_DOC_STORAGE, str(pull_dir), ctx=pdoc.RenderContext())

    # Injection or invalid format in `--date` and `--attempts` is caught before any network
    # request.
    empty_api = _conf_client(RouteTransport())
    with pytest.raises(ConfigError, match="формат даты"):
        pdoc.doc_journal(
            "200300",
            text="Запись.",
            today='2026-11-29"><x',
            profile=SPACE_TEMPLATE_CONTOUR,
            client=empty_api,
        )
    with pytest.raises(ConfigError, match="--attempts"):
        pdoc.doc_cp(
            "200300",
            cp=[1],
            attempts="abc",
            profile=SPACE_TEMPLATE_CONTOUR,
            client=empty_api,
        )

    # CDATA breakout inside a page-link label is forbidden: the tokenizer rejects ']', and
    # `_page_link_markup` also rejects `]]>` on direct calls.
    safe_xml = pdoc.md_inline_to_storage("[page:TEST:Page|bad]]>xml]")
    assert confluence.markup_problem(safe_xml) == ""
    with pytest.raises(ConfigError, match="CDATA"):
        pdoc._page_link_markup("TEST:Page|bad]]>xml")


def test_storage_to_md_and_text_preserve_status_with_empty_param_and_macro_bodies():
    """An empty <ac:parameter ac:name="" /> in a status macro must not drop the status label or
    adjacent variants; expand/panel/info/note/warning/code/jira/toc bodies convert cleanly.
    """
    storage = (
        "<h1>Выбор варианта</h1>"
        "<p>"
        '<ac:structured-macro ac:name="status">'
        '<ac:parameter ac:name="colour">Green</ac:parameter>'
        '<ac:parameter ac:name="title">Выбран</ac:parameter>'
        '<ac:parameter ac:name="" />'
        "</ac:structured-macro> Вариант A – основной подход</p>"
        "<p>"
        '<ac:structured-macro ac:name="status">'
        '<ac:parameter ac:name="">Резервный</ac:parameter>'
        "</ac:structured-macro> Вариант B – запасной</p>"
        '<ac:structured-macro ac:name="toc"><ac:parameter ac:name="maxLevel">2</ac:parameter></ac:structured-macro>'
        '<ac:structured-macro ac:name="panel">'
        '<ac:parameter ac:name="title">Сводка</ac:parameter>'
        '<ac:parameter ac:name="bgColor">#EAE6FF</ac:parameter>'
        "<ac:rich-text-body><p>Текст панели и задача "
        '<ac:structured-macro ac:name="jira"><ac:parameter ac:name="key">WEB-77</ac:parameter></ac:structured-macro>'
        "</p></ac:rich-text-body>"
        "</ac:structured-macro>"
        '<ac:structured-macro ac:name="expand">'
        '<ac:parameter ac:name="title">Детали</ac:parameter>'
        "<ac:rich-text-body><p>Скрытый абзац</p></ac:rich-text-body>"
        "</ac:structured-macro>"
        '<ac:structured-macro ac:name="warning">'
        "<ac:rich-text-body><p>Важное замечание</p></ac:rich-text-body>"
        "</ac:structured-macro>"
        '<ac:structured-macro ac:name="code">'
        '<ac:parameter ac:name="language">python</ac:parameter>'
        "<ac:plain-text-body><![CDATA[print('ok')]]></ac:plain-text-body>"
        "</ac:structured-macro>"
    )

    md = pdoc.storage_to_md(storage, heading_shift=0)
    assert "# Выбор варианта" in md
    assert "[status:Выбран|Green] Вариант A – основной подход" in md
    assert "[status:Резервный] Вариант B – запасной" in md
    assert ":::panel Сводка" in md
    assert "Текст панели и задача [jira:WEB-77]" in md
    assert "#EAE6FF" not in md
    assert ":::expand Детали" in md and "Скрытый абзац" in md
    assert ":::warning" in md and "Важное замечание" in md
    assert "```python\nprint('ok')\n```" in md

    txt = pdoc.storage_to_text(storage)
    assert "Выбор варианта" in txt and "# Выбор варианта" not in txt
    assert "[Выбран] Вариант A – основной подход" in txt
    assert "[Резервный] Вариант B – запасной" in txt
    assert "[panel: Сводка]" in txt and "Текст панели и задача WEB-77" in txt
    assert "#EAE6FF" not in txt
    assert "[expand: Детали]" in txt and "Скрытый абзац" in txt
    assert "[warning]" in txt and "Важное замечание" in txt
    assert "[code: python]\nprint('ok')" in txt


def test_panel_callout_round_trips_between_storage_and_markdown():
    """panel macro is preserved across storage -> md -> storage -> md round-trips (with and without
    title).
    """
    src = (
        '<ac:structured-macro ac:name="panel" ac:schema-version="1">'
        '<ac:parameter ac:name="title">Итог</ac:parameter>'
        "<ac:rich-text-body><p>Первый абзац панели.</p></ac:rich-text-body>"
        "</ac:structured-macro>"
        '<ac:structured-macro ac:name="panel" ac:schema-version="1">'
        "<ac:rich-text-body><p>Панель без заголовка.</p></ac:rich-text-body>"
        "</ac:structured-macro>"
    )
    md = pdoc.storage_to_md(src, heading_shift=0)
    assert ":::panel Итог" in md
    assert ":::panel\n\nПанель без заголовка." in md

    rebuilt = pdoc.md_to_storage(md, heading_shift=0)
    assert '<ac:structured-macro ac:name="panel" ac:schema-version="1">' in rebuilt
    assert '<ac:parameter ac:name="title">Итог</ac:parameter>' in rebuilt
    assert "<p>Первый абзац панели.</p>" in rebuilt
    assert "<p>Панель без заголовка.</p>" in rebuilt
    assert pdoc.storage_to_md(rebuilt, heading_shift=0) == md


def test_inline_rich_text_body_separates_adjacent_blocks_without_gluing():
    """Adjacent <p> and <li> elements inside inline <ac:rich-text-body> are separated by a space
    instead of concatenated.
    """
    storage = (
        "<p>Заметка: "
        '<ac:structured-macro ac:name="excerpt">'
        '<ac:parameter ac:name="title">Выдержка</ac:parameter>'
        "<ac:rich-text-body>"
        "<p>Первый</p><p>Второй</p>"
        "<ul><li>Раз</li><li>Два</li></ul>"
        "</ac:rich-text-body>"
        "</ac:structured-macro>.</p>"
    )
    md = pdoc.storage_to_md(storage, heading_shift=0)
    assert "Первый Второй Раз Два" in md
    assert "ПервыйВторой" not in md
    assert "РазДва" not in md

    txt = pdoc.storage_to_text(storage)
    assert "Выдержка: Первый Второй Раз Два" in txt
    assert "ПервыйВторой" not in txt
    assert "РазДва" not in txt


def test_check_storage_handles_headings_wrapped_in_divs_and_keeps_malformed_rejection():
    """Valid storage pages whose top-level headings sit inside wrapper <div> blocks must not fail
    check_storage with false mismatched-tag errors, while genuinely malformed fragments still raise.
    """
    wrapped = (
        '<div class="container bs-docs-container">'
        "<p>Вводный абзац.</p>"
        '<div><h2><br />Содержание</h2><p><ac:structured-macro ac:name="toc" /></p></div>'
        '<h3>Подраздел до второго заголовка</h3><p><a href="https://example.com/a/b">Один</a><br />два три.</p>'
        "<h2>Основной раздел</h2>"
        "<p>Четыре пять.</p>"
        '<ac:structured-macro ac:name="expand">'
        "<ac:rich-text-body><p>Шесть семь восемь.</p></ac:rich-text-body>"
        "</ac:structured-macro>"
        "</div>"
    )
    res = pdoc.check_storage(wrapped, strict_typography=False)
    assert res["xml-valid"] is True
    assert res["ok"] is True
    by_section = {card["section"]: card for card in res["sections"]}
    assert "Основной раздел" in by_section
    assert by_section["Основной раздел"]["words"] == 2
    assert by_section["Основной раздел"]["words-with-expand"] == 5

    with pytest.raises(ConfigError, match="не разбирается как XML"):
        pdoc.section_word_counts("<p><span>сломанный</p></span>")

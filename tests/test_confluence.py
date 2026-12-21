"""Confluence: reference headings, typography checks, and file publishing.

Checking `&mdash;` is mandatory: Confluence stores em-dashes as entities, and project pages must
not contain them.
"""

from __future__ import annotations

import json

import pytest

from devflowctl import brief, cli, commands, confluence, i18n, taskclose
from devflowctl.errors import ConfigError
from devflowctl.httpjson import HttpResponse, JsonApi

from fixtures import (
    CONTOUR,
    MACRO_STORAGE,
    MACRO_STORAGE_EDITED,
    MACRO_STORAGE_SAVED,
    PAGE,
    PAGE_STORAGE,
    SPACE_TEMPLATE,
    TEMPLATE_STORAGE_BODY,
    RouteTransport,
    listed_template,
)


def client(transport):
    return JsonApi(base="https://wiki.example.com/rest/api", transport=transport)


# -- headings ------------------------------------------------------------------


def test_headings_show_the_structure_of_the_reference_page():
    found = confluence.headings(PAGE_STORAGE)
    assert [h["level"] for h in found] == [1, 1, 2]
    assert found[0]["text"] == "Оглавление"


def test_heading_entities_are_unescaped_for_reading():
    found = confluence.headings(PAGE_STORAGE)
    assert found[1]["text"] == "1. Общие сведения по задаче"
    assert found[2]["text"] == "1.1. Причины \"необходимости\""


def test_third_level_headings_are_not_taken():
    """Procedure spec uses h1 and h2: h3 is excluded from the structure on such pages."""
    assert all("Мелкий" not in h["text"] for h in confluence.headings(PAGE_STORAGE))


# Bug report formatted for the service desk: sections use h3, and subsections inside them use h4
# and h5.
SERVICEDESK_STORAGE = (
    "<h3>Описание</h3><p>Текст.</p>"
    "<h3>Шаги воспроизведения</h3><h4>Пустое приложение</h4><p>Шаг.</p>"
    "<h5>Мелочь</h5><h3>Ожидаемый результат</h3>"
)


def test_a_page_without_upper_levels_names_its_own_top_two():
    """A page using h3 used to return headings: [], hiding whether sections were in place.
    Structure is anchored at the highest heading level present: here h3 and h4, while h5 is
    minor detail inside a section (like h3 in a standard doc).
    """
    found = confluence.headings(SERVICEDESK_STORAGE)
    assert [(h["level"], h["text"]) for h in found] == [
        (3, "Описание"),
        (3, "Шаги воспроизведения"),
        (4, "Пустое приложение"),
        (3, "Ожидаемый результат"),
    ]


def test_the_export_of_an_h3_page_counts_its_sections():
    page = {**PAGE, "body": {"storage": {"value": SERVICEDESK_STORAGE, "representation": "storage"}}}
    transport = RouteTransport().add("GET", "/content/200156", 200, page)
    report = taskclose.page_export("200156", client=client(transport))
    assert report["ok"] is True
    assert len(report["headings"]) == 4
    assert brief.page_answer(report, "confluence-get")["headings-count"] == 4


def test_headings_of_empty_storage_are_empty():
    assert confluence.headings("") == []


# -- typography ----------------------------------------------------------------


def test_mdash_entity_is_a_hard_problem():
    checks = confluence.typography("<p>Текст &mdash; продолжение</p>")
    assert checks["ok"] is False
    assert "mdash" in checks["problems"][0]


def test_long_dash_as_a_character_is_caught_too():
    assert confluence.typography("<p>Текст \u2014 продолжение</p>")["ok"] is False


def test_correct_typography_passes():
    """Negative control: valid text passes the check."""
    checks = confluence.typography("<p>Текст &ndash; продолжение ... и \"кавычки\"</p>")
    assert checks["ok"] is True
    assert checks["problems"] == []


def test_ellipsis_and_curly_quotes_are_warnings_not_refusals():
    checks = confluence.typography("<p>Текст\u2026 и \u201cкавычки\u201d</p>")
    assert checks["ok"] is True
    assert len(checks["warnings"]) == 3


# -- entities unknown to the server --------------------------------------------


def test_an_html5_only_entity_is_refused_with_its_numeric_replacement():
    """Markup with &numero; is valid XML so the check passed, yet Confluence rejected it with HTTP
    400 "Undeclared general entity numero". Catch this before sending and suggest the
    numeric character reference.
    """
    checks = confluence.typography("<p>Задача &numero; 5</p>")
    assert checks["ok"] is False
    assert checks["unknown-entities"] == ["&numero;"]
    assert "&numero;" in checks["problems"][0] and "&#8470;" in checks["problems"][0]


def test_entities_the_server_knows_pass():
    """Negative control: XML and HTML 4 entities (the server writes &nbsp;, &ndash;, &rarr; itself)
    and numeric references pass.
    """
    checks = confluence.typography(
        "<p>1.&nbsp;Раз &ndash; два &rarr; три &amp; &lt;&gt; &quot;&apos; &#8470; &#x2116;</p>"
    )
    assert checks["ok"] is True
    assert checks["unknown-entities"] == []


def test_an_entity_unknown_to_python_too_is_still_refused():
    """No numeric replacement can be suggested, but the failure still holds."""
    checks = confluence.typography("<p>&foobar;</p>")
    assert checks["ok"] is False
    assert "&foobar;" in checks["problems"][0] and "&#" not in checks["problems"][0]


def test_entities_inside_cdata_are_text_not_markup():
    """Inside CDATA, "&numero;" is literal text rather than an entity: the parser ignores it."""
    checks = confluence.typography(
        "<ac:plain-text-body><![CDATA[echo &numero;]]></ac:plain-text-body>"
    )
    assert checks["ok"] is True


def test_mdash_entity_is_not_reported_twice():
    """&mdash; has its own failure message; adding an entity warning would be noise."""
    checks = confluence.typography("<p>Текст &mdash; продолжение</p>")
    assert len(checks["problems"]) == 1


# -- verifying published content against sent payload --------------------------


def test_macro_ids_added_by_confluence_are_not_a_difference():
    """Key invariant: the server assigns ac:macro-id itself, which is NOT a mismatch."""
    check = confluence.compare(MACRO_STORAGE, MACRO_STORAGE_SAVED)
    assert check["same"] is True
    assert "reason" not in check
    assert check["normalized"] is False
    # Normalization strips both ac:macro-id and whitespace removed by the server: the markup
    # matches completely, so no rewrite warning is needed.
    assert "markup-changed" not in check
    # The length still differs, which goes into a note rather than an error.
    assert check["length-delta"] > 0
    assert check["notes"] == [
        "storage длиннее отправленного на 91 символ – Confluence проставляет "
        "макросам свои ac:macro-id; текст страницы совпал"
    ]


def test_changed_text_is_a_real_difference():
    """Negative control: modified text must be caught by verification."""
    check = confluence.compare(MACRO_STORAGE, MACRO_STORAGE_EDITED)
    assert check["same"] is False
    assert "Совсем другой текст" in check["reason"]
    assert "text-difference" in check


def test_equal_storage_has_no_notes_at_all():
    check = confluence.compare(PAGE_STORAGE, PAGE_STORAGE)
    assert check["same"] is True and check["notes"] == []


def test_insignificant_whitespace_is_not_a_difference():
    """Line breaks between tags and &nbsp; are formatting, not content."""
    check = confluence.compare(
        "<p>Раз</p>\n  <p>Два&nbsp;три</p>", "<p>Раз</p><p>Два три</p>"
    )
    assert check["same"] is True
    # Line breaks and &nbsp; do not count as normalization: search-and-replace patterns still
    # work on the page.
    assert check["normalized"] is False


def test_lost_page_content_is_caught_even_when_markup_survives():
    """A missing paragraph is a mismatch, regardless of how much markup remains."""
    check = confluence.compare("<p>Раз</p><p>Два</p>", "<p>Раз</p><p></p>")
    assert check["same"] is False


def test_plain_text_keeps_the_body_of_a_code_macro():
    """CDATA contains "<" and ">": tags must not be stripped there, as code text is significant."""
    text = confluence.plain_text(MACRO_STORAGE)
    assert "devflowctl task-close --issue WEB-33 --apply" in text
    assert "ac:structured-macro" not in text


def test_markup_rewritten_by_the_server_is_a_note_not_a_failure():
    """Confluence rewrote the markup while the text arrived intact - report as a note."""
    check = confluence.compare("<p><b>Раз</b></p>", "<p><strong>Раз</strong></p>")
    assert check["same"] is True
    assert "markup-changed" in check
    assert "текст страницы совпал" in check["notes"][-1]
    assert check["normalized"] is True
    assert "parameters-reordered" not in check


# -- macro parameter order -----------------------------------------------------
#
# When collapsing code listings, the file had collapse before language, while Confluence saved
# parameters in its own order, causing verification to report a text mismatch ("true py" vs "py
# true") even though the page arrived intact.


def code_macro(*parameters, body="print(1)", prose="Листинг плана:", macro_id=""):
    """Paragraph and code macro with parameters in the given order: (name, value) pairs."""
    identity = f" ac:macro-id=\"{macro_id}\"" if macro_id else ""
    listed = "".join(
        f"<ac:parameter ac:name=\"{name}\">{value}</ac:parameter>" for name, value in parameters
    )
    return (
        f"<p>{prose}</p>"
        f"<ac:structured-macro ac:name=\"code\" ac:schema-version=\"1\"{identity}>{listed}"
        f"<ac:plain-text-body><![CDATA[{body}]]></ac:plain-text-body></ac:structured-macro>"
    )


COLLAPSE_FIRST = (("collapse", "true"), ("language", "py"))
LANGUAGE_FIRST = (("language", "py"), ("collapse", "true"))
SAVED_ID = "7c0f2ab8-3d55-42e9-9f60-8b4a6d2e0c34"


def test_the_order_of_macro_parameters_is_not_a_text_difference():
    """Both permutations: file with collapse first vs page with language first, and vice versa."""
    for sent, stored in ((COLLAPSE_FIRST, LANGUAGE_FIRST), (LANGUAGE_FIRST, COLLAPSE_FIRST)):
        check = confluence.compare(code_macro(*sent), code_macro(*stored, macro_id=SAVED_ID))
        assert check["same"] is True, check.get("reason")
        assert "reason" not in check and "text-difference" not in check
        # Markup was rewritten after all: file-based search-and-replace on parameters will not
        # match.
        assert check["normalized"] is True
        assert check["parameters-reordered"] is True
        assert "переставила параметры макросов" in check["notes"][-1]


def test_a_real_difference_survives_the_order_of_parameters():
    """Negative control: changed text or changed parameter values remain a mismatch even when
    parameters are reordered.
    """
    sent = code_macro(*COLLAPSE_FIRST)
    prose = confluence.compare(sent, code_macro(*LANGUAGE_FIRST, prose="Совсем другой текст."))
    assert prose["same"] is False
    assert "Совсем другой текст." in prose["reason"]
    value = confluence.compare(sent, code_macro(("language", "js"), ("collapse", "true")))
    assert value["same"] is False and "text-difference" in value
    lost = confluence.compare(sent, code_macro(("language", "py")))
    assert lost["same"] is False


def test_the_parameters_are_ordered_macro_by_macro():
    """Nested macro parameters must not leak to the outer macro: a group means consecutive
    parameters.
    """
    storage = (
        "<ac:structured-macro ac:name=\"expand\"><ac:parameter ac:name=\"title\">Код</ac:parameter>"
        "<ac:rich-text-body>"
        "<ac:structured-macro ac:name=\"code\"><ac:parameter ac:name=\"linenumbers\">true"
        "</ac:parameter>\n  <ac:parameter ac:name=\"language\">py</ac:parameter>"
        "<ac:parameter ac:name=\"collapse\"/>"
        "<ac:plain-text-body><![CDATA[x]]></ac:plain-text-body></ac:structured-macro>"
        "</ac:rich-text-body></ac:structured-macro>"
    )
    assert confluence.ordered_parameters(storage) == (
        "<ac:structured-macro ac:name=\"expand\"><ac:parameter ac:name=\"title\">Код</ac:parameter>"
        "<ac:rich-text-body>"
        "<ac:structured-macro ac:name=\"code\"><ac:parameter ac:name=\"collapse\"/>"
        "<ac:parameter ac:name=\"language\">py</ac:parameter>"
        "<ac:parameter ac:name=\"linenumbers\">true</ac:parameter>"
        "<ac:plain-text-body><![CDATA[x]]></ac:plain-text-body></ac:structured-macro>"
        "</ac:rich-text-body></ac:structured-macro>"
    )


def test_parameter_markup_inside_a_code_body_is_the_text_of_the_code():
    """Parameter markup inside a code body is listing text: its order is untouched, and reordered
    code lines remain a mismatch.
    """
    listing = (
        "<ac:parameter ac:name=\"language\">py</ac:parameter>\n"
        "<ac:parameter ac:name=\"collapse\">true</ac:parameter>"
    )
    swapped = "\n".join(reversed(listing.split("\n")))
    storage = code_macro(("language", "xml"), body=listing)
    assert confluence.ordered_parameters(storage) == storage
    check = confluence.compare(storage, code_macro(("language", "xml"), body=swapped))
    assert check["same"] is False


# -- page card -----------------------------------------------------------------


def test_page_card_takes_the_nearest_ancestor_as_parent():
    card = confluence.page_card(PAGE)
    assert card["parent"] == "200100"
    assert card["version"] == 4
    assert card["space"] == "DOCS"


def test_storage_is_taken_from_the_body():
    assert confluence.storage_of(PAGE) == PAGE_STORAGE
    assert confluence.storage_of({"id": "1"}) == ""


# -- reference export ----------------------------------------------------------


def test_export_writes_utf8_file_and_returns_headings(tmp_path):
    transport = RouteTransport().add("GET", "/content/200156", 200, PAGE)
    target = tmp_path / "etalon.xml"
    report = taskclose.page_export("200156", out=str(target), client=client(transport))
    assert report["ok"] is True
    assert target.read_text(encoding="utf-8") == PAGE_STORAGE
    assert report["headings"][0]["text"] == "Оглавление"
    assert report["length"] == len(PAGE_STORAGE)


def test_export_names_the_version_the_copy_grew_from():
    """Version number later passed to publish via --base-version: without it, the pull-edit-publish
    cycle cannot close and the version guard has nothing to check.
    """
    transport = RouteTransport().add("GET", "/content/200156", 200, PAGE)
    report = taskclose.page_export("200156", client=client(transport))
    assert report["base-version"] == 4


def test_export_of_a_missing_page_explains_instead_of_failing():
    transport = RouteTransport().add("GET", "/content/999", 404, {"message": "нет"})
    report = taskclose.page_export("999", client=client(transport))
    assert report["ok"] is False
    assert "404" in report["error"]


# -- version history -----------------------------------------------------------


def test_versions_are_listed_page_by_page_with_author_time_and_comment():
    """The experimental version list returns a separate payload with a next link."""
    first = {
        "results": [
            {"number": 4, "by": {"displayName": "Петров Петр"}, "when": "2026-09-19T10:00:00.000Z", "message": "Уточнил итог"},
            {"number": 3, "by": {"username": "sidorov"}, "when": "2026-09-18T10:00:00.000Z", "message": ""},
        ],
        "_links": {"next": "/rest/experimental/content/200156/version?start=2"},
    }
    second = {
        "results": [
            {"number": 2, "by": {"username": "ivanov"}, "when": "2026-09-17T10:00:00.000Z", "message": "Первая правка"},
        ],
        "_links": {},
    }
    transport = RouteTransport().sequence(
        "GET", "/rest/experimental/content/200156/version", [(200, first), (200, second)]
    )

    report = taskclose.page_versions("200156", limit=2, client=client(transport))

    assert report["ok"] is True and report["count"] == 3 and report["truncated"] is False
    assert report["versions"] == [
        {"number": 4, "author": "Петров Петр", "time": "2026-09-19T10:00:00.000Z", "comment": "Уточнил итог"},
        {"number": 3, "author": "sidorov", "time": "2026-09-18T10:00:00.000Z", "comment": ""},
        {"number": 2, "author": "ivanov", "time": "2026-09-17T10:00:00.000Z", "comment": "Первая правка"},
    ]
    urls = [call["url"] for call in transport.calls]
    assert "/rest/experimental/content/200156/version" in urls[0]
    assert "limit=2" in urls[0] and "start=2" in urls[1]


def test_versions_write_the_requested_historical_storage_to_a_file(tmp_path):
    historical = {
        **PAGE,
        "version": {"number": 3, "by": {"username": "sidorov"}},
        "body": {"storage": {"value": "<p>Версия три</p>", "representation": "storage"}},
    }
    transport = RouteTransport().add("GET", "/content/200156", 200, historical)
    target = tmp_path / "version-3.xml"

    report = taskclose.page_versions("200156", version=3, out=str(target), client=client(transport))

    assert report["ok"] is True and report["selected-version"] == 3
    assert target.read_text(encoding="utf-8") == "<p>Версия три</p>"
    assert "storage" not in report
    url = transport.calls[0]["url"]
    assert "status=historical" in url and "version=3" in url and "body.storage" in url


def test_versions_explain_a_missing_page_without_attempting_a_historical_read():
    transport = RouteTransport().add(
        "GET", "/rest/experimental/content/999/version", 404, {"message": "нет"}
    )

    report = taskclose.page_versions("999", client=client(transport))

    assert report["ok"] is False and "404" in report["error"]
    assert len(transport.calls) == 1


def test_versions_refuse_an_output_file_without_a_selected_version(tmp_path):
    transport = RouteTransport()

    with pytest.raises(ConfigError) as error:
        taskclose.page_versions("200156", out=str(tmp_path / "history.xml"), client=client(transport))

    assert "--version" in str(error.value)
    assert transport.calls == []


# -- space template ------------------------------------------------------------
#
# The task-closing workflow uses the "Task description" template as-is, while confluence-get
# only read pages: template IDs return 404 on /rest/api/content. Confluence Server 7.4.6 serves
# templates on the experimental REST root, while /rest/api/template returns 404 "null for uri".


def test_a_template_is_read_from_the_experimental_rest_root(tmp_path):
    transport = RouteTransport().add(
        "GET", "/rest/experimental/template/10020", 200, SPACE_TEMPLATE
    )
    target = tmp_path / "шаблон.xml"

    report = taskclose.template_export("10020", out=str(target), client=client(transport))

    assert report["ok"] is True, report
    assert (report["template"], report["name"], report["space"], report["type"]) == (
        "10020", "Описание задачи", "DOCS", "page"
    )
    assert report["url"] == (
        "https://wiki.example.com/pages/templates2/viewpagetemplate.action"
        "?entityId=10020&key=DOCS"
    )
    assert [heading["text"] for heading in report["headings"]] == [
        "Оглавление", "1. Общие сведения по задаче", "1.1. Причины необходимости"
    ]
    assert target.read_bytes().decode("utf-8") == TEMPLATE_STORAGE_BODY
    # When writing to a file, markup is omitted from the response - matching confluence-get.
    assert "storage" not in report
    called = transport.calls[0]["url"]
    assert "/rest/experimental/template/10020" in called and "expand=body.storage" in called
    assert "/rest/api/" not in called


def test_a_missing_template_points_to_confluence_get_for_pages():
    transport = RouteTransport().add(
        "GET", "/rest/experimental/template/200156", 404, {"statusCode": 404, "message": ""}
    )
    report = taskclose.template_export("200156", client=client(transport))
    assert report["ok"] is False
    assert "404" in report["error"] and "confluence-get" in report["error"]


def test_without_an_id_the_space_templates_are_listed_page_by_page():
    transport = RouteTransport().sequence(
        "GET",
        "/rest/experimental/template/page",
        [
            (
                200,
                {
                    "results": [
                        listed_template("10030", "Аудит кода"),
                        listed_template("10020", "Описание задачи"),
                    ],
                    "start": 0,
                    "limit": 2,
                    "size": 2,
                    "_links": {"base": "https://wiki.example.com", "next": "/rest/experimental/..."},
                },
            ),
            (
                200,
                {
                    "results": [listed_template("10010", "Проектный документ")],
                    "start": 2,
                    "limit": 2,
                    "size": 1,
                    "_links": {"base": "https://wiki.example.com"},
                },
            ),
        ],
    )

    report = taskclose.template_export(space="DOCS", limit=2, client=client(transport))

    assert report["ok"] is True and report["count"] == 3 and report["truncated"] is False
    assert [row["template"] for row in report["templates"]] == ["10030", "10020", "10010"]
    # The envelope reports the server URL once - the template link is still full.
    assert report["templates"][1]["url"].startswith("https://wiki.example.com/pages/templates2/")
    assert report["url"].endswith("listpagetemplates.action?key=DOCS")
    urls = [call["url"] for call in transport.calls]
    assert "spaceKey=DOCS" in urls[0] and "start=2" in urls[1]


def test_the_listing_takes_the_space_of_the_contour():
    transport = RouteTransport().add(
        "GET", "/rest/experimental/template/page", 200, {"results": [], "_links": {}}
    )
    report = taskclose.template_export(profile=CONTOUR, client=client(transport))
    assert report["ok"] is True and report["space"] == "TEST" and report["count"] == 0
    assert "spaceKey=TEST" in transport.calls[0]["url"]


def test_without_an_id_and_a_space_the_command_refuses_before_the_network():
    transport = RouteTransport()
    with pytest.raises(ConfigError, match="пространств"):
        taskclose.template_export("", client=client(transport))
    assert transport.calls == []


def test_the_sibling_rest_root_keeps_the_credentials_and_the_transport():
    transport = RouteTransport()
    api = JsonApi(
        base="https://wiki.example.com/rest/api",
        headers={"Authorization": "Basic секрет"},
        fallback_host="10.0.0.1",
        transport=transport,
    )
    api.login = "alice"
    sibling = confluence.rest_sibling(api, "experimental")
    assert sibling.base == "https://wiki.example.com/rest/experimental"
    assert sibling.headers == api.headers and sibling.transport is transport
    assert (sibling.fallback_host, sibling.login) == ("10.0.0.1", "alice")
    # Negative control: the original client stays on its own REST root.
    assert api.base == "https://wiki.example.com/rest/api"


# -- publish -------------------------------------------------------------------


def prepared(tmp_path, text=PAGE_STORAGE):
    target = tmp_path / "page.xml"
    target.write_text(text, encoding="utf-8", newline="\n")
    return str(target)


def test_publish_refuses_a_file_with_mdash_before_touching_the_network(tmp_path):
    transport = RouteTransport()  # no routes: any request would fail the test
    report = taskclose.page_publish(
        prepared(tmp_path, "<p>Текст &mdash; продолжение</p>"),
        profile=CONTOUR,
        title="Проба",
        parent="200053",
        apply=True,
        force=True,
        client=client(transport),
    )
    assert report["ok"] is False
    assert "типографика" in report["error"]
    assert transport.calls == []


def test_publish_writes_the_report_to_out_even_when_it_refuses(tmp_path):
    """A report is needed even when publish fails, and stdout must be captured via redirection."""
    target = tmp_path / "отчёт.json"
    report = taskclose.page_publish(
        prepared(tmp_path, "<p>Текст &mdash; продолжение</p>"),
        profile=CONTOUR,
        title="Проба",
        parent="200053",
        apply=True,
        force=True,
        out=str(target),
        client=client(RouteTransport()),
    )
    assert report["ok"] is False
    assert report["out"] == str(target)
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["error"] == report["error"]


def test_publish_refuses_a_file_with_an_unknown_entity_before_the_network(tmp_path):
    transport = RouteTransport()  # no routes: any request would fail the test
    report = taskclose.page_publish(
        prepared(tmp_path, "<p>Задача &numero; 5</p>"),
        profile=CONTOUR,
        title="Проба",
        parent="200053",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is False
    assert "&numero;" in report["error"] and "&#8470;" in report["error"]
    assert transport.calls == []


def test_publish_dry_run_does_not_write(tmp_path):
    transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053", "title": "Релиз 2026.1"})
        .add("GET", "/content?", 200, {"results": []})
    )
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        title="Новая страница",
        parent="200053",
        client=client(transport),
    )
    assert report["ok"] is True
    assert report["status"] == "planned"
    assert not transport.made("POST", "/content")


def test_publish_refuses_a_duplicate_title(tmp_path):
    transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": [PAGE]})
    )
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        title=PAGE["title"],
        parent="200053",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is False
    assert "дубли названий" in report["error"]
    assert not transport.made("POST", "/content")


def test_update_of_an_existing_page_demands_force(tmp_path):
    transport = RouteTransport().add("GET", "/content/200156", 200, PAGE)
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        title=PAGE["title"],
        page_id="200156",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is False
    assert "--force" in report["error"]
    assert not transport.made("PUT", "/content/200156")


def test_the_task_page_is_updated_without_force(tmp_path):
    """A project doc is edited 3-4 times per task (tracking, checkpoints, code audit, log), so
    requiring --apply --force every time turns the safety guard into muscle memory. Own
    pages are identified by the task key in the title - the same signal used for MRs.
    """
    own = {**PAGE, "title": "WEB-42 Кэш тарифов и подписок"}
    transport = (
        RouteTransport()
        .add("GET", "/content/200156", 200, own)
        .add("PUT", "/content/200156", 200, own)
        .add("GET", "/content/200156?", 200, own)
    )
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        apply=True,
        client=client(transport),
    )
    assert report["own-page"] is True
    assert transport.made("PUT", "/content/200156")


def test_a_page_of_another_task_still_demands_force(tmp_path):
    """Task key is specified, but the page belongs to another task - the guard stays active."""
    transport = RouteTransport().add("GET", "/content/200156", 200,
                                     {**PAGE, "title": "WEB-7 Совсем другая страница"})
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is False and "--force" in report["error"]
    assert not transport.made("PUT", "/content/200156")


def test_the_refusal_names_the_key_found_in_the_title(tmp_path):
    """The page was renamed for another task: the refusal is right, but it should report the key
    FROM THE TITLE instead of only demanding --force.
    """
    transport = RouteTransport().add(
        "GET", "/content/200156", 200, {**PAGE, "title": "APP-18300 Центр идей в ExtAPI"}
    )
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-141",
        page_id="200156",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is False and report["own-page"] is False
    assert "--issue APP-18300" in report["error"]
    assert report["title-issue-key"] == "APP-18300"
    assert not transport.made("PUT", "/content/200156")


def test_the_refusal_says_when_the_title_has_no_key_at_all(tmp_path):
    transport = RouteTransport().add(
        "GET", "/content/200156", 200, {**PAGE, "title": "Чек-лист без ключа"}
    )
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-141",
        page_id="200156",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is False
    assert "ключа задачи нет" in report["error"] and "--force" in report["error"]
    assert report["title-issue-key"] is None


def test_the_issue_key_is_read_from_the_start_of_the_title():
    assert confluence.title_issue_key("APP-18300 Центр идей") == "APP-18300"
    assert confluence.title_issue_key("WEB-175: хвост ревизии") == "WEB-175"
    assert confluence.title_issue_key("  WEB-5 ") == "WEB-5"
    # Key not at the start does not mark it as an own task page, though it is still shown in the
    # hint.
    assert confluence.title_issue_key("Описание задачи WEB-5") == ""
    assert confluence.title_issue_key("Описание задачи WEB-5", anywhere=True) == "WEB-5"
    assert confluence.title_issue_key("") == ""


# -- base version guard --------------------------------------------------------


def moved_ahead():
    """Task page edited on the server after export: server is at version 4 while the local file is
    from version 2.
    """
    own = {**PAGE, "title": "WEB-42 Кэш тарифов и подписок"}
    transport = (
        RouteTransport()
        .add("GET", "/content/200156", 200, own)
        .add("PUT", "/content/200156", 200, own)
        .add("GET", "/content/200156?", 200, own)
    )
    return own, transport


def test_publish_refuses_when_the_page_moved_ahead_since_the_export(tmp_path):
    """Publishing overwrote concurrent edits made in the Confluence editor; deleting the page does
    not restore them, requiring manual recovery from historical versions.
    """
    _, transport = moved_ahead()
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        base_version="2",
        apply=True,
        force=True,
        client=client(transport),
    )
    assert report["ok"] is False
    assert report["base-version-mismatch"] == {"expected": 2, "actual": 4}
    assert "--base-version 4" in report["error"]
    assert not transport.made("PUT", "/content/200156")


def test_the_version_guard_fires_in_a_dry_run_too(tmp_path):
    """Mismatch must be surfaced BEFORE the user adds --apply to the command."""
    _, transport = moved_ahead()
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        base_version="2",
        client=client(transport),
    )
    assert report["ok"] is False
    assert report.get("status") != "planned"


def test_a_matching_base_version_lets_the_update_through(tmp_path):
    own, transport = moved_ahead()
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        base_version="4",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is True
    assert report["base-version"] == 4
    assert transport.made("PUT", "/content/200156")


def test_without_the_version_the_report_says_it_was_not_checked(tmp_path):
    """Default behavior is unchanged - publish proceeds, but the report does not claim verification
    happened.
    """
    own, transport = moved_ahead()
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is True
    assert report["base-version"] is None
    assert "версия не сверялась" in report["base-version-note"]


def test_a_bad_base_version_is_refused_before_the_network(tmp_path):
    """A guard that fails to verify itself is worse than none: a typo in the version number must
    not silently fall back to an unverified publish.
    """
    transport = RouteTransport()  # no routes: any request would fail the test
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        base_version="v7",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is False
    assert "--base-version" in report["error"]
    assert transport.calls == []


def test_a_base_version_makes_no_sense_when_creating_a_page(tmp_path):
    transport = RouteTransport()
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        title="Новая страница",
        parent="200053",
        base_version="4",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is False
    assert "только при обновлении" in report["error"]
    assert transport.calls == []


def test_an_update_takes_the_title_from_the_page(tmp_path):
    """An existing page's title should not change, and there is no need to require it again: the
    command already fetched the page and knows it.
    """
    own = {**PAGE, "title": "WEB-42 Кэш тарифов и подписок"}
    transport = (
        RouteTransport()
        .add("GET", "/content/200156", 200, own)
        .add("PUT", "/content/200156", 200, own)
        .add("GET", "/content/200156?", 200, own)
    )
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        apply=True,
        client=client(transport),
    )
    assert report["title"] == own["title"]


def test_creating_a_page_still_needs_a_title(tmp_path):
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        parent="200053",
        apply=True,
        client=client(RouteTransport()),
    )
    assert report["ok"] is False and "--title" in report["error"]


def test_publish_is_confirmed_by_reading_the_page_back(tmp_path):
    """Confirmation is done by re-reading: a mismatch with the sent file is a failure."""
    saved = {**PAGE, "id": "700", "body": {"storage": {"value": PAGE_STORAGE}}}
    transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": []})
        .add("POST", "/content", 200, {"id": "700"})
        .add("GET", "/content/700", 200, saved)
    )
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        title="Новая",
        parent="200053",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is True
    assert report["stored-length"] == len(PAGE_STORAGE)


def test_macro_ids_of_confluence_do_not_make_publication_a_failure(tmp_path):
    """Successful publish of a page with macros is a success, not a length mismatch error."""
    saved = {**PAGE, "id": "700", "body": {"storage": {"value": MACRO_STORAGE_SAVED}}}
    transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": []})
        .add("POST", "/content", 200, {"id": "700"})
        .add("GET", "/content/700", 200, saved)
    )
    report = taskclose.page_publish(
        prepared(tmp_path, MACRO_STORAGE),
        profile=CONTOUR,
        title="Новая",
        parent="200053",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is True
    assert "error" not in report
    # Length difference remains visible, but as a note.
    assert report["compare"]["length-delta"] > 0
    assert "ac:macro-id" in report["note"]


def test_publish_warns_when_the_server_normalized_the_storage(tmp_path):
    """The re-read page does not match the sent payload byte-for-byte: the server strips some
    wrappers, causing exact edits (text.count(old) == 1) against a fresh export to fail.
    Warn about this right after publishing rather than when the next edit breaks.
    """
    sent = "<p><span style=\"letter-spacing: 0.0px;\">Текст</span> страницы</p>"
    saved = {**PAGE, "id": "700", "body": {"storage": {"value": "<p>Текст страницы</p>"}}}
    transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": []})
        .add("POST", "/content", 200, {"id": "700"})
        .add("GET", "/content/700", 200, saved)
    )
    report = taskclose.page_publish(
        prepared(tmp_path, sent),
        profile=CONTOUR,
        title="Новая",
        parent="200053",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is True
    assert report["normalized-by-server"] is True
    assert "свежей выгрузке" in report["warning"]


def test_macro_ids_alone_do_not_raise_the_normalization_warning(tmp_path):
    """Negative control: ac:macro-id and stripped line breaks do not count as normalization."""
    saved = {**PAGE, "id": "700", "body": {"storage": {"value": MACRO_STORAGE_SAVED}}}
    transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": []})
        .add("POST", "/content", 200, {"id": "700"})
        .add("GET", "/content/700", 200, saved)
    )
    report = taskclose.page_publish(
        prepared(tmp_path, MACRO_STORAGE),
        profile=CONTOUR,
        title="Новая",
        parent="200053",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is True
    assert report["normalized-by-server"] is False
    assert "warning" not in report


def test_text_changed_by_the_server_still_fails_the_publication(tmp_path):
    """Negative control: text tampering must still be caught after an edit."""
    saved = {**PAGE, "id": "700", "body": {"storage": {"value": MACRO_STORAGE_EDITED}}}
    transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": []})
        .add("POST", "/content", 200, {"id": "700"})
        .add("GET", "/content/700", 200, saved)
    )
    report = taskclose.page_publish(
        prepared(tmp_path, MACRO_STORAGE),
        profile=CONTOUR,
        title="Новая",
        parent="200053",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is False
    assert "по существу" in report["error"] and "Совсем другой текст" in report["error"]


def test_a_page_whose_macro_parameters_confluence_reordered_is_published(tmp_path):
    """The page arrived intact while the server reordered macro parameters: publish succeeds with a
    markup warning instead of a text mismatch error.
    """
    saved = {
        **PAGE,
        "id": "700",
        "body": {"storage": {"value": code_macro(*LANGUAGE_FIRST, macro_id=SAVED_ID)}},
    }
    transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": []})
        .add("POST", "/content", 200, {"id": "700"})
        .add("GET", "/content/700", 200, saved)
    )
    report = taskclose.page_publish(
        prepared(tmp_path, code_macro(*COLLAPSE_FIRST)),
        profile=CONTOUR,
        title="Новая",
        parent="200053",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is True, report.get("error")
    assert "error" not in report
    assert report["compare"]["parameters-reordered"] is True
    assert "переставила параметры" in report["note"]
    assert report["normalized-by-server"] is True


def test_published_page_that_differs_is_reported_as_a_problem(tmp_path):
    saved = {**PAGE, "id": "700", "body": {"storage": {"value": "<p>совсем другое</p>"}}}
    transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": []})
        .add("POST", "/content", 200, {"id": "700"})
        .add("GET", "/content/700", 200, saved)
    )
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        title="Новая",
        parent="200053",
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is False
    assert "отличается" in report["error"]


def test_publish_without_parent_is_refused(tmp_path):
    report = taskclose.page_publish(
        prepared(tmp_path), profile=CONTOUR, title="Новая", client=client(RouteTransport())
    )
    assert report["ok"] is False
    assert "--parent" in report["error"]


def test_publish_without_a_space_anywhere_is_refused(tmp_path):
    """Space is taken from the profile; if missing from both profile and argument, fail."""
    report = taskclose.page_publish(
        prepared(tmp_path),
        title="Новая",
        parent="200053",
        client=client(RouteTransport()),
    )
    assert report["ok"] is False
    assert "--space" in report["error"]


# -- page in report: shared key with doc-new -----------------------------------
#
# Reports for new child pages were previously parsed via page.id and page.url like doc-new,
# yielding empty values because confluence-publish put the --page ID (null for new pages) there
# and placed the page card under result.

NEW_PAGE_URL = "https://wiki.example.com/pages/viewpage.action?pageId=700"


def _created(tmp_path):
    saved = {
        **PAGE, "id": "700", "title": "Новая", "version": {"number": 1},
        "body": {"storage": {"value": PAGE_STORAGE}},
        "_links": {"base": "https://wiki.example.com", "webui": "/pages/viewpage.action?pageId=700"},
    }
    transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": []})
        .add("POST", "/content", 200, {"id": "700"})
        .add("GET", "/content/700", 200, saved)
    )
    return taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        title="Новая",
        parent="200053",
        apply=True,
        client=client(transport),
    )


def test_a_created_page_is_named_by_the_key_of_doc_new(tmp_path):
    report = _created(tmp_path)

    assert report["ok"] is True
    assert report["page"]["id"] == "700" and report["page"]["url"] == NEW_PAGE_URL
    # The card shape matches doc-new: both commands build it with the same helper.
    assert set(report["page"]) == set(confluence.page_card(PAGE))
    # The legacy key stays alongside while older parsers still read it.
    assert report["result"] == report["page"]
    # The compact elemctl output carries the same card rather than a bare ID string.
    assert brief.publish_answer(report, "confluence-publish")["page"] == {
        "id": "700", "title": "Новая", "version": 1, "url": NEW_PAGE_URL,
    }
    assert "страница: 700" in brief.text(report, "confluence-publish")


def test_an_updated_page_is_named_before_and_after_the_write(tmp_path):
    """An update dry-run identifies the page by the server version card, whereas a write uses the
    re-read card.
    """
    own = {**PAGE, "title": "WEB-42 Кэш тарифов и подписок"}
    saved = {**own, "version": {"number": 5}}
    options = dict(profile=CONTOUR, issue="WEB-42", page_id="200156")

    planned = taskclose.page_publish(
        prepared(tmp_path),
        client=client(RouteTransport().add("GET", "/content/200156", 200, own)),
        **options,
    )
    assert planned["status"] == "planned"
    assert planned["page"]["id"] == "200156" and planned["page"]["version"] == 4
    assert planned["page"]["url"] == "https://wiki.example.com/pages/viewpage.action?pageId=200156"

    transport = (
        RouteTransport()
        .sequence("GET", "/content/200156", [(200, own), (200, saved)])
        .add("PUT", "/content/200156", 200, saved)
    )
    written = taskclose.page_publish(prepared(tmp_path), apply=True, client=client(transport), **options)
    assert written["ok"] is True, written
    assert written["page"]["version"] == 5 and written["result"]["version"] == 5
    assert written["current"]["version"] == 4


def test_a_refusal_before_the_network_keeps_the_page_number(tmp_path):
    """A failure before the first request identifies the page by what is known about it: its ID."""
    refused = taskclose.page_publish(
        prepared(tmp_path, "<p>Текст &mdash; продолжение</p>"),
        profile=CONTOUR,
        page_id="200156",
        client=client(RouteTransport()),
    )
    assert refused["ok"] is False and refused["page"] == {"id": "200156"}
    assert brief.publish_answer(refused, "confluence-publish")["page"] == {"id": "200156"}
    # A newly created page does not have an ID yet.
    created = taskclose.page_publish(
        prepared(tmp_path), profile=CONTOUR, title="Новая", client=client(RouteTransport())
    )
    assert created["ok"] is False and created["page"] is None
    assert "page" not in brief.publish_answer(created, "confluence-publish")


# -- draft from reference ------------------------------------------------------


def _blank(issue="WEB-133"):
    from fixtures import TEMPLATE_HEAD_STORAGE

    return confluence.blank_template(TEMPLATE_HEAD_STORAGE, issue)


def test_template_draft_carries_the_key_of_the_new_task():
    """The reference doc belongs to another task: its header key points elsewhere."""
    result = _blank()
    assert '<ac:parameter ac:name="key">WEB-133</ac:parameter>' in result["storage"]
    assert "WEB-5" not in result["storage"]
    assert any("ключ задачи" in note for note in result["changes"])


def test_passed_checkpoints_are_cleared_with_their_dates_and_attempts():
    result = _blank()
    storage = result["storage"]
    assert "<ac:task-status>incomplete</ac:task-status>" in storage
    assert "complete</ac:task-status>" not in storage.replace("incomplete", "")
    assert "<td>1</td>" in storage, "счётчик попыток остался от прошлой задачи"
    assert any("контрольных точек" in note for note in result["changes"])
    assert any("дат" in note for note in result["changes"])


def test_dates_outside_the_checkpoint_table_are_left_alone():
    """In the work log, a date sits next to notes about someone else's work: an undated entry is
    worse than an intact one - the author of the new doc will rewrite it manually.
    """
    storage = _blank()["storage"]
    journal = storage.split("Работа над проектом", 1)[1]
    assert '<time datetime="2026-07-08" />' in journal


def test_blanking_twice_changes_nothing_the_second_time():
    """Negative control: sanitizing a clean draft reports no edits."""
    from fixtures import TEMPLATE_HEAD_STORAGE

    once = confluence.blank_template(TEMPLATE_HEAD_STORAGE, "WEB-133")
    twice = confluence.blank_template(once["storage"], "WEB-133")
    assert twice["changes"] == [] and twice["storage"] == once["storage"]


def test_a_prepared_file_is_not_touched_by_the_blanking():
    """Sanitization applies only to reference drafts: user-written files are left untouched."""
    own = "<h1>Тема</h1><p>Свой текст.</p>"
    assert confluence.blank_template(own, "WEB-133") == {"storage": own, "changes": []}


# -- reparenting a page --------------------------------------------------------


def moved_page(saved_parent="200537"):
    """Update transport: read, write, and re-read afterward."""
    saved = {
        **PAGE,
        "version": {"number": 5},
        "ancestors": [{"id": saved_parent}],
    }
    transport = (
        RouteTransport()
        .add("GET", "/content/200537", 200, {**PAGE, "id": "200537", "title": "Hub"})
        .sequence(
            "GET",
            "/content/200156",
            [(200, PAGE), (200, saved)],
        )
        .add("PUT", "/content/200156", 200, saved)
    )
    return transport


def sent_body(transport, method, fragment):
    """Parsed body of the sent request."""
    import json

    for call in transport.calls:
        if call["method"] == method and fragment in call["url"] and call["data"]:
            return json.loads(call["data"].decode("utf-8"))
    raise AssertionError(f"запрос {method} {fragment} не выполнялся")


def test_update_moves_the_page_under_the_asked_parent(tmp_path):
    """--parent was silently ignored on update: the report showed a move, yet the page stayed put.
    """
    transport = moved_page()
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        parent="200537",
        base_version="4",
        apply=True,
        force=True,
        client=client(transport),
    )
    assert report["ok"] is True
    assert report["parent-move"] == {"from": "200100", "to": "200537"}
    assert sent_body(transport, "PUT", "/content/200156")["ancestors"] == [{"id": "200537"}]
    assert report["result"]["parent"] == "200537"


def test_a_page_already_under_that_parent_is_not_moved(tmp_path):
    """Same parent means no move, so ancestors are omitted from the request."""
    transport = moved_page(saved_parent="200100")
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        parent="200100",
        base_version="4",
        apply=True,
        force=True,
        client=client(transport),
    )
    assert report["ok"] is True
    assert report["parent-move"] is None
    assert "ancestors" not in sent_body(transport, "PUT", "/content/200156")


def test_an_unfulfilled_move_is_a_failure_not_a_success(tmp_path):
    """If the server left the page in place, treat it as a failure rather than reporting success.
    """
    transport = moved_page(saved_parent="200100")  # re-read returned the OLD parent
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        parent="200537",
        base_version="4",
        apply=True,
        force=True,
        client=client(transport),
    )
    assert report["ok"] is False
    assert "перенос НЕ" in report["error"]


def test_the_planned_run_names_the_move(tmp_path):
    transport = moved_page()
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        parent="200537",
        base_version="4",
        client=client(transport),
    )
    assert report["status"] == "planned"
    assert "перенести" in report["message"] and "200537" in report["message"]
    assert not transport.made("PUT", "/content/200156")


# -- own page: task key in title or last-version author ------------------------


def authored(login, *, title=None):
    """Page whose latest version was saved by login."""
    return {
        **PAGE,
        "title": title if title is not None else "Чек-лист настроек фронта",
        "version": {"number": 4, "by": {"username": login, "displayName": "Кто-то"}},
    }


def logged_in(transport, login):
    """Client that knows which account it authenticates as."""
    api = client(transport)
    api.login = login
    return api


def test_the_author_of_the_last_version_makes_the_page_own(tmp_path):
    """A page created by this command used to be treated as foreign and require --force on its
    first update, making habitual --force usage defeat the safety check.
    """
    page = authored("alice")
    transport = (
        RouteTransport()
        .sequence("GET", "/content/200156", [(200, page), (200, {**page, "version": {"number": 5}})])
        .add("PUT", "/content/200156", 200, {**page, "version": {"number": 5}})
    )
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        page_id="200156",
        base_version="4",
        apply=True,
        client=logged_in(transport, "alice"),
    )
    assert report["own-page"] is True
    assert report["own-page-reason"] == "last-version-author"
    assert transport.made("PUT", "/content/200156")


def test_a_page_last_written_by_someone_else_still_demands_force(tmp_path):
    transport = RouteTransport().add("GET", "/content/200156", 200, authored("другой"))
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        page_id="200156",
        base_version="4",
        apply=True,
        client=logged_in(transport, "alice"),
    )
    assert report["ok"] is False
    assert report["own-page"] is False
    assert "--force" in report["error"]
    assert not transport.made("PUT", "/content/200156")


def test_the_issue_key_rule_still_works_when_the_author_is_unknown(tmp_path):
    """Confluence does not always return the author; fall back to the previous rule instead of
    failing.
    """
    page = {**PAGE, "title": "WEB-42 Описание задачи", "version": {"number": 4}}
    transport = (
        RouteTransport()
        .sequence("GET", "/content/200156", [(200, page), (200, {**page, "version": {"number": 5}})])
        .add("PUT", "/content/200156", 200, page)
    )
    report = taskclose.page_publish(
        prepared(tmp_path),
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        base_version="4",
        apply=True,
        client=logged_in(transport, ""),
    )
    assert report["own-page"] is True
    assert report["own-page-reason"] == "issue-key"


def test_the_login_is_compared_without_the_domain_and_the_case():
    assert confluence.same_account("ALICE", r"ACME\alice") is True
    assert confluence.same_account("alice", "alice@example.com") is True
    assert confluence.same_account("alice", "другой") is False
    # An empty side means "nothing to compare", not a match.
    assert confluence.same_account("", "alice") is False
    assert confluence.same_account("alice", "") is False


def test_the_author_is_read_from_whichever_field_the_server_uses():
    assert confluence.version_author({"version": {"by": {"username": "alice"}}}) == "alice"
    assert confluence.version_author({"version": {"by": {"accountId": "5f0e"}}}) == "5f0e"
    assert confluence.version_author({"version": {"number": 4}}) == ""
    assert confluence.version_author(None) == ""


# -- child pages listing --------------------------------------------------------


def child(page_id, title, version=1):
    return {
        "id": page_id,
        "title": title,
        "type": "page",
        "version": {"number": version},
        "_links": {"webui": f"/pages/viewpage.action?pageId={page_id}"},
    }


def test_children_lists_what_already_lies_under_the_parent():
    transport = (
        RouteTransport()
        .add("GET", "/content/200537?", 200, {**PAGE, "id": "200537", "title": "Hub"})
        .add(
            "GET",
            "/content/200537/child/page",
            200,
            {
                "results": [child("1", "Чек-лист"), child("2", "Аудит", 3)],
                "_links": {"base": "https://wiki.example.com"},
            },
        )
    )
    report = taskclose.page_children("200537", profile=CONTOUR, client=client(transport))

    assert report["ok"] is True
    assert report["title"] == "Hub"
    assert report["count"] == 2
    assert [row["title"] for row in report["children"]] == ["Чек-лист", "Аудит"]
    assert report["children"][1]["version"] == 3
    # The envelope provides the server URL once; without carrying it over, links would be
    # relative.
    assert report["children"][0]["url"].startswith("https://wiki.example.com/")
    assert report["truncated"] is False


def test_children_walks_the_pages_of_the_listing():
    transport = (
        RouteTransport()
        .add("GET", "/content/200537?", 200, {**PAGE, "id": "200537"})
        .sequence(
            "GET",
            "/content/200537/child/page",
            [
                (200, {"results": [child("1", "Первая")], "_links": {"next": "/rest/api/..."}}),
                (200, {"results": [child("2", "Вторая")], "_links": {}}),
            ],
        )
    )
    report = taskclose.page_children("200537", profile=CONTOUR, client=client(transport))

    assert [row["id"] for row in report["children"]] == ["1", "2"]
    assert report["truncated"] is False


def test_children_of_a_missing_page_is_a_refusal():
    transport = RouteTransport().add("GET", "/content/999?", 404, {"message": "No content"})
    report = taskclose.page_children("999", profile=CONTOUR, client=client(transport))

    assert report["ok"] is False
    assert "999" in report["error"]


def test_page_export_and_children_validate_page_and_page_id_conflict_before_network():
    from devflowctl.errors import ConfigError

    no_calls = RouteTransport()
    api_client = client(no_calls)

    with pytest.raises(ConfigError, match="два разных идентификатора страницы"):
        taskclose.page_export(page="111", page_id="222", profile=CONTOUR, client=api_client)
    with pytest.raises(ConfigError, match="два разных идентификатора страницы"):
        taskclose.page_children(page="111", page_id="222", profile=CONTOUR, client=api_client)
    with pytest.raises(ConfigError, match="не указан идентификатор"):
        taskclose.page_export(profile=CONTOUR, client=api_client)
    with pytest.raises(ConfigError, match="не указан идентификатор"):
        taskclose.page_children(profile=CONTOUR, client=api_client)
    assert no_calls.calls == []

    transport = (
        RouteTransport()
        .add("GET", "/content/200156?", 200, PAGE)
        .add("GET", "/content/200156/child/page", 200, {"results": [], "_links": {}})
    )
    rep_get = taskclose.page_export(page="200156", page_id="200156", profile=CONTOUR, client=client(transport))
    assert rep_get["ok"] is True and rep_get["id"] == "200156"
    rep_ch = taskclose.page_children(page="200156", page_id="200156", profile=CONTOUR, client=client(transport))
    assert rep_ch["ok"] is True and rep_ch["count"] == 0


# -- attachments ----------------------------------------------------------------


def attachment(att_id, title, size=1024, version=1):
    return {
        "id": att_id,
        "title": title,
        "version": {"number": version},
        "extensions": {"fileSize": size, "mediaType": "image/png"},
        "_links": {"download": f"/download/attachments/200156/{title}"},
    }


def attach_routes(existing=(), page_id="200156"):
    return (
        RouteTransport()
        .add("GET", f"/content/{page_id}?", 200, {**PAGE, "id": page_id})
        .add(
            "GET",
            f"/content/{page_id}/child/attachment",
            200,
            {"results": list(existing), "_links": {"base": "https://wiki.example.com"}},
        )
    )


def test_attachments_without_files_is_the_listing():
    """list mode: show existing page attachments (id, name, size, version)."""
    transport = attach_routes([attachment("att1", "снимок.png", size=2048, version=3)])
    report = taskclose.page_attach("200156", profile=CONTOUR, client=client(transport))

    assert report["ok"] is True and report["apply"] is False
    assert report["count"] == 1
    row = report["attachments"][0]
    assert row["title"] == "снимок.png" and row["size"] == 2048 and row["version"] == 3
    assert row["url"].startswith("https://wiki.example.com/")
    # Nothing was uploaded: listing is read-only.
    assert not transport.made("POST", "/child/attachment")


def test_a_dry_run_shows_the_plan_and_uploads_nothing(tmp_path):
    """Same rule as publish: print the plan without --apply."""
    new = tmp_path / "схема.png"
    new.write_bytes(b"PNG")
    transport = attach_routes([attachment("att1", "снимок.png")])

    report = taskclose.page_attach(
        "200156", files=[str(new)], profile=CONTOUR, client=client(transport)
    )

    assert report["ok"] is True and report["apply"] is False
    assert [step["name"] for step in report["planned"]] == ["схема.png"]
    assert report["planned"][0]["how"] == "создание"
    assert not transport.made("POST", "/child/attachment")


def test_a_file_named_like_an_existing_attachment_becomes_its_new_version(tmp_path):
    """Otherwise the page accumulates "screenshot.png", "screenshot-1.png" while markup links to
    the old one.
    """
    same = tmp_path / "снимок.png"
    same.write_bytes("PNG-новый".encode("utf-8"))
    transport = attach_routes([attachment("att1", "снимок.png")])
    transport.add(
        "POST",
        "/child/attachment/att1/data",
        200,
        {"results": [attachment("att1", "снимок.png", version=2)]},
    )

    report = taskclose.page_attach(
        "200156", files=[str(same)], apply=True, comment="кадр перснят",
        profile=CONTOUR, client=client(transport),
    )

    assert report["ok"] is True and report["apply"] is True
    assert report["uploaded"][0]["how"] == "обновление"
    assert report["uploaded"][0]["id"] == "att1"
    sent = [c for c in transport.calls if c["method"] == "POST"][0]
    assert "/child/attachment/att1/data" in sent["url"]
    # Without this header, Confluence rejects the request with an XSRF check error.
    assert sent["headers"]["X-Atlassian-Token"] == "nocheck"
    assert sent["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    body = sent["data"]
    assert "PNG-новый".encode("utf-8") in body
    assert "снимок.png".encode("utf-8") in body
    assert "кадр перснят".encode("utf-8") in body


def _parse_multipart(content_type: str, body: bytes) -> list[tuple[dict[str, str], bytes]]:
    prefix = "multipart/form-data; boundary="
    assert content_type.startswith(prefix)
    boundary = content_type[len(prefix):].encode("ascii")
    closing = b"--" + boundary + b"--\r\n"
    assert body.endswith(closing)
    raw_parts = body[: -len(closing)].split(b"--" + boundary + b"\r\n")
    assert raw_parts[0] == b""
    parts = []
    for chunk in raw_parts[1:]:
        assert chunk.endswith(b"\r\n")
        head, payload = chunk[:-2].split(b"\r\n\r\n", 1)
        headers = {}
        for line in head.decode("utf-8").split("\r\n"):
            key, value = line.split(": ", 1)
            headers[key] = value
        parts.append((headers, payload))
    return parts


def test_multipart_marks_text_parts_as_utf8_for_cyrillic_comment(tmp_path):
    """Without charset=utf-8, Confluence reads comment as ISO-8859-1 and fails with HTTP 500 over
    255 bytes.
    """
    sample = tmp_path / "снимок экрана.png"
    sample.write_bytes(b"\x89PNG\r\n\x1a\n\x00data")
    long_cyrillic = (
        'Обновленная заставка в стиле технологии прикладного контура и скриншоты с названиями '
        '"Сервис уведомлений", "Очередь сообщений", "Сообщение очереди"'
    )
    assert len(long_cyrillic) <= 255
    assert len(long_cyrillic.encode("utf-8")) > 255

    content_type, body = confluence.multipart(
        [("minorEdit", "true"), ("comment", long_cyrillic)],
        [("file", sample)],
    )

    parts = _parse_multipart(content_type, body)
    assert len(parts) == 3

    minor_headers, minor_body = parts[0]
    assert minor_headers["Content-Disposition"] == 'form-data; name="minorEdit"'
    assert minor_headers["Content-Type"] == "text/plain; charset=utf-8"
    assert minor_body == b"true"

    comment_headers, comment_body = parts[1]
    assert comment_headers["Content-Disposition"] == 'form-data; name="comment"'
    assert comment_headers["Content-Type"] == "text/plain; charset=utf-8"
    assert comment_body == long_cyrillic.encode("utf-8")
    assert comment_body.decode("utf-8") == long_cyrillic

    file_headers, file_body = parts[2]
    assert file_headers["Content-Disposition"] == 'form-data; name="file"; filename="снимок экрана.png"'
    assert file_headers["Content-Type"] == "image/png"
    assert file_body == b"\x89PNG\r\n\x1a\n\x00data"
    assert confluence._disposition_quote('a"b\\c.png') == r'a\"b\\c.png'


def test_attach_with_cyrillic_comment_and_without_comment_builds_valid_multipart(tmp_path):
    sample = tmp_path / "adm-00-splash.png"
    sample.write_bytes(b"PNG-bytes")
    comment = 'Заставка прикладного контура – "Сервис уведомлений" и заказы'
    transport = RouteTransport()
    transport.add("POST", "/child/attachment/att1/data", 200, {"results": [attachment("att1", sample.name, version=2)]})
    transport.add("POST", "/child/attachment", 200, {"results": [attachment("att2", sample.name, version=1)]})
    api = client(transport)

    data_with, reply_with = confluence.attach(
        api, "200929", sample, attachment_id="att1", comment=comment
    )
    assert reply_with.ok and data_with is not None
    sent_with = transport.calls[-1]
    assert sent_with["headers"]["X-Atlassian-Token"] == "nocheck"
    parts_with = _parse_multipart(sent_with["headers"]["Content-Type"], sent_with["data"])
    assert [h["Content-Disposition"] for h, _ in parts_with] == [
        'form-data; name="minorEdit"',
        'form-data; name="comment"',
        'form-data; name="file"; filename="adm-00-splash.png"',
    ]
    assert parts_with[1][0]["Content-Type"] == "text/plain; charset=utf-8"
    assert parts_with[1][1] == comment.encode("utf-8")

    for empty in ("", None):
        data_no, reply_no = confluence.attach(api, "200929", sample, comment=empty or "")
        assert reply_no.ok and data_no is not None
        sent_no = transport.calls[-1]
        assert sent_no["headers"]["X-Atlassian-Token"] == "nocheck"
        parts_no = _parse_multipart(sent_no["headers"]["Content-Type"], sent_no["data"])
        assert [h["Content-Disposition"] for h, _ in parts_no] == [
            'form-data; name="minorEdit"',
            'form-data; name="file"; filename="adm-00-splash.png"',
        ]
        assert parts_no[0][0]["Content-Type"] == "text/plain; charset=utf-8"
        assert b'name="comment"' not in sent_no["data"]


def test_a_new_file_goes_into_the_collection(tmp_path):
    new = tmp_path / "схема.png"
    new.write_bytes(b"PNG")
    transport = attach_routes()
    transport.add("POST", "/child/attachment", 200, {"results": [attachment("att9", "схема.png")]})

    report = taskclose.page_attach(
        "200156", files=[str(new)], apply=True, profile=CONTOUR, client=client(transport)
    )

    assert report["uploaded"][0]["how"] == "создание" and report["uploaded"][0]["id"] == "att9"
    sent = [c for c in transport.calls if c["method"] == "POST"][0]
    assert sent["url"].endswith("/child/attachment")


def test_a_pattern_takes_the_whole_set_at_once(tmp_path):
    """Twenty attachments on a page is normal; no need to list them one by one."""
    for name in ("кадр-1.png", "кадр-2.png", "заметка.md"):
        (tmp_path / name).write_bytes(b"x")
    transport = attach_routes()

    report = taskclose.page_attach(
        "200156", pattern=str(tmp_path / "*.png"), profile=CONTOUR, client=client(transport)
    )

    assert [step["name"] for step in report["planned"]] == ["кадр-1.png", "кадр-2.png"]


def test_a_pattern_that_found_nothing_is_refused_before_a_single_request(tmp_path):
    transport = attach_routes()
    with pytest.raises(ConfigError):
        taskclose.page_attach(
            "200156", pattern=str(tmp_path / "*.png"), profile=CONTOUR, client=client(transport)
        )
    assert transport.calls == []


def test_a_missing_file_is_refused_before_a_single_request(tmp_path):
    transport = attach_routes()
    with pytest.raises(ConfigError):
        taskclose.page_attach(
            "200156", files=[str(tmp_path / "нет-такого.png")],
            profile=CONTOUR, client=client(transport),
        )
    assert transport.calls == []


def test_the_upload_is_confirmed_by_rereading_the_listing(tmp_path):
    """Response status is not confirmation: re-read the page and verify against its attachment
    list.
    """
    new = tmp_path / "схема.png"
    new.write_bytes(b"PNG")
    transport = (
        RouteTransport()
        .add("GET", "/content/200156?", 200, PAGE)
        .sequence(
            "GET",
            "/content/200156/child/attachment",
            [
                (200, {"results": [], "_links": {}}),
                (200, {"results": [], "_links": {}}),
            ],
        )
        .add("POST", "/child/attachment", 200, {"results": [attachment("att9", "схема.png")]})
    )

    report = taskclose.page_attach(
        "200156", files=[str(new)], apply=True, profile=CONTOUR, client=client(transport)
    )

    assert report["ok"] is False
    assert "схема.png" in report["problems"][0]


def test_a_refusal_of_the_server_is_told_in_words(tmp_path):
    new = tmp_path / "схема.png"
    new.write_bytes(b"PNG")
    transport = attach_routes()
    transport.add("POST", "/child/attachment", 403, {"message": "Not permitted"})

    report = taskclose.page_attach(
        "200156", files=[str(new)], apply=True, profile=CONTOUR, client=client(transport)
    )

    assert report["ok"] is False and report["problems"]
    assert "схема.png" in report["problems"][0]


def test_attachments_of_a_missing_page_is_a_refusal():
    transport = RouteTransport().add("GET", "/content/999?", 404, {"message": "No content"})
    report = taskclose.page_attach("999", profile=CONTOUR, client=client(transport))

    assert report["ok"] is False and "999" in report["error"]


# -- concise upload output ------------------------------------------------------
#
# Previously, uploading multiple attachments printed the full JSON response (both uploaded items
# and the re-read list with long encoded URLs, ~6 KB of context) when only count, names, and
# problems are needed.

SEVEN = ["кадр-1.png", "кадр-2.png", "кадр-3.png", "кадр-4.png", "кадр-5.png", "схема.svg"]


def seven_uploaded(tmp_path, out=""):
    """Seven files: one matching an existing attachment and six new; list before and after."""
    for index, name in enumerate(["снимок.png", *SEVEN]):
        (tmp_path / name).write_bytes(b"x" * (1024 * (index + 1) + 300))
    before = [attachment("att1", "снимок.png", version=2)]
    after = [attachment("att1", "снимок.png", size=1324, version=3)] + [
        attachment(f"att{index + 10}", name, size=1024 * (index + 2) + 300)
        for index, name in enumerate(SEVEN)
    ]
    transport = (
        RouteTransport()
        .add("GET", "/content/200156?", 200, PAGE)
        .sequence(
            "GET",
            "/content/200156/child/attachment",
            [
                (200, {"results": before, "_links": {"base": "https://wiki.example.com"}}),
                (200, {"results": after, "_links": {"base": "https://wiki.example.com"}}),
            ],
        )
        .add("POST", "/child/attachment/att1/data", 200, {"results": [after[0]]})
        .add("POST", "/child/attachment", 200, {"results": [after[1]]})
    )
    return taskclose.page_attach(
        "200156",
        pattern=str(tmp_path / "*.*"),
        apply=True,
        out=out,
        profile=CONTOUR,
        client=client(transport),
    )


def test_the_brief_answer_of_an_upload_is_a_line_per_file(tmp_path):
    report = seven_uploaded(tmp_path)
    assert report["ok"] is True, report

    answer = brief.attach_answer(report)

    assert answer["count"] == 7 and answer["problems"] == []
    assert "attachments" not in answer
    assert {item["name"]: item["result"] for item in answer["uploaded"]}["снимок.png"] == (
        "новая версия 3"
    )
    assert {item["result"] for item in answer["uploaded"] if item["name"] != "снимок.png"} == {
        "создано"
    }
    # Seven lines instead of a full report: compact output is several times smaller.
    full = len(json.dumps(report, ensure_ascii=False))
    short = len(json.dumps(answer, ensure_ascii=False))
    assert short * 3 < full, (short, full)

    lines = brief.text(report, "confluence-attach").splitlines()
    assert lines[0].startswith("confluence-attach · ok · загрузка · ")
    assert "снимок.png – 1,3 КБ – новая версия 3" in lines
    assert "кадр-1.png – 2,3 КБ – создано" in lines
    assert "вложений у страницы: 7" in lines
    assert not any("download" in line for line in lines)


def test_the_full_report_of_an_upload_goes_to_the_out_file(tmp_path):
    target = tmp_path / "отчёт" / "вложения.json"
    target.parent.mkdir()
    upload = tmp_path / "файлы"
    upload.mkdir()
    report = seven_uploaded(upload, out=str(target))

    stored = json.loads(target.read_text(encoding="utf-8"))
    assert stored["count"] == 7 and len(stored["attachments"]) == 7
    assert stored["attachments"][0]["url"].startswith("https://wiki.example.com/download/")
    assert brief.attach_answer(report)["out"] == str(target)


def test_the_brief_plan_and_listing_name_each_file(tmp_path):
    new = tmp_path / "схема.png"
    new.write_bytes(b"PNG")
    same = tmp_path / "снимок.png"
    same.write_bytes(b"x" * 2048)
    transport = attach_routes([attachment("att1", "снимок.png", size=5 * 1024 * 1024, version=4)])

    plan = taskclose.page_attach(
        "200156", files=[str(new), str(same)], profile=CONTOUR, client=client(transport)
    )
    listing = taskclose.page_attach("200156", profile=CONTOUR, client=client(transport))

    assert {item["name"]: item["result"] for item in brief.attach_answer(plan)["planned"]} == {
        "схема.png": "будет создано", "снимок.png": "будет новая версия",
    }
    plan_lines = brief.text(plan, "confluence-attach").splitlines()
    assert "сухой прогон" in plan_lines[0]
    assert "схема.png – 3 Б – будет создано" in plan_lines
    assert brief.attach_answer(listing)["attachments"] == [
        {"id": "att1", "title": "снимок.png", "size": 5 * 1024 * 1024, "version": 4}
    ]
    assert "снимок.png – 5,0 МБ – версия 4" in brief.text(listing, "confluence-attach")


def test_the_out_key_of_the_cli_is_the_report_file():
    parsed = cli.build_parser().parse_args(["confluence-attach", "200156", "--out", "r.json"])
    assert parsed.report == "r.json"
    assert commands.CONFLUENCE_ATTACH.compact is brief.attach_answer


# -- multiple files per call ----------------------------------------------------
#
# Previously, --file was single-valued so repeated flags silently overwrote earlier files and
# only reported the last one. Now --file is repeatable and the report lists EVERY specified file
# as uploaded, failed, or skipped.


def test_every_repeated_file_is_uploaded(tmp_path):
    names = ["кадр-1.png", "кадр-2.png", "схема.svg"]
    for name in names:
        (tmp_path / name).write_bytes(b"x")
    transport = attach_routes()
    transport.add("POST", "/child/attachment", 200, {"results": [attachment("att9", "кадр.png")]})

    report = taskclose.page_attach(
        "200156", files=[str(tmp_path / name) for name in names], apply=True,
        profile=CONTOUR, client=client(transport),
    )

    assert [item["name"] for item in report["uploaded"]] == names
    assert len([c for c in transport.calls if c["method"] == "POST"]) == 3


def test_masks_repeat_too(tmp_path):
    (tmp_path / "кадры").mkdir()
    (tmp_path / "схемы").mkdir()
    (tmp_path / "кадры" / "кадр.png").write_bytes(b"x")
    (tmp_path / "схемы" / "схема.svg").write_bytes(b"x")
    transport = attach_routes()

    report = taskclose.page_attach(
        "200156",
        pattern=[str(tmp_path / "кадры" / "*.png"), str(tmp_path / "схемы" / "*.svg")],
        profile=CONTOUR, client=client(transport),
    )

    assert [step["name"] for step in report["planned"]] == ["кадр.png", "схема.svg"]


def test_two_files_with_one_name_become_one_upload_and_a_skip(tmp_path):
    """A page holds one attachment per filename: a second file would overwrite the first as a new
    version.
    """
    (tmp_path / "stage").mkdir()
    (tmp_path / "prod").mkdir()
    first = tmp_path / "stage" / "кадр.png"
    second = tmp_path / "prod" / "кадр.png"
    first.write_bytes(b"stage")
    second.write_bytes(b"prod-prod")
    transport = attach_routes()
    transport.add("POST", "/child/attachment", 200, {"results": [attachment("att9", "кадр.png")]})

    plan = taskclose.page_attach(
        "200156", files=[str(first), str(second)], profile=CONTOUR, client=client(transport),
    )
    assert [step["file"] for step in plan["planned"]] == [str(first)]
    (skipped,) = plan["skipped"]
    assert skipped["file"] == str(second) and skipped["how"] == "пропуск"
    assert str(first) in skipped["reason"]

    done = taskclose.page_attach(
        "200156", files=[str(first), str(second)], apply=True,
        profile=CONTOUR, client=client(transport),
    )
    assert len([c for c in transport.calls if c["method"] == "POST"]) == 1
    assert [item["file"] for item in done["uploaded"]] == [str(first)]
    assert [item["file"] for item in done["skipped"]] == [str(second)]

    lines = brief.text(done, "confluence-attach").splitlines()
    assert any(line.startswith("кадр.png – 5 Б – создано") for line in lines)
    assert any(
        line.startswith("кадр.png – 9 Б – пропущен: имя уже у файла ") for line in lines
    ), lines
    answer = brief.attach_answer(done)
    assert [item["result"] for item in answer["skipped"]] == [
        f"пропущен: имя уже у файла {first} этого вызова"
    ]


def test_the_same_file_named_twice_is_one_upload_and_no_skip(tmp_path):
    """A flag and a glob pointing to the same file count as one file, not a duplicate name."""
    same = tmp_path / "кадр.png"
    same.write_bytes(b"x")
    transport = attach_routes()

    plan = taskclose.page_attach(
        "200156", files=[str(same)], pattern=str(tmp_path / "*.png"),
        profile=CONTOUR, client=client(transport),
    )

    assert [step["name"] for step in plan["planned"]] == ["кадр.png"]
    assert "skipped" not in plan


def test_a_file_the_server_refused_has_its_own_line(tmp_path):
    good = tmp_path / "кадр.png"
    bad = tmp_path / "схема.svg"
    good.write_bytes(b"x")
    bad.write_bytes(b"x")
    after = [attachment("att9", "кадр.png")]
    transport = (
        RouteTransport()
        .add("GET", "/content/200156?", 200, PAGE)
        .sequence("GET", "/content/200156/child/attachment", [
            (200, {"results": [], "_links": {}}),
            (200, {"results": after, "_links": {}}),
        ])
        # First response fails ("схема.svg" goes first), second succeeds.
        .sequence("POST", "/child/attachment", [
            (413, {"message": "Request Entity Too Large"}),
            (200, {"results": after}),
        ])
    )

    report = taskclose.page_attach(
        "200156", files=[str(bad), str(good)], apply=True,
        profile=CONTOUR, client=client(transport),
    )

    assert report["ok"] is False
    assert [item["name"] for item in report["failed"]] == ["схема.svg"]
    assert [item["name"] for item in report["uploaded"]] == ["кадр.png"]
    # A file rejected by the server is not also reported as missing after upload.
    assert len(report["problems"]) == 1 and "схема.svg" in report["problems"][0]
    lines = brief.text(report, "confluence-attach").splitlines()
    failed = [line for line in lines if line.startswith("схема.svg")]
    assert failed and "не загружен: " in failed[0]
    # The reason is shown on the file line and not repeated as a separate problem line.
    assert not any(line.startswith("проблема: ") and "схема.svg" in line for line in lines)
    assert [item["name"] for item in brief.attach_answer(report)["failed"]] == ["схема.svg"]


# -- checklist toggles ----------------------------------------------------------
#
# Previously, toggling checklist items required reading full storage (~130 KB) and patching
# ac:task-id via custom scripts. This fake mirrors that layout: list items under a heading, a
# nested sub-item, and a table row with Stage/Prod checkboxes and description in an adjacent
# cell.


def checkbox(task_id, status="incomplete", body="&nbsp;"):
    return (
        f"<ac:task><ac:task-id>{task_id}</ac:task-id><ac:task-status>{status}</ac:task-status>"
        f"<ac:task-body>{body}</ac:task-body></ac:task>"
    )


def checkbox_list(*boxes):
    return "<ac:task-list>" + "".join(boxes) + "</ac:task-list>"


CHECKLIST = (
    "<h1>Подготовка</h1>"
    + checkbox_list(
        checkbox(1, "complete", "Завести стенд <strong>demo-app</strong>"),
        checkbox(2, "incomplete", "Проверить вход" + checkbox_list(checkbox(3, body="под администратором"))),
    )
    + "<h2>Запуск</h2>"
    "<table><colgroup><col /><col /></colgroup><tbody>"
    "<tr><th>№</th><th>Проверка</th><th>Stage</th><th>Prod</th></tr>"
    "<tr><td>1</td><td>Robots.txt закрывает кабинет</td>"
    f"<td>{checkbox_list(checkbox(7, 'complete'))}</td><td>{checkbox_list(checkbox(8))}</td></tr>"
    "<tr><td>2</td><td>Карта сайта отдается</td>"
    f"<td>{checkbox_list(checkbox(9, 'complete'))}</td><td>{checkbox_list(checkbox(10))}</td></tr>"
    "</tbody></table>"
    # A code block containing checkbox markup is text, not a checkbox.
    "<ac:structured-macro ac:name=\"code\" ac:macro-id=\"m1\"><ac:plain-text-body><![CDATA["
    "<ac:task><ac:task-id>99</ac:task-id><ac:task-status>incomplete</ac:task-status></ac:task>"
    "]]></ac:plain-text-body></ac:structured-macro>"
)
CHECKLIST_ID = "200470"


def test_the_listing_names_each_checkbox_with_its_place():
    cards = confluence.tasks(CHECKLIST)

    assert [card["id"] for card in cards] == ["1", "2", "3", "7", "8", "9", "10"]
    assert cards[0] == {
        "id": "1", "status": "complete", "text": "Завести стенд demo-app", "section": "Подготовка",
    }
    # A sub-item is a separate checkbox and is not pulled into the parent item's text.
    assert cards[1]["text"] == "Проверить вход" and cards[2]["text"] == "под администратором"
    assert cards[4] == {
        "id": "8", "status": "incomplete", "text": "", "section": "Запуск",
        "table": 1, "row": 1, "column": 4, "column-name": "Prod",
        "row-text": "1 Robots.txt закрывает кабинет",
    }
    assert (cards[5]["row"], cards[5]["column-name"]) == (2, "Stage")


def test_markup_inside_a_code_block_is_not_a_checkbox():
    assert "99" not in [card["id"] for card in confluence.tasks(CHECKLIST)]


# Live checklist parsing revealed two bugs: inline tag boundaries inserted an unwanted space
# before punctuation, and header table
# checkboxes before the first heading fell back to a sectionless column/row label. This fake
# mirrors that page: a header table ("Готовность | checkboxes") followed by a section with an
# item table.

HEADED_CHECKLIST = (
    "<table><tbody>"
    "<tr><th>Автор</th><td><ac:link><ri:user ri:userkey=\"u1\" /></ac:link></td></tr>"
    "<tr><th>Готовность</th><td><div class=\"content-wrapper\">"
    + checkbox_list(checkbox(1, "complete", "Подготовлен"))
    + checkbox_list(checkbox(
        2, body="<span class=\"placeholder-inline-tasks\">Выполнен в продуктиве</span>"
    ))
    + "</div></td></tr></tbody></table>"
    "<h2>1. Подготовка</h2>"
    "<table><tbody><tr><th>№</th><th>Пункт</th><th>Stage</th></tr>"
    "<tr><td>2</td><td><p>Сверить список материалов с <strong>обрезанным кодом</strong>: "
    "предел поля &quot;Код&quot; &ndash; 50 символов</p></td>"
    f"<td>{checkbox_list(checkbox(6))}</td></tr>"
    "</tbody></table>"
)


def test_inline_elements_join_the_text_without_a_space():
    text = confluence.plain_text(
        "<p>Сверить с <strong>обрезанным кодом</strong>: предел, суффикс <code>-news</code>: "
        "так, адрес (<code>?locale=</code>), ответ <code>404</code>, а "
        "<ac:link><ri:page ri:content-title=\"Х\" /><ac:plain-text-link-body><![CDATA[страница]]>"
        "</ac:plain-text-link-body></ac:link>.</p><p>Второй</p><ul><li>раз</li><li>два</li></ul>"
        "строка<br />перенос<table><tr><td>1</td><td>ячейка</td></tr></table>"
    )
    assert text == (
        "Сверить с обрезанным кодом: предел, суффикс -news: так, адрес (?locale=), ответ 404, "
        "а страница. Второй раз два строка перенос 1 ячейка"
    )


def test_a_tag_that_only_starts_like_an_inline_one_still_parts_the_text():
    """<section> is not <s>, <br> is not <b>: tag names must match in full."""
    assert confluence.plain_text("<p>раз</p><section>два</section>три<br/>четыре") == (
        "раз два три четыре"
    )


def test_the_checkboxes_before_the_first_heading_get_a_section_and_their_row_name():
    cards = confluence.tasks(HEADED_CHECKLIST)

    assert [card["id"] for card in cards] == ["1", "2", "6"]
    assert cards[0]["section"] == confluence.TASK_TOP_SECTION == "начало страницы"
    assert (cards[0]["row-name"], cards[0]["text"]) == ("Готовность", "Подготовлен")
    assert (cards[1]["row-name"], cards[1]["text"]) == ("Готовность", "Выполнен в продуктиве")
    assert cards[2]["section"] == "1. Подготовка" and "row-name" not in cards[2]
    assert cards[2]["row-text"].startswith(
        "2 Сверить список материалов с обрезанным кодом: предел поля \"Код\""
    )


def test_a_page_without_headings_gets_no_section_at_all():
    cards = confluence.tasks(checkbox_list(checkbox(1, body="Раз"), checkbox(2, body="Два")))
    assert [card.get("section") for card in cards] == [None, None]


def test_the_brief_names_the_top_section_and_the_row_of_a_key_value_table():
    report = {
        "ok": True, "mode": "list", "title": "Чек-лист", "version": 6,
        "tasks": confluence.tasks(HEADED_CHECKLIST), "count": 3, "complete": 1, "incomplete": 2,
    }

    lines = brief.text(report, "confluence-tasks").splitlines()

    assert lines[1] == "раздел: начало страницы"
    assert lines[2].strip() == "[x] 1 · Готовность · Подготовлен"
    assert lines[3].strip() == "[ ] 2 · Готовность · Выполнен в продуктиве"
    assert lines[4] == "раздел: 1. Подготовка"
    assert lines[5].strip().startswith(
        "[ ] 6 · Stage · строка 1 · 2 Сверить список материалов с обрезанным кодом: предел"
    )
    short = brief.tasks_answer(report)
    assert short["sections"][0]["section"] == "начало страницы"
    assert short["sections"][0]["tasks"][0]["row-name"] == "Готовность"


def test_the_columns_count_the_cells_they_span():
    storage = (
        "<table><tbody><tr><th colspan=\"2\">Пункт</th><th>Prod</th></tr>"
        f"<tr><td>1</td><td>Кэш</td><td>{checkbox_list(checkbox(4))}</td></tr>"
        f"<tr><td colspan=\"2\">Метрика</td><td>{checkbox_list(checkbox(5))}</td></tr>"
        "</tbody></table>"
    )
    cards = confluence.tasks(storage)
    assert [(card["row"], card["column"], card["column-name"]) for card in cards] == [
        (1, 3, "Prod"), (2, 3, "Prod"),
    ]


def blank_statuses(text):
    """Storage without status strings, verifying that nothing else changed."""
    return text.replace("incomplete", "#").replace("complete", "#")


def test_the_status_change_touches_nothing_but_the_status():
    """The rest of the markup is sent back byte-for-byte unchanged: the page is not rewritten."""
    changed = confluence.with_task_statuses(CHECKLIST, {1: "complete", 4: "complete", 0: "incomplete"})

    assert [card["status"] for card in confluence.tasks(changed)] == [
        "incomplete", "complete", "incomplete", "complete", "complete", "complete", "incomplete",
    ]
    assert blank_statuses(changed) == blank_statuses(CHECKLIST)


class ChecklistServer:
    """Single-page Confluence mock for checklists: GET returns the page, PUT replaces it.

    keep controls what the server stores from PUT (default: keep as-is), used to simulate a
    server that fails to persist checkbox status changes.
    """

    def __init__(self, storage=CHECKLIST, version=7, keep=None):
        self.storage, self.version = storage, version
        self.keep = keep or (lambda text: text)
        self.calls = []

    def page(self):
        return {
            **PAGE, "id": CHECKLIST_ID, "title": "Чек-лист запуска",
            "version": {"number": self.version},
            "body": {"storage": {"value": self.storage, "representation": "storage"}},
        }

    def request(self, method, url, *, headers=None, data=None, timeout=60.0):
        self.calls.append({"method": method, "url": url, "data": data})
        assert f"/content/{CHECKLIST_ID}" in url, url
        if method == "PUT":
            sent = json.loads(data)
            self.storage = self.keep(sent["body"]["storage"]["value"])
            self.version = sent["version"]["number"]
        body = json.dumps(self.page(), ensure_ascii=False).encode("utf-8")
        return HttpResponse(200, {}, body)

    def made(self, method) -> bool:
        return any(call["method"] == method for call in self.calls)


def checklist(server, **options):
    return taskclose.page_tasks(CHECKLIST_ID, profile=CONTOUR, client=client(server), **options)


def test_without_a_choice_the_command_lists_the_checkboxes():
    server = ChecklistServer()
    report = checklist(server)

    assert report["ok"] is True and report["mode"] == "list"
    assert (report["count"], report["complete"], report["incomplete"]) == (7, 3, 4)
    assert (report["version"], report["base-version"]) == (7, 7)
    assert [card["id"] for card in report["tasks"]] == ["1", "2", "3", "7", "8", "9", "10"]
    assert not server.made("PUT")


def test_the_choice_by_id_is_a_plan_until_apply():
    server = ChecklistServer()
    report = checklist(server, tick=["8", "10"], untick=["1"])

    assert report["ok"] is True and report["mode"] == "dry-run"
    assert report["status"] == "planned" and report["needs"] == "--apply"
    assert [(item["id"], item["from"], item["to"]) for item in report["changes"]] == [
        ("1", "complete", "incomplete"), ("8", "incomplete", "complete"),
        ("10", "incomplete", "complete"),
    ]
    assert "версия не сверялась" in report["base-version-note"]
    assert not server.made("PUT")


def test_the_ids_may_come_as_one_string_with_commas():
    """Core elemctl uses single-valued flags here: item numbers are comma-separated."""
    report = checklist(ChecklistServer(), tick="8, 10")
    assert [item["id"] for item in report["changes"]] == ["8", "10"]


def test_the_apply_writes_only_the_statuses_and_reads_the_page_back():
    server = ChecklistServer()
    report = checklist(server, tick=["8"], untick=["1"], base_version="7", apply=True)

    assert report["ok"] is True, report
    assert report["status"] == "done" and report["problems"] == []
    assert (report["version-before"], report["version"], report["base-version"]) == (7, 8, 8)
    assert (report["complete"], report["incomplete"]) == (3, 4)
    sent = json.loads([call for call in server.calls if call["method"] == "PUT"][0]["data"])
    stored = sent["body"]["storage"]["value"]
    assert sent["version"]["number"] == 8 and sent["title"] == "Чек-лист запуска"
    assert [card["status"] for card in confluence.tasks(stored)] == [
        "incomplete", "incomplete", "incomplete", "complete", "complete", "complete", "incomplete",
    ]
    # Apart from the two checkbox statuses, storage is identical byte-for-byte.
    assert blank_statuses(stored) == blank_statuses(CHECKLIST)


def test_a_status_the_server_did_not_keep_is_a_problem():
    """Verify by re-reading: HTTP status alone proves nothing."""
    server = ChecklistServer(keep=lambda text: CHECKLIST)
    report = checklist(server, tick=["8"], apply=True)

    assert report["ok"] is False
    assert any("флажок 8" in problem for problem in report["problems"])


def test_a_checkbox_already_in_place_is_named_and_not_written():
    server = ChecklistServer()
    report = checklist(server, tick=["7"], untick=["10"], apply=True)

    assert report["ok"] is True and report["status"] == "nothing"
    assert [(item["id"], item["why"]) for item in report["unchanged"]] == [
        ("7", "уже отмечен"), ("10", "уже снят"),
    ]
    assert not server.made("PUT")


def test_the_choice_by_text_finds_the_row_of_an_empty_table_checkbox():
    report = checklist(ChecklistServer(), tick_text=["robots"], column="prod")

    (change,) = report["changes"]
    assert (change["id"], change["column-name"], change["row"]) == ("8", "Prod", 1)
    assert change["by"] == "текст \"robots\""


def test_a_text_that_fits_several_checkboxes_is_refused_with_the_candidates():
    """A table row has two checkboxes (Stage and Prod) sharing the same row description."""
    server = ChecklistServer()
    report = checklist(server, tick_text=["Карта сайта"], apply=True)

    assert report["ok"] is False and not server.made("PUT")
    (ambiguous,) = report["ambiguous"]
    assert [card["id"] for card in ambiguous["candidates"]] == ["9", "10"]
    assert "--column" in report["error"]

    lines = brief.text(report, "confluence-tasks").splitlines()
    assert "подходят к \"Карта сайта\":" in lines
    assert "    [x] 9 · Stage · строка 2 · 2 Карта сайта отдается" in lines


def test_unknown_ids_and_contradictions_are_refused_before_any_write():
    server = ChecklistServer()
    report = checklist(server, tick=["8", "42"], untick=["8"], tick_text=["нет такого"], apply=True)

    assert report["ok"] is False and not server.made("PUT")
    assert report["unknown-ids"] == ["42"] and report["not-found"] == ["нет такого"]
    assert report["conflicts"][0]["id"] == "8"
    for words in ("нет флажков с ид 42", "\"нет такого\" не нашелся", "флажок 8 выбран"):
        assert words in report["error"], words


def test_the_version_guard_fires_before_the_choice_is_written():
    """confluence-publish rule: reject if the page was modified after listing."""
    server = ChecklistServer(version=9)
    report = checklist(server, tick=["8"], base_version="7", apply=True)

    assert report["ok"] is False and not server.made("PUT")
    assert report["base-version-mismatch"] == {"expected": 7, "actual": 9}
    assert "--base-version 9" in report["error"]


def test_a_bad_version_is_refused_before_the_network():
    server = ChecklistServer()
    report = checklist(server, tick=["8"], base_version="седьмая")
    assert report["ok"] is False and server.calls == []


def test_the_brief_listing_names_the_section_once():
    lines = brief.text(checklist(ChecklistServer()), "confluence-tasks").splitlines()

    assert lines[0] == "confluence-tasks · ok · перечень · Чек-лист запуска · версия 7"
    assert lines[1:5] == [
        "раздел: Подготовка",
        "    [x] 1 · Завести стенд demo-app",
        "    [ ] 2 · Проверить вход",
        "    [ ] 3 · под администратором",
    ]
    assert "    [ ] 8 · Prod · строка 1 · 1 Robots.txt закрывает кабинет" in lines
    assert "флажков: 7, отмечено 3, не отмечено 4" in lines


def test_the_brief_answer_of_the_listing_goes_by_sections():
    answer = brief.tasks_answer(checklist(ChecklistServer()))

    assert (answer["count"], answer["base-version"]) == (7, 7)
    assert "tasks" not in answer
    first, second = answer["sections"]
    assert first["section"] == "Подготовка" and len(first["tasks"]) == 3
    assert second["tasks"][1] == {
        "id": "8", "status": "incomplete", "label": "1 Robots.txt закрывает кабинет",
        "row": 1, "column": "Prod",
    }


def test_the_brief_answer_of_a_write_names_the_changes():
    report = checklist(ChecklistServer(), tick=["8"], untick=["7"], base_version="7", apply=True)
    answer = brief.tasks_answer(report)

    assert (answer["version-before"], answer["version"]) == (7, 8)
    assert [(item["id"], item["to"]) for item in answer["changes"]] == [
        ("7", "incomplete"), ("8", "complete"),
    ]
    assert answer["problems"] == []
    lines = brief.text(report, "confluence-tasks").splitlines()
    assert lines[0] == "confluence-tasks · ok · запись · Чек-лист запуска · версия 8 (была 7)"
    assert "снят 7 · Stage · строка 1 · 1 Robots.txt закрывает кабинет" in lines
    assert "отмечен 8 · Prod · строка 1 · 1 Robots.txt закрывает кабинет" in lines


def test_the_out_file_of_the_checkboxes_is_the_report_file_of_the_cli():
    parsed = cli.build_parser().parse_args(["confluence-tasks", CHECKLIST_ID, "--out", "r.json"])
    assert parsed.report == "r.json"
    assert commands.CONFLUENCE_TASKS.compact is brief.tasks_answer


# -- version comment in confluence-publish --------------------------------------


def test_confluence_update_omits_empty_message_and_sends_utf8_cyrillic_message():
    captured = []

    class CaptureTransport:
        def request(self, method, url, *, headers=None, data=None, timeout=None):
            captured.append((method, url, headers or {}, data))
            return HttpResponse(200, {}, b'{"id": "200156", "version": {"number": 5}}')

    api = JsonApi(base="https://wiki.example.com/rest/api", transport=CaptureTransport())
    confluence.update(api, page_id="200156", title="Заголовок", storage="<p>Текст</p>", version=4)
    without_msg = json.loads(captured[0][3].decode("utf-8"))
    assert without_msg["version"] == {"number": 5}

    comment = "Обновлен раздел Анализ – уточнена схема обмена"
    confluence.update(
        api, page_id="200156", title="Заголовок", storage="<p>Текст</p>", version=4, message=f"  {comment}  "
    )
    raw = captured[1][3]
    assert comment.encode("utf-8") in raw
    with_msg = json.loads(raw.decode("utf-8"))
    assert with_msg["version"] == {"number": 5, "message": comment}


def test_page_publish_message_is_shown_in_plan_and_forwarded_on_apply(tmp_path):
    own = {**PAGE, "title": "WEB-42 Кэш тарифов и подписок"}
    saved = {**own, "version": {"number": 5}}
    comment = "Уточнены формулировки и кириллица – проверка UTF-8"
    source = prepared(tmp_path)

    planned = taskclose.page_publish(
        source,
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        message=comment,
        client=client(RouteTransport().add("GET", "/content/200156", 200, own)),
    )
    assert planned["ok"] is True and planned["status"] == "planned"
    assert planned["version-message"] == comment
    assert f'с комментарием версии "{comment}"' in planned["message"]
    assert brief.publish_answer(planned, "confluence-publish")["version-message"] == comment
    assert f"комментарий версии: {comment}" in brief.text(planned, "confluence-publish")

    transport = (
        RouteTransport()
        .sequence("GET", "/content/200156", [(200, own), (200, saved)])
        .add("PUT", "/content/200156", 200, saved)
    )
    written = taskclose.page_publish(
        source,
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        message=comment,
        apply=True,
        client=client(transport),
    )
    assert written["ok"] is True, written
    assert written["version-message"] == comment
    assert brief.publish_answer(written, "confluence-publish")["version-message"] == comment
    put = [c for c in transport.calls if c["method"] == "PUT"][0]
    assert comment.encode("utf-8") in put["data"]
    assert json.loads(put["data"].decode("utf-8"))["version"] == {"number": 5, "message": comment}


def test_page_publish_message_works_with_section_and_from_md(tmp_path):
    live_storage = "<h1>Анализ</h1><p>Старый текст анализа.</p><h1>Журнал</h1><p>Строка.</p>"
    own = {
        **PAGE,
        "title": "WEB-42 Документ",
        "body": {"storage": {"value": live_storage}},
    }
    expected_storage = "<h1>Анализ</h1><p>Новый текст анализа.</p><h1>Журнал</h1><p>Строка.</p>"
    saved = {**own, "version": {"number": 5}, "body": {"storage": {"value": expected_storage}}}
    md_file = tmp_path / "анализ.md"
    md_file.write_text("# Анализ\n\nНовый текст анализа.\n", encoding="utf-8")
    comment = "Точечное обновление раздела Анализ из Markdown"

    transport = (
        RouteTransport()
        .sequence("GET", "/content/200156", [(200, own), (200, saved)])
        .add("PUT", "/content/200156", 200, saved)
    )
    report = taskclose.page_publish(
        from_md=str(md_file),
        section="Анализ",
        profile=CONTOUR,
        issue="WEB-42",
        page_id="200156",
        message=comment,
        apply=True,
        client=client(transport),
    )
    assert report["ok"] is True, report
    assert report["version-message"] == comment
    put = [c for c in transport.calls if c["method"] == "PUT"][0]
    assert comment.encode("utf-8") in put["data"]
    assert json.loads(put["data"].decode("utf-8"))["version"] == {"number": 5, "message": comment}


def test_page_publish_message_on_create_is_ignored_with_warning(tmp_path):
    source = prepared(tmp_path)
    dry_transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": []})
    )
    planned = taskclose.page_publish(
        source,
        profile=CONTOUR,
        title="Новая страница",
        parent="200053",
        message="Первая версия",
        client=client(dry_transport),
    )
    assert planned["ok"] is True and planned["status"] == "planned"
    assert "version-message" not in planned
    assert "--message" in planned["version-message-ignored"]
    assert "--page" in planned["version-message-ignored"]
    planned_ans = brief.publish_answer(planned, "confluence-publish")
    assert planned_ans["version-message-ignored"] == planned["version-message-ignored"]
    assert "version-message" not in planned_ans
    planned_text = brief.text(planned, "confluence-publish")
    assert f"внимание: {planned['version-message-ignored']}" in planned_text

    saved = {**PAGE, "id": "700", "title": "Новая страница", "version": {"number": 1}}
    apply_transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": []})
        .add("POST", "/content", 200, {"id": "700"})
        .add("GET", "/content/700", 200, saved)
    )
    created = taskclose.page_publish(
        source,
        profile=CONTOUR,
        title="Новая страница",
        parent="200053",
        message="Первая версия",
        apply=True,
        client=client(apply_transport),
    )
    assert created["ok"] is True, created
    assert "version-message" not in created
    assert "--message" in created["version-message-ignored"]
    post_call = next(c for c in apply_transport.calls if c["method"] == "POST")
    post_payload = json.loads(post_call["data"].decode("utf-8"))
    assert "version" not in post_payload
    created_ans = brief.publish_answer(created, "confluence-publish")
    assert created_ans["version-message-ignored"] == created["version-message-ignored"]
    assert "version-message" not in created_ans
    assert f"внимание: {created['version-message-ignored']}" in brief.text(
        created, "confluence-publish"
    )

    try:
        i18n.set_lang("en")
        en_planned = taskclose.page_publish(
            source,
            profile=CONTOUR,
            title="Новая страница",
            parent="200053",
            message="Initial version",
            client=client(dry_transport),
        )
        en_text = brief.text(en_planned, "confluence-publish")
        assert "warning: --message" in en_text
    finally:
        i18n.set_lang(None)

    # --base-version without --page remains a strict error before any network call.
    strict_transport = RouteTransport()
    refused_base = taskclose.page_publish(
        source,
        profile=CONTOUR,
        title="Новая страница",
        parent="200053",
        base_version="3",
        client=client(strict_transport),
    )
    assert refused_base["ok"] is False
    assert "--base-version" in refused_base["error"]
    assert strict_transport.calls == []

    # A whitespace-only message is treated as unset and produces no ignored warning.
    blank_transport = (
        RouteTransport()
        .add("GET", "/content/200053", 200, {**PAGE, "id": "200053"})
        .add("GET", "/content?", 200, {"results": []})
        .add("POST", "/content", 200, {"id": "700"})
        .add("GET", "/content/700", 200, saved)
    )
    created_blank = taskclose.page_publish(
        source,
        profile=CONTOUR,
        title="Новая страница",
        parent="200053",
        message="   ",
        apply=True,
        client=client(blank_transport),
    )
    assert created_blank["ok"] is True
    assert "version-message" not in created_blank
    assert "version-message-ignored" not in created_blank


def test_confluence_publish_cli_accepts_message_option():
    parsed = cli.build_parser().parse_args(
        ["confluence-publish", "page.xml", "--page", "200156", "--message", "Правка раздела"]
    )
    assert parsed.file == "page.xml"
    assert parsed.page == "200156"
    assert parsed.message == "Правка раздела"


def test_attach_delete_dry_run_matches_name_and_id_and_deletes_nothing():
    """--delete dry run resolves targets by name and id, deduplicates them, and sends no DELETE."""
    transport = attach_routes([
        attachment("att1", "old.png", size=1024, version=2),
        attachment("att2", "keep.png", size=512, version=1),
        attachment("att3", "draft.svg", size=2048, version=1),
    ])

    report = taskclose.page_attach(
        "200156",
        delete=["old.png", "att1", "att3"],
        profile=CONTOUR,
        client=client(transport),
    )

    assert report["ok"] is True
    assert report["apply"] is False
    assert report["action"] == "delete"
    assert report["missing"] == []
    assert [(item["id"], item["name"], item["matched-by"]) for item in report["planned"]] == [
        ("att1", "old.png", "title"),
        ("att3", "draft.svg", "id"),
    ]
    assert not transport.made("DELETE", "/content/")


def test_attach_delete_refuses_missing_without_partial_deletion():
    """Missing name/id aborts both dry run and --apply without sending DELETE."""
    existing = [attachment("att1", "old.png", size=1024, version=1)]

    for apply_flag in (False, True):
        transport = attach_routes(existing)
        report = taskclose.page_attach(
            "200156",
            delete=["old.png", "absent.png", "att999"],
            apply=apply_flag,
            profile=CONTOUR,
            client=client(transport),
        )
        assert report["ok"] is False
        assert report["action"] == "delete"
        assert report["apply"] is apply_flag
        assert [item["id"] for item in report["planned"]] == ["att1"]
        assert report["missing"] == ["absent.png", "att999"]
        assert "absent.png" in report["error"] and "att999" in report["error"]
        assert not transport.made("DELETE", "/content/")


def test_attach_delete_apply_deletes_and_verifies_by_reread():
    """With --apply, deletes via DELETE /rest/api/content/{id} and verifies by re-reading."""
    att1 = attachment("att1", "old.png", size=1024, version=2)
    att2 = attachment("att2", "keep.png", size=512, version=1)
    transport = (
        RouteTransport()
        .add("GET", "/content/200156?", 200, PAGE)
        .sequence("GET", "/content/200156/child/attachment", [
            (200, {"results": [att1, att2], "_links": {"base": "https://wiki.example.com"}}),
            (200, {"results": [att2], "_links": {"base": "https://wiki.example.com"}}),
        ])
        .add("DELETE", "/content/att1", 204, "")
    )

    report = taskclose.page_attach(
        "200156",
        delete=["old.png"],
        apply=True,
        profile=CONTOUR,
        client=client(transport),
    )

    assert report["ok"] is True
    assert report["apply"] is True
    assert report["action"] == "delete"
    assert report["verified"] is True
    assert report["problems"] == []
    assert [item["id"] for item in report["deleted"]] == ["att1"]
    assert report["count"] == 1
    assert [item["id"] for item in report["attachments"]] == ["att2"]
    delete_calls = [c for c in transport.calls if c["method"] == "DELETE"]
    assert len(delete_calls) == 1
    assert delete_calls[0]["url"].endswith("/rest/api/content/att1")
    assert delete_calls[0]["headers"]["X-Atlassian-Token"] == "nocheck"


def test_attach_delete_reports_unverified_when_attachment_remains():
    """If the server returns 204 but re-reading still shows the attachment, return ok=False,
    verified=False.
    """
    att1 = attachment("att1", "old.png", size=1024, version=1)
    transport = attach_routes([att1]).add("DELETE", "/content/att1", 204, "")

    report = taskclose.page_attach(
        "200156",
        delete=["att1"],
        apply=True,
        profile=CONTOUR,
        client=client(transport),
    )

    assert report["ok"] is False
    assert report["verified"] is False
    assert any("old.png" in p for p in report["problems"])


def test_attach_delete_rejects_upload_and_comment_combinations_before_network(tmp_path):
    """Incompatible flags --delete with --file/--pattern/--comment are rejected before any request.
    """
    sample = tmp_path / "img.png"
    sample.write_bytes(b"PNG")
    transport = RouteTransport()

    with pytest.raises(ConfigError, match="не сочетается с загрузкой"):
        taskclose.page_attach(
            "200156", files=[str(sample)], delete=["old.png"],
            profile=CONTOUR, client=client(transport),
        )
    with pytest.raises(ConfigError, match="не сочетается с загрузкой"):
        taskclose.page_attach(
            "200156", pattern=[str(tmp_path / "*.png")], delete=["old.png"],
            profile=CONTOUR, client=client(transport),
        )
    with pytest.raises(ConfigError, match="--comment"):
        taskclose.page_attach(
            "200156", delete=["old.png"], comment="пояснение",
            profile=CONTOUR, client=client(transport),
        )
    assert transport.calls == []


def test_page_export_supports_text_markdown_and_version_diff(tmp_path):
    """confluence-get supports --format (storage/text/markdown/md), --version, and --diff-version.
    """
    v5_storage = (
        "<h1>Варианты</h1>"
        "<p><ac:structured-macro ac:name=\"status\">"
        "<ac:parameter ac:name=\"title\">Рассматривается</ac:parameter>"
        "<ac:parameter ac:name=\"\" /></ac:structured-macro> Вариант 1</p>"
    )
    v7_storage = (
        "<h1>Варианты</h1>"
        "<p><ac:structured-macro ac:name=\"status\">"
        "<ac:parameter ac:name=\"colour\">Green</ac:parameter>"
        "<ac:parameter ac:name=\"title\">Выбран</ac:parameter>"
        "<ac:parameter ac:name=\"\" /></ac:structured-macro> Вариант 1</p>"
        "<p>Добавлено обоснование</p>"
    )
    page_v5 = {
        **PAGE,
        "version": {"number": 5, "by": {"username": "author"}, "when": "2026-12-01T10:00:00.000+03:00"},
        "body": {"storage": {"value": v5_storage}},
    }
    page_v7 = {
        **PAGE,
        "version": {"number": 7, "by": {"username": "alice"}, "when": "2026-12-10T12:00:00.000+03:00"},
        "body": {"storage": {"value": v7_storage}},
    }

    # 1. Export to markdown/md and text (including saving to --out)
    md_out = tmp_path / "page.md"
    tr_md = RouteTransport().add("GET", "/content/200156?", 200, page_v7)
    rep_md = taskclose.page_export(
        "200156", format="md", out=str(md_out), body=True, profile=CONTOUR, client=client(tr_md)
    )
    assert rep_md["ok"] is True
    assert rep_md["format"] == "markdown"
    assert "[status:Выбран|Green] Вариант 1" in rep_md["content"]
    assert md_out.read_text(encoding="utf-8") == rep_md["content"]

    tr_txt = RouteTransport().add("GET", "/content/200156?", 200, page_v7)
    rep_txt = taskclose.page_export(
        "200156", format="text", body=True, profile=CONTOUR, client=client(tr_txt)
    )
    assert rep_txt["ok"] is True
    assert rep_txt["format"] == "text"
    assert "[Выбран] Вариант 1" in rep_txt["content"]
    assert "Добавлено обоснование" in rep_txt["content"]

    # 2. Diff two versions: --diff-version 5 against current v7 (defaults to markdown)
    diff_out = tmp_path / "diff.patch"
    tr_diff = (
        RouteTransport()
        .add("GET", "status=historical&version=5", 200, page_v5)
        .add("GET", "/content/200156?", 200, page_v7)
    )
    rep_diff = taskclose.page_export(
        "200156", diff_version=5, out=str(diff_out), body=True, profile=CONTOUR, client=client(tr_diff)
    )
    assert rep_diff["ok"] is True
    assert rep_diff["format"] == "markdown"
    assert rep_diff["from-version"] == 5
    assert rep_diff["to-version"] == 7
    assert rep_diff["changed"] is True
    assert rep_diff["added-lines"] >= 2
    assert rep_diff["removed-lines"] >= 1
    assert "-[status:Рассматривается] Вариант 1" in rep_diff["diff"]
    assert "+[status:Выбран|Green] Вариант 1" in rep_diff["diff"]
    assert "+Добавлено обоснование" in rep_diff["diff"]
    assert diff_out.read_text(encoding="utf-8") == rep_diff["diff"]

    # 3. Diff with explicit --version and --format text, plus same-version shortcut (no extra
    # request)
    tr_same = RouteTransport().add("GET", "/content/200156?", 200, page_v7)
    rep_same = taskclose.page_export(
        "200156", diff_version=7, format="text", profile=CONTOUR, client=client(tr_same)
    )
    assert rep_same["ok"] is True
    assert rep_same["changed"] is False
    assert rep_same["diff"] == ""
    assert len(tr_same.calls) == 1

    # 4. Invalid format and non-positive version are rejected before network I/O
    empty = RouteTransport()
    with pytest.raises(ConfigError, match="неизвестный формат"):
        taskclose.page_export("200156", format="html", profile=CONTOUR, client=client(empty))
    with pytest.raises(ConfigError, match="положительным целым"):
        taskclose.page_export("200156", diff_version=0, profile=CONTOUR, client=client(empty))
    with pytest.raises(ConfigError, match="положительным целым"):
        taskclose.page_export("200156", version=True, profile=CONTOUR, client=client(empty))
    with pytest.raises(ConfigError, match="положительным целым"):
        taskclose.page_export("200156", diff_version=False, profile=CONTOUR, client=client(empty))
    assert empty.calls == []

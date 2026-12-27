"""Command declarations for Confluence and project documents."""

from __future__ import annotations

from .. import brief, i18n, pdoc, searchops, taskclose, taskstart
from .common import (
    BUDGET_HELP,
    CONFLUENCE_SEARCH_NOTE,
    DOC_NEW_NOTE,
    PAGE_NOTE,
    PROFILE_HELP,
    PUBLISH_NOTE,
    Option,
    Spec,
    _profile,
    credentials,
    listed,
    tls_choice,
)

DOC_NEW_HELP = (
    "проектный документ задачи: страница Confluence под страницей этапа плюс "
    "ссылка на неё в самой задаче; по умолчанию сухой прогон. Заготовку (--out) команда "
    "собирает из шаблона пространства \"Проектный документ\" (document-space-template "
    "профиля либо --space-template): автор, задача jira-макросом и первая строка журнала "
    "подставляются сами, разделы остаются с подсказками шаблона – их пишет человек. "
    "Страница прошлого проекта (--template) – основа только по явному ключу"
)


def doc_new(
    runtime,
    /,
    *,
    issue="",
    profile="",
    template="",
    space_template="",
    author="",
    parent="",
    stage="",
    file="",  # noqa: A002 - argument name is user-visible (--file)
    from_md="",
    budget=(),
    no_check=False,
    out="",
    title="",
    space="",
    apply=False,
    force=False,
    no_link=False,
    link_in_description=False,
    jira_base="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the project document creation command."""
    contour = _profile(profile)
    runtime.say(f"контур: {contour.name} ({contour.source})")
    runtime.say(f"документ задачи {issue}: {'выполнение' if apply else 'сухой прогон'}")
    report = taskstart.doc_new(
        issue or "",
        profile=contour,
        template=template or "",
        space_template=str(space_template or ""),
        author=author or "",
        parent=parent or "",
        stage=stage or "",
        file=file or "",
        from_md=from_md or "",
        budgets=listed(budget),
        no_check=bool(no_check),
        out=out or "",
        title=title or "",
        space=space or "",
        apply=bool(apply),
        force=bool(force),
        link=not bool(no_link),
        link_in_description=bool(link_in_description),
        jira_base=jira_base or "",
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
        log=runtime.say,
    )
    for key in ("page-message", "link", "warning"):
        value = report.get(key)
        message = value.get("message") if isinstance(value, dict) else value
        if message:
            runtime.say(f"{key}: {message}")
    return report


DOC_NEW = Spec(
    name="doc-new",
    help=DOC_NEW_HELP,
    handler=doc_new,
    arguments=[
        Option("--issue", help="ключ задачи, например WEB-35", required=True),
        Option("--profile", help=PROFILE_HELP),
        Option(
            "--file",
            help="подготовленный человеком файл UTF-8 со storage-разметкой – основной путь",
        ),
        Option(
            "--from-md",
            help=(
                "файл или каталог Markdown проектного документа: разделы компилируются в "
                "storage XHTML и подставляются в шаблон пространства без скриптов сборки"
            ),
        ),
        Option("--budget", help=BUDGET_HELP, multiple=True),
        Option(
            "--no-check",
            type=bool,
            help="пропустить проверку бюджетов слов по разделам (типографика и XML все равно проверяются)",
        ),
        Option(
            "--space-template",
            help=(
                "шаблон пространства Confluence (templateId), из которого собирается заготовка "
                "(по умолчанию document-space-template из секции проекта в профиле); номер "
                "шаблона называет confluence-template без идентификатора"
            ),
        ),
        Option(
            "--template",
            help=(
                "страница-эталон (документ прошлого проекта), с которой снимается заготовка "
                "вместо шаблона пространства; без ключа эталон document-template берётся, "
                "только когда шаблона в профиле нет"
            ),
        ),
        Option(
            "--author",
            help=(
                "логин автора проекта для шапки и первой строки журнала заготовки из шаблона "
                "(по умолчанию учётная запись Confluence, которой идёт прогон)"
            ),
        ),
        Option(
            "--out",
            help="записать разметку документа в файл UTF-8 – заготовка для правки",
            cli_help=(
                "записать разметку документа в файл UTF-8 – заготовка для правки; "
                "отчёт – ключом --report"
            ),
        ),
        Option("--parent", help="страница-родитель (по умолчанию – страница этапа из [stages])"),
        Option("--stage", help="этап задачи, если у неё нет поля этапа (по умолчанию из профиля)"),
        Option("--title", help="заголовок страницы (по умолчанию \"<КЛЮЧ> <тема задачи>\")"),
        Option("--space", help="ключ пространства (по умолчанию из секции проекта в профиле)"),
        Option("--no-link", type=bool, help="не вписывать ссылку на документ в задачу"),
        Option(
            "--link-in-description",
            type=bool,
            help=(
                "вписать ссылку ПЕРВОЙ СТРОКОЙ описания задачи, а не в поле "
                "\"Проектный документ\" – для проектов, где такого поля на экране нет; "
                "описание не переписывается, ссылка встаёт перед ним"
            ),
        ),
        Option("--apply", type=bool, help="создавать страницу, а не показывать план"),
        Option(
            "--force",
            type=bool,
            help=(
                "разрешить публикацию эталона без правки и перезапись ссылки, уже "
                "вписанной в задачу"
            ),
        ),
        *credentials(jira=True, confluence=True),
    ],
    compact=brief.doc_new_answer,
    compact_note=DOC_NEW_NOTE,
)



# -- Confluence ----------------------------------------------------------------

CONFLUENCE_GET_HELP = (
    "выгрузить страницу Confluence в формате storage (по умолчанию), text или markdown/md "
    "(с подписями макросов status и телом макросов expand/panel/info/note/warning/code/jira), "
    "отрендеренный HTML (--view), выбранную версию (--version) либо unified diff двух версий "
    "(--diff-version), сохранить в файл UTF-8 (--out / --save / --output) и показать заголовки (h1/h2)"
)


def confluence_get(
    runtime,
    /,
    *,
    page="",
    page_id="",
    id="",  # noqa: A002 - option name --id is user-visible
    profile="",
    out="",
    save="",
    output="",
    body=False,
    format="",  # noqa: A002 - argument name is user-facing (--format)
    version=None,
    diff_version=None,
    view=False,
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the page export command."""
    resolved = taskclose._resolve_page_id(page, page_id, id_alias=id, label="страницы Confluence")
    resolved_out = taskclose._resolve_str_aliases(
        (("out", out), ("save", save), ("output", output)), label="пути сохранения"
    )
    contour = _profile(profile)
    runtime.say(f"Confluence GET {resolved} (контур {contour.name})")
    return taskclose.page_export(
        resolved,
        profile=contour,
        out=resolved_out,
        body=bool(body),
        format=format or "",
        version=version,
        diff_version=diff_version,
        view=bool(view),
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


CONFLUENCE_GET = Spec(
    name="confluence-get",
    help=CONFLUENCE_GET_HELP,
    handler=confluence_get,
    compact=brief.page_answer,
    compact_note=PAGE_NOTE,
    arguments=[
        Option(
            "page",
            help="идентификатор страницы, например 200156 (принимается и ключом --page, --page-id или --id)",
            required=True,
            cli_alias="--page",
        ),
        Option(
            "--page-id",
            help="синоним page: идентификатор страницы, например 200156",
            alias_of="page",
        ),
        Option(
            "--id",
            help="синоним page: идентификатор страницы, например 200156",
            alias_of="page",
        ),
        Option("--profile", help=PROFILE_HELP),
        Option(
            "--format",
            choices=("storage", "text", "markdown", "md"),
            help=(
                "формат вывода: storage (по умолчанию для выгрузки), text или markdown/md "
                "(по умолчанию markdown при --diff-version)"
            ),
        ),
        Option(
            "--version",
            type=int,
            help="номер версии страницы (по умолчанию текущая; с --diff-version – конечная версия сравнения)",
        ),
        Option(
            "--diff-version",
            type=int,
            help=(
                "сравнить указанную базовую версию с текущей (или с --version) в виде unified diff "
                "в выбранном формате (по умолчанию markdown)"
            ),
        ),
        Option(
            "--view",
            type=bool,
            help="запросить отрендеренный HTML (expand=body.view) вместо storage – для проверки диаграмм и макросов",
        ),
        Option(
            "--out",
            help="записать содержимое страницы или diff в файл UTF-8 (принимается и --save / --output)",
            cli_help="записать содержимое страницы или diff в файл UTF-8 (принимается и --save / --output); отчёт – ключом --report",
        ),
        Option(
            "--save",
            alias_of="out",
            help="синоним --out: записать содержимое страницы или diff в файл UTF-8",
        ),
        Option(
            "--output",
            alias_of="out",
            help="синоним --out: записать содержимое страницы или diff в файл UTF-8",
        ),
        Option("--body", type=bool, help="печатать содержимое (storage/text/markdown/body.view) или diff целиком без обрезки"),
        *credentials(confluence=True),
    ],
)


CONFLUENCE_VERSIONS_HELP = (
    "история версий страницы Confluence: номер, автор, время и комментарий. "
    "С --version и --out выгружает storage выбранной исторической версии. Только чтение"
)


def confluence_versions(
    runtime,
    /,
    *,
    page="",
    page_id="",
    id="",  # noqa: A002 - option name --id is user-visible
    version=None,
    out="",
    limit=100,
    profile="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for reading page version history."""
    resolved = taskclose._resolve_page_id(page, page_id, id_alias=id, label="страницы Confluence")
    contour = _profile(profile)
    what = (
        f"версия {version} страницы {resolved}"
        if version is not None
        else f"версии страницы {resolved}"
    )
    runtime.say(f"Confluence {what} (контур {contour.name})")
    return taskclose.page_versions(
        resolved,
        profile=contour,
        version=version,
        out=out or "",
        limit=limit or 100,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


CONFLUENCE_VERSIONS = Spec(
    name="confluence-versions",
    help=CONFLUENCE_VERSIONS_HELP,
    handler=confluence_versions,
    arguments=[
        Option(
            "page",
            help="идентификатор страницы, например 200156 (принимается и ключом --page, --page-id или --id)",
            required=True,
            cli_alias="--page",
        ),
        Option(
            "--page-id",
            help="синоним page: идентификатор страницы, например 200156",
            alias_of="page",
        ),
        Option(
            "--id",
            help="синоним page: идентификатор страницы, например 200156",
            alias_of="page",
        ),
        Option("--version", type=int, help="номер версии, storage которой нужно выгрузить"),
        Option("--out", help="записать storage выбранной версии в файл UTF-8"),
        Option("--limit", type=int, default=100, help="строк истории в одном запросе выдачи (до 200)"),
        Option("--profile", help=PROFILE_HELP),
        *credentials(confluence=True),
    ],
)


CONFLUENCE_TEMPLATE_HELP = (
    "шаблон пространства Confluence – как confluence-get, но для шаблона: storage в файл "
    "UTF-8 и заголовки (h1/h2); без идентификатора – перечень шаблонов пространства (--space, "
    "по умолчанию из профиля) с ид, именем и описанием. Шаблоны сервер отдаёт на "
    "/rest/experimental/template: /rest/api/template у Confluence Server 7.4 отвечает 404. "
    "Только чтение"
)


def confluence_template(
    runtime,
    /,
    *,
    template="",
    id="",  # noqa: A002 - option name --id is user-visible
    profile="",
    space="",
    out="",
    body=False,
    limit=100,
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for reading a space template."""
    resolved = taskclose._resolve_str_alias(
        template, id, primary_name="template", alias_name="id", label="идентификатора шаблона"
    )
    contour = _profile(profile)
    what = (
        f"шаблон {resolved}"
        if resolved
        else f"шаблоны пространства {space or contour.confluence.space}"
    )
    runtime.say(f"Confluence {what} (контур {contour.name})")
    return taskclose.template_export(
        resolved,
        profile=contour,
        space=space or "",
        out=out or "",
        body=bool(body),
        limit=limit or 100,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


CONFLUENCE_TEMPLATE = Spec(
    name="confluence-template",
    help=CONFLUENCE_TEMPLATE_HELP,
    handler=confluence_template,
    compact=brief.page_answer,
    compact_note=PAGE_NOTE,
    arguments=[
        Option(
            "template",
            help=(
                "идентификатор шаблона, например 10020 (принимается и ключом --template или --id); "
                "без него – перечень шаблонов пространства"
            ),
            cli_alias="--template",
        ),
        Option(
            "--id",
            alias_of="template",
            help="синоним template: идентификатор шаблона, например 10020",
        ),
        Option("--profile", help=PROFILE_HELP),
        Option("--space", help="ключ пространства для перечня (по умолчанию из профиля контура)"),
        Option(
            "--out",
            help="записать storage шаблона в файл UTF-8",
            cli_help="записать storage шаблона в файл UTF-8; отчёт – ключом --report",
        ),
        Option("--body", type=bool, help="печатать storage целиком, а не первые 1000 символов"),
        Option(
            "--limit", type=int, default=100, help="строк перечня в одном запросе выдачи (до 200)"
        ),
        *credentials(confluence=True),
    ],
)


CONFLUENCE_CHILDREN_HELP = (
    "перечень дочерних страниц: ид, заголовок, версия и ссылка – чтобы перед "
    "публикацией нового документа видеть, что под родителем уже лежит"
)


def confluence_children(
    runtime,
    /,
    *,
    page="",
    page_id="",
    id="",  # noqa: A002 - option name --id is user-visible
    profile="",
    limit=200,
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for listing child pages."""
    resolved = taskclose._resolve_page_id(page, page_id, id_alias=id, label="родительской страницы")
    contour = _profile(profile)
    runtime.say(f"Confluence дети {resolved} (контур {contour.name})")
    return taskclose.page_children(
        resolved,
        profile=contour,
        limit=limit or 200,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


CONFLUENCE_CHILDREN = Spec(
    name="confluence-children",
    help=CONFLUENCE_CHILDREN_HELP,
    handler=confluence_children,
    arguments=[
        Option(
            "page",
            help="идентификатор родительской страницы (принимается и ключом --page, --page-id или --id)",
            required=True,
            cli_alias="--page",
        ),
        Option(
            "--page-id",
            help="синоним page: идентификатор родительской страницы",
            alias_of="page",
        ),
        Option(
            "--id",
            help="синоним page: идентификатор родительской страницы",
            alias_of="page",
        ),
        Option("--profile", help=PROFILE_HELP),
        Option("--limit", type=int, default=200, help="строк в одном запросе выдачи (до 200)"),
        *credentials(confluence=True),
    ],
)


CONFLUENCE_ATTACH_HELP = (
    "вложения страницы Confluence: без файлов, --delete и --download – перечень (ид, имя, размер, "
    "версия), с --file / --pattern (оба ключа повторяются) – загрузка, с --delete (повторяется, "
    "имя файла или ид вложения; не сочетается с загрузкой) – удаление, с --download (повторяется) "
    "или --download-all и --out – скачивание на диск (только чтение, --apply не нужен, с проверкой "
    "path traversal и SHA-256). Файл с именем уже имеющегося вложения обновляется новой версией, "
    "а не заводится вторым; из файлов вызова с одним именем грузится первый, остальные идут в отчет "
    "пропущенными. По умолчанию для записи – сухой прогон, пишет только --apply; после загрузки "
    "или удаления перечень перечитывается (verified)"
)
ATTACH_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, страница, по "
    "строке на файл (создано, новая версия N, удалено, ошибка, пропуск повтора имени), "
    "missing/verified при удалении, problems и число вложений у страницы; перечитанный перечень "
    "вложений с адресами – параметр full или файл out"
)

CONFLUENCE_PUBLISH_HELP = (
    "опубликовать подготовленный storage-файл или Markdown (--from-md) страницей Confluence "
    "(создать под родителем, обновить существующую или точечно заменить один раздел "
    "--section); типографика, XML и бюджеты слов проверяются до отправки"
)


def confluence_publish(
    runtime,
    /,
    *,
    file="",  # noqa: A002 - argument name is user-visible
    body_file="",
    from_md="",
    section="",
    budget=(),
    no_check=False,
    profile="",
    issue="",
    title="",
    parent="",
    space="",
    page="",
    page_id="",
    id="",  # noqa: A002 - option name --id is user-visible
    apply=False,
    force=False,
    base_version="",
    message="",
    version_message="",
    out="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the page publish command."""
    resolved_page = taskclose._resolve_page_id(
        page, page_id, id_alias=id, required=False, label="страницы Confluence"
    )
    resolved_file = taskclose._resolve_str_alias(
        file, body_file, primary_name="file", alias_name="body_file", label="пути к файлу"
    )
    resolved_message = taskclose._resolve_str_alias(
        message,
        version_message,
        primary_name="message",
        alias_name="version_message",
        label="комментария версии",
    )
    contour = _profile(profile)
    source_label = from_md or resolved_file or ""
    runtime.say(f"Confluence {'публикация' if apply else 'сухой прогон'}: {source_label}")
    report = taskclose.page_publish(
        resolved_file,
        from_md=from_md or "",
        section=section or "",
        budgets=listed(budget),
        no_check=bool(no_check),
        profile=contour,
        issue=issue or "",
        title=title or "",
        parent=parent or "",
        space=space or "",
        page_id=resolved_page,
        apply=bool(apply),
        force=bool(force),
        base_version=base_version or "",
        message=resolved_message,
        out=out or "",
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )
    if report.get("warning"):
        runtime.say(f"warning: {report['warning']}")
    if report.get("version-message-ignored"):
        label = i18n.t("publish.version-message-ignored-label")
        runtime.say(f"{label}: {report['version-message-ignored']}")
    if report.get("hint"):
        label = "hint" if i18n.get_lang() == "en" else "подсказка"
        runtime.say(f"{label}: {report['hint']}")
    return report


CONFLUENCE_PUBLISH = Spec(
    name="confluence-publish",
    help=CONFLUENCE_PUBLISH_HELP,
    handler=confluence_publish,
    compact=brief.publish_answer,
    compact_note=PUBLISH_NOTE,
    arguments=[
        Option(
            "file",
            help=(
                "файл UTF-8 со storage-разметкой страницы (необязателен при --from-md; "
                "принимается и ключом --file или --body-file)"
            ),
            cli_alias="--file",
        ),
        Option(
            "--body-file",
            alias_of="file",
            help="синоним file: файл UTF-8 со storage-разметкой страницы",
        ),
        Option(
            "--from-md",
            help=(
                "файл или каталог Markdown проектного документа (вместо storage-файла): "
                "компилируется в storage XHTML с проверкой бюджетов слов и вложений"
            ),
        ),
        Option(
            "--section",
            help=(
                "имя раздела (например, \"Анализ\") для точечной замены на странице --page: "
                "соседние разделы, шапка с ac:task-id, встроенные комментарии неизмененных "
                "абзацев и журнал остаются нетронутыми побайтно"
            ),
        ),
        Option("--budget", help=BUDGET_HELP, multiple=True),
        Option(
            "--no-check",
            type=bool,
            help="пропустить проверку бюджетов слов и наличия вложений на странице",
        ),
        Option(
            "--title",
            help=(
                "заголовок страницы; обязателен при создании, при обновлении (--page) "
                "берётся у самой страницы"
            ),
        ),
        Option("--profile", help=PROFILE_HELP),
        Option(
            "--issue",
            help="ключ задачи, под которую пишется страница – по нему берётся пространство проекта",
        ),
        Option(
            "--parent",
            help=(
                "идентификатор родительской страницы: при создании – где завести, "
                "при обновлении (--page) – куда перенести"
            ),
        ),
        Option(
            "--page",
            help="идентификатор существующей страницы – тогда она обновляется (принимается и --page-id / --id)",
        ),
        Option(
            "--page-id",
            help="синоним --page: идентификатор существующей страницы",
            alias_of="page",
        ),
        Option(
            "--id",
            help="синоним --page: идентификатор существующей страницы",
            alias_of="page",
        ),
        Option("--space", help="ключ пространства (по умолчанию из профиля проекта)"),
        Option("--apply", type=bool, help="публиковать, а не показывать план"),
        Option(
            "--force",
            type=bool,
            help=(
                "разрешить перезапись ЧУЖОЙ страницы; страница задачи из --issue "
                "(заголовок начинается её ключом) обновляется без него"
            ),
        ),
        Option(
            "--base-version",
            help=(
                "версия страницы, от которой готовился файл (её печатает confluence-get "
                "полем base-version): если страницу с тех пор правили, публикация откажет"
            ),
        ),
        Option(
            "--message",
            help=(
                "комментарий к новой версии страницы (при обновлении --page попадает в "
                "историю версий Confluence, при создании новой страницы пропускается с "
                "предупреждением; принимается и --version-message)"
            ),
        ),
        Option(
            "--version-message",
            alias_of="message",
            help="синоним --message: комментарий к новой версии страницы",
        ),
        Option(
            "--out",
            help="записать отчёт в файл UTF-8 (пишется при любом исходе)",
            report_alias=True,
        ),
        *credentials(confluence=True),
    ],
)



def confluence_attach(
    runtime,
    /,
    *,
    page="",
    page_id="",
    id="",  # noqa: A002 - option name --id is user-visible
    file=(),  # noqa: A002 - argument name is user-visible
    pattern=(),
    delete=(),
    download=(),
    download_all=False,
    comment="",
    apply=False,
    out="",
    profile="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the page attachments command.

    --file, --pattern, --delete, and --download are repeatable: both the CLI and elemctl core
    with repeatable flags pass a list, while core without them passes a string; listed normalizes both to a list.
    """
    resolved = taskclose._resolve_page_id(page, page_id, id_alias=id, label="страницы Confluence")
    contour = _profile(profile)
    chosen, masks, removed, downloaded = listed(file), listed(pattern), listed(delete), listed(download)
    if downloaded or download_all:
        runtime.say(f"Confluence вложения {resolved}: скачивание (контур {contour.name})")
    elif removed:
        runtime.say(
            f"Confluence вложения {resolved}: "
            f"{'удаление' if apply else 'сухой прогон удаления'} (контур {contour.name})"
        )
    elif chosen or masks:
        runtime.say(
            f"Confluence вложения {resolved}: "
            f"{'загрузка' if apply else 'сухой прогон'} (контур {contour.name})"
        )
    else:
        runtime.say(f"Confluence вложения {resolved}: перечень (контур {contour.name})")
    return taskclose.page_attach(
        resolved,
        files=chosen,
        pattern=masks,
        delete=removed,
        download=downloaded,
        download_all=bool(download_all),
        comment=comment or "",
        apply=bool(apply),
        out=out or "",
        profile=contour,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


CONFLUENCE_ATTACH = Spec(
    name="confluence-attach",
    help=CONFLUENCE_ATTACH_HELP,
    handler=confluence_attach,
    compact=brief.attach_answer,
    compact_note=ATTACH_NOTE,
    arguments=[
        Option(
            "page",
            help="идентификатор страницы, например 200156 (принимается и ключом --page, --page-id или --id)",
            required=True,
            cli_alias="--page",
        ),
        Option(
            "--page-id",
            help="синоним page: идентификатор страницы, например 200156",
            alias_of="page",
        ),
        Option(
            "--id",
            help="синоним page: идентификатор страницы, например 200156",
            alias_of="page",
        ),
        Option(
            "--file",
            help=(
                "файл к загрузке; без --file, --pattern и --delete команда дает перечень. Два файла "
                "с одним именем – одно вложение: грузится первый, второй в отчете пропущен"
            ),
            multiple=True,
        ),
        Option(
            "--pattern",
            help=(
                "маска файлов вроде \"снимки/*.png\" – раскрывается самой командой, "
                "а не оболочкой (двадцать вложений одной страницы перечислять незачем)"
            ),
            multiple=True,
        ),
        Option(
            "--delete",
            help=(
                "удалить вложение по имени файла или идентификатору (не сочетается с --file, "
                "--pattern, --download и --comment); без --apply показывает план и отсутствующие"
            ),
            multiple=True,
        ),
        Option(
            "--download",
            help=(
                "скачать вложение по имени файла или идентификатору в файл или каталог --out "
                "(только чтение, --apply не нужен; не сочетается с загрузкой, удалением и --download-all)"
            ),
            multiple=True,
        ),
        Option(
            "--download-all",
            type=bool,
            help="скачать все вложения страницы в каталог --out (только чтение, --apply не нужен)",
        ),
        Option("--comment", help="комментарий к версии вложения"),
        Option("--apply", type=bool, help="грузить или удалять, а не показывать план"),
        Option(
            "--out",
            help=(
                "записать ПОЛНЫЙ отчёт в файл UTF-8 при любом исходе – с перечитанным "
                "перечнем вложений и их адресами; в ответе тогда хватает краткой формы"
            ),
            report_alias=True,
        ),
        Option("--profile", help=PROFILE_HELP),
        *credentials(confluence=True),
    ],
)


CONFLUENCE_TASKS_HELP = (
    "флажки чек-листов страницы Confluence без чтения storage: без ключей выбора – перечень "
    "(ид флажка, статус, текст, раздел, а в таблице – строка, колонка и текст строки), с "
    "ключами – отметка (--tick по ид, --tick-text по тексту) и снятие (--untick, "
    "--untick-text). Текст, подошедший к нескольким флажкам, – отказ со списком кандидатов; "
    "--column сужает поиск колонкой таблицы. По умолчанию сухой прогон, пишет только --apply, "
    "и меняются только статусы выбранных флажков; --base-version из перечня отказывает, если "
    "страницу с тех пор правили"
)
TASKS_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, версия и счет "
    "флажков, у перечня – флажки по разделам (ид, статус, текст до 80 знаков, строка и колонка "
    "таблицы), у выбора – что отметить или снять и что уже в нужном состоянии; полный отчет с "
    "текстами целиком – параметр full или файл out"
)


def confluence_tasks(
    runtime,
    /,
    *,
    page="",
    page_id="",
    id="",  # noqa: A002 - option name --id is user-visible
    tick=(),
    untick=(),
    tick_text=(),
    untick_text=(),
    column="",
    apply=False,
    base_version="",
    out="",
    profile="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the checklist tasks command.

    Selection options repeat just like --file in confluence-attach; task IDs may also be
    comma-separated, which is how elemctl cores without repeatable options pass them.
    """
    resolved = taskclose._resolve_page_id(page, page_id, id_alias=id, label="страницы Confluence")
    contour = _profile(profile)
    chosen = [listed(value) for value in (tick, untick, tick_text, untick_text)]
    what = ("запись" if apply else "сухой прогон") if any(chosen) else "перечень"
    runtime.say(f"Confluence флажки {resolved}: {what} (контур {contour.name})")
    return taskclose.page_tasks(
        resolved,
        tick=chosen[0],
        untick=chosen[1],
        tick_text=chosen[2],
        untick_text=chosen[3],
        column=column or "",
        apply=bool(apply),
        base_version=base_version or "",
        out=out or "",
        profile=contour,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


CONFLUENCE_TASKS = Spec(
    name="confluence-tasks",
    help=CONFLUENCE_TASKS_HELP,
    handler=confluence_tasks,
    compact=brief.tasks_answer,
    compact_note=TASKS_NOTE,
    arguments=[
        Option(
            "page",
            help="идентификатор страницы, например 200156 (принимается и ключом --page, --page-id или --id)",
            required=True,
            cli_alias="--page",
        ),
        Option(
            "--page-id",
            help="синоним page: идентификатор страницы, например 200156",
            alias_of="page",
        ),
        Option(
            "--id",
            help="синоним page: идентификатор страницы, например 200156",
            alias_of="page",
        ),
        Option(
            "--tick",
            help="отметить флажок по ид из перечня; несколько ид – и через запятую",
            multiple=True,
        ),
        Option(
            "--untick",
            help="снять флажок по ид из перечня; несколько ид – и через запятую",
            multiple=True,
        ),
        Option(
            "--tick-text",
            help=(
                "отметить флажок, чей текст содержит эти слова (без учета регистра); у пустого "
                "флажка в таблице ищется текст строки"
            ),
            multiple=True,
        ),
        Option(
            "--untick-text",
            help="снять флажок, чей текст содержит эти слова – так же, как у --tick-text",
            multiple=True,
        ),
        Option(
            "--column",
            help=(
                "искать по тексту только в колонке таблицы с таким заголовком (часть слова, без "
                "учета регистра) и перечень показать по ней же: в строке с флажками Stage и "
                "Prod текст строки один на оба"
            ),
        ),
        Option("--apply", type=bool, help="записать статусы, а не показывать план"),
        Option(
            "--base-version",
            help=(
                "версия страницы, по которой готовился выбор (ее печатает перечень полем "
                "base-version): если страницу с тех пор правили, команда откажет"
            ),
        ),
        Option(
            "--out",
            help="записать полный отчет в файл UTF-8 при любом исходе",
            report_alias=True,
        ),
        Option("--profile", help=PROFILE_HELP),
        *credentials(confluence=True),
    ],
)


CONFLUENCE_COMMENTS_HELP = (
    "комментарии страницы Confluence (инлайн и подвальные) с цепочками ответов, цитируемым "
    "фрагментом, автором, статусом open/resolved и сводными счетчиками; без чтения storage. "
    "Инлайн-комментарии и ответы читаются через /rest/inlinecomments/1.0, подвальные – через "
    "/rest/api/content/{id}/child/comment с пагинацией. Только чтение"
)
COMMENTS_NOTE = (
    "Через инструмент MCP ответ краткий: карточка страницы, "
    "сводные счетчики и комментарии с умеренным сокращением длинных текстов и ответов; "
    "полные тексты целиком – параметр full или файл out"
)


def confluence_comments(
    runtime,
    /,
    *,
    page="",
    page_id="",
    id="",  # noqa: A002 - option name --id is user-visible
    status="open",
    location="inline",
    out="",
    profile="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for reading Confluence page comments."""
    resolved = taskclose._resolve_page_id(page, page_id, id_alias=id, label="страницы Confluence")
    contour = _profile(profile)
    runtime.say(
        f"Confluence комментарии {resolved} ({status}/{location}, контур {contour.name})"
    )
    return taskclose.page_comments(
        resolved,
        status=status or "open",
        location=location or "inline",
        out=out or "",
        profile=contour,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


CONFLUENCE_COMMENTS = Spec(
    name="confluence-comments",
    help=CONFLUENCE_COMMENTS_HELP,
    handler=confluence_comments,
    compact=brief.comments_answer,
    compact_note=COMMENTS_NOTE,
    arguments=[
        Option(
            "page",
            help="идентификатор страницы Confluence, например 200516 (принимается и ключом --page, --page-id или --id)",
            required=True,
            cli_alias="--page",
        ),
        Option(
            "--page-id",
            help="синоним page: идентификатор страницы Confluence, например 200516",
            alias_of="page",
        ),
        Option(
            "--id",
            help="синоним page: идентификатор страницы Confluence, например 200516",
            alias_of="page",
        ),
        Option(
            "--status",
            default="open",
            choices=("open", "resolved", "all"),
            help="фильтр по статусу комментариев: open, resolved или all (по умолчанию open)",
        ),
        Option(
            "--location",
            default="inline",
            choices=("inline", "footer", "all"),
            help="какие комментарии читать: inline, footer или all (по умолчанию inline)",
        ),
        Option(
            "--out",
            help="записать полный отчет в файл UTF-8 при любом исходе",
            report_alias=True,
        ),
        Option("--profile", help=PROFILE_HELP),
        *credentials(confluence=True),
    ],
)


CONFLUENCE_COMMENT_RESOLVE_HELP = (
    "пометить инлайн-комментарии Confluence решенными или переоткрыть (--reopen) по --id "
    "(повторяется или через запятую) либо пакетно все открытые на странице (--all-open). "
    "Работает строго через PUT /rest/inlinecomments/1.0/comments/{id}/resolve/{true|false}/dangling/false, "
    "не повреждая extensions.resolution. По умолчанию сухой прогон, пишет только --apply; "
    "при указанной странице результат подтверждается перечитыванием"
)
COMMENT_RESOLVE_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, действие, "
    "списки измененных, неизмененных и ошибок, флаг перечитывания verified; "
    "полный отчет со всеми полями – параметр full или файл out"
)


def confluence_comment_resolve(
    runtime,
    /,
    *,
    page="",
    page_id="",
    id=(),  # noqa: A002 - option name --id is user-visible
    all_open=False,
    reopen=False,
    apply=False,
    out="",
    profile="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for resolving/reopening Confluence inline comments."""
    resolved = taskclose._resolve_page_id(
        page, page_id, required=False, label="страницы Confluence"
    )
    contour = _profile(profile)
    action = "переоткрытие" if reopen else "разрешение"
    mode = "выполнение" if apply else "сухой прогон"
    target = f"страницы {resolved}" if resolved else "по ид"
    runtime.say(f"Confluence {action} комментариев {target}: {mode} (контур {contour.name})")
    return taskclose.comment_resolve(
        resolved,
        ids=listed(id),
        all_open=bool(all_open),
        reopen=bool(reopen),
        apply=bool(apply),
        out=out or "",
        profile=contour,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


CONFLUENCE_COMMENT_RESOLVE = Spec(
    name="confluence-comment-resolve",
    help=CONFLUENCE_COMMENT_RESOLVE_HELP,
    handler=confluence_comment_resolve,
    compact=brief.comment_resolve_answer,
    compact_note=COMMENT_RESOLVE_NOTE,
    arguments=[
        Option(
            "page",
            help=(
                "идентификатор страницы Confluence (принимается и ключом --page или --page-id): "
                "обязателен при --all-open, а с --id включает проверку наличия и перечитывание статуса"
            ),
            cli_alias="--page",
        ),
        Option(
            "--page-id",
            help="синоним page: идентификатор страницы Confluence",
            alias_of="page",
        ),
        Option(
            "--id",
            help="идентификатор инлайн-комментария; несколько ид – повтором ключа или через запятую",
            multiple=True,
        ),
        Option(
            "--all-open",
            type=bool,
            help="выбрать все открытые инлайн-комментарии указанной страницы (требует page / --page)",
        ),
        Option(
            "--reopen",
            type=bool,
            help="переоткрыть выбранные инлайн-комментарии вместо пометки решенными",
        ),
        Option("--apply", type=bool, help="выполнить изменение статуса, а не показывать план"),
        Option(
            "--out",
            help="записать полный отчет в файл UTF-8 при любом исходе",
            report_alias=True,
        ),
        Option("--profile", help=PROFILE_HELP),
        *credentials(confluence=True),
    ],
)


DOC_PULL_HELP = (
    "выгрузить проектный документ Confluence по разделам в каталог Markdown (01-тема.md, "
    "02-требования.md, ...) с сохранением макросов шаблона (status, jira, plantuml, expand, "
    "@логин, чек-листы, якоря комментариев) и записать шапку с базовой версией в manifest.json"
)
DOC_PULL_NOTE = (
    "Через инструмент MCP ответ краткий: карточка страницы, "
    "каталог, базовая версия и список разделов со счетчиками слов; полный отчет – параметр full"
)


def doc_pull(
    runtime,
    /,
    *,
    page="",
    page_id="",
    dir="",  # noqa: A002 - option name --dir
    out="",
    profile="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for exporting project document sections to Markdown."""
    resolved = taskclose._resolve_page_id(page, page_id, label="страницы Confluence")
    contour = _profile(profile)
    runtime.say(f"Confluence doc-pull {resolved} -> {dir} (контур {contour.name})")
    return pdoc.doc_pull(
        resolved,
        directory=dir or "",
        out=out or "",
        profile=contour,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


DOC_PULL = Spec(
    name="doc-pull",
    help=DOC_PULL_HELP,
    handler=doc_pull,
    compact=brief.doc_pull_answer,
    compact_note=DOC_PULL_NOTE,
    arguments=[
        Option(
            "page",
            help="идентификатор страницы Confluence, например 200300 (принимается и ключом --page или --page-id)",
            required=True,
            cli_alias="--page",
        ),
        Option(
            "--page-id",
            help="синоним page: идентификатор страницы Confluence, например 200300",
            alias_of="page",
        ),
        Option(
            "--dir",
            help="каталог, куда разложить файлы разделов Markdown и manifest.json",
            required=True,
        ),
        Option(
            "--out",
            help="записать полный отчет в файл UTF-8 при любом исходе",
            report_alias=True,
        ),
        Option("--profile", help=PROFILE_HELP),
        *credentials(confluence=True),
    ],
)


DOC_JOURNAL_HELP = (
    "добавить строку в таблицу \"Работа над проектом\" проектного документа Confluence без "
    "пересборки страницы (перед незаполненными строками согласования КТ с перенумерацией "
    "1..N либо дописать в строку за сегодня ключом --append-today). По умолчанию сухой прогон"
)
DOC_JOURNAL_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, страница, "
    "дата, номер строки журнала и сверка; полный отчет – параметр full"
)


def doc_journal(
    runtime,
    /,
    *,
    page="",
    page_id="",
    text="",
    text_file="",
    append_today=False,
    date="",
    author="",
    issue="",
    apply=False,
    force=False,
    base_version="",
    out="",
    profile="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for appending a row to the "Работа над проектом" table."""
    resolved = taskclose._resolve_page_id(page, page_id, label="страницы Confluence")
    contour = _profile(profile)
    runtime.say(
        f"Confluence журнал {resolved}: {'запись' if apply else 'сухой прогон'} (контур {contour.name})"
    )
    return pdoc.doc_journal(
        resolved,
        text=text or "",
        text_file=text_file or "",
        append_today=bool(append_today),
        today=date or "",
        author=author or "",
        issue=issue or "",
        apply=bool(apply),
        force=bool(force),
        base_version=base_version or "",
        out=out or "",
        profile=contour,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


DOC_JOURNAL = Spec(
    name="doc-journal",
    help=DOC_JOURNAL_HELP,
    handler=doc_journal,
    compact=brief.doc_journal_answer,
    compact_note=DOC_JOURNAL_NOTE,
    arguments=[
        Option(
            "page",
            help="идентификатор страницы Confluence (принимается и ключом --page или --page-id)",
            required=True,
            cli_alias="--page",
        ),
        Option(
            "--page-id",
            help="синоним page: идентификатор страницы Confluence",
            alias_of="page",
        ),
        Option("--text", help="текст записи результата в диалекте Markdown"),
        Option("--text-file", help="файл UTF-8 с текстом записи (вместо --text)"),
        Option(
            "--append-today",
            type=bool,
            help="дописать в существующую строку за указанную дату вместо вставки новой строки",
        ),
        Option("--date", help="дата записи ГГГГ-ММ-ДД (по умолчанию сегодня)"),
        Option("--author", help="логин участника (по умолчанию учетная запись Confluence)"),
        Option("--issue", help="ключ задачи – разрешает запись в свою страницу без --force"),
        Option("--apply", type=bool, help="записать строку на сервер, а не показывать план"),
        Option("--force", type=bool, help="разрешить правку чужой страницы"),
        Option("--base-version", help="ожидаемая версия страницы на сервере"),
        Option(
            "--out",
            help="записать полный отчет в файл UTF-8 при любом исходе",
            report_alias=True,
        ),
        Option("--profile", help=PROFILE_HELP),
        *credentials(confluence=True),
    ],
)

DOC_CP_HELP = (
    "обновить статус контрольной точки (1..4) и плашек стадий разработки в шапке "
    "проектного документа Confluence без затрагивания разделов и с сохранением ac:task-id "
    "и ac:macro-id. По умолчанию сухой прогон"
)
DOC_CP_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, страница, "
    "обновленные контрольные точки и стадии, сверка; полный отчет – параметр full"
)


def doc_cp(
    runtime,
    /,
    *,
    page="",
    page_id="",
    cp=(),
    status="ПРОЙДЕНА",
    stage="",
    attempts="",
    date="",
    no_stages=False,
    issue="",
    apply=False,
    force=False,
    base_version="",
    out="",
    profile="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for updating checkpoint status and stage badges in the page header."""
    resolved = taskclose._resolve_page_id(page, page_id, label="страницы Confluence")
    contour = _profile(profile)
    runtime.say(
        f"Confluence CP {resolved}: {'запись' if apply else 'сухой прогон'} (контур {contour.name})"
    )
    return pdoc.doc_cp(
        resolved,
        cp=listed(cp),
        status=status or "ПРОЙДЕНА",
        stages=stage or "",
        attempts=str(attempts or ""),
        today=date or "",
        no_stages=bool(no_stages),
        issue=issue or "",
        apply=bool(apply),
        force=bool(force),
        base_version=base_version or "",
        out=out or "",
        profile=contour,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


DOC_CP = Spec(
    name="doc-cp",
    help=DOC_CP_HELP,
    handler=doc_cp,
    compact=brief.doc_cp_answer,
    compact_note=DOC_CP_NOTE,
    arguments=[
        Option(
            "page",
            help="идентификатор страницы Confluence (принимается и ключом --page или --page-id)",
            required=True,
            cli_alias="--page",
        ),
        Option(
            "--page-id",
            help="синоним page: идентификатор страницы Confluence",
            alias_of="page",
        ),
        Option(
            "--cp",
            help="номер контрольной точки 1..4 (принимается повтором или через запятую, например 1,2)",
            multiple=True,
        ),
        Option(
            "--status",
            default="ПРОЙДЕНА",
            help="статус контрольной точки (по умолчанию ПРОЙДЕНА; для снятия – НЕ ПРОЙДЕНА, либо Заголовок|Цвет)",
        ),
        Option(
            "--stage",
            help="явные цвета плашек стадий через запятую, например \"Сбор требований=Green,Анализ=Yellow\"",
        ),
        Option("--attempts", help="число попыток согласования контрольной точки (или +1 для инкремента)"),
        Option("--date", help="дата прохождения контрольной точки ГГГГ-ММ-ДД (по умолчанию сегодня)"),
        Option(
            "--no-stages",
            type=bool,
            help="не пересчитывать цвета плашек \"Стадия разработки\" автоматически по отмеченным контрольным точкам",
        ),
        Option("--issue", help="ключ задачи – разрешает запись в свою страницу без --force"),
        Option("--apply", type=bool, help="записать правку на сервер, а не показывать план"),
        Option("--force", type=bool, help="разрешить правку чужой страницы"),
        Option("--base-version", help="ожидаемая версия страницы на сервере"),
        Option(
            "--out",
            help="записать полный отчет в файл UTF-8 при любом исходе",
            report_alias=True,
        ),
        Option("--profile", help=PROFILE_HELP),
        *credentials(confluence=True),
    ],
)


DOC_CHECK_HELP = (
    "локально проверить проектный документ (Markdown или storage XHTML): бюджеты слов по "
    "разделам шаблона, строгая типографика владельца, валидность XML и (при --page) наличие "
    "всех упомянутых вложений ri:attachment на странице. Только чтение"
)
DOC_CHECK_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, точные "
    "счетчики слов по разделам и найденные проблемы; полный отчет – параметр full"
)


def doc_check(
    runtime,
    /,
    *,
    file="",  # noqa: A002 - argument name is user-visible
    dir="",  # noqa: A002 - option name --dir
    page="",
    page_id="",
    section="",
    budget=(),
    out="",
    profile="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for checking document word budgets, typography, XML, and attachments."""
    resolved_page = taskclose._resolve_page_id(
        page, page_id, required=False, label="страницы Confluence"
    )
    contour = _profile(profile)
    target = file or dir or resolved_page or ""
    runtime.say(f"Проверка проектного документа: {target}")
    return pdoc.doc_check(
        file=file or "",
        directory=dir or "",
        page_id=resolved_page,
        section=section or "",
        budgets=listed(budget),
        out=out or "",
        profile=contour,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


DOC_CHECK = Spec(
    name="doc-check",
    help=DOC_CHECK_HELP,
    handler=doc_check,
    compact=brief.doc_check_answer,
    compact_note=DOC_CHECK_NOTE,
    arguments=[
        Option(
            "file",
            help="файл Markdown или storage XHTML (принимается и ключом --file)",
            cli_alias="--file",
        ),
        Option("--dir", help="каталог разделов от doc-pull"),
        Option(
            "--page",
            help=(
                "идентификатор страницы Confluence (проверить саму страницу или сверить вложения "
                "файла; принимается и --page-id)"
            ),
        ),
        Option(
            "--page-id",
            help="синоним --page: идентификатор страницы Confluence",
            alias_of="page",
        ),
        Option("--section", help="имя раздела при проверке файла одного раздела или одного раздела страницы"),
        Option("--budget", help=BUDGET_HELP, multiple=True),
        Option(
            "--out",
            help="записать полный отчет в файл UTF-8 при любом исходе",
            report_alias=True,
        ),
        Option("--profile", help=PROFILE_HELP),
        *credentials(confluence=True),
    ],
)


CONFLUENCE_SEARCH_HELP = (
    "поиск страниц Confluence по CQL (--cql) либо по простым фильтрам (--title, --text, --space) "
    "с автоматическим экранированием кавычек. Возвращает total, shown и компактные карточки страниц. "
    "Только чтение"
)


def confluence_search(
    runtime,
    /,
    *,
    cql="",
    title="",
    text="",
    query="",
    space="",
    limit=searchops.DEFAULT_CONFLUENCE_SEARCH_LIMIT,
    start=0,
    profile="",
    base="",
    user="",
    password_env="",
    fallback_host="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the Confluence page search command."""
    resolved_text = taskclose._resolve_str_alias(
        text, query, primary_name="text", alias_name="query", label="текста поиска"
    )
    contour = _profile(profile)
    runtime.say(f"Confluence search (контур {contour.name})")
    return searchops.confluence_search(
        cql=cql or "",
        title=title or "",
        text=resolved_text,
        space=space or "",
        limit=searchops.DEFAULT_CONFLUENCE_SEARCH_LIMIT if limit is None else int(limit),
        start=0 if start is None else int(start),
        profile=contour,
        base=base or "",
        user=user or "",
        password_env=password_env or "",
        fallback_host=fallback_host or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


CONFLUENCE_SEARCH = Spec(
    name="confluence-search",
    help=CONFLUENCE_SEARCH_HELP,
    handler=confluence_search,
    compact=brief.confluence_search_answer,
    compact_note=CONFLUENCE_SEARCH_NOTE,
    arguments=[
        Option(
            "--cql",
            help=(
                "явный запрос CQL, например 'space = \"DOCS\" AND title ~ \"Релиз\"' "
                "(не сочетается с --title / --text / --space)"
            ),
        ),
        Option("--title", help="фильтр по заголовку страницы (title ~ ...)"),
        Option("--text", help="фильтр по содержимому страницы (text ~ ...; принимается и --query)"),
        Option(
            "--query",
            alias_of="text",
            help="синоним --text: фильтр по содержимому страницы (text ~ ...)",
        ),
        Option("--space", help="ключ пространства Confluence (space = ...)"),
        Option(
            "--limit",
            type=int,
            default=searchops.DEFAULT_CONFLUENCE_SEARCH_LIMIT,
            help=f"сколько страниц вернуть (по умолчанию {searchops.DEFAULT_CONFLUENCE_SEARCH_LIMIT})",
        ),
        Option("--start", type=int, default=0, help="смещение выдачи (по умолчанию 0)"),
        Option("--profile", help=PROFILE_HELP),
        *credentials(confluence=True),
    ],
)


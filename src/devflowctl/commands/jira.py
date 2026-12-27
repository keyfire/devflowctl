"""Command declarations for Jira: issue-create, issue-update, issue-get, issue-comments,
issue-comment, issue-comment-edit, issue-attach, issue-link, issue-unlink, issue-transitions,
issue-search.
"""

from __future__ import annotations

from .. import brief, issueops, jira, searchops, taskstart
from .common import (
    COMMENT_NOTE,
    CREATE_NOTE,
    ISSUE_NOTE,
    ISSUE_SEARCH_NOTE,
    PROFILE_HELP,
    RESOLUTION_HELP,
    TRANSITION_FIELDS_HELP,
    TRANSITION_HELP,
    TRANSITIONS_NOTE,
    UPDATE_NOTE,
    Option,
    Spec,
    _profile,
    credentials,
    joined,
    listed,
    tls_choice,
)

# -- cycle start: issue and its project document -------------------------------

ISSUE_CREATE_HELP = (
    "завести задачу или подзадачу (--parent) в Jira: тип разрешается по имени, поля этапа "
    "и трудозатрат – по ролям из профиля, остальные поля экрана – ключом --fields; по "
    "умолчанию сухой прогон. В отчёте ключ заведённой задачи лежит в \"key\" (и в \"issue\"), "
    "родитель подзадачи – в \"parent\", адрес – в \"url\", перечитанная карточка – в \"created\""
)


def issue_create(
    runtime,
    /,
    *,
    project="",
    summary="",
    profile="",
    type="",  # noqa: A002 - argument name is user-visible (--type)
    type_id="",
    parent="",
    description_file="",
    stage="",
    estimate=None,
    fields="",
    assignee="",
    apply=False,
    out="",
    jira_base="",
    user="",
    password_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the issue creation command."""
    contour = _profile(profile)
    runtime.say(f"контур: {contour.name} ({contour.source})")
    runtime.say(f"заведение задачи в {project}: {'выполнение' if apply else 'сухой прогон'}")
    report = taskstart.issue_create(
        summary or "",
        profile=contour,
        project=project or "",
        type_name=type or "",
        type_id=str(type_id or ""),
        parent=parent or "",
        description_file=description_file or "",
        stage=stage or "",
        estimate=estimate,
        field_pairs=joined(fields, "&"),
        assignee=assignee or "",
        apply=bool(apply),
        out=out or "",
        base=jira_base or "",
        user=user or "",
        password_env=password_env or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
        log=runtime.say,
    )
    if report.get("message"):
        runtime.say(report["message"])
    return report


ISSUE_CREATE = Spec(
    name="issue-create",
    help=ISSUE_CREATE_HELP,
    handler=issue_create,
    compact=brief.create_answer,
    compact_note=CREATE_NOTE,
    arguments=[
        Option("--project", cli_short="-p", help="ключ проекта Jira, например WEB (не ключ задачи)", required=True),
        Option("--summary", help="тема задачи", required=True),
        Option("--profile", help=PROFILE_HELP),
        Option(
            "--type",
            help=(
                "имя типа задачи, например \"Задача\" (по умолчанию issue-type из секции "
                "проекта в профиле). Если это имя носят несколько типов, нужный выбирает "
                "номер: --type-id или issue-type-id профиля; без номера команда "
                "останавливается и называет номера"
            ),
        ),
        Option(
            "--type-id",
            help=(
                "номер типа – нужен там, где в проекте несколько типов с одним именем; "
                "инструмент назовёт номера сам. Вместе с --type выбирает одного из тёзок, "
                "а номер, который этому имени не принадлежит, останавливает команду"
            ),
        ),
        Option(
            "--parent",
            help=(
                "ключ родительской задачи для создания подзадачи, например WEB-42 "
                "(поле parent типа issuelink; обязательно для типов подзадач с subtask: true)"
            ),
        ),
        Option(
            "--description-file",
            help="файл UTF-8 с описанием задачи (текст пишет человек, инструмент переносит)",
        ),
        Option("--stage", help="этап – значение поля роли stage-field"),
        Option("--estimate", type=float, help="плановые трудозатраты в днях (поле estimate-field)"),
        Option(
            "--fields",
            help=(
                "поля экрана создания одной строкой \"имя=значение&имя=значение\": имя – "
                "название поля или его идентификатор, например \"Затронуты версии=1.1.57\"; "
                "одно и то же имя дважды – два значения списочного поля; в bash брать "
                "строку в одинарные кавычки"
            ),
            multiple=True,
        ),
        Option(
            "--assignee",
            help=(
                "логин исполнителя: полем экрана создания, а где поля на экране нет – "
                "отдельной операцией назначения сразу после создания"
            ),
        ),
        Option("--apply", type=bool, help="заводить задачу, а не показывать план"),
        Option(
            "--out",
            help=(
                "записать отчёт в файл UTF-8 при любом исходе – и в сухом прогоне, "
                "и при отказе; режим прогона различает поле mode отчёта"
            ),
            report_alias=True,
        ),
        *credentials(jira=True),
    ],
)


ISSUE_UPDATE_HELP = (
    "поправить заведённую задачу: тему и/или описание (описание – файлом UTF-8), "
    "назначить исполнителя, перевести в статус по имени – переходом, названным по имени "
    "или номеру, с решением (resolution) по имени или номеру и прочими полями экрана "
    "перехода (--fields). Без перехода --fields берёт поля экрана редактирования. "
    "Результат подтверждается перечитыванием"
)
ISSUE_UPDATE_FIELDS_HELP = (
    "поля экрана редактирования, если не задан переход или статус, либо поля выбранного "
    "перехода. Формат \"имя=значение&имя=значение\" – например \"Релиз=1.2.0\": "
    "имя – название поля или его "
    "идентификатор, значение из списка допустимых – по имени или номеру (уходит номером). "
    "Команда проверяет доступность поля на соответствующем экране. Обязательные поля "
    "экрана перехода, пустые в задаче, план называет заранее. Заключайте строку в кавычки"
)


def issue_update(
    runtime,
    /,
    *,
    issue="",
    key="",
    profile="",
    summary="",
    description_file="",
    assignee="",
    unassign=False,
    status="",
    transition="",
    resolution="",
    fields="",
    apply=False,
    out="",
    jira_base="",
    user="",
    password_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the issue update command."""
    resolved = issueops.resolve_issue_key(issue, key, "--issue")
    contour = _profile(profile)
    runtime.say(f"правка задачи {resolved}: {'выполнение' if apply else 'сухой прогон'}")
    report = taskstart.issue_update(
        resolved,
        profile=contour,
        summary=summary or "",
        description_file=description_file or "",
        assignee=assignee or "",
        unassign=bool(unassign),
        status=status or "",
        transition=str(transition or ""),
        resolution=resolution or "",
        fields=joined(fields, "&"),
        apply=bool(apply),
        out=out or "",
        base=jira_base or "",
        user=user or "",
        password_env=password_env or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )
    if report.get("message"):
        runtime.say(report["message"])
    return report


ISSUE_UPDATE = Spec(
    name="issue-update",
    help=ISSUE_UPDATE_HELP,
    handler=issue_update,
    compact=brief.update_answer,
    compact_note=UPDATE_NOTE,
    arguments=[
        Option(
            "issue",
            help="ключ задачи, например WEB-42 (принимается и ключом --issue или --key)",
            required=True,
            cli_alias="--issue",
        ),
        Option("--key", help="синоним issue: ключ задачи, например WEB-42", alias_of="issue"),
        Option("--profile", help=PROFILE_HELP),
        Option("--summary", help="новая тема задачи"),
        Option(
            "--description-file",
            help=(
                "файл UTF-8 с новым описанием (описание многострочное, и через аргумент "
                "командной строки на Windows приезжает искажённым)"
            ),
        ),
        Option(
            "--assignee",
            help=(
                "логин исполнителя; ставится отдельной операцией назначения, а не записью "
                "поля – общий PUT по assignee без поля на экране отвечает 400"
            ),
        ),
        Option(
            "--unassign",
            type=bool,
            help="снять исполнителя задачи (взаимоисключающе с --assignee)",
        ),
        Option(
            "--status",
            help=(
                "имя целевого статуса; переход ищется по нему (без учёта регистра), как "
                "закрывающий переход у task-close – номер перехода не нужен. Задача уже в "
                "этом статусе – успех без перехода и без --apply"
            ),
        ),
        Option(
            "--transition",
            help=TRANSITION_HELP + ". Без --status статус назначения – тот, куда ведёт переход",
        ),
        Option("--resolution", help=RESOLUTION_HELP + ". Нужен --status или --transition"),
        Option("--fields", help=ISSUE_UPDATE_FIELDS_HELP, multiple=True),
        Option("--apply", type=bool, help="записывать, а не показывать план"),
        Option(
            "--out",
            help=(
                "записать отчёт в файл UTF-8 при любом исходе – и в сухом прогоне, "
                "и при отказе (как у issue-create)"
            ),
            report_alias=True,
        ),
        *credentials(jira=True),
    ],
)


ISSUE_GET_HELP = (
    "прочитать задачу Jira: тема, статус, тип, исполнитель и автор, связи с другими задачами, "
    "подзадачи, вложения (перечень в карточке и скачивание в каталог ключом --download-attachments), "
    "внешние ссылки (страницы Confluence, MR), заполненные пользовательские поля "
    "(customfield_*) и описание – первые 1000 знаков в ответе, целиком ключом --body, в файл "
    "UTF-8 ключом --out; с --comments – комментарии задачи, с --editmeta – поля экрана "
    "редактирования. Только чтение: в Jira ничего не меняется"
)


def issue_get(
    runtime,
    /,
    *,
    issue="",
    key="",
    profile="",
    out="",
    body=False,
    comments=False,
    custom_fields=False,
    editmeta=False,
    download_attachments="",
    attachment=(),
    jira_base="",
    user="",
    password_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the issue read command."""
    contour = _profile(profile)
    shown = (issue or "").strip() or (key or "").strip()
    runtime.say(f"Jira GET {shown} (контур {contour.name})")
    return taskstart.issue_get(
        issue or "",
        key=key or "",
        profile=contour,
        out=out or "",
        body=bool(body),
        comments=bool(comments),
        custom_fields=bool(custom_fields),
        editmeta=bool(editmeta),
        download_attachments=download_attachments or "",
        attachment=listed(attachment),
        base=jira_base or "",
        user=user or "",
        password_env=password_env or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


ISSUE_GET = Spec(
    name="issue-get",
    help=ISSUE_GET_HELP,
    handler=issue_get,
    compact=brief.issue_answer,
    compact_note=ISSUE_NOTE,
    arguments=[
        Option(
            "issue",
            help="ключ задачи, например WEB-236 (принимается и ключом --issue или --key)",
            required=True,
            cli_alias="--issue",
        ),
        Option(
            "--key",
            help="синоним issue: ключ задачи, например WEB-236",
            alias_of="issue",
        ),
        Option("--profile", help=PROFILE_HELP),
        Option(
            "--out",
            help="записать описание задачи в файл UTF-8 как есть",
            cli_help="записать описание задачи в файл UTF-8 как есть; отчёт – ключом --report",
        ),
        Option("--body", type=bool, help="отдать описание целиком, а не первые 1000 знаков"),
        Option(
            "--comments",
            type=bool,
            help=(
                "включить комментарии задачи (GET /issue/{key}/comment; в кратком ответе MCP "
                "длинные тексты сокращаются, целиком – вместе с --body)"
            ),
        ),
        Option(
            "--custom-fields",
            type=bool,
            help="включить заполненные пользовательские поля (customfield_*) и в кратком ответе MCP",
        ),
        Option(
            "--editmeta",
            type=bool,
            help="прочитать экран редактирования (/editmeta): id, имя, обязательность, операции и тип полей",
        ),
        Option(
            "--download-attachments",
            help=(
                "скачать вложения задачи в указанный каталог с безопасными именами файлов "
                "(защита от выхода за каталог); без --attachment скачиваются все вложения"
            ),
        ),
        Option(
            "--attachment",
            help=(
                "имя файла или id вложения для выборочного скачивания вместе с "
                "--download-attachments (можно повторять)"
            ),
            multiple=True,
        ),
        *credentials(jira=True),
    ],
)


ISSUE_COMMENT_HELP = (
    "оставить комментарий к задаче Jira. Текст передаётся строкой (--body) или файлом UTF-8 "
    "(--body-file) взаимоисключающе; по умолчанию сухой прогон. Такой же комментарий второй "
    "раз не пишется: текст сверяется с уже оставленными. Записанное подтверждается "
    "перечитыванием, а отчёт называет номер и адрес комментария"
)


def issue_comment(
    runtime,
    /,
    *,
    issue="",
    key="",
    profile="",
    body="",
    body_file="",
    file="",  # noqa: A002 - option name --file is user-visible
    apply=False,
    jira_base="",
    user="",
    password_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the issue comment command."""
    resolved = issueops.resolve_issue_key(issue, key, "--issue")
    first_file = "" if body_file is None else str(body_file).strip()
    alias_file = "" if file is None else str(file).strip()
    if first_file and alias_file and first_file != alias_file:
        from ..errors import ConfigError

        raise ConfigError(
            f"указаны два разных файла комментария: body_file={first_file} и file={alias_file}; оставьте один"
        )
    resolved_file = first_file or alias_file
    contour = _profile(profile)
    runtime.say(f"комментарий к {resolved}: {'выполнение' if apply else 'сухой прогон'}")
    report = taskstart.issue_comment(
        resolved,
        profile=contour,
        body="" if body is None else str(body),
        body_file=resolved_file,
        apply=bool(apply),
        base=jira_base or "",
        user=user or "",
        password_env=password_env or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )
    if report.get("message"):
        runtime.say(report["message"])
    return report


ISSUE_COMMENT = Spec(
    name="issue-comment",
    help=ISSUE_COMMENT_HELP,
    handler=issue_comment,
    compact=brief.comment_answer,
    compact_note=COMMENT_NOTE,
    arguments=[
        Option(
            "issue",
            help="ключ задачи, например WEB-256 (принимается и ключом --issue или --key)",
            required=True,
            cli_alias="--issue",
        ),
        Option("--key", help="синоним issue: ключ задачи, например WEB-256", alias_of="issue"),
        Option("--body", help="текст комментария строкой (взаимоисключающе с --body-file)"),
        Option(
            "--body-file",
            help=(
                "файл UTF-8 с текстом комментария (взаимоисключающе с --body; "
                "рекомендуется для многострочной кириллицы в CLI; принимается и --file)"
            ),
        ),
        Option(
            "--file",
            alias_of="body_file",
            help="синоним --body-file: файл UTF-8 с текстом комментария",
        ),
        Option("--profile", help=PROFILE_HELP),
        Option("--apply", type=bool, help="оставить комментарий, а не показывать план"),
        *credentials(jira=True),
    ],
)


def _issue_client(runtime, *, profile="", jira_base="", user="", password_env="",
                  verify_tls=False, insecure=False):
    return jira.api(
        _profile(profile), jira_base or "", user=user or "", password_env=password_env or "",
        verify_tls=tls_choice(verify_tls, insecure), timeout=runtime.timeout,
    )


def issue_comment_edit(
    runtime, /, *, issue="", key="", comment_id="", body_file="", replace_attachment=(), out="",
    expected_author="", expected_sha256="", apply=False, profile="", jira_base="", user="",
    password_env="", verify_tls=False, insecure=False,
):
    resolved = issueops.resolve_issue_key(issue, key, "--issue")
    client = _issue_client(
        runtime, profile=profile, jira_base=jira_base, user=user, password_env=password_env,
        verify_tls=verify_tls, insecure=insecure,
    )
    return issueops.issue_comment_edit(
        client, resolved, comment_id, body_file=body_file, replace_attachment=replace_attachment,
        out=out, expected_author=expected_author, expected_sha256=expected_sha256, apply=apply,
    )


def issue_attach(
    runtime, /, *, issue="", key="", file="", apply=False, profile="", jira_base="", user="",
    password_env="", verify_tls=False, insecure=False,
):
    resolved = issueops.resolve_issue_key(issue, key, "--issue")
    client = _issue_client(
        runtime, profile=profile, jira_base=jira_base, user=user, password_env=password_env,
        verify_tls=verify_tls, insecure=insecure,
    )
    return issueops.issue_attach(client, resolved, file, apply=apply)


def issue_link(
    runtime, /, *, from_issue="", to="", type="", apply=False, profile="", jira_base="",
    user="", password_env="", verify_tls=False, insecure=False,
):
    client = _issue_client(
        runtime, profile=profile, jira_base=jira_base, user=user, password_env=password_env,
        verify_tls=verify_tls, insecure=insecure,
    )
    return issueops.issue_link(client, from_issue, to, type, apply=apply)


def issue_unlink(
    runtime, /, *, from_issue="", to="", type="", apply=False, profile="", jira_base="",
    user="", password_env="", verify_tls=False, insecure=False,
):
    client = _issue_client(
        runtime, profile=profile, jira_base=jira_base, user=user, password_env=password_env,
        verify_tls=verify_tls, insecure=insecure,
    )
    return issueops.issue_unlink(client, from_issue, to, type, apply=apply)


def issue_transitions(
    runtime, /, *, issue="", key="", field="", profile="", jira_base="", user="", password_env="",
    verify_tls=False, insecure=False,
):
    resolved = issueops.resolve_issue_key(issue, key, "--issue")
    contour = _profile(profile)
    client = jira.api(
        contour, jira_base or "", user=user or "", password_env=password_env or "",
        verify_tls=tls_choice(verify_tls, insecure), timeout=runtime.timeout,
    )
    return issueops.issue_transitions(client, resolved, field=field, profile=contour)


ISSUE_COMMENT_EDIT = Spec(
    name="issue-comment-edit",
    help=(
        "прочитать или обновить существующий комментарий Jira по номеру "
        "(для --apply обязательны --expected-author и --expected-sha256 из отчёта чтения)"
    ),
    handler=issue_comment_edit,
    arguments=[
        Option("--issue", help="ключ задачи Jira (принимается и ключом --key)", required=True),
        Option("--key", help="синоним --issue: ключ задачи Jira", alias_of="issue"),
        Option("--comment-id", help="номер комментария Jira", required=True),
        Option("--out", help="сохранить исходный текст в файл UTF-8"),
        Option("--body-file", help="файл UTF-8 с новым текстом"),
        Option("--replace-attachment", help="заменить ссылку СТАРОЕ=НОВОЕ", multiple=True),
        Option("--expected-author", help="логин автора из отчета чтения"),
        Option("--expected-sha256", help="SHA-256 исходного текста из отчета чтения"),
        Option("--profile", help=PROFILE_HELP),
        Option("--apply", type=bool, help="обновить комментарий и перечитать его"),
        *credentials(jira=True),
    ],
)


ISSUE_ATTACH = Spec(
    name="issue-attach",
    help=(
        "приложить файл к задаче Jira. По умолчанию показать план. После записи "
        "команда сверяет имя и размер вложения по данным задачи"
    ),
    handler=issue_attach,
    arguments=[
        Option("--issue", help="ключ задачи Jira (принимается и ключом --key)", required=True),
        Option("--key", help="синоним --issue: ключ задачи Jira", alias_of="issue"),
        Option("--file", help="путь к файлу", required=True),
        Option("--profile", help=PROFILE_HELP),
        Option("--apply", type=bool, help="приложить файл"),
        *credentials(jira=True),
    ],
)


ISSUE_LINK = Spec(
    name="issue-link",
    help=(
        "связать задачи Jira. От исходной задачи к целевой действует исходящее "
        "описание типа связи. По умолчанию показать план. Команда перечитывает "
        "записанную связь и сверяет ее тип и направление"
    ),
    handler=issue_link,
    arguments=[
        Option(
            "from_issue", help="ключ исходной задачи Jira", required=True, cli_alias="--from",
        ),
        Option("--to", help="ключ целевой задачи Jira", required=True),
        Option("--type", help="имя или номер типа связи", required=True),
        Option("--profile", help=PROFILE_HELP),
        Option("--apply", type=bool, help="создать связь"),
        *credentials(jira=True),
    ],
)


ISSUE_UNLINK = Spec(
    name="issue-unlink",
    help=(
        "удалить связь между задачами Jira. Ищет связь между --from и --to в обоих "
        "направлениях; если связей несколько, уточните тип ключом --type. По умолчанию "
        "показать план. После удаления команда перечитывает связи исходной задачи для "
        "подтверждения"
    ),
    handler=issue_unlink,
    arguments=[
        Option(
            "from_issue", help="ключ исходной задачи Jira", required=True, cli_alias="--from",
        ),
        Option("--to", help="ключ связанной задачи Jira", required=True),
        Option(
            "--type",
            help="имя или номер типа связи (нужен, если связей между задачами несколько)",
        ),
        Option("--profile", help=PROFILE_HELP),
        Option("--apply", type=bool, help="удалить связь"),
        *credentials(jira=True),
    ],
)


ISSUE_TRANSITIONS = Spec(
    name="issue-transitions",
    help=(
        "показать доступные переходы Jira, обязательные поля их экранов (id, имя, тип, "
        "компактные допустимые значения) и открытые подзадачи текущей задачи. Полный список "
        "допустимых значений (allowedValues) выводится для поля, выбранного через --field"
    ),
    handler=issue_transitions,
    compact=brief.transitions_answer,
    compact_note=TRANSITIONS_NOTE,
    arguments=[
        Option(
            "issue",
            help="ключ задачи Jira, например WEB-236 (принимается и ключом --issue или --key)",
            required=True,
            cli_alias="--issue",
        ),
        Option("--key", help="синоним issue: ключ задачи Jira", alias_of="issue"),
        Option("--field", help="идентификатор или название поля для просмотра допустимых значений"),
        Option("--profile", help=PROFILE_HELP),
        *credentials(jira=True),
    ],
)


ISSUE_SEARCH_HELP = (
    "поиск задач Jira по запросу JQL (GET /rest/api/2/search): возвращает общее число (total), "
    "число показанных (shown) и компактные карточки задач. Только чтение"
)


def issue_search(
    runtime,
    /,
    *,
    jql="",
    limit=None,
    max_results=None,
    start=0,
    fields="",
    profile="",
    jira_base="",
    user="",
    password_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the JQL issue search command."""
    resolved_limit = searchops._resolve_issue_limit(
        limit, max_results, default=searchops.DEFAULT_ISSUE_SEARCH_LIMIT
    )
    contour = _profile(profile)
    runtime.say(f"Jira search (контур {contour.name})")
    return searchops.issue_search(
        jql or "",
        limit=resolved_limit,
        start=0 if start is None else int(start),
        fields=fields or "",
        profile=contour,
        base=jira_base or "",
        user=user or "",
        password_env=password_env or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
    )


ISSUE_SEARCH = Spec(
    name="issue-search",
    help=ISSUE_SEARCH_HELP,
    handler=issue_search,
    compact=brief.issue_search_answer,
    compact_note=ISSUE_SEARCH_NOTE,
    arguments=[
        Option(
            "--jql",
            help="запрос JQL, например \"project = WEB AND status != Закрыт ORDER BY updated DESC\"",
            required=True,
        ),
        Option(
            "--limit",
            type=int,
            default=None,
            help=(
                f"сколько задач вернуть (maxResults, по умолчанию {searchops.DEFAULT_ISSUE_SEARCH_LIMIT}; "
                "принимается и --max-results)"
            ),
        ),
        Option(
            "--max-results",
            type=int,
            alias_of="limit",
            help=(
                f"синоним --limit: сколько задач вернуть "
                f"(maxResults, по умолчанию {searchops.DEFAULT_ISSUE_SEARCH_LIMIT})"
            ),
        ),
        Option(
            "--start",
            type=int,
            default=0,
            help="смещение выдачи (startAt, по умолчанию 0)",
        ),
        Option(
            "--fields",
            help=f"список полей Jira через запятую (по умолчанию {jira.SEARCH_FIELDS})",
        ),
        Option("--profile", help=PROFILE_HELP),
        *credentials(jira=True),
    ],
)


ISSUE_COMMENTS_HELP = (
    "прочитать комментарии задачи Jira (GET /rest/api/2/issue/{key}/comment): возвращает общее "
    "число (total), число показанных (shown) и карточки комментариев (id, автор, даты, текст) "
    "с отбором по автору, порядком asc/desc и ограничением числа. Только чтение"
)
ISSUE_COMMENTS_NOTE = (
    "Через инструмент MCP ответ краткий: счетчики и карточки комментариев с умеренным "
    "сокращением длинных текстов; тексты целиком – параметр body или full (или файл out)"
)


def issue_comments(
    runtime,
    /,
    *,
    issue="",
    key="",
    author="",
    limit=issueops.DEFAULT_COMMENTS_LIMIT,
    order="asc",
    body=False,
    out="",
    profile="",
    jira_base="",
    user="",
    password_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for reading Jira issue comments."""
    resolved = issueops.resolve_issue_key(issue, key, "--issue")
    contour = _profile(profile)
    runtime.say(f"Jira GET {resolved}/comment (контур {contour.name})")
    client = _issue_client(
        runtime,
        profile=profile,
        jira_base=jira_base,
        user=user,
        password_env=password_env,
        verify_tls=verify_tls,
        insecure=insecure,
    )
    return issueops.issue_comments(
        client,
        resolved,
        author=author or "",
        limit=issueops.DEFAULT_COMMENTS_LIMIT if limit is None else int(limit),
        order=order or "asc",
        body=bool(body),
        out=out or "",
    )


ISSUE_COMMENTS = Spec(
    name="issue-comments",
    help=ISSUE_COMMENTS_HELP,
    handler=issue_comments,
    compact=brief.issue_comments_answer,
    compact_note=ISSUE_COMMENTS_NOTE,
    arguments=[
        Option(
            "issue",
            help="ключ задачи Jira, например WEB-236 (принимается и ключом --issue или --key)",
            required=True,
            cli_alias="--issue",
        ),
        Option(
            "--key",
            help="синоним issue: ключ задачи Jira, например WEB-236",
            alias_of="issue",
        ),
        Option("--author", help="фильтр по логину или отображаемому имени автора комментария"),
        Option(
            "--limit",
            type=int,
            default=issueops.DEFAULT_COMMENTS_LIMIT,
            help=(
                "сколько последних комментариев вернуть "
                f"(0 – все; по умолчанию {issueops.DEFAULT_COMMENTS_LIMIT})"
            ),
        ),
        Option(
            "--order",
            default="asc",
            choices=issueops.COMMENT_ORDERS,
            help="порядок вывода: asc (старые -> новые, срез с конца) или desc (сначала новые)",
        ),
        Option(
            "--body",
            type=bool,
            help="отдать тексты комментариев целиком без сокращения в кратком ответе MCP",
        ),
        Option(
            "--out",
            help="записать полный отчет с комментариями в файл UTF-8 JSON",
        ),
        Option("--profile", help=PROFILE_HELP),
        *credentials(jira=True),
    ],
)



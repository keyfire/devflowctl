"""Command declarations for cloneless GitLab read commands: ci-jobs, ci-trace, ci-artifact,
repo-file, repo-tree, ci-pipelines, ci-packages, ci-triggers, ci-registry.
"""

from __future__ import annotations

from .. import brief, gitlabread, searchops
from .common import (
    CI_JOBS_NOTE,
    CI_REGISTRY_NOTE,
    MR_LIST_NOTE,
    READ_ONLY,
    Option,
    Spec,
    _gitlab_options,
    _pipeline_options,
    _reading,
    listed,
)

# -- cloneless GitLab reads ----------------------------------------------------

CI_JOBS_HELP = (
    "джобы пайплайна: по номеру (--pipeline), по MR (--mr – пайплайн его головы) или "
    "по ветке (--branch – последний пайплайн ветки либо пайплайн её MR, что новее; по "
    "умолчанию текущая ветка каталога --repo); --failed оставляет только упавшие. "
    "В отчёте – карточки джоб с номерами для ci-trace и ci-artifact, свод по упавшим "
    "и вердикт словами; ключ --brief в СВОЁМ CLI печатает вместо этого статус конвейера "
    "и по строке на джобу (имя, статус, длительность, у упавшей – номер для ci-trace), "
    "а без ключа JSON в CLI остаётся прежним. " + READ_ONLY
)

CI_TRACE_HELP = (
    "лог джобы: по номеру (--job) либо по имени в пайплайне (--name вместе с "
    "--pipeline / --mr / --branch; неоднозначное имя – отказ со списком). По умолчанию "
    "показывает хвост (--tail, 0 – весь) без ANSI-кодов и меток GitLab; --head N "
    "показывает первые N строк лога (не сочетается с явным --tail, --grep, --errors и "
    "--sections). Причина падения "
    "лежит обычно в СЕРЕДИНЕ лога, и до неё хвостом не добраться: --grep <выражение> "
    "печатает куски вокруг совпадений (--context – сколько строк вокруг), --errors – то "
    "же по известным маркерам падения. --raw оставляет строки как есть. --out пишет весь "
    "лог в файл UTF-8, и тогда в ОТВЕТЕ только сводка – путь, размер, число строк и "
    "найденные маркерами ошибки: лог джобы прогона тестов – это десятки тысяч строк, и "
    "в ответ они не помещаются (явно запрошенные --head / --grep / --errors в ответе "
    "остаются). --sections отвечает, куда ушло время джобы: секции "
    "трассы и команды script с длительностями, без лога; с --name и --last N – последние N "
    "успешных джоб этого имени по проекту, с --since – сводка медианами за период. "
    + READ_ONLY
)

CI_ARTIFACT_HELP = (
    "файл из артефактов джобы (--path) или весь архив zip (--archive) – в файл --out "
    "побайтно, без перекодирования: junit и логи доезжают как есть; без --out – отказ, "
    "двоичное в stdout не печатается. Что внутри артефактов лежит, показывает "
    "--list-paths: пути читаются из хвоста архива Range-запросом и стоят 64 КБ при любом "
    "размере архива. К отказу 404 по неверному пути прикладываются похожие пути. "
    + READ_ONLY
)

REPO_FILE_HELP = (
    "файл ветки без клона (--path / --file / --file-path): --out / --output пишет байты как есть (BOM и "
    "переводы строк не трогаются); без --out текст UTF-8 попадает в отчёт полем text вместе со "
    "сведениями bom и eol – не длиннее --max-chars, иначе отказ. Ветка по умолчанию – "
    "текущая ветка каталога --repo, если он клон этого проекта, иначе целевая ветка "
    "контура. " + READ_ONLY
)

REPO_TREE_HELP = (
    "дерево ветки без клона: каталог --path, с --recursive – вглубь, с --grep / --match – "
    "фильтр записей по path/name до обрезки по --max-entries; постранично до конца, в отчёте – "
    "path, type и name каждой записи, count и total-entries. " + READ_ONLY
)




def ci_jobs(
    runtime,
    /,
    *,
    pipeline=0,
    pipeline_id=None,
    mr=0,
    branch="",
    failed=False,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-jobs command."""
    resolved_pipeline = gitlabread._resolve_int_alias(
        pipeline, pipeline_id, "pipeline", "pipeline_id", "номера конвейера"
    )
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return gitlabread.ci_jobs(
        pipeline=resolved_pipeline, mr=int(mr or 0), branch=branch or "", failed=bool(failed),
        **common,
    )


CI_JOBS = Spec(
    name="ci-jobs",
    help=CI_JOBS_HELP,
    handler=ci_jobs,
    compact=brief.ci_jobs_answer,
    compact_note=CI_JOBS_NOTE,
    arguments=[
        *_pipeline_options(positional=True),
        Option("--failed", type=bool, help="показывать только упавшие джобы"),
        *_gitlab_options(),
    ],
)


def _grep_patterns(value) -> list[str]:
    """Keep --grep patterns as a list without stripping whitespace: leading/trailing spaces are
    part of the pattern.
    """
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [str(item) for item in (value or ()) if item is not None and str(item).strip()]


def ci_trace(
    runtime,
    /,
    *,
    job=0,
    job_id=None,
    name="",
    pipeline=0,
    pipeline_id=None,
    mr=0,
    branch="",
    tail=gitlabread.DEFAULT_TAIL,
    head=0,
    grep="",
    match="",
    errors=False,
    context=gitlabread.DEFAULT_CONTEXT,
    raw=False,
    out="",
    sections=False,
    last=0,
    since="",
    until="",
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-trace command."""
    resolved_job = gitlabread._resolve_int_alias(job, job_id, "job", "job_id", "номера джобы")
    resolved_pipeline = gitlabread._resolve_int_alias(
        pipeline, pipeline_id, "pipeline", "pipeline_id", "номера конвейера"
    )
    resolved_grep = gitlabread._resolve_pattern_alias(_grep_patterns(grep), _grep_patterns(match))
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return gitlabread.ci_trace(
        job=resolved_job,
        name=name or "",
        pipeline=resolved_pipeline,
        mr=int(mr or 0),
        branch=branch or "",
        # Zero is a meaningful value (entire log), so "or" cannot be used here.
        tail=gitlabread.DEFAULT_TAIL if tail is None else int(tail),
        head=0 if head is None else int(head),
        # Patterns are passed as a list verbatim: leading/trailing whitespace is part of the
        # pattern. A single string (from Python callers or older elemctl cores) is normalized to
        # a list.
        grep=resolved_grep,
        errors=bool(errors),
        context=gitlabread.DEFAULT_CONTEXT if context is None else int(context),
        raw=bool(raw),
        out=out or "",
        sections=bool(sections),
        last=int(last or 0),
        since=since or "",
        until=until or "",
        **common,
    )


CI_TRACE = Spec(
    name="ci-trace",
    help=CI_TRACE_HELP,
    handler=ci_trace,
    arguments=[
        Option(
            "job",
            type=int,
            required=False,
            cli_alias="--job",
            help="номер джобы (показывает ci-jobs; принимается позиционно, ключом --job или --job-id)",
        ),
        Option("--job-id", type=int, alias_of="job", help="синоним --job: номер джобы"),
        Option(
            "--name",
            help=(
                "имя джобы в пайплайне – вместо --job, вместе с --pipeline / --mr / --branch; "
                "точное имя, иначе вхождение; несколько подходящих – отказ со списком"
            ),
        ),
        *_pipeline_options(),
        Option(
            "--tail",
            type=int,
            default=gitlabread.DEFAULT_TAIL,
            help=(
                f"сколько последних строк показать (по умолчанию {gitlabread.DEFAULT_TAIL}); "
                "0 – весь лог"
            ),
        ),
        Option(
            "--head",
            type=int,
            default=0,
            help=(
                "сколько первых строк лога показать (0 – выключено, действует --tail); "
                "не сочетается с явным --tail, --grep, --errors и --sections"
            ),
        ),
        Option(
            "--grep",
            help=(
                "показать куски лога вокруг строк, где нашлось это РЕГУЛЯРНОЕ ВЫРАЖЕНИЕ "
                "(регистр не важен), вместо хвоста: нужный блок лежит в середине лога, а "
                "хвост залит прогрессом. Текст со скобками и точками экранируется "
                r"(\(, \.); негодное выражение – отказ до первого запроса. В отчёте – "
                "blocks с номерами строк и счётчик matches. Несколько выражений – строка "
                "берется, если нашлось любое из них (принимается и --match)"
            ),
            multiple=True,
        ),
        Option(
            "--match",
            alias_of="grep",
            help="синоним --grep: регулярное выражение для поиска фрагментов лога",
            multiple=True,
        ),
        Option(
            "--errors",
            type=bool,
            help=(
                "готовая выжимка по маркерам падения (" + ", ".join(
                    f'"{marker}"' for marker in gitlabread.ERROR_MARKERS
                ) + ") – то же, что --grep, но образец задавать не надо"
            ),
        ),
        Option(
            "--context",
            type=int,
            default=gitlabread.DEFAULT_CONTEXT,
            help=(
                "сколько строк показывать вокруг каждого совпадения --grep / --errors "
                f"(по умолчанию {gitlabread.DEFAULT_CONTEXT})"
            ),
        ),
        Option(
            "--raw",
            type=bool,
            help="не снимать ANSI-коды, метки разделов и метки времени GitLab – строки как есть",
        ),
        Option(
            "--out",
            help=(
                "записать весь лог (очищенный, с --raw – как есть) в файл UTF-8; в ответ "
                "тогда идёт сводка (путь, размер, число строк, найденные ошибки), а не "
                "сам лог – явно запрошенные --head / --grep / --errors в ответе остаются"
            ),
            cli_help=(
                "записать весь лог (очищенный, с --raw – как есть) в файл UTF-8; в ответ "
                "тогда идёт сводка (путь, размер, число строк, найденные ошибки), а не "
                "сам лог; отчёт – ключом --report"
            ),
        ),
        Option(
            "--sections",
            type=bool,
            help=(
                "куда ушло время джобы – вместо лога: длительности секций трассы по меткам "
                "section_start/section_end (у любого раннера: prepare_executor – подъём "
                "образов сервисов, restore_cache, step_script, archive_cache и прочие) и "
                "команд script по меткам строк (только gitlab-runner 19.x; у раннера без "
                "меток ответ так и говорит). Сам лог в ответ не идёт"
            ),
        ),
        Option(
            "--last",
            type=int,
            help=(
                "с --sections и --name: последние N успешных джоб с этим именем по всему "
                "проекту – строка на джобу и сводка медианами (имя – целиком, без учёта "
                "регистра)"
            ),
        ),
        Option(
            "--since",
            help=(
                "с --sections и --name: сводка медианами по успешным джобам с этим именем за "
                "период – начало датой ГГГГ-ММ-ДД или временем ISO"
            ),
        ),
        Option("--until", help="конец периода для --since (по умолчанию – сейчас)"),
        *_gitlab_options(),
    ],
)


def ci_artifact(
    runtime,
    /,
    *,
    job=0,
    job_id=None,
    path="",
    archive=False,
    list_paths=False,
    path_prefix="",
    out="",
    output="",
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-artifact command."""
    resolved_job = gitlabread._resolve_int_alias(job, job_id, "job", "job_id", "номера джобы")
    resolved_out = gitlabread._resolve_str_alias(out, output, "out", "output", "пути сохранения")
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return gitlabread.ci_artifact(
        job=resolved_job,
        path=path or "",
        archive=bool(archive),
        list_paths=bool(list_paths),
        path_prefix=path_prefix or "",
        out=resolved_out,
        **common,
    )


CI_ARTIFACT = Spec(
    name="ci-artifact",
    help=CI_ARTIFACT_HELP,
    handler=ci_artifact,
    arguments=[
        Option("--job", type=int, help="номер джобы (показывает ci-jobs; принимается и --job-id)", required=True),
        Option("--job-id", type=int, alias_of="job", help="синоним --job: номер джобы"),
        Option(
            "path",
            required=False,
            cli_alias="--path",
            help=(
                "путь файла внутри артефактов, например reports/junit.xml "
                "(принимается позиционно или ключом --path)"
            ),
        ),
        Option("--archive", type=bool, help="весь архив артефактов (zip) вместо одного файла"),
        Option(
            "--list-paths",
            type=bool,
            help=(
                "перечислить пути внутри артефактов вместо скачивания: --out не нужен, "
                "путей в отчёте – поле paths, сколько их всего – paths-total и total-paths. "
                "Читается хвост архива Range-запросом; способ чтения – в поле paths-source"
            ),
        ),
        Option(
            "--path-prefix",
            help=(
                "фильтр путей внутри артефактов по префиксу (только с --list-paths; "
                "слеши нормализуются к \"/\", ведущий \"/\" снимается, регистр учитывается)"
            ),
        ),
        Option(
            "--out",
            help=(
                "файл, куда записать артефакт побайтно (обязателен: двоичное в stdout не "
                "печатается; принимается и --output)"
            ),
            cli_help=(
                "файл, куда записать артефакт побайтно (обязателен: двоичное в stdout не "
                "печатается; принимается и --output); отчёт – ключом --report"
            ),
        ),
        Option(
            "--output",
            alias_of="out",
            help="синоним --out: файл, куда записать артефакт побайтно",
        ),
        *_gitlab_options(),
    ],
)


def repo_file(
    runtime,
    /,
    *,
    path="",
    file="",  # noqa: A002 - option name --file is user-visible
    file_path="",
    ref="",
    branch="",
    out="",
    output="",
    max_chars=gitlabread.DEFAULT_MAX_CHARS,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the repo-file command."""
    resolved_path = gitlabread._resolve_str_aliases(
        (("path", path), ("file", file), ("file_path", file_path)), label="пути файла"
    )
    if not resolved_path.lstrip("/"):
        raise gitlabread.ConfigError("укажите --path / --file / --file-path <путь к файлу в репозитории>")
    resolved_ref = gitlabread._resolve_str_alias(ref, branch, "ref", "branch", "ветки или ревизии")
    resolved_out = gitlabread._resolve_str_alias(out, output, "out", "output", "пути сохранения")
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return gitlabread.repo_file(
        ref=resolved_ref,
        path=resolved_path,
        out=resolved_out,
        max_chars=int(max_chars or gitlabread.DEFAULT_MAX_CHARS),
        **common,
    )


REPO_FILE = Spec(
    name="repo-file",
    help=REPO_FILE_HELP,
    handler=repo_file,
    arguments=[
        Option(
            "--path",
            help="путь файла в репозитории, например src/tasks/Раздел/Главная.py (принимается и --file / --file-path)",
            required=True,
        ),
        Option(
            "--file",
            alias_of="path",
            help="синоним --path: путь файла в репозитории",
        ),
        Option(
            "--file-path",
            alias_of="path",
            help="синоним --path: путь файла в репозитории",
        ),
        Option(
            "--ref",
            help=(
                "ветка, тег или sha (по умолчанию текущая ветка каталога --repo, если он клон "
                "этого проекта, иначе основная ветка проекта из GitLab или цель контура; "
                "принимается и --branch)"
            ),
        ),
        Option(
            "--branch",
            alias_of="ref",
            help="синоним --ref: ветка, тег или sha",
        ),
        Option(
            "--out",
            help="записать файл побайтно как есть – BOM и переводы строк не трогаются (принимается и --output)",
            cli_help=(
                "записать файл побайтно как есть – BOM и переводы строк не трогаются "
                "(принимается и --output); отчёт – ключом --report"
            ),
        ),
        Option(
            "--output",
            alias_of="out",
            help="синоним --out: записать файл побайтно как есть",
        ),
        Option(
            "--max-chars",
            type=int,
            default=gitlabread.DEFAULT_MAX_CHARS,
            help=(
                "предел текста в отчёте без --out "
                f"(по умолчанию {gitlabread.DEFAULT_MAX_CHARS}); длиннее – отказ \"берите --out\""
            ),
        ),
        *_gitlab_options(),
    ],
)


def repo_tree(
    runtime,
    /,
    *,
    ref="",
    branch="",
    path="",
    grep="",
    match="",
    recursive=False,
    max_pages=0,
    max_entries=0,
    max_seconds=0.0,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the repo-tree command."""
    resolved_ref = gitlabread._resolve_str_alias(ref, branch, "ref", "branch", "ветки или ревизии")
    resolved_grep = gitlabread._resolve_pattern_alias(_grep_patterns(grep), _grep_patterns(match))
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return gitlabread.repo_tree(
        ref=resolved_ref,
        path=path or "",
        grep=resolved_grep,
        recursive=bool(recursive),
        max_pages=int(max_pages or 0),
        max_entries=int(max_entries or 0),
        max_seconds=float(max_seconds or 0.0),
        **common,
    )


REPO_TREE = Spec(
    name="repo-tree",
    help=REPO_TREE_HELP,
    handler=repo_tree,
    arguments=[
        Option("--path", help="каталог в репозитории (по умолчанию корень)"),
        Option(
            "--ref",
            help=(
                "ветка, тег или sha (по умолчанию текущая ветка каталога --repo, если он клон "
                "этого проекта, иначе основная ветка проекта из GitLab или цель контура; "
                "принимается и --branch)"
            ),
        ),
        Option(
            "--branch",
            alias_of="ref",
            help="синоним --ref: ветка, тег или sha",
        ),
        Option(
            "--grep",
            help=(
                "фильтр записей дерева по подстроке или регулярному выражению (регистр не важен) "
                "по path/name до обрезки по --max-entries; в отчёте добавляет total-entries "
                "(принимается и --match)"
            ),
            multiple=True,
        ),
        Option(
            "--match",
            alias_of="grep",
            help="синоним --grep: фильтр записей дерева по path/name",
            multiple=True,
        ),
        Option("--recursive", type=bool, help="обходить подкаталоги (с защитными лимитами страниц, записей и времени)"),
        Option(
            "--max-pages",
            type=int,
            default=0,
            help=f"предел страниц при обходе дерева (0 – умолчание: {gitlabread.RECURSIVE_PAGES_LIMIT} для --recursive)",
        ),
        Option(
            "--max-entries",
            type=int,
            default=0,
            help=f"предел записей в ответе (0 – умолчание: {gitlabread.RECURSIVE_ENTRIES_LIMIT} для --recursive)",
        ),
        Option(
            "--max-seconds",
            type=float,
            default=0.0,
            help=f"бюджет времени обхода в секундах (0 – умолчание: {int(gitlabread.RECURSIVE_TIMEOUT)} с для --recursive)",
        ),
        *_gitlab_options(),
    ],
)


CI_PIPELINES_HELP = (
    "список конвейеров проекта или конкретного MR (--mr / --iid) GitLab с фильтрами по ветке, "
    "статусу, источнику и SHA (только чтение)"
)


def ci_pipelines(
    runtime,
    /,
    *,
    mr=None,
    iid=None,
    ref="",
    status="",
    source="",
    sha="",
    limit=None,
    per_page=None,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-pipelines command."""
    resolved_limit = gitlabread._resolve_limit_alias(limit, per_page)
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return gitlabread.ci_pipelines(
        mr=mr,
        iid=iid,
        ref=ref or "",
        status=status or "",
        source=source or "",
        sha=sha or "",
        limit=resolved_limit,
        **common,
    )


CI_PIPELINES = Spec(
    name="ci-pipelines",
    help=CI_PIPELINES_HELP,
    handler=ci_pipelines,
    arguments=[
        Option(
            "project",
            required=False,
            cli_alias="--project",
            cli_short="-p",
            help=(
                "проект GitLab: номер или \"группа/проект\" (принимается позиционно или "
                "ключом --project / -p; по умолчанию – project из профиля, иначе remote рабочего "
                "каталога; remote другого сервера – отказ)"
            ),
        ),
        Option(
            "--mr",
            type=int,
            help="номер MR (iid) – список конвейеров этого MR (не сочетается с --ref)",
        ),
        Option(
            "--iid",
            type=int,
            alias_of="mr",
            help="синоним --mr: номер MR (iid) – список конвейеров этого MR",
        ),
        Option("--ref", help="фильтр по ветке или тегу (не сочетается с --mr/--iid)"),
        Option("--status", help="фильтр по статусу (running, pending, success, failed, canceled, skipped, manual)"),
        Option("--source", help="фильтр по источнику (push, merge_request_event, web, trigger, schedule, api)"),
        Option("--sha", help="фильтр по SHA коммита"),
        Option(
            "--limit",
            type=int,
            default=None,
            help=(
                f"сколько последних конвейеров вернуть (по умолчанию {gitlabread.DEFAULT_PIPELINES_LIMIT}, "
                "до 100; принимается и --per-page)"
            ),
        ),
        Option(
            "--per-page",
            type=int,
            alias_of="limit",
            help=(
                f"синоним --limit: сколько последних конвейеров вернуть "
                f"(по умолчанию {gitlabread.DEFAULT_PIPELINES_LIMIT}, до 100)"
            ),
        ),
        *_gitlab_options(include_project=False),
    ],
)


CI_PACKAGES_HELP = (
    "Package Registry проекта GitLab: без --package-id и --upload – список пакетов (только чтение); "
    "с --package-id – список файлов пакета (--files), скачивание файла (--download <имя|id> "
    "--out <путь> с проверкой SHA-256 и защитой от path traversal) или удаление файла "
    "(--delete-file <file_id>, сухой прогон по умолчанию, реальное удаление с перечитыванием "
    "verified – только с --apply); с --upload – загрузка файла в Generic Package Registry "
    "(--package-name, --package-version, --file, опционально --remote-name; сухой прогон по "
    "умолчанию, реальная загрузка с проверкой verified – только с --apply)"
)


def ci_packages(
    runtime,
    /,
    *,
    package_id=None,
    files=False,
    download="",
    out="",
    delete_file=None,
    upload=False,
    package_version="",
    file="",  # noqa: A002 - option name --file is user-visible
    remote_name="",
    apply=False,
    package_type="",
    package_name="",
    name="",
    order_by="created_at",
    sort="desc",
    limit=gitlabread.DEFAULT_PACKAGES_LIMIT,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-packages command."""
    resolved_name = gitlabread._resolve_str_alias(
        package_name, name, "package_name", "name", "имени пакета"
    )
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return gitlabread.ci_packages(
        package_id=package_id,
        files=bool(files),
        download=download or "",
        out=out or "",
        delete_file=delete_file,
        upload=bool(upload),
        package_version=package_version or "",
        file=file or "",
        remote_name=remote_name or "",
        apply=bool(apply),
        package_type=package_type or "",
        package_name=resolved_name,
        order_by=order_by or "created_at",
        sort=sort or "desc",
        limit=gitlabread.DEFAULT_PACKAGES_LIMIT if (limit is None or limit == "") else limit,
        **common,
    )


CI_PACKAGES = Spec(
    name="ci-packages",
    help=CI_PACKAGES_HELP,
    handler=ci_packages,
    arguments=[
        Option(
            "--package-id",
            type=int,
            help="номер пакета Package Registry – для --files, --download и --delete-file",
        ),
        Option(
            "--files",
            type=bool,
            help="список файлов выбранного пакета (требует --package-id)",
        ),
        Option(
            "--download",
            help="скачать файл пакета по имени или file_id (требует --package-id и --out)",
        ),
        Option(
            "--out",
            help="путь файла или каталога для сохранения скачанного файла пакета (--download)",
            cli_help=(
                "путь файла или каталога для сохранения скачанного файла пакета (--download); "
                "отчет – ключом --report"
            ),
        ),
        Option(
            "--delete-file",
            type=int,
            help="удалить файл пакета по file_id (требует --package-id; без --apply – сухой прогон)",
        ),
        Option(
            "--upload",
            type=bool,
            help=(
                "загрузить файл в Generic Package Registry "
                "(требует --package-name, --package-version и --file; без --apply – сухой прогон)"
            ),
        ),
        Option(
            "--package-version",
            help="версия пакета Generic Package Registry для --upload (например, 1.0.0)",
        ),
        Option(
            "--file",
            help="путь к локальному файлу для загрузки через --upload",
        ),
        Option(
            "--remote-name",
            help="имя файла в Generic Package Registry для --upload (по умолчанию имя локального файла)",
        ),
        Option(
            "--apply",
            type=bool,
            help="выполнить запись в Package Registry (--delete-file или --upload; без ключа – сухой прогон)",
        ),
        Option("--package-type", help="тип пакета (pypi, generic, npm, maven и т.д.)"),
        Option("--package-name", help="имя пакета (фильтр списка или целевой пакет для --upload; принимается и --name)"),
        Option("--name", alias_of="package_name", help="синоним --package-name: имя пакета"),
        Option("--order-by", default="created_at", help="поле сортировки (created_at, name, version, type)"),
        Option("--sort", default="desc", choices=("desc", "asc"), help="направление сортировки"),
        Option(
            "--limit",
            type=int,
            default=gitlabread.DEFAULT_PACKAGES_LIMIT,
            help=f"сколько пакетов или файлов вернуть (по умолчанию {gitlabread.DEFAULT_PACKAGES_LIMIT}, до 100)",
        ),
        *_gitlab_options(),
    ],
)


CI_TRIGGERS_HELP = "список триггеров конвейера проекта GitLab без печати секретных токенов (только чтение)"


def ci_triggers(
    runtime,
    /,
    *,
    limit=gitlabread.DEFAULT_TRIGGERS_LIMIT,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-triggers command."""
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return gitlabread.ci_triggers(
        limit=int(limit or gitlabread.DEFAULT_TRIGGERS_LIMIT),
        **common,
    )


CI_TRIGGERS = Spec(
    name="ci-triggers",
    help=CI_TRIGGERS_HELP,
    handler=ci_triggers,
    arguments=[
        Option(
            "--limit",
            type=int,
            default=gitlabread.DEFAULT_TRIGGERS_LIMIT,
            help=f"сколько триггеров вернуть (по умолчанию {gitlabread.DEFAULT_TRIGGERS_LIMIT}, до 100)",
        ),
        *_gitlab_options(),
    ],
)


CI_REGISTRY_HELP = (
    "репозитории Container Registry проекта GitLab и теги образов: без --repository-id – "
    "перечень репозиториев с числом тегов (опционально с тегами по --tags, фильтрами --name "
    "и --tag); с --repository-id – список тегов выбранного репозитория. " + READ_ONLY
)


def ci_registry(
    runtime,
    /,
    *,
    repository_id=None,
    name="",
    tags=False,
    tag="",
    limit=gitlabread.DEFAULT_REGISTRY_LIMIT,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-registry command."""
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return gitlabread.ci_registry(
        repository_id=repository_id,
        name=name or "",
        tags=bool(tags),
        tag=tag or "",
        limit=int(limit or gitlabread.DEFAULT_REGISTRY_LIMIT),
        **common,
    )


CI_REGISTRY = Spec(
    name="ci-registry",
    help=CI_REGISTRY_HELP,
    handler=ci_registry,
    compact=brief.ci_registry_answer,
    compact_note=CI_REGISTRY_NOTE,
    arguments=[
        Option(
            "--repository-id",
            type=int,
            help="номер репозитория Container Registry – вернуть его теги (не сочетается с --name)",
        ),
        Option(
            "--name",
            help=(
                "фильтр репозиториев по имени или пути (подстрока без учёта регистра; "
                "не сочетается с --repository-id)"
            ),
        ),
        Option(
            "--tags",
            type=bool,
            help="включить список тегов каждого репозитория (tags=true)",
        ),
        Option(
            "--tag",
            help=(
                "фильтр тегов по имени (подстрока без учёта регистра; без --repository-id "
                "включает --tags и оставляет репозитории с подходящими тегами)"
            ),
        ),
        Option(
            "--limit",
            type=int,
            default=gitlabread.DEFAULT_REGISTRY_LIMIT,
            help=(
                f"сколько репозиториев или тегов вернуть (по умолчанию "
                f"{gitlabread.DEFAULT_REGISTRY_LIMIT}, до 100)"
            ),
        ),
        *_gitlab_options(),
    ],
)


MR_LIST_HELP = (
    "список merge request проекта GitLab с фильтрами по состоянию, автору, ревьюеру, веткам, "
    "поиску и признаку черновика. " + READ_ONLY
)


def mr_list(
    runtime,
    /,
    *,
    state="opened",
    author="",
    reviewer="",
    source_branch="",
    target_branch="",
    search="",
    draft="",
    limit=searchops.DEFAULT_MR_LIST_LIMIT,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the mr-list command."""
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return searchops.mr_list(
        state=state or "opened",
        author=author or "",
        reviewer=reviewer or "",
        source_branch=source_branch or "",
        target_branch=target_branch or "",
        search=search or "",
        draft=draft or "",
        limit=searchops.DEFAULT_MR_LIST_LIMIT if limit is None else int(limit),
        **common,
    )


MR_LIST = Spec(
    name="mr-list",
    help=MR_LIST_HELP,
    handler=mr_list,
    compact=brief.mr_list_answer,
    compact_note=MR_LIST_NOTE,
    arguments=[
        Option(
            "--state",
            default="opened",
            choices=searchops.MR_LIST_STATES,
            help="состояние MR: opened (по умолчанию), merged, closed или all",
        ),
        Option("--author", help="логин автора MR (author_username)"),
        Option("--reviewer", help="логин ревьюера MR (reviewer_username)"),
        Option("--source-branch", help="фильтр по исходной ветке (source_branch)"),
        Option("--target-branch", help="фильтр по целевой ветке (target_branch)"),
        Option("--search", help="поиск по заголовку и описанию MR"),
        Option(
            "--draft",
            choices=searchops.MR_DRAFT_FILTERS,
            help="фильтр по признаку черновика: yes (только Draft) или no (без Draft)",
        ),
        Option(
            "--limit",
            type=int,
            default=searchops.DEFAULT_MR_LIST_LIMIT,
            help=f"сколько MR вернуть (по умолчанию {searchops.DEFAULT_MR_LIST_LIMIT}, до 100)",
        ),
        *_gitlab_options(),
    ],
)



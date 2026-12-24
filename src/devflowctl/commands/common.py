"""Single-source command declarations across all surfaces (standalone CLI and MCP tools via
elemctl_ext).

Declarations are self-contained so the package works without elemctl installed, while matching
elemctl's schema constraints (str/int/float/bool types, boolean flags as options only).
Repeatable options (multiple) are supported by the standalone CLI and newer elemctl cores, and
degrade to a single string on older cores, so handlers accept either a list or a string.

Arguments carry no hardcoded contour defaults; None means "read from profile".
"""

from __future__ import annotations

import contextvars
import difflib
from dataclasses import dataclass, field

from .. import brief, doctor, gitlab, gitlabread, issueops, jira, mrget, mrready, mrupdate, pdoc, searchops
from .. import profile as profiles
from .. import taskclose, taskstart
from ..errors import ConfigError

PROFILE_HELP = (
    "профиль контура: имя встроенного либо путь к своему .toml; по умолчанию "
    "переменная DEVFLOWCTL_PROFILE, файл devflowctl.toml рядом с репозиторием или "
    "встроенный " + profiles.DEFAULT_NAME
)

READ_ONLY = "Только чтение: ни в GitLab, ни в рабочем каталоге ничего не меняется"


@dataclass(frozen=True)
class Option:
    """Command argument specification; `name` uses "--branch" for options or "branch" for
    positionals.

    `cli_alias` adds a CLI-only named option alias for a positional argument; `cli_short`
    registers a CLI-only short flag (e.g. `-p` for `--project`) without altering MCP
    schemas; `alias_of`
    creates a cross-surface alias targeting another argument's `dest` (mutually exclusive in
    the CLI, separate parameter in MCP/elemctl); `report_alias` maps an option to the CLI's
    global `--report` flag while remaining a handler parameter in MCP; `cli_help` overrides
    help text for the standalone CLI. `multiple` enables repeated flags (`action="append"`
    in CLI, array in MCP when supported by elemctl, or a single string fallback on older
    cores); for positional arguments with an alias, `multiple` is forwarded to elemctl only
    when `POSITIONAL_MULTIPLE` is supported.
    """

    name: str
    help: str = ""
    type: type = str
    default: object = None
    required: bool = False
    choices: tuple = ()
    cli_alias: str = ""
    alias_of: str = ""
    report_alias: bool = False
    cli_help: str = ""
    multiple: bool = False
    accepts_mapping: bool = False
    cli_short: str = ""
    nargs: str = ""
    const: object = None
    help_key: str = ""

    @property
    def is_option(self) -> bool:
        return self.name.startswith("-")

    @property
    def dest(self) -> str:
        """Destination key matching the attribute name stored in the argparse namespace."""
        return self.name.lstrip("-").replace("-", "_")

    @property
    def value_default(self):
        """Default value: False for flags, a fresh list for repeatable options, or the declared
        default.
        """
        if self.type is bool:
            return bool(self.default)
        if self.multiple:
            return list(self.default or ())
        return self.default


def listed(value) -> list:
    """Normalize a repeatable option value into a list of non-empty strings.

    Accepts a list from the standalone CLI or elemctl cores with repeatable-option support,
    a single string from older cores, or None when omitted.
    """
    items = [value] if isinstance(value, (str, int, float)) else list(value or ())
    return [str(item).strip() for item in items if item is not None and str(item).strip()]


def joined(value, separator: str) -> str:
    """Join repeatable option values into a single delimited string.

    Uses the same delimiter the option accepts within a single value (e.g., "," for
    --allow-keys and MR IDs, "&" for --fields) so repeated flags combine cleanly with inline
    lists.
    """
    return separator.join(listed(value))


@dataclass(frozen=True)
class Spec:
    """Command definition specifying name, help, `handler(runtime, **values)`, and arguments.

    `cli_only` restricts diagnostic commands to the standalone CLI. `brief` selects compact
    human-readable CLI output by default (typical for multi-step procedures, while
    single-step commands default to full JSON for automation). `compact` is a `(report,
    command_name) -> dict` formatter for elemctl/MCP tools (which return full reports only
    when `full` is set), and `compact_note` appends field-omission details to the MCP tool
    description.
    """

    name: str
    help: str
    handler: object
    arguments: list = field(default_factory=list)
    cli_only: bool = False
    brief: bool = False
    compact: object = None
    compact_note: str = ""


@dataclass
class Runtime:
    """Runtime context passed to command handlers: progress channel, timeout, and report path.

    The profile name is passed as a regular command argument and resolved uniformly across
    surfaces. `report` receives the `--report` file path (or `out` in MCP) so long-running
    handlers can flush incremental state in case of interruption.
    """

    log: object = None
    timeout: object = None
    report: str = ""
    # Optional sink for milestone lines (step markers, wait status, merges) shown in compact
    # elemctl output; falls back to `log` when None.
    events: object = None
    # Optional in-place status callback `live(text, changed)` provided by the CLI when stderr is
    # a TTY; None emits plain lines.
    live: object = None
    # Skipped profile entries and reasons (`profile.Profile.warnings`), attached to the command
    # report as "profile-warnings" by `invoke`.
    profile_warnings: list = field(default_factory=list)
    # Invocation surface name for environment diagnostics; excludes credentials.
    surface: str = "unknown"

    def say(self, message):
        if self.log:
            self.log(str(message))


def tls_choice(verify_tls: bool, insecure: bool):
    """TLS certificate verification tri-state: True, False, or None (defer to profile).

    Uses two flags because a single boolean flag can only enable verification and cannot
    override a profile that disables it.
    """
    if verify_tls:
        return True
    if insecure:
        return False
    return None


#: Active `invoke` runtime context, allowing profile loading to record warnings without altering
#: handler signatures.
_RUNNING = contextvars.ContextVar("devflow_runtime", default=None)


def _profile(spec: str, start: str = ""):
    """Environment profile. start is the directory from which devflow.toml is searched.

    Unrecognized keys skipped during reading (see the profile module header) are emitted as
    warning lines to progress and accumulated in the run so invoke includes them in the
    report.
    """
    contour = profiles.load(spec or "", start=start or None)
    runtime = _RUNNING.get()
    if runtime is not None:
        # Progress line is primary: the compact elemctl output prints only primary lines
        # (events), so otherwise the reason would only appear in the response itself.
        channel = runtime.log or runtime.events
        for warning in contour.warnings:
            if warning not in runtime.profile_warnings:
                runtime.profile_warnings.append(warning)
                if channel:
                    channel(f"внимание: {warning}")
    return contour


PARAMETER_SYNONYMS: dict[str, tuple[str, ...]] = {
    "artifact_path": ("path",),
    "artifact": ("path",),
    "file": ("path", "body_file", "from_md"),
    "file_path": ("path", "file", "body_file", "from_md"),
    "filepath": ("path", "file", "body_file", "from_md"),
    "filename": ("path", "file", "remote_name"),
    "output_path": ("out", "output", "save"),
    "output_file": ("out", "output", "save"),
    "out_file": ("out", "output", "save"),
    "save_to": ("out", "output", "save"),
    "per_page": ("limit", "max_entries"),
    "page_size": ("limit", "max_entries"),
    "max_results": ("limit", "max_entries"),
    "count": ("limit", "max_entries"),
    "max_items": ("limit", "max_entries"),
    "mr_id": ("mr", "iid"),
    "merge_request": ("mr", "iid"),
    "merge_request_id": ("mr", "iid"),
    "job_name": ("name",),
    "text": ("body", "description", "description_file", "comment", "query", "message"),
    "body": ("description", "description_file", "text", "message", "body_file"),
    "comment": ("body", "message", "text"),
    "description": ("body", "text", "message"),
    "message": ("body", "text", "version_message"),
    "version_comment": ("version_message", "message"),
    "change_comment": ("version_message", "message"),
    "change_message": ("version_message", "message"),
    "edit_comment": ("version_message", "message"),
    "branch_name": ("branch", "ref", "source"),
    "ref_name": ("ref", "branch"),
    "source_branch": ("source", "branch"),
    "target_branch": ("target",),
    "repo_path": ("project", "repo"),
    "project_path": ("project",),
    "repository": ("project", "repo"),
    "id": ("page_id", "page", "issue", "mr", "job", "pipeline"),
    "pageid": ("page_id", "page"),
    "content_id": ("page_id", "page"),
    "issue_key": ("issue", "key"),
    "issue_id": ("issue", "key"),
    "parent_issue": ("parent",),
    "parent_key": ("parent",),
    "page_title": ("title", "page"),
    "page_name": ("title", "page"),
    "space_key": ("space",),
    "jql_query": ("jql",),
    "cql_query": ("cql",),
    "pattern": ("grep", "match"),
    "regex": ("grep", "match"),
    "offset": ("start",),
    "interval": ("poll",),
    "poll_interval": ("poll",),
    "polling_interval": ("poll",),
    "poll_sec": ("poll",),
    "poll_seconds": ("poll",),
    "wait_interval": ("poll",),
    "timeout_seconds": ("timeout",),
    "timeout_sec": ("timeout",),
    "vars": ("var", "variables"),
    "env": ("var", "variables"),
}


def suggest_parameter(name: str, allowed) -> str | None:
    """Suggest the closest or semantically equivalent allowed parameter or flag name."""
    candidates = tuple(allowed or ())
    if not candidates:
        return None
    norm = name.strip().lstrip("-").lower().replace("-", "_")
    if not norm:
        return None
    by_norm: dict[str, str] = {}
    for candidate in candidates:
        by_norm.setdefault(candidate.lstrip("-").lower().replace("-", "_"), candidate)
    if norm in by_norm and by_norm[norm] != name:
        return by_norm[norm]
    for synonym in PARAMETER_SYNONYMS.get(norm, ()):
        if synonym in by_norm and by_norm[synonym] != name:
            return by_norm[synonym]
    # Match normalized names without leading dashes so shared "--" prefixes do not
    # inflate similarity between unrelated flags (such as "--interval" and "--insecure").
    norm_matches = difflib.get_close_matches(norm, list(by_norm), n=1, cutoff=0.6)
    return by_norm[norm_matches[0]] if norm_matches else None


def check_values(spec, values: dict, *, extra: tuple[str, ...] = ()) -> None:
    """Validate passed command parameter names; reject unknown ones with a hint."""
    allowed = [option.dest for option in spec.arguments]
    for name in extra:
        if name not in allowed:
            allowed.append(name)
    allowed_set = set(allowed)
    unknown = [name for name in values if name not in allowed_set]
    if not unknown:
        return
    parts = []
    for name in unknown:
        suggestion = suggest_parameter(name, allowed)
        if suggestion:
            parts.append(f'"{name}" (возможно, "{suggestion}")')
        else:
            parts.append(f'"{name}"')
    label = "неизвестный параметр" if len(unknown) == 1 else "неизвестные параметры"
    raise ConfigError(
        f"{label} команды {spec.name}: {', '.join(parts)}; допустимые: {', '.join(allowed)}"
    )


def invoke(spec, runtime, values: dict):
    """Invoke the command handler (shared entry point for both the native CLI and elemctl).

    Handlers are unaware of profile-reading warnings: the run accumulates them, and this
    step attaches them as profile-warnings on every command report so MCP agents see them
    even when a long-lived server predates a package update.
    """
    check_values(spec, values)
    token = _RUNNING.set(runtime)
    try:
        report = spec.handler(runtime, **values)
    finally:
        _RUNNING.reset(token)
    if runtime.profile_warnings and isinstance(report, dict):
        report["profile-warnings"] = list(runtime.profile_warnings)
    return report


# -- shared credential options -------------------------------------------------
#
# System credentials are declared ONCE and distributed to commands per target system so every
# command shares the exact same option name, semantics, and default. Per-command copies
# previously drifted silently (e.g. mr-create lacked --user even though --issue reads Jira,
# causing argument parsing to fail before MR creation). Any credential option a command did not
# need is accepted by the native CLI and skipped with a progress notice (COMMON_KEYS, see
# cli.py) so a shared trailing option list never breaks parsing.

GITLAB_KEYS = (
    Option("--gitlab-base", help="корень GitLab (по умолчанию из профиля)"),
    Option("--token-env", help="имя переменной с токеном GitLab (по умолчанию из профиля)"),
)
JIRA_KEYS = (Option("--jira-base", help="корень Jira (по умолчанию из профиля)"),)
CONFLUENCE_KEYS = (
    Option("--base", help="корень Confluence (по умолчанию из профиля)"),
    Option(
        "--fallback-host",
        help="запасной адрес в обход прокси (по умолчанию из профиля; \"-\" отключает)",
    ),
)
TLS_KEYS = (
    Option("--verify-tls", type=bool, help="проверять сертификат вопреки профилю"),
    Option("--insecure", type=bool, help="не проверять сертификат вопреки профилю"),
)


def _account_keys(systems: str) -> tuple:
    """Basic auth credentials: Jira and Confluence share the same CLI options, with system-specific
    help text.

    doc-new accesses both systems using a single option pair, so they are declared together
    while default environment variables remain per-system (from the profile).
    """
    return (
        Option("--user", help=f"логин {systems} (по умолчанию из переменных окружения профиля)"),
        Option(
            "--password-env",
            help=f"имя переменной окружения с паролем {systems} (по умолчанию из профиля)",
        ),
    )


def credentials(*, gitlab: bool = False, jira: bool = False, confluence: bool = False) -> list:
    """Trailing options for a command declaration: credentials for the specified systems followed
    by the TLS pair, always in the same order.
    """
    keys = []
    if gitlab:
        keys += GITLAB_KEYS
    if jira:
        keys += JIRA_KEYS
    if confluence:
        keys += CONFLUENCE_KEYS
    if jira or confluence:
        systems = " и ".join(
            name for name, used in (("Jira", jira), ("Confluence", confluence)) if used
        )
        keys += _account_keys(systems)
    return keys + list(TLS_KEYS)


# -- compact response for elemctl surface -------------------------------------
#
# Compact-response guidance is appended to the tool description: MCP tool parameters carry no
# help text, so this is the only place agents learn about full.

DOC_NEW_NOTE = (
    "Через инструмент MCP ответ краткий: план или карточка "
    "страницы, статус ссылки, путь заготовки и предупреждение; подробный отчет – параметр full"
)
MR_GET_NOTE = (
    "Через инструмент MCP ответ краткий: состояние MR, "
    "готовность к слиянию, конвейер головы, идущие и упавшие джобы и адрес; подробная "
    "карточка – параметр full"
)
MR_DISCUSSIONS_NOTE = (
    "Через инструмент MCP ответ краткий: карточка MR, "
    "сводные счетчики и обсуждения с умеренным сокращением длинных текстов заметок; "
    "полные тексты целиком – параметр full или файл out"
)
MR_COMMENT_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, действие, "
    "размещение (general, inline, fallback-general, reply), discussion-id, note-id, адрес "
    "заметки, предупреждение при fallback, а у сухого прогона – план; отказ – целиком. "
    "Карточка MR, источник текста и превью – параметр full или файл out"
)
MR_DISCUSSION_RESOLVE_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, действие, "
    "списки измененных, неизмененных и ошибок, счетчики и флаг перечитывания verified; "
    "полный отчет со всеми полями – параметр full или файл out"
)
PROCEDURE_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, строка на шаг "
    "(статус, номер MR с адресом, номер конвейера, merge-коммит, упавшие джобы), подсказка "
    "next и контур одной строкой. Главные строки хода – отметки шагов, строки ожидания "
    "конвейера при смене состояния и раз в пять минут, слияние – идут и в краткой форме: "
    "у подкоманды в stderr по ходу прогона, у MCP полем log; полный отчёт с карточками MR и "
    "конвейера, хвостами логов и подробными строками хода – параметр full"
)
PAGE_NOTE = (
    "Через инструмент MCP ответ краткий: карточка, формат, "
    "число заголовков, содержимое/diff (если файл не заказан или заказан body), путь файла "
    "и то, что нашла проверка типографики; список заголовков и проверка целиком – параметр full"
)
PUBLISH_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, страница "
    "карточкой page (id, title, version, url – ключ тот же, что у doc-new), версия до и "
    "после, сверка текста, ссылка и причина отказа; заголовки документа, полные карточки "
    "страницы и примечания сверки – параметр full"
)
CI_JOBS_NOTE = (
    "Через инструмент MCP ответ краткий по умолчанию: статус "
    "конвейера, короткие карточки джоб (номер, имя, статус, длительность, причина падения) и "
    "вердикт словами; полные карточки (стадия, ссылка, allow-failure), свод summary целиком и "
    "то, откуда взяты пайплайн и ветка, – параметр full"
)
CI_REGISTRY_NOTE = (
    "Через инструмент MCP ответ краткий: карточки репозиториев "
    "(id, path, location, tags-count и имена первых 20 тегов при запросе тегов) или имена и "
    "адреса тегов выбранного репозитория; полный отчёт со всеми полями и тегами целиком – "
    "параметр full"
)
ISSUE_NOTE = (
    "Через инструмент MCP ответ краткий: карточка задачи как в "
    "полном ответе (включая компактный перечень вложений attachments, если они есть, и список "
    "скачанных файлов при download_attachments), но внешние ссылки – счётом по видам и карточками "
    "только MR и Confluence (заголовок, адрес), а пользовательские поля – только числом "
    "(custom-fields-count; целиком – параметром custom_fields или full); с editmeta возвращается "
    "перечень полей экрана редактирования; полный перечень внешних ссылок (коммиты и прочее "
    "поимённо) и пользовательских полей – параметр full"
)
UPDATE_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, статус было и "
    "стало (status-change), поля экрана перехода и решение – именем, отправленным значением и "
    "пометкой kept (сохранилось ли после перехода), открытые подзадачи (open-subtasks), у "
    "сухого прогона – план словами и допустимые значения недостающих полей; отказ – целиком "
    "(с недостающими полями, примером --fields и открытыми подзадачами). Карточки задачи до и "
    "после, переход, номера полей и контур – параметр full или файл out"
)
TRANSITIONS_NOTE = (
    "Через инструмент MCP ответ краткий: статус задачи, "
    "открытые подзадачи (open-subtasks) и по каждому переходу id, имя, целевой статус, "
    "признак closing, обязательные поля экрана перехода (id, имя, тип, компактные допустимые "
    "значения) и имена прочих полей экрана (а для поля из --field – полные allowedValues); "
    "полная карта всех полей всех экранов – параметр full"
)
COMMENT_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт и комментарий "
    "номером и адресом (comment), у сухого прогона – план; отказ – целиком. Карточка задачи, "
    "источник текста, автор и время комментария – параметр full"
)
CREATE_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, ключ и адрес "
    "заведенной задачи, у сухого прогона – план; отказ – целиком. Проект, тип, поля экрана и "
    "перечитанная карточка (created) – параметр full или файл out"
)
MR_UPDATE_NOTE = (
    "Через инструмент MCP ответ краткий: вердикт, сообщение с "
    "заголовком и проектом MR, короткая карточка MR (номер, состояние, черновик, адрес), смена "
    "заголовка (title-change) и пометки черновика (draft-change), у сухого прогона – первый "
    "измененный блок описания; отказ – целиком. Полная карточка MR с конвейером, откуда взяты "
    "проект и MR, ключи задач в заголовке и описании – параметр full"
)
MR_LIST_NOTE = (
    "Через инструмент MCP ответ краткий: проект, фильтры, счет "
    "и компактный список MR (iid, title, state, draft, author, source-branch, target-branch, "
    "updated-at, web-url); источник проекта – параметр full"
)
ISSUE_SEARCH_NOTE = (
    "Через инструмент MCP ответ краткий: запрос JQL, total, "
    "shown и компактные карточки задач (id, key, summary, status, type, assignee, updated); "
    "полный ответ – параметр full"
)
CONFLUENCE_SEARCH_NOTE = (
    "Через инструмент MCP ответ краткий: запрос CQL, total, "
    "shown и компактные карточки страниц (id, title, space, type, version, url); полный ответ – "
    "параметр full"
)


#: Options accepted by EVERY native CLI command: working directory and credentials for all
#: systems. Anything a command did not declare itself is accepted and skipped with a notice by
#: the parser. --profile is excluded because every command declares and requires it explicitly.
COMMON_KEYS = (
    Option("--repo", help="рабочий каталог"),
    *credentials(gitlab=True, jira=True, confluence=True),
)



TRANSITION_HELP = (
    "переход по имени или номеру – когда в статус ведёт несколько переходов (у старых задач "
    "WEB в \"Закрыт\" ведут 171 \"Закрыть\" и 181 \"Прекратить\"); без ключа несколько "
    "переходов – отказ со списком, а не выбор наугад. Переход, который ведёт в другой "
    "статус, – тоже отказ"
)
RESOLUTION_HELP = (
    "решение (resolution) по имени или номеру: уходит полем экрана перехода – правкой задачи "
    "решение не записать. Имя сверяется со списком допустимых на экране перехода; если его "
    "носят несколько решений (\"Готово\" – это и 1, и 10602), берется номер из values процесса "
    "задачи в профиле, а без него – отказ с номерами. Решение, которое процесс стер сам, – "
    "предупреждение в отчете: это настройка процесса у администратора Jira"
)


TRANSITION_FIELDS_HELP = (
    "поля экранов переходов шага jira строкой \"имя=значение&имя=значение\": имя – название "
    "поля или его идентификатор, значение из списка допустимых – по имени или номеру. Поле "
    "уходит с первым переходом, на экране которого оно есть; ключ главнее заполненного в "
    "задаче и значений профиля. Вопрос шага о недостающих полях называет этот ключ с "
    "заготовками значений; в bash строку брать в одинарные кавычки"
)




BUDGET_HELP = (
    "переопределить бюджет слов раздела строкой \"Раздел=ЧИСЛО\" (например, \"Анализ=1900\" "
    "или \"Анализ:expand=2500\"); по умолчанию Тема=100, Требования=200, "
    "Текущее положение=400, Анализ=700 без expand и 1900 с expand"
)



def _gitlab_options(*, include_project: bool = True) -> list:
    """Common GitLab read options - same as mr-create (credentials come from the shared
    declaration).
    """
    options = [Option("--profile", help=PROFILE_HELP)]
    if include_project:
        options.append(
            Option(
                "--project",
                cli_short="-p",
                help=(
                    "проект GitLab: номер или \"группа/проект\"; по умолчанию – project из "
                    "профиля, иначе remote рабочего каталога (remote другого сервера – отказ)"
                ),
            )
        )
    options.append(
        Option("--repo", default=".", help="рабочий каталог – источник проекта и ветки по умолчанию")
    )
    options.extend(credentials(gitlab=True))
    return options


def _pipeline_options(*, positional: bool = False) -> list:
    """Pipeline selection options - shared by ci-jobs and job-name lookups in ci-trace."""
    pipeline_opt = (
        Option(
            "pipeline",
            type=int,
            required=False,
            cli_alias="--pipeline",
            help="номер пайплайна (принимается позиционно, ключом --pipeline или --pipeline-id)",
        )
        if positional
        else Option("--pipeline", type=int, help="номер пайплайна (принимается и --pipeline-id)")
    )
    return [
        pipeline_opt,
        Option(
            "--pipeline-id",
            type=int,
            alias_of="pipeline",
            help="синоним --pipeline: номер пайплайна",
        ),
        Option("--mr", type=int, help="номер MR (iid) – берётся пайплайн его головы"),
        Option(
            "--branch",
            help=(
                "ветка – последний её пайплайн либо пайплайн её MR, что новее "
                "(по умолчанию текущая ветка каталога --repo)"
            ),
        ),
    ]


def _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure) -> dict:
    """Common arguments for read handlers - profile parsed, credentials resolved."""
    profile_start = "." if (not project and gitlab.project_path_from_repo(repo)) else (repo or ".")
    contour = _profile(profile, profile_start)
    runtime.say(f"контур: {contour.name} ({contour.source})")
    return {
        "profile": contour,
        "repo": repo or ".",
        "project": str(project or ""),
        "gitlab_base": gitlab_base or "",
        "token_env": token_env or "",
        "verify_tls": tls_choice(verify_tls, insecure),
        "timeout": runtime.timeout,
        "log": runtime.say,
    }



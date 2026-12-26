"""Runtime language selection and bilingual UI strings for devflowctl.

Language resolution order:
1. set_lang() / CLI `--lang en|ru` (parsed before argparse builds help text);
2. environment variable DEVFLOWCTL_LANG;
3. default ("ru", keeping existing deterministic CLI/test output).
"""

from __future__ import annotations

import os

LANGS = ("ru", "en")
DEFAULT_LANG = "ru"
ENV_LANG = "DEVFLOWCTL_LANG"

_selected: str | None = None

MESSAGES: dict[str, dict[str, str]] = {
    "cli.description": {
        "ru": "Процесс разработки одной командой: задачи Jira, MR и CI GitLab, страницы Confluence.",
        "en": "Agent-safe CLI and MCP server for Jira issues, GitLab MRs/CI, and Confluence pages.",
    },
    "cli.lang-help": {
        "ru": "язык справки и сообщений оболочки (ru или en; по умолчанию DEVFLOWCTL_LANG или ru)",
        "en": "interface and help language (ru or en; defaults to DEVFLOWCTL_LANG or ru)",
    },
    "cli.did-you-mean-command": {
        "ru": 'подсказка: возможно, имелась в виду команда "{suggestion}"',
        "en": 'hint: did you mean "{suggestion}"?',
    },
    "cli.did-you-mean-command-group": {
        "ru": 'подсказка: команды группы "{prefix}" пишутся через дефис – возможно, имелась в виду одна из них: {suggestions}',
        "en": 'hint: "{prefix}" commands use hyphens – did you mean one of: {suggestions}?',
    },
    "cli.did-you-mean-flag": {
        "ru": 'подсказка: возможно, имелся в виду ключ "{suggestion}"',
        "en": 'hint: did you mean "{suggestion}"?',
    },
    "mr.dirty-pycache-hint": {
        "ru": (
            "в рабочем дереве только кэш Python (__pycache__/ или *.pyc) – удалите "
            "каталоги __pycache__/ (и файлы *.pyc) или добавьте их в .gitignore, "
            "затем повторите команду"
        ),
        "en": (
            "the working tree is dirty only with Python cache files (__pycache__/ or "
            "*.pyc) – remove __pycache__/ (and *.pyc files) or add them to .gitignore, "
            "then retry"
        ),
    },
    "mcp.help": {
        "ru": "запустить встроенный сервер MCP (stdio) для ИИ-агентов (требует devflowctl[mcp])",
        "en": "start the built-in stdio MCP server for AI agents (requires devflowctl[mcp])",
    },
    "plugins.help": {
        "ru": "показать подключенные плагины профилей и команд (devflowctl.profiles / devflowctl.commands)",
        "en": "list discovered profile and command plugins (devflowctl.profiles / devflowctl.commands)",
    },
    "selfupdate.help": {
        "ru": "безопасно обновить devflowctl с PyPI распаковкой пакета .whl без удаления плагинов",
        "en": "safely update devflowctl from PyPI by unpacking the wheel while keeping installed plugins",
    },
    "selfupdate.version-help": {
        "ru": "установить конкретную версию (например, 0.11.0); без ключа берется последний выпуск",
        "en": "install a specific version (for example, 0.11.0); defaults to the latest release",
    },
    "selfupdate.stop-help": {
        "ru": (
            "остановить серверы, держащие установку (MCP-сессии devflowctl), и обновиться. "
            "Идущие команды других сессий называются по pid и не трогаются; со значением all "
            "останавливаются и они, и такая команда оборвется без результата. Без флага "
            "держатели только называются"
        ),
        "en": (
            "stop servers holding the installation (devflowctl MCP sessions) and update. "
            "Running commands of other sessions are named by pid and left alone; with the "
            "value all they are stopped too, and such a command ends without a result. "
            "Without the flag the holders are only named"
        ),
    },
    "selfupdate.check-help": {
        "ru": "только проверить наличие новой версии и держателей без скачивания и записи",
        "en": "only check whether a newer version is available and list holders without downloading or writing",
    },
    "selfupdate.dry-run-help": {
        "ru": "синоним --check: проверить обновление без скачивания, остановки процессов и изменений на диске",
        "en": "alias of --check: check for updates without downloading, stopping processes, or writing files",
    },
    "selfupdate.version-not-found": {
        "ru": "версия не найдена на PyPI",
        "en": "the version was not found on PyPI",
    },
    "selfupdate.pypi-http-error": {
        "ru": "PyPI ответил {status}",
        "en": "PyPI responded {status}",
    },
    "selfupdate.pypi-unreachable": {
        "ru": "не удалось обратиться к PyPI: {error}",
        "en": "could not reach PyPI: {error}",
    },
    "selfupdate.no-wheel": {
        "ru": "на PyPI нет пакета .whl для devflowctl {version}",
        "en": "PyPI has no wheel for devflowctl {version}",
    },
    "selfupdate.already-current": {
        "ru": "уже актуально: devflowctl {version}",
        "en": "already current: devflowctl {version}",
    },
    "selfupdate.available": {
        "ru": "доступно обновление: devflowctl {current} -> {target}",
        "en": "update available: devflowctl {current} -> {target}",
    },
    "selfupdate.sources-differ": {
        "ru": (
            "источники PyPI расходятся: {sources}. Беру {version}: списки выпусков догоняют "
            "новую версию за несколько минут"
        ),
        "en": (
            "the PyPI sources disagree: {sources}. Taking {version}: the release listings "
            "catch up with a new version within minutes"
        ),
    },
    "selfupdate.source-simple": {
        "ru": "простой индекс называет последней {version}",
        "en": "the simple index names {version} as the latest",
    },
    "selfupdate.source-summary": {
        "ru": "сводный JSON – {version}",
        "en": "the JSON summary names {version}",
    },
    "selfupdate.source-page": {
        "ru": "страница версии {version} уже опубликована",
        "en": "the page of version {version} is already published",
    },
    "selfupdate.newer-installed": {
        "ru": (
            "установлена devflowctl {installed}, а PyPI пока называет последней {latest}: "
            "списки выпусков еще не догнали новую версию. Ничего не меняю"
        ),
        "en": (
            "devflowctl {installed} is installed, while PyPI still names {latest} as the "
            "latest: the release listings have not caught up with the new version yet. "
            "Nothing changed"
        ),
    },
    "selfupdate.downloading": {
        "ru": "скачиваю devflowctl {version} с PyPI...",
        "en": "downloading devflowctl {version} from PyPI...",
    },
    "selfupdate.download-failed": {
        "ru": "не удалось скачать пакет .whl: {error}",
        "en": "could not download the wheel: {error}",
    },
    "selfupdate.unpacking": {
        "ru": "распаковываю в {path}...",
        "en": "unpacking into {path}...",
    },
    "selfupdate.done": {
        "ru": (
            "готово: devflowctl {before} -> {after}, импорт проверен отдельным процессом. "
            "Перезапустите MCP-сессии (devflowctl mcp)."
        ),
        "en": (
            "done: devflowctl {before} -> {after}, the import verified in a separate process. "
            "Restart the MCP sessions (devflowctl mcp)."
        ),
    },
    "selfupdate.busy": {
        "ru": (
            "установку сейчас не заменить – файлы заняты ({error}). {holders}. "
            "Прежняя установка НЕ ТРОНУТА и работает"
        ),
        "en": (
            "the installation cannot be replaced right now – files are held ({error}). "
            "{holders}. The previous installation is UNTOUCHED and working"
        ),
    },
    "selfupdate.holders": {
        "ru": "Держат установку серверы: {list}",
        "en": "Servers holding the installation: {list}",
    },
    "selfupdate.holders-commands": {
        "ru": "Идут команды: {list}",
        "en": "Commands are running: {list}",
    },
    "selfupdate.holders-unknown": {
        "ru": "Определить держателей не удалось; обычно это MCP-сессии агента (devflowctl mcp)",
        "en": (
            "Could not tell which processes hold it; usually the agent's MCP sessions "
            "(devflowctl mcp)"
        ),
    },
    "selfupdate.advice-servers": {
        "ru": "Закройте их и повторите, либо запустите с --stop-holders",
        "en": "Close them and repeat, or run with --stop-holders",
    },
    "selfupdate.advice-close": {
        "ru": "Закройте их и повторите",
        "en": "Close them and repeat",
    },
    "selfupdate.advice-commands": {
        "ru": (
            "Это чужая работа, и --stop-holders ее не трогает: дождитесь конца команд и "
            "повторите. Ключ --stop-holders=all остановит и их, но такая команда оборвется без "
            "результата"
        ),
        "en": (
            "That is someone else's work, and --stop-holders leaves it alone: wait for the "
            "commands to finish and repeat. --stop-holders=all stops them as well, and such "
            "a command ends without a result"
        ),
    },
    "selfupdate.server-stopped": {
        "ru": "остановлен сервер: {process}",
        "en": "stopped the server: {process}",
    },
    "selfupdate.command-stopped": {
        "ru": "остановлена команда: {process}",
        "en": "stopped the command: {process}",
    },
    "selfupdate.stop-failed": {
        "ru": "не удалось остановить {process}: {error}",
        "en": "could not stop {process}: {error}",
    },
    "selfupdate.command-spared": {
        "ru": "не трогаю идущую команду: {process}",
        "en": "leaving a running command alone: {process}",
    },
    "selfupdate.process": {"ru": "процесс", "en": "process"},
    "selfupdate.unpack-failed": {
        "ru": "распаковка не удалась ({error}); прежняя установка возвращена на место",
        "en": "extraction failed ({error}); the previous installation is back in place",
    },
    "selfupdate.unverified": {
        "ru": "новая установка не проверилась ({reason}); возвращена прежняя версия {version}",
        "en": (
            "the new installation did not verify ({reason}); the previous version {version} "
            "is back"
        ),
    },
    "selfupdate.reason-version": {
        "ru": "импорт отдал {version}",
        "en": "the import answered {version}",
    },
    "selfupdate.reason-no-import": {
        "ru": "пакет не импортируется",
        "en": "the package does not import",
    },
    "selfupdate.metadata-updated": {
        "ru": "обновлен pipx_metadata.json",
        "en": "pipx_metadata.json updated",
    },
    "mcp.full-help": {
        "ru": "отдать отчет целиком: без ключа ответ краткий – вердикт, ссылки и главное",
        "en": "return the full report instead of the default compact summary",
    },
    "mcp.no-params-arg": {
        "ru": 'инструмент {tool} не принимает параметров, передан неизвестный "{unknown}"',
        "en": 'tool {tool} takes no parameters, got unknown "{unknown}"',
    },
    "mcp.no-params-args": {
        "ru": "инструмент {tool} не принимает параметров, переданы неизвестные: {unknown}",
        "en": "tool {tool} takes no parameters, got unknown: {unknown}",
    },
    "mcp.unknown-arg-hint": {
        "ru": 'неизвестный параметр "{unknown}" у {tool} (возможно, "{suggestion}"); допустимые: {allowed}',
        "en": 'unknown parameter "{unknown}" for {tool} (did you mean "{suggestion}"?); allowed: {allowed}',
    },
    "mcp.unknown-arg": {
        "ru": 'неизвестный параметр "{unknown}" у {tool}; допустимые: {allowed}',
        "en": 'unknown parameter "{unknown}" for {tool}; allowed: {allowed}',
    },
    "mcp.unknown-args-hint": {
        "ru": "неизвестные параметры у {tool}: {unknown} (подсказки: {suggestions}); допустимые: {allowed}",
        "en": "unknown parameters for {tool}: {unknown} (suggestions: {suggestions}); allowed: {allowed}",
    },
    "mcp.unknown-args": {
        "ru": "неизвестные параметры у {tool}: {unknown}; допустимые: {allowed}",
        "en": "unknown parameters for {tool}: {unknown}; allowed: {allowed}",
    },
    "mcp.plugin-failed": {
        "ru": "плагин {source} пропущен: {error}",
        "en": "plugin {source} skipped: {error}",
    },
    "publish.budget-hint": {
        "ru": (
            "--force не снимает проверку бюджета слов: сожмите раздел, уберите "
            "подробности в сворачиваемый блок expand или явно задайте предел через "
            '--budget "Раздел=N" (параметр budget в MCP).'
        ),
        "en": (
            "--force does not bypass the word-budget check: tighten the section, move "
            "details into an expand block, or raise the limit explicitly with "
            '--budget "Section=N" (budget in MCP).'
        ),
    },
    "publish.version-message-ignored": {
        "ru": (
            "--message (комментарий версии) применяется только при обновлении существующей "
            "страницы (--page) и при создании новой страницы пропущен"
        ),
        "en": (
            "--message (version comment) applies only when updating an existing page (--page) "
            "and was ignored when creating a new page"
        ),
    },
    "publish.version-message-ignored-label": {
        "ru": "внимание",
        "en": "warning",
    },
}

COMMAND_EN: dict[str, str] = {
    "issue-create": "Create a Jira issue or subtask (--parent): resolve type by name, fill role-mapped and custom fields, set assignee.",
    "issue-update": "Update a Jira issue: summary, description, assignee, status transition with resolution and transition fields.",
    "issue-get": "Read a Jira issue: status, links, subtasks, attachments, remote links, custom-fields, editmeta, description.",
    "issue-search": "Search Jira issues by JQL query (--jql, --limit, --start, --fields).",
    "issue-comments": "Read comments of a Jira issue with author filter, limit, and ordering.",
    "issue-comment": "Post a comment to a Jira issue with duplicate protection.",
    "issue-comment-edit": "Read or update an existing Jira comment with author and base-text verification.",
    "issue-attach": "Attach a file to a Jira issue.",
    "issue-link": "Create a link between two Jira issues.",
    "issue-unlink": "Delete a link between two Jira issues.",
    "issue-transitions": "List available Jira status transitions and their transition screen fields.",
    "task-close": "End-to-end task closure: branch -> MR -> pipeline -> merge -> Jira workflow status.",
    "mr-create": "Create or update a GitLab merge request (draft or ready) and optionally merge with --merge --force.",
    "mr-list": "List GitLab merge requests of a project with state, author, reviewer, branch, search, and draft filters.",
    "mr-update": "Update description or draft flag of an existing GitLab merge request.",
    "mr-get": "Read a GitLab merge request: state, merge readiness, head pipeline.",
    "mr-discussions": "Read GitLab MR discussions and inline diff threads (open, resolved, counters).",
    "mr-comment": "Create a general or inline diff discussion on a GitLab MR, or reply to a thread (with --resolve).",
    "mr-discussion-resolve": "Resolve or reopen (--reopen) discussions on a GitLab MR.",
    "mr-ready": "Check whether one or more GitLab merge requests can be merged right now.",
    "wait": "Wait for MR merge, target branch unlock, or MR head pipelines.",
    "target-push": "Push a single-commit update to the target branch without interrupting running MR pipelines.",
    "ci-jobs": "List jobs of a GitLab pipeline by pipeline ID, MR, or branch.",
    "ci-trace": "Read a GitLab CI job log: tail, head, error summary, regex search, section timings.",
    "ci-artifact": "Download a single file or the artifact archive from a GitLab CI job.",
    "ci-pipelines": "List GitLab pipelines of a project or MR with branch, status, source, and SHA filters.",
    "ci-packages": "List, inspect, download, upload (generic), or delete files in the GitLab project Package Registry.",
    "ci-registry": "List GitLab Container Registry repositories and image tags.",
    "ci-triggers": "List GitLab pipeline triggers without exposing secret tokens.",
    "ci-run": "Start a new GitLab pipeline on --ref with optional --var KEY=VALUE variables (dry-run by default).",
    "ci-retry": "Retry a failed or canceled GitLab CI job (--job) or pipeline (--pipeline) (dry-run by default).",
    "ci-cancel": "Cancel a running GitLab CI pipeline (--pipeline) or job (--job) (dry-run by default).",
    "ci-play": "Trigger a manual GitLab CI job (--job) with optional --var variables (dry-run by default).",
    "ci-vars": "List GitLab project CI/CD variable metadata strictly without secret values.",
    "ci-runners": "List GitLab project runners with --status, --tag, and --paused filters.",
    "repo-file": "Read a file from a GitLab branch or ref without a local clone.",
    "repo-tree": "List files and directories of a GitLab ref (with safety limits for --recursive).",
    "confluence-get": "Read a Confluence page in storage, text, markdown, or rendered HTML, or compute a version diff.",
    "confluence-search": "Search Confluence pages by CQL (--cql) or --title, --text, and --space filters.",
    "confluence-versions": "List Confluence page version history or export storage of a historical version.",
    "confluence-template": "List Confluence space templates or export a template's storage XHTML.",
    "confluence-children": "List direct child pages of a Confluence page.",
    "confluence-publish": "Create or update a Confluence page, or patch a single section with base-version protection.",
    "confluence-attach": "List, upload, or delete (--delete) attachments on a Confluence page.",
    "confluence-tasks": "List and toggle checklist tasks on a Confluence page.",
    "confluence-comments": "Read inline and footer comments with replies on a Confluence page.",
    "confluence-comment-resolve": "Resolve or reopen inline comments on a Confluence page.",
    "doc-new": "Create a project document in Confluence from a space template or Markdown and link it to Jira.",
    "doc-pull": "Export a Confluence project document into per-section Markdown files.",
    "doc-journal": "Append or update today's entry in the project work log table on Confluence.",
    "doc-cp": "Update checkpoint and stage status badges in a Confluence project document header.",
    "doc-check": "Validate section word budgets, typography, XML entities, and attachments before publishing.",
    "doctor": "Compare configuration sources and credential variable presence (CLI vs MCP) without network calls or secret values.",
    "profile": "Inspect the resolved environment profile and its origin, or print an example TOML profile (--example).",
    "plugins": "List discovered profile and command plugins (devflowctl.profiles and devflowctl.commands).",
    "self-update": "Safely update devflowctl from PyPI by unpacking the wheel while keeping installed plugins.",
    "mcp": "Start the built-in stdio MCP server for AI agents.",
}


def normalize_lang(code: str | None) -> str | None:
    if not code:
        return None
    short = code.strip().lower().replace("-", "_").split("_", 1)[0]
    return short if short in LANGS else None


def set_lang(lang: str | None) -> str:
    """Pin the active language ('ru' or 'en'), or None to reset to environment/default."""
    global _selected
    if lang is None:
        _selected = None
        return get_lang()
    norm = normalize_lang(lang)
    if norm is None:
        raise ValueError(f"unsupported language: {lang!r} (expected one of {LANGS})")
    _selected = norm
    return norm


def get_lang(environ=None) -> str:
    if _selected is not None:
        return _selected
    env = os.environ if environ is None else environ
    from_env = normalize_lang(env.get(ENV_LANG))
    if from_env is not None:
        return from_env
    return DEFAULT_LANG


def lang_from_argv(argv: list[str] | None) -> str | None:
    """Extract `--lang <code >` or `--lang=<code>` from argv before building argparse."""
    if not argv:
        return None
    found: str | None = None
    i = 0
    while i < len(argv):
        item = argv[i]
        if item == "--":
            break
        if item == "--lang" and i + 1 < len(argv):
            found = normalize_lang(argv[i + 1])
            i += 2
            continue
        if item.startswith("--lang="):
            found = normalize_lang(item.split("=", 1)[1])
        i += 1
    return found


def t(key: str, **kwargs) -> str:
    entry = MESSAGES.get(key)
    if entry is None:
        return key.format(**kwargs) if kwargs else key
    lang = get_lang()
    template = entry.get(lang) or entry.get(DEFAULT_LANG) or key
    return template.format(**kwargs) if kwargs else template


def command_help(name: str, ru_help: str) -> str:
    """Return command description in the active language."""
    if get_lang() == "en" and name in COMMAND_EN:
        return COMMAND_EN[name]
    return ru_help


__all__ = [
    "COMMAND_EN",
    "DEFAULT_LANG",
    "ENV_LANG",
    "LANGS",
    "MESSAGES",
    "command_help",
    "get_lang",
    "lang_from_argv",
    "normalize_lang",
    "set_lang",
    "t",
]

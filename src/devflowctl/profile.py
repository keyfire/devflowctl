"""Environment contour profile defining Jira, GitLab, and Confluence endpoints and project
overrides via `profiles/*.toml` (no hardcoded URLs or transition IDs in code; only env var names
for credentials). Contours map to servers rather than projects: `[projects.<KEY>]` sections
override settings by issue key prefix (falling back to contour defaults), while target statuses
(`done-status`) resolve dynamically to transition IDs. Profiles resolve in order: `--profile`,
`DEVFLOW_PROFILE`, `devflow.toml`/`.devflow.toml` walking up from CWD, or the built-in default,
and the active source is always reported. Unknown keys fail fast unless an older running process
(e.g. an MCP server) reads a newer on-disk built-in profile, in which case the key is skipped
with a restart warning.
"""

from __future__ import annotations

import dataclasses
import os
import re
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path

try:  # pragma: no cover - branch selected by Python version, not a test condition
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    import tomli as tomllib

from . import __version__, plugins
from .errors import ConfigError
from .httpjson import DEFAULT_TIMEOUT

# Built-in profiles directory and the fallback profile name when no plugin overrides it.
PACKAGED = Path(__file__).parent / "profiles"
DEFAULT_NAME = "example"

ENV_PROFILE = "DEVFLOWCTL_PROFILE"
LEGACY_ENV_PROFILE = "DEVFLOW_PROFILE"
# Local profile filenames searched upwards from the working directory.
LOCAL_NAMES = ("devflowctl.toml", ".devflowctl.toml", "devflow.toml", ".devflow.toml")

#: Distribution name used to read the on-disk installed package version.
DISTRIBUTION = "devflowctl"
#: Remediation when in-memory code is older than files on disk.
RESTART = (
    "перезапустите сервер MCP (devflowctl mcp) или другой долгоживущий процесс devflowctl, и ключ "
    "заработает"
)


@dataclass(frozen=True)
class Jira:
    """Issue tracker server config: URL and target status transition defaults. No project key lives
    here because a contour is a server hosting many projects; per-project overrides go in
    [projects.<KEY>] (see Project). Defaults only specify standard env var names; URLs and
    transition IDs come from the profile.
    """

    base: str = ""
    # Target status names considered closed. Configured as a list because workflows vary even
    # within one project (e.g. "Готово" vs "Закрыто"); transition IDs are resolved dynamically
    # by status name (see jira.py).
    done_status: tuple = ()
    # Explicit transition ID used only to disambiguate when multiple transitions lead to the
    # target status; usually 0.
    done_transition: int = 0
    # Minimal fields required by workflows: issue summary goes into the MR title, and status
    # checks whether the issue is already closed.
    issue_fields: str = "summary,status,issuetype,assignee"
    # Fields mapped by semantic role rather than contour-specific name. Accepts either an ID
    # ("customfield_10010") or a human-readable field name resolved via the server catalog; an
    # empty value disables the role and rejects its CLI argument.
    stage_field: str = ""
    document_field: str = ""
    estimate_field: str = ""
    base_env: tuple = ("JIRA_BASE",)
    token_env: tuple = ()
    user_env: tuple = ("JIRA_USER",)
    password_env: tuple = ("JIRA_PWD",)


@dataclass(frozen=True)
class GitLab:
    """Repository config: URL, target branch, and issue branch template. The contour-level project
    fallback is used only when the project ID or "group/project" path cannot be inferred
    from the working directory remote or [projects.<KEY>].
    """

    base: str = ""
    project: str = ""
    target: str = "master"
    # {issue} expands to the issue key; contour convention, not platform-enforced.
    branch: str = "feature/{issue}"
    base_env: tuple = ("GITLAB_BASE",)
    token_env: tuple = ("GITLAB_TOKEN",)


@dataclass(frozen=True)
class Confluence:
    """Knowledge base config: base URL, space, and proxy-bypass fallback address."""

    base: str = ""
    space: str = ""
    # Fallback address (usually an IP) used when a proxy blocks the hostname; empty disables
    # fallback.
    fallback_host: str = ""
    base_env: tuple = ("CONFLUENCE_BASE",)
    fallback_env: tuple = ("CONFLUENCE_FALLBACK_HOST",)
    token_env: tuple = ()
    user_env: tuple = ("CONFLUENCE_USER",)
    password_env: tuple = ("CONFLUENCE_PWD",)
    # Jira application link used by the Confluence jira macro: name (server) and ID (serverId).
    # When unset, doc-new falls back to a plain issue link.
    jira_server: str = ""
    jira_server_id: str = ""


@dataclass(frozen=True)
class Net:
    """Network settings: TLS verification and timeout. verify-tls defaults to true and is disabled
    per contour only for internal hosts with self-signed certificates. no-proxy marks
    contour servers as internal so requests bypass environment proxies directly without
    setting DEVFLOW_NO_PROXY per call (needed for MCP).
    """

    verify_tls: bool = True
    timeout: float = DEFAULT_TIMEOUT
    no_proxy: bool = False


#: Substitutions for workflow field values (values table), supplied at runtime rather than in
#: the profile.
PLACEHOLDERS = {
    "issue": "ключ задачи",
    "login": "учётная запись Jira, которой идёт прогон",
    "stage": "этап проекта – ключ stage его секции",
    "mr": "адрес MR ветки задачи",
}
PLACEHOLDER = re.compile(r"\{(\w+)\}")


@dataclass(frozen=True)
class Workflow:
    """Jira workflow path for an issue: which issue types it handles and which statuses it
    traverses.

    Issues often require multi-step transitions with validator-required fields, and Jira
    admins configure separate workflows per project, so paths live in profile data
    (`[projects.<KEY>.workflow."<workflow>"]`, named for reference after the Jira workflow)
    rather than code.

    `types` lists handled issue types by name or ID (IDs disambiguate duplicate names such
    as "Bug" for both type 1 and legacy type 10603). `path` lists statuses in order: the
    `jira` step advances from the current status to the next one, matching transitions by
    target status. `done-status` lists statuses where the issue is considered done for the
    team (defaults to the last status in `path`). `required` maps target statuses to
    validator-required fields (`"target status = [fields]"`), which transition screens
    report as optional. `values` sets default field values (`"field = value"` supporting
    `{issue}`, `{login}`, `{stage}`, `{mr}`), overridden by CLI flags or existing issue
    values, and can pin an ID to disambiguate duplicate option names (e.g., "Done").

    Auto-created subtasks are matched by summary prefix: `close-subtasks` are closed
    immediately, `wait-subtasks` are listed and waited on until removed manually, and any
    other open subtask owned by the assignee stops the step with a prompt.
    """

    name: str = ""
    types: tuple = ()
    path: tuple = ()
    done_status: tuple = ()
    required: dict = field(default_factory=dict, metadata={"parse": "status-fields"})
    values: dict = field(default_factory=dict, metadata={"parse": "values"})
    close_subtasks: tuple = ()
    wait_subtasks: tuple = ()

    def applies_to(self, type_id: str = "", type_name: str = "") -> bool:
        """Return whether this workflow handles the issue type: IDs match IDs, names match names.
        """
        for item in self.types:
            text = str(item).strip()
            if text.isdigit():
                if text == str(type_id or "").strip():
                    return True
            elif text.casefold() == str(type_name or "").strip().casefold():
                return True
        return False

    def finished(self) -> tuple:
        """Statuses in which the issue is considered done for the team."""
        return tuple(self.done_status) or tuple(self.path[-1:])

    def position(self, status: str) -> int:
        """Index of the status in `path` (-1 if absent); case-insensitive."""
        wanted = str(status or "").strip().casefold()
        for index, name in enumerate(self.path):
            if name.strip().casefold() == wanted:
                return index
        return -1

    def required_for(self, status: str) -> tuple:
        """Fields required by the transition validator for this target status (from profile)."""
        wanted = str(status or "").strip().casefold()
        for name, fields in self.required.items():
            if str(name).strip().casefold() == wanted:
                return tuple(fields)
        return ()

    def card(self) -> dict:
        """Serialize the workflow for reporting: types, path, and automated actions."""
        return {
            "types": list(self.types),
            "path": list(self.path),
            "done-status": list(self.finished()),
            "required": {name: list(fields) for name, fields in self.required.items()} or None,
            "values": dict(self.values) or None,
            "close-subtasks": list(self.close_subtasks) or None,
            "wait-subtasks": list(self.wait_subtasks) or None,
        }


@dataclass(frozen=True)
class Project:
    """Project-specific tracker settings within a shared contour.

    A single Jira instance hosts many projects with different GitLab repos, Confluence
    spaces, and workflow transition IDs. Any unset field inherits the contour default, so
    only project overrides need to be specified.
    """

    # Jira project ID for reference (shown in reports to identify the project).
    jira_id: int = 0
    done_status: tuple = ()
    done_transition: int = 0
    # Numeric ID or "group/project" path (GitLab accepts both).
    gitlab_project: str = ""
    target: str = ""
    branch: str = ""
    confluence_space: str = ""
    # Default issue type name for newly created issues (type IDs vary across projects).
    issue_type: str = ""
    # Issue type ID, needed only when type names are not unique within a project (e.g., two
    # different types share the name "Task" with IDs 10601 and 10001). Validated against the
    # create screen and echoed with its name in the report; also disambiguates when `--type` is
    # given by name.
    issue_type_id: str = ""
    # Current release stage for new project issues. Required when project screens lack a stage
    # field, as it selects the parent Confluence page for project documents.
    stage: str = ""
    # Reference page for project documents, cloned when `document-space-template` is unset or
    # when selected via `--template`.
    document_template: str = ""
    # Confluence space template (`templateId`) used as the base for new project documents
    # instead of cloning an existing page.
    document_space_template: str = ""
    # Fields enforced by workflow validators that the create screen reports as optional
    # (otherwise discovered only via server rejection on `--apply`). Mapping of issue type name
    # (or "*" for any type) to field IDs or names.
    required_fields: dict = field(default_factory=dict)
    # Project workflows mapping issue types to completion paths (`Workflow`).
    workflow: dict = field(default_factory=dict, metadata={"parse": "workflows"})


@dataclass(frozen=True)
class Docs:
    """Project document template settings: work-log section heading and word budgets."""

    journal_section: str = "Работа над проектом"
    budgets: dict = field(default_factory=dict, metadata={"parse": "int-map"})
    expand_budgets: dict = field(default_factory=dict, metadata={"parse": "int-map"})


SECTIONS = {"jira": Jira, "gitlab": GitLab, "confluence": Confluence, "net": Net, "docs": Docs}
# Top-level keys that are not sub-sections.
TOP_KEYS = ("name", "title")
# Project settings table: `[projects.WEB]`, `[projects.APP]`, etc.
PROJECTS_KEY = "projects"
# Mapping of release stage to parent Confluence page for project documents (e.g., `[stages] "1.0"
# = "200100"`). Stages belong to the shared contour rather than a single project and change over
# time, so they live in the profile.
STAGES_KEY = "stages"


@dataclass(frozen=True)
class Settings:
    """Effective settings for a specific issue: contour defaults merged with its project overrides.

    Centralizes override resolution in one place instead of scattering fallback checks
    across callers.
    """

    project_key: str = ""
    described: bool = False
    jira_id: int = 0
    done_status: tuple = ()
    done_transition: int = 0
    gitlab_project: str = ""
    target: str = "master"
    branch: str = "{issue}"
    confluence_space: str = ""
    issue_type: str = ""
    issue_type_id: str = ""
    stage: str = ""
    document_template: str = ""
    document_space_template: str = ""
    required_fields: dict = field(default_factory=dict)
    workflows: tuple = ()

    def workflow_for(self, type_id: str = "", type_name: str = ""):
        """Matching `Workflow` for the issue type, or `None` if no path is defined."""
        for flow in self.workflows:
            if flow.applies_to(type_id, type_name):
                return flow
        return None

    def branch_for(self, issue_key: str) -> str:
        """Issue branch name formatted from the contour or project template."""
        return (self.branch or "{issue}").format(issue=(issue_key or "").strip())

    def required_for(self, type_name: str) -> tuple:
        """Validator-required fields configured in the profile for the issue type.

        Type names are matched case-insensitively; "*" applies to all types. Preserves
        declaration order with duplicates removed.
        """
        wanted = (type_name or "").strip().casefold()
        found = []
        for name, items in self.required_fields.items():
            if name == "*" or str(name).strip().casefold() == wanted:
                found.extend(item for item in items if item not in found)
        return tuple(found)

    def note(self, target: str = "", target_source: str = "") -> str:
        """Report note; empty string when the project is configured in the profile.

        Unlisted projects are allowed and fall back to contour defaults, with the MR
        target taken from the GitLab project's default branch. When the caller passes
        the resolved target and source, the note includes them; otherwise it states the
        fallback rule (used by the `profile` command).
        """
        if self.described or not self.project_key:
            return ""
        if target_source:
            about_target = f"Целевая ветка {target or self.target}, её источник: {target_source}."
        else:
            about_target = (
                "Целевой веткой без ключа --target станет основная ветка проекта GitLab, "
                f"поле default_branch его карточки. Цель контура {self.target} останется, "
                "только если карточку не удастся прочитать."
            )
        return (
            f"проект {self.project_key} в профиле не описан, поэтому взяты умолчания "
            f"контура. {about_target} Если у проекта свой репозиторий, своё пространство "
            f"Confluence или другой процесс, добавьте секцию [projects.{self.project_key}]"
        )

    def card(self) -> dict:
        """Serialize the resolved settings applied to this issue for reporting."""
        return {
            "key": self.project_key,
            "described": self.described,
            "jira-id": self.jira_id or None,
            "done-status": list(self.done_status),
            "gitlab-project": self.gitlab_project or None,
            "target": self.target,
            "confluence-space": self.confluence_space or None,
            "issue-type": self.issue_type or None,
            "issue-type-id": self.issue_type_id or None,
            "stage": self.stage or None,
            "document-template": self.document_template or None,
            "document-space-template": self.document_space_template or None,
            "required-fields": (
                {name: list(items) for name, items in self.required_fields.items()}
                or None
            ),
            "workflows": {flow.name: flow.card() for flow in self.workflows} or None,
        }


def issue_project(issue_key: str) -> str:
    """Extract the project key from an issue key (e.g., `WEB-33` -> `WEB`)."""
    return (issue_key or "").strip().split("-")[0].upper()


@dataclass(frozen=True)
class Profile:
    """Parsed profile paired with its source.

    `argument` holds the `--profile` value (built-in name or path) when explicitly passed,
    or empty string if auto-discovered (via env var, `devflow.toml`, or default), so rerun
    hints preserve the same contour.

    `warnings` lists keys skipped because the running process is older than the package on
    disk (empty when parsed cleanly).
    """

    name: str = ""
    title: str = ""
    source: str = ""
    path: str = ""
    argument: str = ""
    jira: Jira = field(default_factory=Jira)
    gitlab: GitLab = field(default_factory=GitLab)
    confluence: Confluence = field(default_factory=Confluence)
    net: Net = field(default_factory=Net)
    docs: Docs = field(default_factory=Docs)
    projects: dict = field(default_factory=dict)
    stages: dict = field(default_factory=dict)
    warnings: tuple = ()

    def card(self) -> dict:
        """Profile summary dict for command reports showing the active contour.

        Parse warnings are omitted here and attached centrally by `commands.invoke`
        under `profile-warnings`.
        """
        return {
            "name": self.name,
            "title": self.title,
            "source": self.source,
            "path": self.path,
            "projects": sorted(self.projects),
            "stages": dict(sorted(self.stages.items())),
        }

    def stage_parent(self, stage: str) -> str:
        """Parent Confluence page ID for the given stage ("" if the stage is not defined)."""
        return self.stages.get(str(stage or "").strip(), "")

    def settings(self, issue_key: str = "") -> Settings:
        """Resolve contour defaults with project overrides for the given issue key."""
        key = issue_project(issue_key)
        own = self.projects.get(key)
        return Settings(
            project_key=key,
            described=own is not None,
            jira_id=(own.jira_id if own else 0),
            done_status=((own.done_status if own and own.done_status else self.jira.done_status)),
            done_transition=((own.done_transition if own and own.done_transition else self.jira.done_transition)),
            gitlab_project=((own.gitlab_project if own and own.gitlab_project else self.gitlab.project)),
            target=((own.target if own and own.target else self.gitlab.target) or "master"),
            branch=((own.branch if own and own.branch else self.gitlab.branch) or "{issue}"),
            confluence_space=(
                (own.confluence_space if own and own.confluence_space else self.confluence.space)
            ),
            issue_type=(own.issue_type if own else ""),
            issue_type_id=(own.issue_type_id if own else ""),
            stage=(own.stage if own else ""),
            document_template=(own.document_template if own else ""),
            document_space_template=(own.document_space_template if own else ""),
            required_fields=(dict(own.required_fields) if own else {}),
            workflows=(tuple(own.workflow.values()) if own else ()),
        )

    def target_for_gitlab(self, project: str) -> tuple:
        """Resolve target branch for an issue-less branch from `gitlab-project`: `(branch, source)`
        or `("", "")`.

        Falls back to matching `gitlab-project` when no issue key is present. Returns
        empty if multiple projects share the same repo with distinct targets (e.g.,
        `acme/lib`), leaving resolution to another rule.
        """
        wanted = str(project or "").strip().casefold()
        if not wanted:
            return "", ""
        keys = sorted(
            key for key, own in self.projects.items()
            if str(own.gitlab_project or "").strip().casefold() == wanted
        )
        targets = {self.settings(key).target for key in keys}
        if len(targets) != 1:
            return "", ""
        sections = ", ".join(f"[projects.{key}]" for key in keys)
        return targets.pop(), f"секция профиля {sections} по проекту GitLab {project}"

    def need(self, section: str, key: str):
        """Return a required profile field or raise a clear error naming what is missing.

        Validated lazily at access time so contours that only use issues do not need
        unrelated settings like Confluence.
        """
        value = getattr(getattr(self, section), key.replace("-", "_"), None)
        if value in (None, "", 0):
            raise ConfigError(
                f"в профиле \"{self.name or 'без имени'}\" ({self.source}) не задан "
                f"[{section}] {key.replace('_', '-')} – допишите его в файл профиля "
                "либо укажите значение аргументом командной строки"
            )
        return value

    def branch_for(self, issue_key: str) -> str:
        """Issue branch name formatted from its project's template."""
        return self.settings(issue_key).branch_for(issue_key)


# -- parsing -------------------------------------------------------------------


def installed_version() -> str:
    """Version of the package currently installed on disk, or "" if not installed.

    Reads package metadata on every call so upgrades underneath a long-running process are
    detected against the cached `devflow.__version__`.
    """
    try:
        return metadata.version(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return ""


def _packaged(path: str) -> bool:
    """Whether path points to a packaged or plugin-shipped profile."""
    if not path:
        return False
    try:
        resolved = Path(path).resolve()
        if resolved.parent == PACKAGED.resolve():
            return True
        entries, _ = plugins.discover_profiles()
        return any(entry.path.resolve() == resolved for entry in entries)
    except OSError:  # pragma: no cover - unresolvable path
        return False


def stale_reason(path: str = "") -> str:
    """Return why the running process is older than files on disk, or "" if up to date.

    Checks two signals: a mismatch between the imported `devflow.__version__` and installed
    metadata, or an unknown key in a built-in profile (which happens when code is updated
    under a live process, including editable installs).
    """
    installed = installed_version()
    if installed and installed != __version__:
        return f"процесс запущен с devflowctl {__version__}, а установлен уже {installed}"
    if _packaged(path):
        return (
            f"встроенный профиль {Path(path).name} новее кода в памяти (devflowctl {__version__}): "
            "пакет обновлен после запуска процесса"
        )
    return ""


class _Parsing:
    """Control profile parsing: strict or skipping keys newer than the running process.

    Checks for a stale process lazily on the first unknown key so valid profiles never read
    package metadata.
    """

    def __init__(self, path: str = ""):
        self.path = path
        self.reason = None
        self.warnings = []

    def skipped(self, what: str) -> bool:
        """Handle an unknown entry: returns True if skipped with a warning, False to fail.

        `what` describes the skipped item as phrased in the warning (e.g., "skipped key
        ...").
        """
        if self.reason is None:
            self.reason = stale_reason(self.path)
        if not self.reason:
            return False
        self.warnings.append(f"{what}: {self.reason} – {RESTART}")
        return True


def _strict_hint() -> str:
    """Hint appended on unknown profile keys."""
    return (
        f". Если ключ появился в версии devflowctl новее этой ({__version__}), обновите пакет и "
        "перезапустите сервер MCP (devflowctl mcp)"
    )


def _fields_table(value, section: str, key: str, owner: str, example: str) -> dict:
    """Mapping `<owner> = [fields]`; a single field may be given as a string."""
    where = f"[{section}] {key}"
    if not isinstance(value, dict):
        raise ConfigError(
            f"{where}: ожидается таблица \"{owner} = список полей\", например "
            f"[{section}.{key}] {example}"
        )
    table = {}
    for name, items in value.items():
        if isinstance(items, str):
            items = [items]
        if not isinstance(items, (list, tuple)) or not all(isinstance(item, str) for item in items):
            raise ConfigError(
                f"{where}: у значения \"{name}\" ожидается строка или список строк с полями"
            )
        table[str(name)] = tuple(items)
    return table


def _values(value, section: str, key: str, parsing=None) -> dict:
    """Mapping of "field = value": value is a string (numbers are accepted) supporting
    placeholders.

    Placeholders not yet recognized by this workflow's code are skipped along with the field
    value during parsing (_Parsing) when the workflow is newer than the package on disk: the
    step will prompt for an unset field, whereas an unparsed "{...}" would be sent to Jira
    verbatim.
    """
    where = f"[{section}] {key}"
    if not isinstance(value, dict):
        raise ConfigError(
            f"{where}: ожидается таблица \"поле = значение\", например "
            f"[{section}.{key}] \"Разработчик\" = \"{{login}}\""
        )
    table = {}
    for name, item in value.items():
        if isinstance(item, bool) or not isinstance(item, (str, int, float)):
            raise ConfigError(f"{where}: у поля \"{name}\" ожидается строка")
        text = str(item)
        unknown = [found for found in PLACEHOLDER.findall(text) if found not in PLACEHOLDERS]
        if unknown and parsing is not None and parsing.skipped(
            f"пропущено значение поля \"{name}\" в {where} профиля (подстановка "
            f"{{{unknown[0]}}} этому процессу незнакома)"
        ):
            continue
        if unknown:
            raise ConfigError(
                f"{where}: у поля \"{name}\" неизвестная подстановка {{{unknown[0]}}}; известные: "
                + ", ".join(f"{{{known}}} – {words}" for known, words in PLACEHOLDERS.items())
            )
        table[str(name)] = text
    return table


def _workflows(value, section: str, key: str, parsing=None) -> dict:
    """Project workflows: [<section>.workflow."<workflow>"] - one table per workflow."""
    if not isinstance(value, dict) or not all(isinstance(item, dict) for item in value.values()):
        raise ConfigError(
            f"[{section}] {key}: ожидаются таблицы процессов – [{section}.{key}.\"<процесс>\"] "
            "с ключами types и path"
        )
    flows = {}
    owners = {}
    for name, data in value.items():
        place = f"{section}.{key}.\"{name}\""
        flow = dataclasses.replace(_section(Workflow, data, place, parsing), name=str(name))
        _check_workflow(flow, place)
        for item in flow.types:
            marker = str(item).strip().casefold()
            if marker in owners:
                raise ConfigError(
                    f"[{place}] types: тип \"{item}\" уже ведёт процесс \"{owners[marker]}\" – "
                    "у типа задачи один путь"
                )
            owners[marker] = str(name)
        flows[str(name)] = flow
    return flows


def _check_workflow(flow: Workflow, place: str) -> None:
    """Reject workflows with no issue types, a single-status path, or a field under a status
    outside the path.
    """
    if not flow.types:
        raise ConfigError(f"[{place}] types: назовите типы задач процесса – имя или номер")
    if len(flow.path) < 2:
        raise ConfigError(
            f"[{place}] path: ожидаются статусы пути по порядку, хотя бы два – откуда и куда"
        )
    seen = set()
    for name in flow.path:
        marker = name.strip().casefold()
        if marker in seen:
            raise ConfigError(f"[{place}] path: статус \"{name}\" назван дважды")
        seen.add(marker)
    stray = [name for name in flow.required if flow.position(name) < 0]
    if stray:
        raise ConfigError(
            f"[{place}.required]: статуса \"{stray[0]}\" нет на пути ("
            + " → ".join(flow.path) + ")"
        )
    lists = (("close-subtasks", flow.close_subtasks), ("wait-subtasks", flow.wait_subtasks))
    for key, starts in lists:
        if any(not str(item).strip() for item in starts):
            raise ConfigError(f"[{place}] {key}: пустое начало темы подзадачи")
    # A subtask covered by both keys would be both closed and awaited by the command: the
    # profile must make the choice rather than relying on check order.
    for closing in flow.close_subtasks:
        for waiting in flow.wait_subtasks:
            first, second = str(closing).strip(), str(waiting).strip()
            if first.startswith(second) or second.startswith(first):
                raise ConfigError(
                    f"[{place}] wait-subtasks: начало темы \"{waiting}\" пересекается с "
                    f"\"{closing}\" из close-subtasks – подзадачу команда либо закрывает сама, "
                    "либо ждет, пока ее удалит человек"
                )


def _int_map(value, section: str, key: str) -> dict:
    """Table 'section-title = integer word budget'."""
    where = f"[{section}] {key}"
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: ожидается таблица \"раздел = целое число\"")
    table = {}
    for name, item in value.items():
        if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
            raise ConfigError(f"{where}: у раздела \"{name}\" ожидается положительное целое число")
        table[str(name)] = int(item)
    return table


def _coerce(spec, value, section: str, key: str, parsing=None):
    """Coerce value to the section field's type; raise a clear error on mismatch."""
    parser = spec.metadata.get("parse")
    if parser == "int-map":
        return _int_map(value, section, key)
    if parser == "workflows":
        return _workflows(value, section, key, parsing)
    if parser == "values":
        return _values(value, section, key, parsing)
    if parser == "status-fields":
        return _fields_table(value, section, key, "статус", "\"Аудит\" = [\"Порядок выкладки\"]")
    default = spec.default
    if default is dataclasses.MISSING:
        default = spec.default_factory()
    where = f"[{section}] {key}"
    if isinstance(default, dict):
        # Mapping of "issue type name -> fields": a single field may be given as a string.
        return _fields_table(value, section, key, "тип задачи", "\"Ошибка\" = [\"versions\"]")
    if isinstance(default, tuple):
        # A single value is accepted as a string: done-status = "Done" reads more naturally than
        # a one-element list with the same meaning.
        if isinstance(value, str):
            return (value,)
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{where}: ожидается строка или список строк, а не {type(value).__name__}")
        return tuple(str(item) for item in value)
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"{where}: ожидается true или false")
        return value
    if isinstance(default, int) and not isinstance(default, bool):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{where}: ожидается целое число")
        return int(value)
    if isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{where}: ожидается число")
        return float(value)
    # The GitLab project ID is stored as a string, but quoting a number feels unnatural:
    # integers are accepted and coerced (a "group/project" path is also valid here).
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if not isinstance(value, str):
        raise ConfigError(f"{where}: ожидается строка")
    return value


def _section(cls, data, section: str, parsing=None):
    """Build a profile section. Raise an error listing known keys on an unknown key.

    When parsing (_Parsing) a workflow newer than the package on disk, unknown keys are
    skipped with a warning; otherwise parsing is strict.
    """
    if not isinstance(data, dict):
        raise ConfigError(f"секция [{section}] профиля должна быть таблицей TOML")
    specs = {spec.name: spec for spec in dataclasses.fields(cls)}
    values = {}
    for key, value in data.items():
        name = str(key).replace("-", "_")
        if name not in specs:
            if parsing is not None and parsing.skipped(
                f"пропущен ключ \"{key}\" в секции [{section}] профиля"
            ):
                continue
            known = ", ".join(sorted(spec.name.replace("_", "-") for spec in dataclasses.fields(cls)))
            raise ConfigError(
                f"незнакомый ключ \"{key}\" в секции [{section}] профиля; известные: {known}"
                + _strict_hint()
            )
        values[name] = _coerce(specs[name], value, section, str(key), parsing)
    return cls(**values)


def parse(
    data: dict, *, name: str = "", source: str = "", path: str = "", argument: str = ""
) -> Profile:
    """Parse profile contents. Separated from file reading for testability.

    path identifies the profile file, used to detect built-in profiles (see stale_reason).
    """
    if not isinstance(data, dict):
        raise ConfigError("профиль должен быть таблицей TOML")
    parsing = _Parsing(path)
    extra_keys = (PROJECTS_KEY, STAGES_KEY)
    unknown = [
        key for key in data if key not in SECTIONS and key not in TOP_KEYS and key not in extra_keys
    ]
    if unknown and not all(
        parsing.skipped(f"пропущен ключ верхнего уровня \"{key}\" профиля") for key in sorted(unknown)
    ):
        known = ", ".join(sorted(list(SECTIONS) + list(TOP_KEYS) + list(extra_keys)))
        raise ConfigError(
            "незнакомые ключи в профиле: " + ", ".join(sorted(unknown)) + f"; известные: {known}"
            + _strict_hint()
        )
    sections = {
        key: _section(cls, data.get(key) or {}, key, parsing) for key, cls in SECTIONS.items()
    }
    raw_projects = data.get(PROJECTS_KEY) or {}
    if not isinstance(raw_projects, dict):
        raise ConfigError("секция [projects] профиля должна быть таблицей TOML")
    projects = {
        str(key).upper(): _section(Project, value, f"{PROJECTS_KEY}.{key}", parsing)
        for key, value in raw_projects.items()
    }
    raw_stages = data.get(STAGES_KEY) or {}
    if not isinstance(raw_stages, dict):
        raise ConfigError(
            "секция [stages] профиля должна быть таблицей \"этап = страница-родитель\""
        )
    stages = {}
    for key, value in raw_stages.items():
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ConfigError(
                f"[{STAGES_KEY}] {key}: ожидается идентификатор страницы – число или строка"
            )
        stages[str(key).strip()] = str(value).strip()
    return Profile(
        name=str(data.get("name") or name or ""),
        title=str(data.get("title") or ""),
        source=source,
        path=path,
        argument=argument,
        projects=projects,
        stages=stages,
        warnings=tuple(parsing.warnings),
        **sections,
    )


def read(path) -> dict:
    """Read the profile file. UTF-8 decoding is handled by tomllib itself (it reads bytes)."""
    target = Path(path)
    try:
        with target.open("rb") as stream:
            return tomllib.load(stream)
    except OSError as error:
        raise ConfigError(f"профиль не прочитан ({target}): {error}") from error
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"профиль {target} – не годный TOML: {error}") from error


# -- lookup --------------------------------------------------------------------


def available(environ=None) -> list[str]:
    """Names of built-in and plugin-provided profiles."""
    names = {item.stem for item in PACKAGED.glob("*.toml")}
    entries, _ = plugins.discover_profiles(environ=environ)
    names |= {entry.name for entry in entries}
    return sorted(names)


def packaged_path(name: str, environ=None) -> Path:
    """Path of a built-in or plugin-provided profile by name."""
    entries, _ = plugins.discover_profiles(environ=environ)
    for entry in entries:
        if entry.name == name:
            return entry.path
    target = PACKAGED / f"{name}.toml"
    if not target.is_file():
        raise ConfigError(
            f"нет встроенного профиля \"{name}\"; есть: " + ", ".join(available(environ=environ))
            + ". Свой контур описывается своим файлом: --profile <путь к .toml>"
        )
    return target


def _looks_like_path(spec: str) -> bool:
    """Whether spec looks like a filesystem path rather than a profile name."""
    text = str(spec)
    return text.endswith(".toml") or "/" in text or "\\" in text


def _as_path(spec: str, environ=None) -> Path:
    """Resolve a profile path from an argument or environment variable value."""
    if _looks_like_path(spec):
        target = Path(spec).expanduser()
        if not target.is_file():
            raise ConfigError(f"файл профиля не найден: {target}")
        return target
    return packaged_path(spec, environ=environ)


def find_local(start=None):
    """Search upwards from start (or cwd) for devflowctl.toml / devflow.toml."""
    current = Path(start or Path.cwd()).expanduser().resolve()
    if current.is_file():
        current = current.parent
    for folder in [current, *current.parents]:
        for name in LOCAL_NAMES:
            candidate = folder / name
            if candidate.is_file():
                return candidate
    return None


def user_config_path(environ=None) -> Path | None:
    """Optional user-wide profile (~/.config/devflowctl/profile.toml or DEVFLOWCTL_CONFIG_DIR)."""
    if environ is not None and "DEVFLOWCTL_CONFIG_DIR" not in environ:
        return None
    env = os.environ if environ is None else environ
    explicit = (env.get("DEVFLOWCTL_CONFIG_DIR") or "").strip()
    if explicit:
        base = Path(explicit).expanduser()
    else:
        xdg = (env.get("XDG_CONFIG_HOME") or "").strip()
        base = Path(xdg).expanduser() / "devflowctl" if xdg else Path.home() / ".config" / "devflowctl"
    candidate = base / "profile.toml"
    return candidate if candidate.is_file() else None


def load(spec: str = "", *, start=None, environ=None) -> Profile:
    """Load the contour profile from the first matching source."""
    env = os.environ if environ is None else environ
    if (spec or "").strip():
        path = _as_path(spec.strip(), environ=env)
        return parse(
            read(path),
            name=path.stem,
            source=f"аргумент --profile: {path}",
            path=str(path),
            argument=spec.strip(),
        )
    for var_name in (ENV_PROFILE, LEGACY_ENV_PROFILE):
        from_env = (env.get(var_name) or "").strip()
        if from_env:
            path = _as_path(from_env, environ=env)
            return parse(
                read(path),
                name=path.stem,
                source=f"переменная {var_name}: {path}",
                path=str(path),
            )
    local = find_local(start)
    if local:
        return parse(read(local), name=local.stem, source=f"файл {local}", path=str(local))
    user_cfg = user_config_path(environ)
    if user_cfg:
        return parse(
            read(user_cfg),
            name=user_cfg.stem,
            source=f"пользовательский профиль {user_cfg}",
            path=str(user_cfg),
        )
    plugin_default = plugins.default_profile(environ=env)
    if plugin_default is not None:
        return parse(
            read(plugin_default.path),
            name=plugin_default.name,
            source=f"встроенный профиль {plugin_default.name} (плагин {plugin_default.source})",
            path=str(plugin_default.path),
        )
    path = packaged_path(DEFAULT_NAME, environ=env)
    return parse(
        read(path),
        name=DEFAULT_NAME,
        source=f"встроенный профиль {DEFAULT_NAME} (свой контур – --profile <файл.toml>)",
        path=str(path),
    )


def example() -> str:
    """Return the example TOML profile text printed by `profile --example`."""
    target = PACKAGED / "example.toml"
    return target.read_text(encoding="utf-8") if target.is_file() else ""


__all__ = [
    "Confluence",
    "DEFAULT_NAME",
    "DISTRIBUTION",
    "Docs",
    "ENV_PROFILE",
    "GitLab",
    "Jira",
    "LEGACY_ENV_PROFILE",
    "LOCAL_NAMES",
    "Net",
    "PLACEHOLDERS",
    "Profile",
    "Project",
    "Settings",
    "Workflow",
    "available",
    "example",
    "find_local",
    "installed_version",
    "issue_project",
    "load",
    "packaged_path",
    "parse",
    "read",
    "stale_reason",
    "user_config_path",
]

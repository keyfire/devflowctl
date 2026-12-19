"""GitLab client: merge requests, pipelines, jobs, and merges.

Response parsing lives in pure functions (pipeline_state, summarize_jobs, merge_readiness)
tested against recorded fixtures without network access; server URL, project ID, and target
branch come from the environment profile (profile module).

Key invariants:
- Pipelines are matched by commit SHA rather than branch name, because MR pipelines use `refs/merge-requests/<iid>/head` instead of `?ref=feature/...`.
- After a push, `head_pipeline` and `detailed_merge_status` (`checking`) may lag, so polling verifies the expected commit SHA instead of trusting the first response.
- Pipeline status alone can reflect a transient `failed` state, so individual jobs are inspected after polling completes; job traces arrive as UTF-8 text with ANSI escapes, GitLab section markers, and GitLab 17 timestamp/stream prefixes that are stripped before display.
- List endpoints paginate (defaulting to 20 items without per_page) and must follow X-Next-Page so failed jobs or large trees are not truncated.

Clone-free read helpers (job artifacts, files, and repository trees) live here; CLI command
workflows live in gitlabread.
"""

from __future__ import annotations

import re
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from . import vcs
from .errors import ConfigError, GitLabRefusal, GitLabServerError
from .httpjson import JsonApi
from .httpjson import environ as env_source
from .httpjson import resolve_secret

# Maximum items per page accepted by GitLab and page cap per listing to prevent infinite
# pagination loops.
PER_PAGE = 100
PAGES_LIMIT = 100

# Headers for binary downloads (job artifacts and raw repository files), avoiding JSON
# negotiation.
BINARY = {"Accept": "*/*"}

# Transient GitLab 400 error when creating an MR right after a push before the server finishes
# indexing the source branch; retried because the same request succeeds once indexing catches
# up.
BRANCH_NOT_INDEXED = re.compile(r"source_branch.{0,60}does not exist", re.IGNORECASE | re.DOTALL)
MR_RETRIES = 2
MR_RETRY_PAUSE = float(10)

# Number of recent successful pipelines used to estimate typical duration (median of 5 resists
# single slow-runner outliers).
TYPICAL_SAMPLE = 5

# Page limit when checking recent push events for target branch activity; the after filter
# bounds results to two days, so this only guards against broken pagination.
EVENTS_PAGES_LIMIT = 10

# Terminal pipeline statuses where polling can stop.
TERMINAL_PIPELINE = ("success", "failed", "canceled", "skipped")
# Pipeline statuses indicating execution is still in progress.
RUNNING_PIPELINE = (
    "created",
    "waiting_for_resource",
    "preparing",
    "pending",
    "running",
    "scheduled",
)
# Pipeline states in which a target-branch pipeline may still run.
ACTIVE_TARGET_PIPELINE = (*RUNNING_PIPELINE, "waiting_for_callback", "canceling")
# "manual" is effectively terminal (paused waiting for human action) but not a success state.
BLOCKED_PIPELINE = ("manual",)

# detailed_merge_status values indicating GitLab has not finished computing mergeability yet.
TRANSIENT_MERGE_STATUS = ("checking", "unchecked", "preparing")

# ANSI escape sequences (CSI and two-byte escapes) and GitLab section markers
# ("section_start:<timestamp>:<name>\r\x1b[0K") stripped from job logs for clean console output.
ANSI_SEQUENCE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
SECTION_MARK = re.compile(r"section_(?:start|end):\d+:[^\r\n\x1b]*")
# Trailing incomplete escape sequence from a truncated or live job log.
BROKEN_SEQUENCE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*)?$", re.MULTILINE)
# GitLab 17 per-line timestamp and stream prefix (e.g., "2026-09-01T14:35:42.352223Z 01O text",
# where two digits denote stream index, letter denotes stdout/stderr, and '+' marks line
# continuation) stripped from log tails.
LINE_STAMP = re.compile(
    r"\A(?P<time>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z) \d{2}[A-Z](?P<more>\+?) ?"
)
# Default number of trailing log lines to show for a failed job.
DEFAULT_LOG_LINES = 30

# Commit message marker that disables CI ([skip ci] or [ci skip], case-insensitive, separated by
# space, hyphen, or underscore); used to distinguish intentional CI skips from broken pipelines
# when an MR has no pipeline.
SKIP_CI_MARK = re.compile(r"\[\s*(?:ci[\s_-]*skip|skip[\s_-]*ci)\s*\]", re.IGNORECASE)

# Human-readable merge block reasons keyed by detailed_merge_status.
MERGE_BLOCKERS = {
    "conflict": (
        "конфликт с целевой веткой: сначала влить целевую ветку В ВЕТКУ ЗАДАЧИ и "
        "разрешить конфликт руками (чаще всего конфликтует общий файл, который правят "
        "несколько задач сразу, – разделы соседних задач сохранять, а не выбирать сторону)"
    ),
    "ci_must_pass": "пайплайн обязан пройти, а он не зелёный",
    "ci_still_running": "пайплайн ещё идёт",
    "discussions_not_resolved": "остались неразрешённые обсуждения",
    "draft_status": "MR помечен черновиком (Draft)",
    "not_approved": "не хватает подтверждений (approvals)",
    "not_open": "MR не открыт (уже слит или закрыт)",
    "need_rebase": "требуется rebase на целевую ветку",
    "blocked_status": "MR заблокирован другим MR",
    "requested_changes": "запрошены изменения",
    "jira_association_missing": "в заголовке нет ключа задачи Jira",
    "broken_status": "GitLab не может слить MR (broken)",
}


def api(
    profile,
    base: str = "",
    *,
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    transport=None,
    environ=None,
) -> JsonApi:
    """GitLab API client; reads the access token solely from the environment."""
    env = env_source(environ)
    root = (base or "").strip()
    if not root:
        for name in profile.gitlab.base_env:
            if env.get(name):
                root = env[name].strip()
                break
    if not root:
        root = profile.need("gitlab", "base")
    name, token = resolve_secret(profile.gitlab.token_env, token_env, environ)
    client = JsonApi(
        base=root.rstrip("/") + "/api/v4",
        headers={"PRIVATE-TOKEN": token},
        timeout=profile.net.timeout if timeout is None else timeout,
        verify_tls=profile.net.verify_tls if verify_tls is None else verify_tls,
        no_proxy=profile.net.no_proxy,
        transport=transport,
        name="GitLab",
    )
    client.secret_env = name
    return client


def _project(project) -> str:
    """URL-encoded project identifier for GitLab API paths."""
    value = str(project)
    return value if value.isdigit() else quote(value, safe="")


# Strict GitLab project path format ("group/project" or "group/subgroup/project"): ASCII slugs
# only, rejecting spaces, non-ASCII characters, Windows drive prefixes, ".", and "..".
_PROJECT_SEGMENT = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9._-]*\Z")


def project_path_from_repo(repo) -> str:
    """Return repo if it does not exist locally and strictly matches a GitLab project path
    ("group/project"); otherwise return "".

    Existing local paths, absolute paths, backslashes, Windows drive letters, ".", "..",
    "~", and single-segment names without "/" are treated as local paths.
    """
    text = str(repo or "").strip()
    if not text or text in (".", ".."):
        return ""
    if "\\" in text or ":" in text or text.startswith(("/", ".", "~")) or text.endswith("/"):
        return ""
    parts = text.split("/")
    if len(parts) < 2:
        return ""
    for part in parts:
        if (
            not part
            or part in (".", "..")
            or ".." in part
            or part.startswith(".")
            or part.endswith(".")
            or part.endswith(".git")
            or not _PROJECT_SEGMENT.match(part)
        ):
            return ""
    if Path(text).exists():
        return ""
    return text


def project_from_remote(profile, repo, *, section: str = "") -> tuple[str, str]:
    """Resolve the GitLab project from the working directory's git remote, returning (project_path,
    source).

    Fails immediately if the remote points to a different GitLab host than the active
    profile instead of failing later with a confusing 404. section names the tracker project
    key for config error hints.
    """
    host, path = vcs.split_remote(vcs.remote_url(repo))
    if not path:
        hint = (
            f" либо добавьте его в профиль секцией [projects.{section}]"
            if section
            else " либо добавьте его в профиль ключом project секции [gitlab]"
        )
        slug = project_path_from_repo(repo)
        if slug:
            raise ConfigError(
                f"не удалось определить проект GitLab: \"{repo}\" не существует как локальный "
                f"каталог и похоже на путь проекта GitLab – передайте его параметром "
                f"--project {slug} (параметр --repo задаёт локальный рабочий каталог git)"
                + hint
            )
        raise ConfigError(
            f"не удалось определить проект GitLab: у каталога {repo} нет remote "
            "\"origin\" с разбираемым адресом. Укажите --project <номер|группа/проект>"
            + hint
        )
    expected = urlsplit(profile.gitlab.base or "").netloc.split("@")[-1]
    if expected and host and host.casefold() != expected.casefold():
        raise ConfigError(
            f"remote рабочего каталога ведёт на {host}, а профиль "
            f"\"{profile.name}\" описывает GitLab {expected}: это разные серверы. "
            "Проверьте профиль (--profile) или укажите проект явно (--project)"
        )
    return path, f"remote origin каталога ({host})"


def paged(client, path, params=None, *, per_page: int = PER_PAGE, limit: int = PAGES_LIMIT,
          headers=None, max_entries: int = 0, deadline: float | None = None,
          clock=time.monotonic, reason: dict | None = None):
    """Fetch all pages of a list endpoint and return (items, last_response, complete).

    Follows X-Next-Page (or stops when a page is shorter than per_page if the header is
    absent). Returns complete=False if any request, item, or time limit is reached, and
    returns ([], response, False) if any page fails or returns a non-list payload.
    """
    items = []
    reply = None
    page = 1
    cap = max(0, int(max_entries or 0))
    for _ in range(max(1, int(limit))):
        if reply is not None and deadline is not None and clock() >= deadline:
            if reason is not None:
                reason["truncated"] = "timeout"
            return items, reply, False
        reply = client.get(
            path, params={**(params or {}), "per_page": per_page, "page": page}, headers=headers
        )
        if not reply.ok or not isinstance(reply.data, list):
            return [], reply, False
        items.extend(reply.data)
        following = reply.header("X-Next-Page")
        if following is not None:
            following = str(following).strip()
            has_more = following.isdigit()
            next_page = int(following) if has_more else 0
        else:
            has_more = len(reply.data) >= per_page
            next_page = page + 1
        if cap and len(items) > cap:
            if reason is not None:
                reason["truncated"] = "entries"
            return items[:cap], reply, False
        if cap and len(items) == cap and has_more:
            if reason is not None:
                reason["truncated"] = "entries"
            return items, reply, False
        if not has_more:
            return items, reply, True
        page = next_page
    if reason is not None:
        reason["truncated"] = "pages"
    return items, reply, False


# -- reading -------------------------------------------------------------------


def project_card(client, project):
    """Project record: (record|None, response), used to determine the default branch.

    For a project not configured in the profile, the MR target is its own default branch
    rather than the contour-wide default (for example, main vs. master).
    """
    reply = client.get(f"projects/{_project(project)}")
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def branch(client, project, name):
    """Project branch record, or None if missing (404 is treated as absent, not an error)."""
    reply = client.get(f"projects/{_project(project)}/repository/branches/{quote(name, safe='')}")
    return reply.data if reply.ok else None


def branch_card(client, project, name):
    """Branch record with HTTP response: (record|None, response); response explains failures.

    Besides the head commit, the record includes `protected` and `can_push`, indicating
    whether the token's account may push given branch protection and project role.
    """
    reply = client.get(f"projects/{_project(project)}/repository/branches/{quote(name, safe='')}")
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def delete_branch(client, project, name):
    """Delete a project branch in GitLab. Returns (deleted, response)."""
    reply = client.delete(f"projects/{_project(project)}/repository/branches/{quote(name, safe='')}")
    return (reply.ok or reply.status == 404), reply


def protected_branch(client, project, name):
    """Branch protection rule: (rule|None, response); 404 means no exact-name protection.

    The rule's `push_access_levels` lists who may push - roles (access_level 0: "No one",
    30: "Developers", 40: "Maintainers"), specific users, groups, or deploy keys - using
    server wording in `access_level_description`.
    """
    reply = client.get(f"projects/{_project(project)}/protected_branches/{quote(name, safe='')}")
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def push_levels(rule) -> list:
    """List who the protection rule allows to push, using server labels (e.g. "No one",
    "Maintainers").
    """
    words = []
    for level in (rule or {}).get("push_access_levels") or []:
        text = str((level or {}).get("access_level_description") or "").strip()
        if not text:
            text = f"access_level {(level or {}).get('access_level')}"
        if text not in words:
            words.append(text)
    return words


def push_closed_for_all(rule) -> bool:
    """Whether push is restricted for everyone ("Allowed to push" is "No one", with no users,
    groups, or deploy keys).
    """
    levels = (rule or {}).get("push_access_levels") or []
    if not levels:
        return False
    return all(
        (level or {}).get("access_level") == 0
        and not any((level or {}).get(key) for key in ("user_id", "group_id", "deploy_key_id"))
        for level in levels
    )


def branch_head(client, project, name) -> str:
    """Head SHA of a GitLab branch, or an empty string if the branch does not exist.

    Do not substitute the MR record's `sha` field for the branch head: MR `sha` reflects the
    last diff calculation and briefly retains the previous head and `head_pipeline` after a
    push, which can falsely pass freshness checks.
    """
    card = branch(client, project, name) or {}
    commit = card.get("commit") or {}
    return str(commit.get("id") or "")


def merge_requests(
    client, project, source_branch: str, target: str = "master", state: str = "all", *,
    strict: bool = False,
):
    """List MRs by source branch across all states (opened, merged, closed).

    An empty target branch matches any target (useful when reading a foreign project without
    a local clone). By default, non-2xx responses (including 401/403/404) return []; with
    `strict=True` (used by `taskclose._poll`), 401/403 and 404 fail immediately via
    `_refuse` because a 404 on this endpoint means the project is not visible to the token
    (an absent or deleted MR returns 200 with `[]`).
    """
    reply = client.get(
        f"projects/{_project(project)}/merge_requests",
        params={"source_branch": source_branch, "target_branch": target, "state": state},
    )
    if strict and not reply.ok:
        _refuse(reply, f"MR ветки {source_branch}", not_found=True)
    return reply.data if reply.ok and isinstance(reply.data, list) else []


def list_merge_requests(
    client,
    project,
    *,
    state: str = "opened",
    author: str = "",
    reviewer: str = "",
    source_branch: str = "",
    target_branch: str = "",
    search: str = "",
    draft: str = "",
    limit: int = 20,
):
    """List project MRs with filters: (items, response)."""
    per_page = min(max(1, int(limit or 20)), PER_PAGE)
    params = {"state": state or "opened", "per_page": per_page}
    if author:
        params["author_username"] = author
    if reviewer:
        params["reviewer_username"] = reviewer
    if source_branch:
        params["source_branch"] = source_branch
    if target_branch:
        params["target_branch"] = target_branch
    if search:
        params["search"] = search
    if draft in ("yes", "no"):
        params["wip"] = draft
    reply = client.get(f"projects/{_project(project)}/merge_requests", params=params)
    return (reply.data if reply.ok and isinstance(reply.data, list) else []), reply


def users_by_username(client, username: str):
    """Search GitLab users by username (GET /users?username=...): (items, response)."""
    reply = client.get("users", params={"username": username})
    return (reply.data if reply.ok and isinstance(reply.data, list) else []), reply


def resolve_user(client, username: str) -> tuple[dict | None, str]:
    """Resolve a GitLab username to {"id", "username", "name"} or a clear error."""
    login = (username or "").strip().lstrip("@")
    if not login:
        return None, "не указан логин пользователя GitLab"
    items, reply = users_by_username(client, login)
    if not reply.ok:
        return None, f"не удалось найти пользователя GitLab \"{login}\": " + explain(
            reply, f"пользователь {login}"
        )
    folded = login.casefold()
    exact = [
        item for item in items
        if isinstance(item, dict) and str(item.get("username") or "").strip().casefold() == folded
    ]
    if len(exact) > 1:
        names = ", ".join(f"{item.get('username')} (#{item.get('id')})" for item in exact)
        return None, f"логин GitLab \"{login}\" неоднозначен: найдено несколько пользователей ({names})"
    if not exact:
        if len(items) > 1:
            names = ", ".join(
                f"{item.get('username')} (#{item.get('id')})"
                for item in items if isinstance(item, dict)
            )
            return None, (
                f"пользователь GitLab \"{login}\" не найден (похожие: {names})"
                if names else f"пользователь GitLab \"{login}\" не найден"
            )
        if len(items) == 1 and isinstance(items[0], dict):
            other = items[0].get("username") or ""
            hint = f" (найден \"{other}\")" if other else ""
            return None, f"пользователь GitLab \"{login}\" не найден{hint}"
        return None, f"пользователь GitLab \"{login}\" не найден"
    user = exact[0]
    uid = user.get("id")
    if uid is None or not str(uid).isdigit():
        return None, f"GitLab не вернул числовой id для пользователя \"{login}\""
    return {
        "id": int(uid),
        "username": str(user.get("username") or login),
        "name": str(user.get("name") or ""),
    }, ""


def resolve_reviewers(client, spec) -> tuple[list[dict], str]:
    """Resolve reviewer username(s) (comma-separated string or list) into user cards."""
    raw = [spec] if isinstance(spec, str) else list(spec or ())
    has_nonempty_input = any(str(piece or "").strip() for piece in raw)
    logins: list[str] = []
    seen: set[str] = set()
    for piece in raw:
        for word in re.split(r"[\s,;]+", str(piece or "").strip()):
            clean = word.strip().lstrip("@")
            if clean and clean.casefold() not in seen:
                seen.add(clean.casefold())
                logins.append(clean)
    if not logins:
        if has_nonempty_input:
            return [], f"не указан корректный логин ревьюера в \"{spec}\""
        return [], ""
    resolved: list[dict] = []
    for login in logins:
        card, error = resolve_user(client, login)
        if error:
            return [], error
        resolved.append(card)
    return resolved, ""


def mr_reviewers(mr) -> list[dict]:
    """Reviewers from an MR card: [{"id", "username", "name"}]."""
    out = []
    for item in (mr or {}).get("reviewers") or []:
        if not isinstance(item, dict):
            continue
        uid = item.get("id")
        if uid is None:
            continue
        out.append({
            "id": int(uid) if str(uid).isdigit() else uid,
            "username": str(item.get("username") or ""),
            "name": str(item.get("name") or ""),
        })
    return out


def mr_reviewer_ids(mr) -> list[int]:
    """Numeric reviewer IDs from an MR card."""
    ids: list[int] = []
    for item in mr_reviewers(mr):
        uid = item.get("id")
        if isinstance(uid, int) and uid not in ids:
            ids.append(uid)
    return ids


def open_merge_requests(client, project, target: str = "master", *, strict: bool = False):
    """Fetch open MRs targeting the given branch for the `mr-ready` command."""
    reply = client.get(
        f"projects/{_project(project)}/merge_requests",
        params={"target_branch": target, "state": "opened"},
    )
    if strict and not reply.ok:
        _refuse(reply, f"открытые MR в {target}", not_found=True)
    return reply.data if reply.ok and isinstance(reply.data, list) else []


def account(client, *, strict: bool = False):
    """Account owning the current token: `GET /user` record or None.

    Used to distinguish self-merges from merges by others; a failed read leaves that status
    unknown rather than aborting polling.
    """
    reply = client.get("user")
    if strict and not reply.ok:
        _refuse(reply, "учётная запись токена")
    return reply.data if reply.ok and isinstance(reply.data, dict) else None


_TARGET_MERGE_REQUESTS = """
query TargetMergeRequests($path: ID!, $target: String!,
    $readOpened: Boolean!, $openedAfter: String,
    $readLocked: Boolean!, $lockedAfter: String) {
  project(fullPath: $path) {
    opened: mergeRequests(state: opened, targetBranches: [$target], first: 20, after: $openedAfter)
      @include(if: $readOpened) { ...TargetMergeRequestPage }
    locked: mergeRequests(state: locked, targetBranches: [$target], first: 20, after: $lockedAfter)
      @include(if: $readLocked) { ...TargetMergeRequestPage }
  }
}
fragment TargetMergeRequestPage on MergeRequestConnection {
  pageInfo { hasNextPage endCursor }
  nodes {
    iid title webUrl sourceBranch sourceProject { fullPath }
    draft mergeOngoing autoMergeEnabled
  }
}
"""


def target_project_path(client, project) -> str:
    """GraphQL queries address the project by path, even when the profile specifies a numeric ID.
    """
    path = str(project)
    if not path.isdigit():
        return path
    card, reply = project_card(client, project)
    _refuse(reply, f"путь проекта {project}", not_found=True)
    path = (card or {}).get("path_with_namespace")
    if not path:
        raise GitLabRefusal(f"Не удалось прочитать путь проекта {project}")
    return path


def target_merge_requests(client, project_path: str, target: str) -> list:
    """Fetch open and merge-blocked MRs along with the operation status."""
    graph = replace(client, base=client.base.removesuffix("/v4"))
    subject = f"GraphQL, MR в {target}"
    pending = {"opened": None, "locked": None}
    found = {}
    for _ in range(PAGES_LIMIT):
        reply = graph.post("graphql", payload={
            "query": _TARGET_MERGE_REQUESTS,
            "variables": {
                "path": project_path, "target": target,
                "readOpened": "opened" in pending, "openedAfter": pending.get("opened"),
                "readLocked": "locked" in pending, "lockedAfter": pending.get("locked"),
            },
        })
        _refuse(reply, subject, not_found=True)
        if not reply.ok:
            raise GitLabRefusal(explain(reply, subject))
        body = reply.data if isinstance(reply.data, dict) else {}
        data = body.get("data")
        project = data.get("project") if isinstance(data, dict) else None
        if body.get("errors") or not isinstance(project, dict):
            raise GitLabRefusal(f"{subject}: GitLab не подтвердил полный ответ")
        following = {}
        for state, cursor in pending.items():
            connection = project.get(state)
            if not isinstance(connection, dict):
                raise GitLabRefusal(f"{subject}: нет списка {state}")
            nodes, page = connection.get("nodes"), connection.get("pageInfo")
            if not isinstance(nodes, list) or not isinstance(page, dict):
                raise GitLabRefusal(f"{subject}: неполная страница {state}")
            for node in nodes:
                if not isinstance(node, dict) or not str(node.get("iid", "")).isdigit() or any(
                    not isinstance(node.get(field), bool)
                    for field in ("draft", "mergeOngoing", "autoMergeEnabled")
                ):
                    raise GitLabRefusal(f"{subject}: GitLab не вернул состояние слияния MR")
                iid = int(node["iid"])
                previous = found.get(iid) or {}
                found[iid] = {
                    **node,
                    "iid": iid,
                    "mergeOngoing": node["mergeOngoing"] or state == "locked" or bool(previous.get("mergeOngoing")),
                    "autoMergeEnabled": node["autoMergeEnabled"] or bool(previous.get("autoMergeEnabled")),
                }
            has_next = page.get("hasNextPage")
            if has_next is False:
                continue
            next_cursor = page.get("endCursor")
            if has_next is not True or not next_cursor or next_cursor == cursor:
                raise GitLabRefusal(f"{subject}: GitLab не вернул курсор следующей страницы")
            following[state] = next_cursor
        if not following:
            return list(found.values())
        pending = following
    raise GitLabRefusal(f"{subject}: достигнут предел страниц")


def merge_request(client, project, iid, *, strict: bool = False):
    """Full MR record including `head_pipeline` and `detailed_merge_status`.

    With `strict=True` (see `merge_requests`), 404 also fails immediately because it
    indicates a missing or inaccessible MR by `iid`.
    """
    reply = client.get(f"projects/{_project(project)}/merge_requests/{iid}")
    if strict and not reply.ok:
        _refuse(reply, f"MR !{iid}", not_found=True)
    return reply.data if reply.ok else None


def merge_request_commits(client, project, iid):
    """All paginated MR commits: (commits, last_response, is_complete).

    Used to check whether the head commit has `[skip ci]` and whether any commit lacks it;
    the head is matched by `sha` rather than assumed first (see `skip_ci_state`).
    """
    return paged(client, f"projects/{_project(project)}/merge_requests/{iid}/commits")


def merge_request_diffs(client, project, iid, *, strict: bool = False):
    """All paginated changed files of an MR: (entries, last_response, is_complete).

    Uses `/diffs` rather than `/changes` (deprecated since GitLab 15.7) to inspect changed
    paths without fetching a monolithic payload. With `strict=True` (see `merge_requests`),
    access errors fail immediately instead of returning empty.
    """
    items, reply, complete = paged(
        client, f"projects/{_project(project)}/merge_requests/{iid}/diffs"
    )
    if strict and reply is not None and not reply.ok:
        _refuse(reply, f"изменения MR !{iid}", not_found=True)
    return items, reply, complete


def merge_request_discussions(client, project, iid, *, strict: bool = False):
    """All paginated MR discussions: (entries, last_response, is_complete).

    With `strict=True` (see `merge_requests`), 404 and access errors fail immediately
    instead of appearing as no discussions.
    """
    items, reply, complete = paged(
        client, f"projects/{_project(project)}/merge_requests/{iid}/discussions"
    )
    if strict and reply is not None and not reply.ok:
        _refuse(reply, f"обсуждения MR !{iid}", not_found=True)
    return items, reply, complete


def merge_request_discussion(client, project, iid, discussion_id):
    """Single MR discussion by ID: (record|None, response)."""
    did = quote(str(discussion_id), safe="")
    reply = client.get(
        f"projects/{_project(project)}/merge_requests/{iid}/discussions/{did}"
    )
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def create_merge_request_discussion(client, project, iid, body: str, *, position=None):
    """Create an MR discussion (general or inline on a diff): (record|None, response)."""
    payload = {"body": body}
    if position is not None:
        payload["position"] = position
    reply = client.post(
        f"projects/{_project(project)}/merge_requests/{iid}/discussions",
        payload=payload,
    )
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def reply_merge_request_discussion(client, project, iid, discussion_id, body: str):
    """Add a reply to an existing MR discussion: (note|None, response)."""
    did = quote(str(discussion_id), safe="")
    reply = client.post(
        f"projects/{_project(project)}/merge_requests/{iid}/discussions/{did}/notes",
        payload={"body": body},
    )
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def resolve_merge_request_discussion(client, project, iid, discussion_id, *, resolved: bool = True):
    """Resolve or reopen an MR discussion: (record|None, response)."""
    did = quote(str(discussion_id), safe="")
    reply = client.put(
        f"projects/{_project(project)}/merge_requests/{iid}/discussions/{did}",
        payload={"resolved": bool(resolved)},
    )
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def _safe_url(url: str) -> str:
    """Sanitized request URL for reporting, with userinfo and query parameters stripped."""
    text = str(url or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _probe_missing_branch(client, project, source: str, target: str, expected_sha: str = "") -> dict:
    """Pre-retry diagnostic check after a 400 `source_branch does not exist` error.

    Inspects the resolved project (`id`, `path_with_namespace`, `web_url`), any open MR, and
    the source branch SHA via the GitLab API; auxiliary read failures do not abort the
    retry.
    """
    current = str(project)
    resolved = current
    project_info = None
    try:
        card, proj_reply = project_card(client, current)
    except Exception:  # noqa: BLE001 - diagnostic check must not crash the main loop
        card, proj_reply = None, None
    if card:
        project_info = {
            "id": card.get("id"),
            "path": card.get("path_with_namespace"),
            "web-url": _safe_url(card.get("web_url") or ""),
            "url": _safe_url(proj_reply.url if proj_reply else ""),
        }
        if not current.isdigit() and card.get("id") is not None and str(card.get("id")).isdigit():
            resolved = str(card["id"])

    existing = None
    try:
        opened = merge_requests(client, resolved, source, target, state="opened")
        if opened:
            existing = opened[0]
    except Exception:  # noqa: BLE001 - diagnostic check must not crash the main loop
        existing = None

    br_card, br_reply = None, None
    try:
        br_card, br_reply = branch_card(client, resolved, source)
    except Exception:  # noqa: BLE001 - diagnostic check must not crash the main loop
        br_card, br_reply = None, None
    api_sha = str(((br_card or {}).get("commit") or {}).get("id") or "")

    if existing:
        verdict = "mr-already-exists"
    elif api_sha and (not expected_sha or api_sha == expected_sha):
        verdict = "confirmed-mismatch"
    elif api_sha and expected_sha and api_sha != expected_sha:
        verdict = "sha-mismatch"
    else:
        verdict = "branch-missing-in-api"

    return {
        "resolved-project": resolved,
        "project-resolved": project_info,
        "existing-mr": existing,
        "api-branch-sha": api_sha,
        "api-branch-url": _safe_url(br_reply.url if br_reply else ""),
        "api-branch-status": br_reply.status if br_reply else None,
        "verdict": verdict,
    }


def create_merge_request(
    client, project, *, source, target, title, description="",
    reviewer_ids=None,
    remove_source_branch: bool = True,
    retries: int = MR_RETRIES, pause: float = MR_RETRY_PAUSE, sleep=None,
    diagnose: bool = False, expected_sha: str = "", diagnostics: dict | None = None,
    log=None,
):
    """Create an MR. Returns (record|None, response), where response explains failures.

    A missing source branch immediately after push usually reflects GitLab indexing lag, so
    that error is retried after a pause while substantive errors fail fast. When
    `diagnose=True` (or a `diagnostics` dict is provided), pre-retry checks verify project
    URL/ID, open MR, and branch SHA, switch path-based targets to the confirmed numeric ID,
    and record sanitized diagnostics.
    """
    wait = sleep or time.sleep
    reply = None
    current_project = project
    inspect = diagnose or diagnostics is not None
    attempts = []
    last_probe = None
    payload = {
        "source_branch": source,
        "target_branch": target,
        "title": title,
        "description": description or "",
        "remove_source_branch": bool(remove_source_branch),
    }
    if reviewer_ids:
        payload["reviewer_ids"] = [int(uid) for uid in reviewer_ids]
    for attempt in range(max(0, retries) + 1):
        reply = client.post(
            f"projects/{_project(current_project)}/merge_requests",
            payload=payload,
        )
        if reply.ok or not BRANCH_NOT_INDEXED.search(reply.text or ""):
            if inspect and attempts:
                attempts.append({
                    "attempt": attempt + 1,
                    "project": str(current_project),
                    "request-url": _safe_url(reply.url),
                    "via": reply.via or "",
                    "http-status": reply.status,
                    "ok": reply.ok,
                })
            break
        if inspect:
            probe = _probe_missing_branch(client, current_project, source, target, expected_sha)
            last_probe = probe
            entry = {
                "attempt": attempt + 1,
                "project": str(current_project),
                "request-url": _safe_url(reply.url),
                "via": reply.via or "",
                "http-status": reply.status,
                "verdict": probe["verdict"],
                "api-branch-sha": probe["api-branch-sha"],
                "api-branch-status": probe["api-branch-status"],
            }
            if probe["resolved-project"] != str(current_project):
                entry["switched-to-project"] = probe["resolved-project"]
            attempts.append(entry)
            if log:
                log(
                    f"создание MR: {_safe_url(reply.url)} вернул HTTP {reply.status} "
                    f"(source_branch does not exist); сверка: {probe['verdict']}"
                    + (
                        f", ветка в API {probe['api-branch-sha'][:8]}"
                        if probe["api-branch-sha"] else ""
                    )
                    + (
                        f", повтор с ID проекта {probe['resolved-project']}"
                        if probe["resolved-project"] != str(current_project) else ""
                    )
                )
            if probe["existing-mr"]:
                if diagnostics is not None:
                    diagnostics.update({
                        "request-url": _safe_url(reply.url),
                        "via": reply.via or "",
                        "http-status": reply.status,
                        "project-requested": str(project),
                        "project-used": str(current_project),
                        "project-resolved": probe["project-resolved"],
                        "branch": source,
                        "expected-sha": expected_sha,
                        "api-branch-sha": probe["api-branch-sha"],
                        "api-branch-url": probe["api-branch-url"],
                        "api-branch-status": probe["api-branch-status"],
                        "existing-mr": mr_card(probe["existing-mr"]),
                        "verdict": probe["verdict"],
                        "attempts": attempts,
                    })
                return probe["existing-mr"], reply
            if probe["resolved-project"] != str(current_project):
                current_project = probe["resolved-project"]
        if attempt < retries:
            wait(pause)

    if diagnostics is not None and (last_probe is not None or (reply is not None and not reply.ok)):
        probe = last_probe or {}
        diagnostics.update({
            "request-url": _safe_url(reply.url if reply else ""),
            "via": (reply.via or "") if reply else "",
            "http-status": reply.status if reply else None,
            "project-requested": str(project),
            "project-used": str(current_project),
            "project-resolved": probe.get("project-resolved"),
            "branch": source,
            "expected-sha": expected_sha,
            "api-branch-sha": probe.get("api-branch-sha", ""),
            "api-branch-url": probe.get("api-branch-url", ""),
            "api-branch-status": probe.get("api-branch-status"),
            "existing-mr": mr_card(probe["existing-mr"]) if probe.get("existing-mr") else None,
            "verdict": probe.get("verdict", ""),
            "attempts": attempts,
        })
    return (reply.data if reply and reply.ok else None), reply


def update_merge_request(client, project, iid, *, title=None, description=None, reviewer_ids=None):
    """Update MR title, description, and/or reviewers. Returns (card|None, response).

    Needed because re-running creation with a corrected --title does not touch an existing
    MR: both the title and description of an open MR can only be updated by writing to it
    directly. Omitted fields are excluded from the payload - PUT overwrites only what is
    specified.
    """
    payload = {}
    if title is not None:
        payload["title"] = title
    if description is not None:
        payload["description"] = description
    if reviewer_ids is not None:
        payload["reviewer_ids"] = [int(uid) for uid in reviewer_ids]
    reply = client.put(
        f"projects/{_project(project)}/merge_requests/{iid}",
        payload=payload,
    )
    return (reply.data if reply.ok else None), reply


def pipeline_jobs_listing(client, project, pipeline_id):
    """All paginated pipeline jobs: (jobs, last_response, is_complete)."""
    return paged(client, f"projects/{_project(project)}/pipelines/{pipeline_id}/jobs")


def pipeline_jobs(client, project, pipeline_id):
    """Fetch all pipeline jobs, not just the first 20, so failed jobs are not hidden."""
    return pipeline_jobs_listing(client, project, pipeline_id)[0]


def pipeline(client, project, pipeline_id, *, strict: bool = False):
    """Pipeline record or None; the second element is the response explaining failures."""
    reply = client.get(f"projects/{_project(project)}/pipelines/{pipeline_id}")
    if strict and not reply.ok:
        _refuse(reply, f"конвейер {pipeline_id}", not_found=True)
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def latest_pipeline(client, project, ref: str, *, strict: bool = False):
    """Latest pipeline for the given `ref`, or None (GitLab returns newest first).

    MR pipelines use `refs/merge-requests/<iid>/head` rather than branch names and must be
    looked up via the MR record. With `strict=True` (see `merge_requests`), 404 fails
    alongside 401/403 because it means the project is invisible to the token, whereas zero
    pipelines return 200 with `[]`.
    """
    reply = client.get(
        f"projects/{_project(project)}/pipelines", params={"ref": ref, "per_page": 1}
    )
    if strict and not reply.ok:
        _refuse(reply, f"конвейеры ветки {ref}", not_found=True)
    found = reply.data if reply.ok and isinstance(reply.data, list) else []
    return (found[0] if found else None), reply


def target_pipeline(client, project, ref: str) -> tuple:
    """Return the active target-branch pipeline, or the latest finished one for reference."""
    path = f"projects/{_project(project)}/pipelines"
    subject = f"конвейеры ветки {ref}"
    latest = None
    for source in ("", "parent_pipeline"):
        params = {"ref": ref, "per_page": 1, "source": source}
        pipeline = _target_pipeline_page(client, path, params, subject)
        if not pipeline:
            continue
        if latest is None or pipeline["id"] > latest["id"]:
            latest = pipeline
        if pipeline["status"] in ACTIVE_TARGET_PIPELINE:
            return pipeline, True
        # Even if the newest pipeline has finished, an older one may still be pending or
        # running.
        for status in ACTIVE_TARGET_PIPELINE:
            active = _target_pipeline_page(client, path, {**params, "status": status}, subject)
            if active:
                return active, True
    return latest, False


def _target_pipeline_page(client, path, params, subject):
    reply = client.get(path, params=params)
    _refuse(reply, subject, not_found=True)
    if not reply.ok or not isinstance(reply.data, list):
        raise GitLabRefusal(explain(reply, subject) if not reply.ok else f"{subject}: нет списка")
    if not reply.data:
        return None
    pipeline = reply.data[0]
    if not isinstance(pipeline, dict) or not isinstance(pipeline.get("id"), int) or not pipeline.get("status"):
        raise GitLabRefusal(f"{subject}: GitLab вернул неполные данные конвейера")
    if params.get("status") and pipeline["status"] != params["status"]:
        raise GitLabRefusal(f"{subject}: GitLab вернул конвейер с другим статусом")
    return pipeline


def project_jobs(client, project, *, page: int = 1, scope: str = "success"):
    """Single page of project jobs, newest first: (jobs, response).

    Paged rather than fetched in full because projects accumulate tens of thousands of jobs;
    callers stop once enough matching jobs or history is collected, using the `X-Next-Page`
    response header for pagination.
    """
    reply = client.get(
        f"projects/{_project(project)}/jobs",
        params={"scope": scope, "per_page": PER_PAGE, "page": page},
    )
    return (reply.data if reply.ok and isinstance(reply.data, list) else []), reply


def job(client, project, job_id):
    """Job record or None; the second element is the response."""
    reply = client.get(f"projects/{_project(project)}/jobs/{job_id}")
    return (reply.data if reply.ok and isinstance(reply.data, dict) else None), reply


def job_trace(client, project, job_id):
    """Job log as text: (text, response); empty text indicates failure (see response).

    The endpoint returns `text/plain`, which the request layer already decodes as UTF-8 with
    invalid byte replacement.
    """
    reply = client.get(
        f"projects/{_project(project)}/jobs/{job_id}/trace", headers={"Accept": "text/plain"}
    )
    return (reply.text if reply.ok else ""), reply


def job_artifact(client, project, job_id, path: str):
    """Raw bytes of a file from job artifacts: (body|None, response).

    Each path segment is URL-encoded while keeping `/` as separator (`*artifact_path` in the
    API).
    """
    reply = client.get(
        f"projects/{_project(project)}/jobs/{job_id}/artifacts/{quote(path, safe='/')}",
        headers=BINARY,
    )
    return (reply.body if reply.ok else None), reply


def job_artifacts_archive(client, project, job_id):
    """Full job artifacts zip archive as raw bytes: (body|None, response)."""
    reply = client.get(f"projects/{_project(project)}/jobs/{job_id}/artifacts", headers=BINARY)
    return (reply.body if reply.ok else None), reply


def job_artifacts_head(client, project, job_id):
    """Artifact archive headers without body: response.

    Checks archive size and `Accept-Ranges` upfront so callers know whether range requests
    are supported before downloading the entire archive.
    """
    return client.head(f"projects/{_project(project)}/jobs/{job_id}/artifacts", headers=BINARY)


def job_artifacts_part(client, project, job_id, span: str):
    """Byte slice of an artifact archive: (body|None, response); `span` is the `Range` header
    value.

    A 206 status confirms a partial response; 200 means the server ignored `Range` and sent
    the full archive.
    """
    reply = client.get(
        f"projects/{_project(project)}/jobs/{job_id}/artifacts",
        headers={**BINARY, "Range": f"bytes={span}"},
    )
    return (reply.body if reply.ok else None), reply


def content_range(reply) -> tuple:
    """Parse `Content-Range` into `(start, end, total)`, or `(0, 0, 0)` if empty.

    A 206 response specifies its byte range via `Content-Range` (e.g. "bytes
    131723190-131788725/131788726"), providing an authoritative total size from storage.
    """
    header = str(reply.header("Content-Range") or "").strip()
    match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+)\s*$", header, re.IGNORECASE)
    if not match:
        return 0, 0, 0
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def accepts_ranges(reply) -> bool:
    """Whether storage supports byte ranges (`Accept-Ranges` header is present and not `none`)."""
    value = str(reply.header("Accept-Ranges") or "").strip().casefold()
    return bool(value) and value != "none"


def repository_file(client, project, path: str, ref: str):
    """Raw branch file bytes preserving BOM and line endings: (body|None, response).

    The entire path, including slashes, is URL-encoded as a single API path segment.
    """
    reply = client.get(
        f"projects/{_project(project)}/repository/files/{quote(path, safe='')}/raw",
        params={"ref": ref},
        headers=BINARY,
    )
    return (reply.body if reply.ok else None), reply


def repository_tree(
    client, project, ref: str, path: str = "", recursive: bool = False, *,
    limit: int = PAGES_LIMIT, max_entries: int = 0, deadline: float | None = None,
    clock=time.monotonic, reason: dict | None = None,
):
    """Repository tree of a branch across all pages: (entries, last response, whether complete)."""
    params = {"ref": ref, "path": path or "", "recursive": "true" if recursive else ""}
    return paged(
        client,
        f"projects/{_project(project)}/repository/tree",
        params,
        limit=limit,
        max_entries=max_entries,
        deadline=deadline,
        clock=clock,
        reason=reason,
    )


def project_pipelines(
    client, project, *, ref: str = "", status: str = "", source: str = "", sha: str = "",
    limit: int = 20,
):
    """Project pipelines ordered newest to oldest: (items, response)."""
    per_page = min(max(1, int(limit or 20)), PER_PAGE)
    params = {"per_page": per_page}
    if ref:
        params["ref"] = ref
    if status:
        params["status"] = status
    if source:
        params["source"] = source
    if sha:
        params["sha"] = sha
    reply = client.get(f"projects/{_project(project)}/pipelines", params=params)
    return (reply.data if reply.ok and isinstance(reply.data, list) else []), reply


def pipelines_for_merge_request(client, project, iid, *, limit: int = 20, pages: int = 1):
    """Pipelines for a specific MR ordered newest to oldest: (items, response).

    GET /projects/:id/merge_requests/:iid/pipelines does not support server-side filtering
    by status/source/sha, so callers filtering locally can request up to PER_PAGE items per
    page across multiple pages via pages.
    """
    per_page = min(max(1, int(limit or 20)), PER_PAGE)
    path = f"projects/{_project(project)}/merge_requests/{int(iid)}/pipelines"
    if pages > 1:
        items, reply, _ = paged(client, path, per_page=per_page, limit=pages)
        return items, reply
    reply = client.get(path, params={"per_page": per_page})
    return (reply.data if reply.ok and isinstance(reply.data, list) else []), reply


def project_packages(
    client, project, *, package_type: str = "", package_name: str = "",
    order_by: str = "created_at", sort: str = "desc", limit: int = 20,
):
    """Project Package Registry packages: (items, response)."""
    per_page = min(max(1, int(limit or 20)), PER_PAGE)
    params = {"per_page": per_page}
    if package_type:
        params["package_type"] = package_type
    if package_name:
        params["package_name"] = package_name
    if order_by:
        params["order_by"] = order_by
    if sort:
        params["sort"] = sort
    reply = client.get(f"projects/{_project(project)}/packages", params=params)
    return (reply.data if reply.ok and isinstance(reply.data, list) else []), reply


def project_triggers(client, project, *, limit: int = 50):
    """Project pipeline triggers: (items, response). Callers are responsible for stripping secrets.
    """
    per_page = min(max(1, int(limit or 50)), PER_PAGE)
    reply = client.get(f"projects/{_project(project)}/triggers", params={"per_page": per_page})
    return (reply.data if reply.ok and isinstance(reply.data, list) else []), reply


def project_registry_repositories(
    client, project, *, tags: bool = False, tags_count: bool = True,
    limit: int = 20, pages: int = 1,
):
    """Project Container Registry repositories: (items, response)."""
    per_page = min(max(1, int(limit or 20)), PER_PAGE)
    params = {}
    if tags:
        params["tags"] = "true"
    if tags_count:
        params["tags_count"] = "true"
    path = f"projects/{_project(project)}/registry/repositories"
    if pages > 1:
        items, reply, _ = paged(client, path, params, per_page=per_page, limit=pages)
        return items, reply
    reply = client.get(path, params={**params, "per_page": per_page})
    return (reply.data if reply.ok and isinstance(reply.data, list) else []), reply


def registry_repository_tags(client, project, repository_id, *, limit: int = 20, pages: int = 1):
    """Tags for a given Container Registry repository: (items, response)."""
    per_page = min(max(1, int(limit or 20)), PER_PAGE)
    path = f"projects/{_project(project)}/registry/repositories/{int(repository_id)}/tags"
    if pages > 1:
        items, reply, _ = paged(client, path, per_page=per_page, limit=pages)
        return items, reply
    reply = client.get(path, params={"per_page": per_page})
    return (reply.data if reply.ok and isinstance(reply.data, list) else []), reply


def pipelines_for_sha(client, project, sha: str, ref: str = "", *, strict: bool = False):
    """Pipelines for a specific commit (`ref` acts as a filter, not a lookup key).

    See `merge_requests` for `strict`; unlike MR listing, 404 is not treated as an
    error here (only 401/403 fail immediately). Even though GitLab normally returns
    200 [] for a commit without pipelines, a newly merged commit can transiently
    return 404 after project visibility is already confirmed, so treating 404 as
    "no pipeline yet" is safer than aborting a post-merge check bounded by
    --pipeline-timeout.
    """
    params = {"sha": sha, "per_page": 20}
    if ref:
        params["ref"] = ref
    reply = client.get(f"projects/{_project(project)}/pipelines", params=params)
    if strict and not reply.ok:
        _refuse(reply, f"конвейеры коммита {sha[:8]}")
    return reply.data if reply.ok and isinstance(reply.data, list) else []


def merge_request_pipelines(client, project, *, strict: bool = False):
    """Recent MR pipelines for the project (up to 100), ordered newest to oldest.

    MR pipelines are triggered with source=merge_request_event and use
    refs/merge-requests/<iid>/head instead of a branch name, so we query by source; any
    active run is well within the latest 100. See merge_requests for strict: 401/403 and 404
    (project invisible to token) fail immediately rather than reporting no active MR
    pipelines.
    """
    reply = client.get(
        f"projects/{_project(project)}/pipelines",
        params={"source": "merge_request_event", "per_page": PER_PAGE},
    )
    if strict and not reply.ok:
        _refuse(reply, "конвейеры MR проекта", not_found=True)
    return reply.data if reply.ok and isinstance(reply.data, list) else []


def recent_pipelines(client, project, *, source: str = "", ref: str = "",
                     count: int = TYPICAL_SAMPLE) -> list:
    """Recent successful pipelines of one kind as detail records (including finish time).

    Kind is specified by source (e.g., source=merge_request_event for MR pipelines) or
    branch ref. List endpoints omit finish times, and updated_at is unreliable because
    GitLab updates it later when unlocking artifacts on subsequent green runs, so each of
    the `count` pipelines is fetched individually. Read failures return an empty list since
    this metric is advisory.
    """
    params = {"status": "success", "per_page": max(1, int(count)), "order_by": "id", "sort": "desc"}
    if source:
        params["source"] = source
    if ref:
        params["ref"] = ref
    reply = client.get(f"projects/{_project(project)}/pipelines", params=params)
    listed = reply.data if reply.ok and isinstance(reply.data, list) else []
    cards = []
    for item in listed[: max(1, int(count))]:
        card, _ = pipeline(client, project, item.get("id"))
        if card:
            cards.append(card)
    return cards


def push_events(client, project, *, after: str = "", limit: int = EVENTS_PAGES_LIMIT):
    """Project push events ("pushed") across all pages: (events, last response, whether complete).

    Used to determine when commits actually arrived in the target branch, since commit
    timestamps precede the push and can misorder against other pipelines, whereas push
    events carry the arrival time. `after` is a YYYY-MM-DD date string (API limit); callers
    filter exact timestamps via `created_at`.
    """
    params = {"action": "pushed"}
    if after:
        params["after"] = after
    return paged(client, f"projects/{_project(project)}/events", params, limit=limit)


def skip_ci_merge_message(mr, message: str = "") -> str:
    """Merge commit message with [skip ci] suffix (without duplicating if already present)."""
    base = (message or "").strip()
    if not base:
        card = mr or {}
        source = str(card.get("source_branch") or "").strip()
        target = str(card.get("target_branch") or "").strip()
        title = str(card.get("title") or "").strip()
        iid = card.get("iid")
        if source and target:
            head = f"Merge branch '{source}' into '{target}'"
        elif title:
            head = title
        elif iid:
            head = f"Merge request !{iid}"
        else:
            head = "Merge branch"
        parts = [head]
        if title and title != head:
            parts.append(title)
        if iid:
            parts.append(f"See merge request !{iid}")
        base = "\n\n".join(parts)
    if SKIP_CI_MARK.search(base):
        return base
    return f"{base} [skip ci]"


def accept(
    client,
    project,
    iid,
    *,
    sha: str = "",
    merge_commit_message: str = "",
    remove_source_branch: bool = True,
):
    """Merge an MR. `sha` guards against race conditions: GitLab rejects the merge if the head
    moved.
    """
    payload = {"should_remove_source_branch": bool(remove_source_branch)}
    if sha:
        payload["sha"] = sha
    if merge_commit_message:
        payload["merge_commit_message"] = merge_commit_message
    reply = client.put(f"projects/{_project(project)}/merge_requests/{iid}/merge", payload=payload)
    return (reply.data if reply.ok else None), reply


# -- response parsing (pure functions, testable offline) -------------------------


def pick_merge_request(items, target: str = "master") -> dict | None:
    """Select the matching MR: prefer an open MR, otherwise the most recently merged one.

    Multiple open MRs for one branch only happen by mistake, and historical merged MRs must
    not shadow an open one. An empty target branch matches an MR targeting any branch (see
    `merge_requests`).
    """
    candidates = [m for m in (items or []) if not target or m.get("target_branch") == target]
    opened = [m for m in candidates if m.get("state") == "opened"]
    if opened:
        return sorted(opened, key=lambda m: m.get("iid", 0))[-1]
    merged = [m for m in candidates if m.get("state") == "merged"]
    if merged:
        return sorted(merged, key=lambda m: m.get("iid", 0))[-1]
    return sorted(candidates, key=lambda m: m.get("iid", 0))[-1] if candidates else None


def diff_paths(diffs) -> list:
    """Deduplicated paths of files changed in an MR: new path, or old path if deleted.

    Renames include BOTH old and new paths, because a concurrent edit to the old path
    conflicts with the rename just like a direct modification.
    """
    paths = []
    for item in diffs or []:
        for key in ("new_path", "old_path"):
            path = str((item or {}).get(key) or "").strip()
            if path and path not in paths:
                paths.append(path)
    return paths


def pipeline_state(pipeline) -> str:
    """Normalized single-word pipeline state: absent / running / blocked / success / failed.

    Any unrecognized status is treated as running, since it is safer to keep waiting than to
    misclassify it as a success.
    """
    if not pipeline:
        return "absent"
    status = (pipeline.get("status") or "").strip()
    if status == "success":
        return "success"
    if status in BLOCKED_PIPELINE:
        return "blocked"
    if status in TERMINAL_PIPELINE:
        return "failed"
    if status in RUNNING_PIPELINE:
        return "running"
    return "running"


def pipeline_fresh(pipeline, expected_sha: str) -> bool:
    """Return whether the pipeline belongs to the expected commit.

    This distinguishes a new run from a stale one, as GitLab briefly continues returning the
    previous commit's `head_pipeline` right after a push.
    """
    if not pipeline or not expected_sha:
        return False
    return (pipeline.get("sha") or "") == expected_sha


def pick_pipeline(items, sha: str = ""):
    """Return the latest pipeline for the given commit from a /pipelines response.

    Recency is determined by pipeline ID (monotonically increasing) rather than relying on
    server sort order. If `sha` is empty, no commit filtering is applied and the newest
    returned pipeline is picked.
    """
    same = [p for p in (items or []) if not sha or (p.get("sha") or "") == sha]
    return sorted(same, key=lambda p: p.get("id") or 0)[-1] if same else None


#: GitLab timestamp pattern: date, time to the second, fractional seconds, and timezone ("Z" or
#: "+03:00").
TIME_MARK = re.compile(r"\A(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?\Z")


def parse_time(value):
    """Parse a GitLab timestamp into a timezone-aware datetime, or None if missing/invalid.

    Uses a custom parser instead of bare `fromisoformat` because Python 3.10 rejects "Z" and
    fractional seconds whose length is neither 3 nor 6 digits, both of which GitLab emits.
    Naive timestamps default to UTC (matching log line timestamps).
    """
    match = TIME_MARK.match(str(value or "").strip())
    if not match:
        return None
    whole, fraction, zone = match.groups()
    text = whole + ("." + (fraction + "000000")[:6] if fraction else "")
    if zone and zone != "Z":
        text += zone if ":" in zone else f"{zone[:3]}:{zone[3:]}"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def target_pushes(events, target: str, since) -> list:
    """Return pushes to `target` branch at or after `since`, ordered oldest to newest.

    Only branch commit pushes (`push_data.action` is "pushed" or "created") are counted;
    branch deletions and tag pushes do not advance the target branch. Each entry includes
    timestamp, target commit, commit count, and last commit title.
    """
    found = []
    for event in events or []:
        data = (event or {}).get("push_data") or {}
        if data.get("ref_type") != "branch" or data.get("ref") != target:
            continue
        if data.get("action") not in ("pushed", "created") or not data.get("commit_to"):
            continue
        moment = parse_time((event or {}).get("created_at"))
        if moment is None or since is None or moment < since:
            continue
        found.append({
            "at": event.get("created_at"),
            "sha": data.get("commit_to"),
            "commits": data.get("commit_count"),
            "title": data.get("commit_title") or "",
            "author": event.get("author_username") or "",
        })
    return sorted(found, key=lambda item: parse_time(item["at"]))


#: MR pipeline ref: refs/merge-requests/<iid>/head (or /merge for merged-results pipelines).
MR_PIPELINE_REF = re.compile(r"\Arefs/merge-requests/(\d+)/")


def merge_request_of(pipeline):
    """Extract the MR IID from a pipeline ref, or None if it is not an MR pipeline."""
    match = MR_PIPELINE_REF.match(str((pipeline or {}).get("ref") or ""))
    return int(match.group(1)) if match else None


#: Jira issue key regex matching GitLab's GitLab-Jira integration
#: (Gitlab::Regex.jira_issue_key_regex): an uppercase letter followed by uppercase letters,
#: digits, or underscores, a hyphen, and a number. Must not be preceded by an ASCII letter or
#: digit (matching the server's ASCII-only "\b").
JIRA_KEY = re.compile(r"(?<![A-Za-z0-9_])([A-Z][A-Z0-9_]+-\d+)")


def jira_keys(text: str) -> list:
    """Extract unique Jira issue keys from text, preserving order of appearance."""
    found = []
    for match in JIRA_KEY.finditer(text or ""):
        if match.group(1) not in found:
            found.append(match.group(1))
    return found


def mentioned_keys(text: str, *, own=(), projects=()) -> dict:
    """Classify issue keys in MR text into {"own", "foreign", "key-like"}.

    GitLab-Jira integration attaches the MR as an external link to every Jira issue key
    mentioned in the description. Own keys come from the branch name and the current run's
    issue; foreign keys belong to known Jira projects (from profile `projects:` sections and
    own-key prefixes); remaining key-like tokens (e.g. "UTF-8", "SHA-256") are listed
    separately without triggering warnings.
    """
    mine = {str(key).strip().upper() for key in own if str(key or "").strip()}
    known = {str(name).strip().upper() for name in projects if str(name or "").strip()}
    known |= {key.rsplit("-", 1)[0] for key in mine}
    result = {"own": [], "foreign": [], "key-like": []}
    for key in jira_keys(text):
        if key in mine:
            result["own"].append(key)
        elif key.rsplit("-", 1)[0] in known:
            result["foreign"].append(key)
        else:
            result["key-like"].append(key)
    return result


#: CLI flag used to allow linking an MR to foreign Jira issues; kept consistent across command
#: help, dry-run warnings, and rejection errors.
ALLOW_KEYS = "--allow-keys"


def allowed_keys(value) -> list:
    """Parse keys from --allow-keys (comma-, semicolon-, or whitespace-separated,
    case-insensitive).

    Non-key tokens fail validation before any API call, so a typo in an allowlist does not
    cause a confusing downstream rejection.
    """
    found = []
    for word in re.split(r"[\s,;]+", str(value or "").strip()):
        if not word:
            continue
        key = word.upper()
        if not JIRA_KEY.fullmatch(key):
            raise ConfigError(
                f"{ALLOW_KEYS}: \"{word}\" – не ключ задачи Jira; ожидается вида WEB-292, "
                "несколько ключей – через запятую"
            )
        if key not in found:
            found.append(key)
    return found


def _broken(key: str) -> str:
    """Break up an issue key with a space so GitLab-Jira ignores it while remaining readable."""
    return key.replace("-", " ", 1)


#: Format the location of detected issue keys for warning and error messages.
IN_DESCRIPTION = "в описании MR"


def keys_place(keys, *, title: str = "", description: str = "") -> str:
    """Determine where keys appear in MR text: description, title, or both.

    GitLab-Jira scans both title and description, so accurately reporting --title prevents
    users from looking in the wrong place.
    """
    in_title = bool(set(keys) & set(jira_keys(title)))
    in_description = bool(set(keys) & set(jira_keys(description)))
    if in_title and in_description:
        return "в заголовке и описании MR"
    return "в заголовке MR" if in_title else IN_DESCRIPTION


def foreign_keys_warning(keys, *, stops: bool = False, where: str = IN_DESCRIPTION) -> str:
    """Build a warning about foreign issue keys in MR text, or empty string if none.

    `stops` indicates the run plans to write this text (so `--apply` without explicit
    permission will abort, surfaced early in dry-run); `where` specifies their location (via
    `keys_place`).
    """
    if not keys:
        return ""
    return (
        f"{where} ключи других задач: " + ", ".join(keys) + " – интеграция GitLab-Jira "
        "повесит MR внешней ссылкой в каждую из них; если связь не нужна, уберите ключ или "
        f"разорвите его (\"{_broken(keys[0])}\"), если нужна – разрешите ее ключом "
        f"{ALLOW_KEYS} {','.join(keys)}"
        + (", без него запись под --apply остановится" if stops else "")
    )


def foreign_keys_refusal(keys, *, where: str = IN_DESCRIPTION) -> str:
    """Abort message when MR text contains foreign issue keys not permitted by --allow-keys.

    Links and comments added by GitLab-Jira to foreign issues cannot be undone by editing
    the MR description and must be removed manually in Jira, so --apply blocks until
    explicitly allowed. --force does not bypass this check because it is used for routine
    closing and would silently authorize unintended links.
    """
    return (
        f"{where} ключи других задач: " + ", ".join(keys) + " – интеграция GitLab-Jira "
        "повесит MR внешней ссылкой и комментарием в каждую из них, поэтому запись не "
        f"выполнена. Связь не нужна – уберите ключ или разорвите его (\"{_broken(keys[0])}\"); "
        f"нужна – разрешите ее ключом {ALLOW_KEYS} {','.join(keys)} (--force этого "
        "разрешения не дает)"
    )


#: Describe where foreign keys appear in commits for the `mr` step warning and error messages.
IN_COMMITS = "в сообщениях коммитов ветки"
#: Suggest how to reword a commit message, for HEAD vs. earlier commits.
REWORD = "git commit --amend у последнего коммита, git rebase -i у прочих"
#: Same as above for target-push: there is a single commit, which is always HEAD.
IN_RECORD = "в сообщении коммита записи"
REWORD_RECORD = "git commit --amend"


def commits_words(commits, limit: int = 3) -> str:
    """Format commits containing keys on a single line: short SHA and title, up to `limit` items
    plus count.
    """
    shown = [
        f"{str(item.get('sha') or '')[:8]} \"{' '.join(str(item.get('title') or '').split())[:60]}\""
        for item in commits[:limit]
    ]
    more = len(commits) - limit
    return ", ".join(shown) + (f" и еще {more}" if more > 0 else "")


def commit_keys_warning(keys, commits, *, stops: bool = False, pushed: bool = False,
                        where: str = IN_COMMITS, reword: str = REWORD) -> str:
    """Build a warning about foreign issue keys in branch commit messages, or empty string if none.

    GitLab-Jira links and comments on every Jira issue mentioned in a pushed commit message,
    just like MR descriptions. `pushed` means commits are already on origin (no need to
    block), while `stops` means they are about to be pushed so --apply aborts without
    permission; `where` and `reword` specify which commits and how to rewrite them (for
    target-push, a single commit).
    """
    if not keys:
        return ""
    head = f"{where} ключи других задач: " + ", ".join(keys) + f" ({commits_words(commits)})"
    if pushed:
        return head + (
            " – коммиты уже в origin, и интеграция GitLab-Jira повесила их ссылками в эти задачи "
            "при пуше; снять ссылки можно только в Jira"
        )
    return head + (
        " – интеграция GitLab-Jira при пуше повесит коммит ссылкой в каждую из них; если связь "
        f"не нужна, перепишите сообщение ({reword}) и уберите ключ или разорвите его "
        f"(\"{_broken(keys[0])}\"), если нужна – разрешите ее ключом {ALLOW_KEYS} {','.join(keys)}"
        + (", без него пуш под --apply остановится" if stops else "")
    )


def commit_keys_refusal(keys, commits, *, where: str = IN_COMMITS, reword: str = REWORD,
                        unpushed: str = "ветка не запушена", force_note: bool = True) -> str:
    """Push rejected: commit messages contain foreign issue keys not permitted by --allow-keys.

    where, reword, and unpushed explain which commits failed, how to reword them, and what
    remains unpushed; force_note reminds that --force does not grant permission (target-push
    has no --force flag).
    """
    return (
        f"{where} ключи других задач: " + ", ".join(keys) + f" ({commits_words(commits)}) – "
        "интеграция GitLab-Jira при пуше повесит коммит ссылкой и комментарием в каждую из них, "
        f"поэтому {unpushed}. Связь не нужна – перепишите сообщение ({reword}) и уберите "
        f"ключ или разорвите его (\"{_broken(keys[0])}\"); нужна – разрешите ее ключом "
        f"{ALLOW_KEYS} {','.join(keys)}" + (" (--force этого разрешения не дает)" if force_note else "")
    )


def skip_ci_marked(message: str) -> bool:
    """Does the commit message disable CI with a [skip ci] tag?"""
    return bool(SKIP_CI_MARK.search(message or ""))


def commit_card(commit) -> dict:
    """Short commit summary for reporting: ID, title, [skip ci] flag."""
    if not commit:
        return {}
    message = (commit.get("message") or "").strip()
    title = commit.get("title") or (message.splitlines()[0] if message else "")
    return {
        "id": commit.get("id"),
        "title": title,
        "skip-ci": skip_ci_marked(message or title),
    }


def skip_ci_state(commits, head_sha: str = "", complete: bool = True) -> dict:
    """Summarize [skip ci] tags across MR commits: head commit, whether head is tagged, and tagged
    count.

    The head commit is matched by SHA rather than taking the first entry, since response
    order is not guaranteed; if head is missing from the list, return an empty dict instead
    of guessing. An incomplete list (complete=False) prevents concluding that all commits
    are tagged, as untagged commits may remain on unread pages.
    """
    items = [commit_card(item) for item in (commits or [])]
    if not items:
        return {}
    head = next((c for c in items if c["id"] == head_sha), None) if head_sha else items[0]
    if not head:
        return {}
    marked = [c for c in items if c["skip-ci"]]
    plain = [c for c in items if not c["skip-ci"]]
    return {
        "head": head,
        "head-marked": head["skip-ci"],
        "total": len(items),
        "marked": len(marked),
        # Latest commit without [skip ci]: when head is tagged, its pipeline is what actually
        # tested the branch. Takes the first match since GitLab returns commits newest-first;
        # this is a hint, not a verdict, returned as a full commit card.
        "last-plain": plain[0] if plain else None,
        "all-marked": bool(complete) and len(marked) == len(items),
        "listing-complete": bool(complete),
    }


def summarize_jobs(jobs) -> dict:
    """Summarize pipeline jobs: what failed and why, and what is still running.

    Jobs with allow_failure are tracked separately because they show as red without failing
    the pipeline.
    """
    items = list(jobs or [])
    failed, running, allowed, other = [], [], [], []
    for job in items:
        card = {
            # Job ID is included so callers can fetch the failed job log without looking it up
            # manually.
            "id": job.get("id"),
            "name": job.get("name"),
            "stage": job.get("stage"),
            "status": job.get("status"),
            "failure-reason": job.get("failure_reason"),
            "url": job.get("web_url"),
        }
        status = job.get("status")
        if status == "failed" and job.get("allow_failure"):
            allowed.append(card)
        elif status == "failed":
            failed.append(card)
        elif status in RUNNING_PIPELINE:
            running.append(card)
        else:
            other.append(card)
    return {
        "total": len(items),
        "failed": failed,
        "failed-allowed": allowed,
        "running": running,
        "ok": bool(items) and not failed and not running,
        "names": [job.get("name") for job in items],
    }


def jobs_in_progress(jobs, now=None) -> list:
    """Currently active jobs as [{name, status, seconds}], with running jobs ordered before queued
    ones.

    Progress reporting needs the job name and elapsed seconds from duration (or started_at
    if absent); queued jobs (pending, created) have no elapsed time because they have not
    started.
    """
    moment = now or datetime.now(timezone.utc)
    running, waiting = [], []
    for job in jobs or []:
        status = str(job.get("status") or "")
        if status == "running":
            seconds = job.get("duration")
            if not isinstance(seconds, (int, float)):
                started = parse_time(job.get("started_at"))
                seconds = (moment - started).total_seconds() if started else None
            running.append({"name": job.get("name"), "status": status, "seconds": seconds})
        elif status in ("pending", "created", "waiting_for_resource", "preparing"):
            waiting.append({"name": job.get("name"), "status": status, "seconds": None})
    return running + waiting


def pipeline_seconds(card):
    """Total pipeline wall-clock duration from creation to finish (what a waiter observes), or None
    if unknown.

    Uses wall-clock time rather than duration (which excludes queue time); falls back to
    duration + queued_duration when finished_at is missing.
    """
    started = parse_time((card or {}).get("created_at"))
    finished = parse_time((card or {}).get("finished_at"))
    if started and finished and finished >= started:
        return (finished - started).total_seconds()
    duration = (card or {}).get("duration")
    if isinstance(duration, (int, float)):
        queued = (card or {}).get("queued_duration")
        return float(duration) + (float(queued) if isinstance(queued, (int, float)) else 0.0)
    return None


def pipeline_card(pipeline) -> dict:
    """Short pipeline summary for read reports."""
    if not pipeline:
        return {}
    return {
        "id": pipeline.get("id"),
        "status": pipeline.get("status"),
        "sha": pipeline.get("sha"),
        "ref": pipeline.get("ref"),
        "source": pipeline.get("source"),
        "created-at": pipeline.get("created_at"),
        "url": pipeline.get("web_url"),
    }


def job_card(job) -> dict:
    """Job summary for read reports; includes the job ID for fetching logs and artifacts."""
    if not job:
        return {}
    return {
        "id": job.get("id"),
        "name": job.get("name"),
        "stage": job.get("stage"),
        "status": job.get("status"),
        "duration": job.get("duration"),
        "allow-failure": bool(job.get("allow_failure")),
        "failure-reason": job.get("failure_reason"),
        "url": job.get("web_url"),
    }


def find_job(jobs, name: str) -> tuple:
    """Find a job by name, returning (job | None, candidates).

    Matches exact name first, then case-insensitive exact match, then substring (e.g. "lint"
    matches a unique "code-lint"). Returns the job on a unique match, None with candidates
    on ambiguity, or (None, []) when none match.
    """
    wanted = (name or "").strip()
    if not wanted:
        return None, []
    items = list(jobs or [])
    folded = wanted.casefold()
    for match in (
        lambda value: value == wanted,
        lambda value: value.casefold() == folded,
        lambda value: folded in value.casefold(),
    ):
        found = [item for item in items if match(str(item.get("name") or ""))]
        if found:
            return (found[0] if len(found) == 1 else None), found
    return None, []


def server_message(reply) -> str:
    """Extract the message text from a GitLab response (e.g. "404 Commit Not Found"), or empty
    string if absent.
    """
    data = reply.data if isinstance(reply.data, dict) else {}
    message = data.get("message") or data.get("error") or ""
    return str(message).strip() if message else ""


# Include the 404 message detail in the explanation, since GitLab uses 404 for distinct errors
# (e.g. missing branch vs missing file).
NOT_FOUND_WORDS = (
    ("project", "нет такого проекта (или нет доступа к нему)"),
    ("commit", "нет такой ветки или коммита"),
    ("tree", "нет такой ветки или каталога"),
    ("file", "нет такого файла"),
    ("branch", "нет такой ветки"),
    ("pipeline", "нет такого пайплайна"),
    ("job", "нет такой джобы"),
)


def explain(reply, what: str = "") -> str:
    """Format a human-readable explanation for a GitLab error from its status code and message."""
    status = reply.status
    subject = what or "запрошенное"
    if status == 404:
        message = server_message(reply)
        words = f" {message.casefold()} "
        for word, meaning in NOT_FOUND_WORDS:
            if f" {word} " in words:
                return f"{subject}: {meaning} (HTTP 404, ответ сервера: {message})"
        tail = f", ответ сервера: {message}" if message else ""
        return f"не найдено: {subject} (HTTP 404{tail})"
    if status == 401:
        return (
            "GitLab не принял токен (HTTP 401): проверьте переменную окружения с токеном "
            "(имя – в отчёте и в профиле)"
        )
    if status == 403:
        return f"нет прав: {subject} (HTTP 403)"
    return f"GitLab ответил HTTP {status}: {(reply.text or '')[:300]}"


def _refuse(reply, subject: str, *, not_found: bool = False) -> None:
    """Raise on errors that polling retries cannot fix (see taskclose._poll), used only by
    merge_requests, merge_request, and pipelines_for_sha under strict=True; messages come
    from explain().

    401/403 always fail immediately; 404 fails only when not_found=True (for
    merge_request/merge_requests, where 404 means missing MR or inaccessible project,
    whereas pipelines_for_sha treats 404 as empty after confirmed access). 5xx raises
    GitLabServerError (a TransportError subclass) so _poll skips the tick using a counter
    separate from consecutive network failures.
    """
    if reply.status in (401, 403):
        raise GitLabRefusal(explain(reply, subject))
    if reply.status == 404 and not_found:
        raise GitLabRefusal(explain(reply, subject))
    if reply.status >= 500:
        raise GitLabServerError(explain(reply, subject))


def job_verdict(summary: dict) -> str:
    """Human-readable summary of job issues, or empty string if all jobs are fine."""
    if not summary.get("total"):
        return "у пайплайна нет джоб"
    if summary.get("running"):
        names = ", ".join(str(j["name"]) for j in summary["running"])
        return f"джобы ещё идут: {names}"
    failed = summary.get("failed") or []
    if failed:
        parts = []
        for job in failed:
            reason = job.get("failure-reason") or "без указанной причины"
            parts.append(f"{job['name']} ({job['stage']}): {reason}")
        return "упали джобы – " + "; ".join(parts)
    return ""


def logical_lines(text: str) -> list:
    """Parse raw job trace lines as [[timestamp | None, text], ...].

    Runner 19.x prefixes each line with a timestamp and splits long lines into "+"-marked
    continuation chunks. Because splits can occur mid-escape sequence (e.g. "\\x1b[0" and
    "K"), ANSI codes and section markers are processed only after joining chunks; timestamps
    are returned as raw strings.
    """
    lines = []
    for raw in (text or "").split("\n"):
        match = LINE_STAMP.match(raw)
        if match is None:
            lines.append([None, raw])
            continue
        body = raw[match.end():]
        if match.group("more") and lines:
            lines[-1][1] += body
            continue
        lines.append([match.group("time"), body])
    return lines


def clean_trace(text: str) -> list[str]:
    """Clean log lines with ANSI codes, section markers, GitLab timestamps, and blank lines
    removed.

    Continuation chunks must be joined before stripping ANSI sequences; otherwise runner
    splits across codes like "\\x1b[0K" leave fragments ("\\x1b[0", "K", "KCleaning up
    project directory...").
    """
    text = "\n".join(body for _, body in logical_lines(text))
    text = ANSI_SEQUENCE.sub("", text)
    text = SECTION_MARK.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = BROKEN_SEQUENCE.sub("", text)
    return [line.rstrip() for line in text.split("\n") if line.strip()]


def log_tail(text: str, count: int = DEFAULT_LOG_LINES) -> list[str]:
    """Last count lines of the cleaned log; returns nothing when count <= 0."""
    if count <= 0:
        return []
    return clean_trace(text)[-count:]


def merge_readiness(mr) -> dict:
    """Determine MR merge readiness: ready / waiting / blocked plus an explanation.

    waiting is kept distinct from blocked so callers retry while GitLab recalculates status
    (checking). Draft status is checked first because a draft cannot be merged regardless of
    GitLab's status, and sets the draft flag so the merge step can offer the flag that
    removes the prefix.
    """
    if not mr:
        return {"state": "absent", "reason": "MR не найден"}
    if mr.get("state") == "merged":
        return {"state": "merged", "reason": "MR уже слит", "merge-commit": mr.get("merge_commit_sha")}
    if mr.get("state") == "closed":
        return {"state": "blocked", "reason": "MR закрыт без слияния"}
    detailed = (mr.get("detailed_merge_status") or "").strip()
    if mr_is_draft(mr):
        return {
            "state": "blocked",
            "reason": MERGE_BLOCKERS["draft_status"],
            "detailed": detailed or "draft",
            "draft": True,
        }
    if detailed in TRANSIENT_MERGE_STATUS:
        return {"state": "waiting", "reason": f"GitLab ещё считает статус ({detailed})", "detailed": detailed}
    if detailed == "mergeable":
        return {"state": "ready", "reason": "", "detailed": detailed}
    if not detailed:
        # Legacy GitLab without detailed_merge_status: fall back to merge_status.
        if mr.get("merge_status") == "can_be_merged" and not mr.get("has_conflicts"):
            return {"state": "ready", "reason": "", "detailed": "merge_status=can_be_merged"}
        return {"state": "blocked", "reason": "GitLab не сообщил статус готовности", "detailed": ""}
    return {
        "state": "blocked",
        "reason": MERGE_BLOCKERS.get(detailed, f"GitLab вернул статус {detailed}"),
        "detailed": detailed,
    }


def mr_list_card(mr) -> dict:
    """Compact MR card for mr-list."""
    if not mr:
        return {}
    author = mr.get("author") or {}
    return {
        "iid": mr.get("iid"),
        "title": mr.get("title"),
        "state": mr.get("state"),
        "draft": mr_is_draft(mr),
        "author": author.get("username") or author.get("name") or "",
        "source-branch": mr.get("source_branch") or "",
        "target-branch": mr.get("target_branch") or "",
        "updated-at": mr.get("updated_at") or "",
        "web-url": mr.get("web_url") or "",
    }


def mr_card(mr) -> dict:
    """Short MR summary for reporting."""
    if not mr:
        return {}
    pipeline = mr.get("head_pipeline") or {}
    return {
        "iid": mr.get("iid"),
        "title": mr.get("title"),
        "state": mr.get("state"),
        "draft": mr_is_draft(mr),
        "sha": mr.get("sha"),
        "detailed-merge-status": mr.get("detailed_merge_status"),
        "has-conflicts": mr.get("has_conflicts"),
        "merge-commit": mr.get("merge_commit_sha"),
        "url": mr.get("web_url"),
        "pipeline": {
            "id": pipeline.get("id"),
            "status": pipeline.get("status"),
            "sha": pipeline.get("sha"),
            "url": pipeline.get("web_url"),
        }
        if pipeline
        else None,
    }


def merged_by(mr) -> dict:
    """Who merged the MR and when: {"username", "name", "at"}, or an empty dict if unavailable.

    Checks merge_user then legacy merged_by; if neither is populated (common on older
    merges), returns an empty dict.
    """
    user = (mr or {}).get("merge_user") or (mr or {}).get("merged_by") or {}
    if not isinstance(user, dict) or not (user.get("username") or user.get("name")):
        return {}
    card = {"username": user.get("username") or "", "name": user.get("name") or ""}
    at = (mr or {}).get("merged_at") or ""
    return {**card, "at": at} if at else card


#: Prefix used by the tool to mark a new MR as draft.
DRAFT_PREFIX = "Draft:"

#: Draft prefixes recognized by the server: "[Draft]", "(Draft)", and "Draft:" at the start of
#: the title, case-insensitive and repeatable (Gitlab::Regex.merge_request_draft in GitLab 19).
#: The REST API (PUT /merge_requests/:iid) accepts no draft parameter, so draft status can only
#: be cleared by editing the title.
DRAFT_MARK = re.compile(r"\A\s*(?:\[draft\]|\(draft\)|draft:)+\s*", re.IGNORECASE)
#: Same regex plus legacy prefixes: "WIP:" stopped indicating draft in GitLab 14. Stripped only
#: when the server itself reports the MR as draft; on GitLab 19 it is ordinary title text and
#: left untouched.
LEGACY_DRAFT_MARK = re.compile(
    r"\A\s*(?:\[draft\]|\(draft\)|draft:|\[wip\]|\(wip\)|wip:)+\s*", re.IGNORECASE
)
#: Max consecutive draft prefixes stripped, matching the server limit (MAX_DRAFT_PREFIX_STRIPS).
DRAFT_STRIPS = 20


def is_draft(title: str) -> bool:
    """Does the title declare the MR a draft with a server-recognized prefix?"""
    return DRAFT_MARK.match(title or "") is not None


def draft_title(title: str) -> str:
    """Return the title with a draft prefix, without duplicating an existing one."""
    value = (title or "").strip()
    return value if is_draft(value) else f"{DRAFT_PREFIX} {value}".strip()


def ready_title(title: str, legacy: bool = False) -> str:
    """Strip leading draft prefixes from the title.

    Mirrors server stripping: repeats up to DRAFT_STRIPS times while the title changes (e.g.
    "Draft: [Draft] topic" -> "topic"). When legacy=True, also strips "WIP:" for MRs that
    the server reports as draft without a modern prefix.
    """
    mark = LEGACY_DRAFT_MARK if legacy else DRAFT_MARK
    value = title or ""
    for _ in range(DRAFT_STRIPS):
        stripped = mark.sub("", value, count=1)
        if stripped == value:
            break
        value = stripped
    return value.strip()


def mr_is_draft(mr) -> bool:
    """Return whether the MR is a draft according to the server, falling back to the title only
    when server fields are absent.

    Checks draft (and work_in_progress, deprecated in 19.0), then detailed_merge_status
    "draft_status", and finally the title prefix.
    """
    if not mr:
        return False
    for key in ("draft", "work_in_progress"):
        if isinstance(mr.get(key), bool):
            return mr[key]
    if (mr.get("detailed_merge_status") or "").strip() == "draft_status":
        return True
    return is_draft(mr.get("title") or "")


def undrafted_title(mr) -> str:
    """Compute the title that clears draft status on this MR, or "" if nothing needs stripping.

    Legacy prefixes ("WIP:") are stripped only when the server reports the MR as draft and
    no modern prefix is present.
    """
    if not mr_is_draft(mr):
        return ""
    actual = (mr.get("title") or "").strip()
    return ready_title(actual, legacy=not is_draft(actual))


def expected_title(issue_key: str, summary: str) -> str:
    """MR title, used by GitLab to link the MR to a Jira issue."""
    return f"{issue_key} {summary}".strip()


def title_matches(title: str, issue_key: str) -> bool:
    """Check whether the title starts with an issue key so GitLab links it to Jira.

    Any non-key separator after the key is valid (e.g. "WEB-175: topic" links just like
    "WEB-175 topic"), while a trailing letter, digit, or hyphen denotes a different key
    (WEB-1750, WEB-175-2).
    """
    key = (issue_key or "").strip()
    if not key:
        return False
    # In a draft MR, the key immediately follows the draft prefix (e.g. "Draft: WEB-1 topic" or
    # "[Draft] WEB-1 topic"), which GitLab links to Jira just like a non-draft title.
    value = ready_title(title or "")
    return re.match(r"\s*" + re.escape(key) + r"(?![A-Za-z0-9_-])", value) is not None


__all__ = [
    "ALLOW_KEYS",
    "accept",
    "account",
    "allowed_keys",
    "api",
    "branch",
    "branch_card",
    "clean_trace",
    "create_merge_request",
    "delete_branch",
    "draft_title",
    "expected_title",
    "explain",
    "find_job",
    "foreign_keys_refusal",
    "foreign_keys_warning",
    "is_draft",
    "jira_keys",
    "keys_place",
    "job",
    "job_artifact",
    "job_artifacts_archive",
    "job_card",
    "create_merge_request_discussion",
    "job_trace",
    "job_verdict",
    "latest_pipeline",
    "list_merge_requests",
    "log_tail",
    "merge_readiness",
    "merge_request",
    "merge_request_discussion",
    "merge_request_discussions",
    "merge_request_of",
    "merge_request_pipelines",
    "merge_requests",
    "mentioned_keys",
    "merged_by",
    "mr_card",
    "mr_is_draft",
    "mr_list_card",
    "mr_reviewer_ids",
    "mr_reviewers",
    "open_merge_requests",
    "paged",
    "parse_time",
    "pick_merge_request",
    "pipeline",
    "pipeline_card",
    "pipeline_fresh",
    "pipeline_jobs",
    "pipeline_jobs_listing",
    "pipeline_state",
    "pipelines_for_merge_request",
    "pipelines_for_sha",
    "project_card",
    "project_from_remote",
    "project_jobs",
    "project_packages",
    "project_path_from_repo",
    "project_pipelines",
    "project_registry_repositories",
    "project_triggers",
    "protected_branch",
    "push_closed_for_all",
    "push_events",
    "push_levels",
    "ready_title",
    "registry_repository_tags",
    "reply_merge_request_discussion",
    "repository_file",
    "repository_tree",
    "resolve_merge_request_discussion",
    "resolve_reviewers",
    "resolve_user",
    "server_message",
    "skip_ci_merge_message",
    "summarize_jobs",
    "target_pushes",
    "title_matches",
    "undrafted_title",
    "update_merge_request",
    "users_by_username",
]

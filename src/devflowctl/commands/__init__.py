"""Command declarations facade: core commands and discovered plugin commands."""

from __future__ import annotations

from .. import (
    brief,
    ciops,
    doctor,
    gitlabread,
    issueops,
    jira,
    mrdiscussions,
    mrget,
    mrready,
    mrupdate,
    pdoc,
    plugins,
    searchops,
)
from .. import profile as profiles
from .. import taskclose, taskstart
from .common import *  # noqa: F401, F403
from .common import _account_keys, _gitlab_options, _pipeline_options, _profile, _reading
from .confluence import *  # noqa: F401, F403
from .gitlab_ci import *  # noqa: F401, F403
from .gitlab_flow import *  # noqa: F401, F403
from .gitlab_read import *  # noqa: F401, F403
from .jira import *  # noqa: F401, F403
from .jira import _issue_client
from .system import *  # noqa: F401, F403

SPECS = [
    ISSUE_CREATE, ISSUE_UPDATE, ISSUE_GET, ISSUE_COMMENT, ISSUE_COMMENT_EDIT, DOC_NEW, TASK_CLOSE,
    ISSUE_ATTACH, ISSUE_LINK, ISSUE_UNLINK, ISSUE_TRANSITIONS, ISSUE_SEARCH, ISSUE_COMMENTS, MR_CREATE,
    MR_READY, MR_UPDATE, MR_GET, MR_DISCUSSIONS, MR_COMMENT, MR_DISCUSSION_RESOLVE, MR_LIST,
    TARGET_PUSH, WAIT, CI_JOBS, CI_TRACE, CI_ARTIFACT, REPO_FILE,
    REPO_TREE, CI_PIPELINES, CI_PACKAGES, CI_TRIGGERS, CI_REGISTRY,
    CI_RUN, CI_RETRY, CI_CANCEL, CI_PLAY, CI_VARS, CI_RUNNERS,
    CONFLUENCE_GET, CONFLUENCE_SEARCH, CONFLUENCE_VERSIONS, CONFLUENCE_TEMPLATE, CONFLUENCE_CHILDREN, CONFLUENCE_PUBLISH,
    CONFLUENCE_ATTACH, CONFLUENCE_TASKS, CONFLUENCE_COMMENTS, CONFLUENCE_COMMENT_RESOLVE,
    DOC_PULL, DOC_JOURNAL, DOC_CP, DOC_CHECK,
    DOCTOR, PROFILE_CMD, PLUGINS_CMD, SELF_UPDATE_CMD, MCP_CMD,
]


def specs(*, mcp_only: bool = False, include_plugins: bool = False) -> list:
    """Return declared command Specs; include_plugins appends discovered plugin commands."""
    core = [spec for spec in SPECS if not (mcp_only and spec.cli_only)]
    if not include_plugins:
        return core
    taken = {spec.name for spec in SPECS}
    extra = []
    found, _ = plugins.discover_commands()
    for entry in found:
        if entry.spec.name in taken:
            continue
        if mcp_only and getattr(entry.spec, "cli_only", False):
            continue
        taken.add(entry.spec.name)
        extra.append(entry.spec)
    return [*core, *extra]


__all__ = [
    "CI_ARTIFACT",
    "CI_CANCEL",
    "CI_JOBS",
    "CI_PACKAGES",
    "CI_PIPELINES",
    "CI_PLAY",
    "CI_REGISTRY",
    "CI_RETRY",
    "CI_RUN",
    "CI_RUNNERS",
    "CI_TRACE",
    "CI_TRIGGERS",
    "CI_VARS",
    "COMMON_KEYS",
    "CONFLUENCE_ATTACH",
    "CONFLUENCE_CHILDREN",
    "CONFLUENCE_COMMENTS",
    "CONFLUENCE_COMMENT_RESOLVE",
    "CONFLUENCE_GET",
    "CONFLUENCE_PUBLISH",
    "CONFLUENCE_SEARCH",
    "CONFLUENCE_TASKS",
    "CONFLUENCE_TEMPLATE",
    "CONFLUENCE_VERSIONS",
    "DOC_CHECK",
    "DOC_CP",
    "DOC_JOURNAL",
    "DOC_NEW",
    "DOC_PULL",
    "DOCTOR",
    "ISSUE_ATTACH",
    "ISSUE_COMMENT",
    "ISSUE_COMMENTS",
    "ISSUE_COMMENT_EDIT",
    "ISSUE_CREATE",
    "ISSUE_GET",
    "ISSUE_LINK",
    "ISSUE_SEARCH",
    "ISSUE_TRANSITIONS",
    "ISSUE_UNLINK",
    "ISSUE_UPDATE",
    "MCP_CMD",
    "MR_COMMENT",
    "MR_CREATE",
    "MR_DISCUSSIONS",
    "MR_DISCUSSION_RESOLVE",
    "MR_GET",
    "MR_LIST",
    "MR_READY",
    "MR_UPDATE",
    "Option",
    "PLUGINS_CMD",
    "PROFILE_CMD",
    "REPO_FILE",
    "REPO_TREE",
    "Runtime",
    "SELF_UPDATE_CMD",
    "SPECS",
    "Spec",
    "TARGET_PUSH",
    "TASK_CLOSE",
    "WAIT",
    "check_values",
    "credentials",
    "invoke",
    "listed",
    "specs",
    "suggest_parameter",
    "tls_choice",
]

---
title: "MCP server, plugins and library"
description: "Using devflowctl from AI coding agents over stdio MCP, extending profiles and commands through Python entry-point plugins, and calling the Python API."
sidebar:
  label: MCP and plugins
  order: 7
---

## MCP server

`devflowctl mcp` starts a built-in stdio MCP server compatible with `mcp` SDK `1.x` and `2.x`:

```bash
pip install "devflowctl[mcp]"
claude mcp add devflowctl -- devflowctl mcp
```

Pass `--profile <name-or-path>` to `devflowctl mcp` to pin a default profile for the server process, or pass `profile` per tool call.

### Compact output and safety model

- **Compact replies by default**: every MCP tool omits bulky raw payloads and returns the verdict, identifiers, counters and changed fields to keep agent context windows lean. Pass `full=true` on any tool call when you need the complete JSON report.
- **Dry-run by default**: mutating tools return an execution plan unless `apply=true` is passed; irreversible steps (merging an MR, closing an issue, overwriting another author's page) require `apply=true` and `force=true`.
- **Strict argument checking and structured errors**: unknown parameter names, invalid values and API failures return a structured JSON payload `{"ok": false, "error": ..., "hint": ...}` instead of opaque tool exceptions.
- **Background CLI for multi-minute waits**: tools that wait on CI pipelines (`task_close`, `mr_create` with `merge=true`, `target_push`, `wait`) cap in-process MCP wait budgets so the MCP client transport does not time out; launch `devflowctl` as a background shell command when waiting on long pipelines.

### Tools

| Tool | What it does |
|---|---|
| `issue_create` | Create a Jira issue or subtask (`parent`): resolve type by name, fill role-mapped and custom screen fields, normalize Markdown and set assignee. |
| `issue_update` | Update Jira summary, description, assignee or screen fields, or walk a multi-step status transition route. |
| `issue_get` | Read a Jira issue card: status, links, subtasks, attachments, remote links, custom fields, edit screen and description. |
| `issue_search` | Search Jira issues by JQL query with field selection and pagination. |
| `issue_comment` | Post a Jira comment with duplicate protection and rendered HTML verification. |
| `issue_comments` | Read comments of a Jira issue with author filter, ordering and limit. |
| `issue_comment_edit` | Read or update an existing Jira comment with author and `--base-text` checks. |
| `issue_attach` | Upload a file attachment to a Jira issue and verify its size on readback. |
| `issue_link` | Create a typed link between two Jira issues. |
| `issue_unlink` | Delete a link between two Jira issues. |
| `issue_transitions` | List available Jira status transitions and their required transition-screen fields. |
| `task_close` | End-to-end task closure across git, GitLab MR/CI and Jira workflow status. |
| `mr_create` | Create or reuse a GitLab merge request (draft or ready) with key and CI rule checks, optionally merging with `merge=true, force=true`. |
| `mr_list` | List GitLab project merge requests with state, author, reviewer, branch, search and draft filters. |
| `mr_ready` | Check whether one or more GitLab merge requests satisfy all server and CI conditions to merge right now. |
| `mr_update` | Update description or draft/ready state of an existing GitLab merge request. |
| `mr_get` | Read a GitLab merge request card (`mr` / `iid` / `mr_iid`): state, merge readiness, discussions and head pipeline. |
| `mr_discussions` | Read general and inline diff discussion threads on a GitLab merge request. |
| `mr_comment` | Open a general or inline diff discussion on a GitLab MR, or reply to a thread (with optional `resolve=true`). |
| `mr_discussion_resolve` | Resolve or reopen one or all open discussion threads on a GitLab MR. |
| `target_push` | Push a single-commit fast-forward update to the target branch once active MR pipelines finish. |
| `wait` | Wait for MR merge completion, target-branch unlock, MR head pipelines or a `--pipeline` ID (optional `out` writes the full UTF-8 JSON report). |
| `ci_pipelines` | List GitLab pipelines of a project or MR with branch, status, source and SHA filters. |
| `ci_jobs` | List jobs of a GitLab pipeline by pipeline ID, MR or branch (`failed_only` supported). |
| `ci_trace` | Read a GitLab CI job log: ANSI cleanup, tail/head, error blocks, regex search and section timings. |
| `ci_artifact` | Download a single file or the full artifact archive from a GitLab CI job. |
| `ci_run` | Start a new GitLab pipeline on a ref with optional CI variables (`KEY=VALUE` list or `{KEY: VALUE}` dict; dry-run by default). |
| `ci_retry` | Retry a failed or canceled GitLab CI job or pipeline (dry-run by default). |
| `ci_cancel` | Cancel a running GitLab CI pipeline or job (dry-run by default). |
| `ci_play` | Trigger a manual GitLab CI job with optional variables (`KEY=VALUE` list or `{KEY: VALUE}` dict; dry-run by default). |
| `ci_vars` | List GitLab project CI/CD variable metadata strictly without secret values. |
| `ci_runners` | List GitLab project runners with status, tag and paused filters. |
| `ci_packages` | List packages in the GitLab project Package Registry, inspect files, download, upload generic packages or delete. |
| `ci_registry` | List GitLab Container Registry repositories and image tags. |
| `ci_triggers` | List GitLab pipeline triggers with secret tokens masked. |
| `repo_file` | Read a text or binary file from any GitLab branch, tag or commit without a local clone. |
| `repo_tree` | List files and directories of a GitLab ref without a local clone. |
| `confluence_get` | Read a Confluence page in storage, text, Markdown or rendered HTML, or compute a version diff. |
| `confluence_search` | Search Confluence pages by CQL query or title, text and space filters. |
| `confluence_versions` | List Confluence page version history or export Storage XHTML of a historical version. |
| `confluence_template` | List Confluence space templates or export a template's Storage XHTML. |
| `confluence_children` | List direct child pages of a Confluence page. |
| `confluence_publish` | Create or update a Confluence page, or patch a single section from Markdown with base-version and ownership checks. |
| `confluence_attach` | List, upload or delete attachments on a Confluence page. |
| `confluence_tasks` | List and toggle native checklist tasks on a Confluence page. |
| `confluence_comments` | Read inline and footer comments with threaded replies on a Confluence page. |
| `confluence_comment_resolve` | Resolve or reopen inline review comments on a Confluence page. |
| `doc_new` | Create a Confluence project document from a space template or Markdown and link it to Jira. |
| `doc_pull` | Export a Confluence project document into numbered per-section Markdown files. |
| `doc_journal` | Append or update today's entry in the Confluence project work-log table. |
| `doc_cp` | Update approval checkpoint and stage status badges in a Confluence project document header. |
| `doc_check` | Validate section word budgets, typography, XHTML entities and attachments before publishing. |
| `doctor` | Compare configuration sources and credential variable presence (CLI vs MCP) without network calls or secret values. |

## Plugins

External packages extend devflowctl through standard `importlib.metadata` entry points without modifying the public package. Keep internal company profiles and stand-management commands in a small private package and install it into the same environment (`pipx inject devflowctl my-company-plugin`).

- **`devflowctl.profiles`**: registers one or more `ProfileEntry` objects (or a `Path` / callable returning them). Setting `default=True` makes that profile the automatic fallback when no `--profile`, `DEVFLOWCTL_PROFILE` or local `devflowctl.toml` is present.
- **`devflowctl.commands`**: registers one or more `Spec` declarations from `devflowctl.commands` (or a zero-argument callable returning them). Each `Spec` becomes a CLI subcommand and, unless `cli_only=True`, an MCP tool on `devflowctl mcp`.

```toml
# pyproject.toml of an internal plugin package
[project]
name = "acme-devflow"
version = "0.1.0"
dependencies = ["devflowctl>=0.1.0"]

[project.entry-points."devflowctl.profiles"]
acme = "acme_devflow:profile_entry"

[project.entry-points."devflowctl.commands"]
stand = "acme_devflow:STAND_SPEC"
```

```python
# acme_devflow/__init__.py
from pathlib import Path
from devflowctl.commands import Option, Spec
from devflowctl.plugins import ProfileEntry


def profile_entry() -> ProfileEntry:
    return ProfileEntry(
        name="acme",
        path=Path(__file__).parent / "acme.toml",
        default=True,
    )


def stand_status(runtime, /, *, env="staging"):
    runtime.say(f"checking {env} (surface={runtime.surface})")
    return {"ok": True, "env": env, "status": "healthy"}


STAND_SPEC = Spec(
    name="stand-status",
    help="Check internal test environment readiness",
    handler=stand_status,
    cli_only=True,
    arguments=[Option("--env", default="staging", help="target stand name")],
)
```

Handler return values must be JSON-serializable dictionaries. An integer `0..255` in `"exit-code"` controls the CLI exit status explicitly; otherwise `"ok": False` produces exit code `1` and `"ok": True` produces `0`. Never call `sys.exit()` inside a command handler because the same handler runs inside `devflowctl mcp`.

Inspect active plugins with `devflowctl plugins`, or bypass all plugins for a run with `DEVFLOWCTL_NO_PLUGINS=1`.

## Use as a library

```python
from devflowctl import gitlabread, profile, taskstart

contour = profile.load("devflowctl.toml")

issue = taskstart.issue_get("WEB-42", profile=contour)
print(issue["status"], issue["summary"])

jobs = gitlabread.ci_jobs(profile=contour, project="acme/web-portal", mr="128", failed_only=True)
for job in jobs.get("jobs", []):
    print(job["id"], job["name"], job["status"])
```

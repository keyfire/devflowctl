# Devflowctl

**English** · [Русский](https://github.com/keyfire/devflowctl/blob/main/README.ru.md)

**Documentation: [docs.keyfire.ru/devflowctl](https://docs.keyfire.ru/devflowctl/)**

A command-line tool, stdio MCP server and Python library for running software development tasks across **Jira Server / Data Center**, **GitLab** and **Confluence Server / Data Center** from one declarative engine.

devflowctl connects all three systems without hardcoding server URLs, custom-field IDs or workflow transition numbers in source code. Every environment is configured by a declarative TOML profile, credentials live exclusively in environment variables, mutating commands return a dry-run execution plan by default unless `--apply` is passed, irreversible actions require `--force`, and every write is confirmed by re-reading server state.

One engine, three surfaces: the `devflowctl` CLI for terminals and CI pipelines, `devflowctl mcp` for AI coding agents over stdio MCP, and the `devflowctl` Python package for custom scripts and entry-point plugins.

*devflowctl is an agent-safe CLI tool, MCP server and Python library for Jira, GitLab and Confluence development workflows: declarative TOML profiles, dry-run by default with post-write verification, end-to-end task closure, CI log analysis and section-level Confluence publishing.*

Development notes and updates (in Russian): the [1C × AI: engineering workshop](https://t.me/ceh_1c_ai) Telegram channel.

![How devflowctl is wired](https://raw.githubusercontent.com/keyfire/devflowctl/main/docs/architecture.png)

## Features

<!-- features:start -->

- **Declarative TOML profiles**: describe Jira, GitLab and Confluence addresses, credential variable names, role-mapped fields (`stage-field`, `document-field`, `estimate-field`), multi-step status workflows and per-project `[projects.<KEY>]` overrides in one TOML file without touching code.
- **Dry-run and verified writes**: mutating commands inspect live state and return an execution plan unless `--apply` is passed. Irreversible actions (merging a merge request, closing an issue, overwriting another author's page) require `--force`, and every mutation re-reads server state instead of trusting HTTP 200 alone.
- **Jira issues and workflows**: create, inspect and update issues, attach files, manage issue links, post and edit comments with duplicate and base-text checks, normalize Markdown into safe Jira Wiki Markup with rendered HTML verification, and walk multi-step status routes automatically.
- **GitLab merge requests and task closure**: `mr-create` and `task-close` check branch synchronization with the target branch, block stray foreign issue keys unless `--allow-keys` is given, evaluate `.gitlab-ci.yml` rules locally before waiting on a pipeline that will never appear, verify merge completion via `git merge-base --is-ancestor`, and advance the Jira issue to its target status.
- **CI and repository inspection**: list pipelines, jobs, package and container registry artifacts, inspect job logs (`ci-trace`) with error extraction, regex filtering and section timings, download job artifacts, and read repository files or trees without a local clone.
- **Confluence pages and project documents**: export and publish Confluence Storage XHTML or edit structured documents section by section in Markdown (`doc-pull`, `confluence-publish --section --from-md`, `doc-journal`, `doc-cp`, `doc-check`) while preserving `ac:task-id`, `ac:macro-id`, inline comments and sibling sections byte-for-byte.
- **MCP server**: `devflowctl mcp` exposes 53 tools over stdio with compact token-efficient responses by default (`full=true` returns the full JSON report) and strict parameter validation with typo suggestions.
- **Plugins**: external Python packages register internal profiles (`devflowctl.profiles`) and extra CLI/MCP commands (`devflowctl.commands`) via `importlib.metadata` entry points without modifying the public core.

<!-- features:end -->

## Installation

<!-- installation:start -->

```bash
pipx install devflowctl            # or: pip install devflowctl
pip install "devflowctl[mcp]"      # with the stdio MCP server
```

Requires Python 3.10 or newer. On Python 3.11+ the core CLI uses only the Python standard library (`tomli` is pulled automatically on Python 3.10); the optional `[mcp]` extra adds the `mcp` SDK (`1.x` or `2.x`).

To update an existing installation without touching injected plugins in the same `pipx` environment (or breaking locked files while an MCP server is open on Windows), use `devflowctl self-update`:

```bash
devflowctl self-update --check          # preview available version and live holders (--dry-run)
devflowctl self-update                  # unpack the latest wheel and verify import in a child process
devflowctl self-update --stop-holders   # stop devflowctl MCP servers first; use =all for running commands
devflowctl self-update --version 0.11.0 # install an explicit release
```

<!-- installation:end -->

## Configuration

<!-- configuration:start -->

devflowctl separates environment configuration from credentials:

1. **A declarative TOML profile** describes server addresses, custom-field roles, workflow status routes, document word budgets, per-project overrides and the **names** of environment variables holding credentials. A profile contains no secrets and can be committed to a repository or distributed as a Python plugin.
2. **Environment variables** hold the credentials themselves (tokens, logins and passwords). Reports and diagnostic commands print variable names and presence flags, never secret values.

### Profile resolution order

When a command runs, the active profile is selected from the first matching source:

1. Explicit `--profile <name-or-path>` CLI argument (or `profile` MCP parameter). A value ending in `.toml` or containing a path separator is read as a file path; otherwise it is looked up among plugin and built-in profile names.
2. `DEVFLOWCTL_PROFILE` environment variable (with fallback to `DEVFLOW_PROFILE`).
3. A local file found by walking upwards from the working directory (`--repo`): `devflowctl.toml`, `.devflowctl.toml`, `devflow.toml`, or `.devflow.toml`.
4. User-wide configuration file `profile.toml` inside `DEVFLOWCTL_CONFIG_DIR` (or `$XDG_CONFIG_HOME/devflowctl/profile.toml`, defaulting to `~/.config/devflowctl/profile.toml`).
5. A plugin profile registered via the `devflowctl.profiles` entry point with `default = True`.
6. Built-in starter template `example`.

Generate a complete annotated starter profile and verify what `devflowctl` resolves in your shell:

```bash
devflowctl profile --example > devflowctl.toml
devflowctl profile --issue WEB-42
devflowctl doctor
```

### TOML profile structure

```toml
name = "acme"
title = "Acme Engineering Contour"

[jira]
base = "https://issues.example.com/rest/api/2"
done-status = ["Done", "Closed"]
stage-field = "Target Milestone"
document-field = "Design Document"
estimate-field = "Original Estimate"
user-env = ["JIRA_USER"]
password-env = ["JIRA_PWD"]
# Optional Bearer Personal Access Token (takes precedence over Basic auth when present):
# token-env = ["JIRA_TOKEN"]

[jira.workflows."Standard Workflow"]
types = ["Task", "Bug"]
path = ["Open", "In Progress", "In Review", "Ready", "Done"]
resolution = "Done"

[gitlab]
base = "https://git.example.com/api/v4"
target = "main"
branch = "feature/{issue}"
token-env = ["GITLAB_TOKEN"]

[confluence]
base = "https://wiki.example.com/rest/api"
space = "ENG"
jira-server = "Acme Jira"
jira-server-id = "00000000-0000-0000-0000-000000000000"
user-env = ["CONFLUENCE_USER"]
password-env = ["CONFLUENCE_PWD"]
# token-env = ["CONFLUENCE_TOKEN"]

[net]
verify-tls = true
timeout = 20.0
no-proxy = false

[docs]
journal-section = "Work Log"
budgets = { "Summary" = 100, "Requirements" = 300, "Analysis" = 700 }
expand-budgets = { "Analysis" = 1900 }

[projects.WEB]
gitlab-project = "acme/web-portal"
target = "main"
branch = "feature/{issue}"
done-status = ["Done"]
workflow = "Standard Workflow"
confluence-space = "WEB"
```

Per-project `[projects.<KEY>]` tables are matched automatically by the Jira issue key prefix (`WEB-42` selects `[projects.WEB]`) and override contour defaults for GitLab project slug, target branch, branch naming template, target statuses, workflow route, required validator fields and Confluence space.

### Environment variables

| Variable | Purpose |
|---|---|
| `DEVFLOWCTL_PROFILE` | default profile name or path to a `.toml` file (`DEVFLOW_PROFILE` is also accepted as a compatibility alias) |
| `DEVFLOWCTL_CONFIG_DIR` | directory searched for user-wide `profile.toml`; falls back to `XDG_CONFIG_HOME` (`$XDG_CONFIG_HOME/devflowctl`) or `~/.config/devflowctl` |
| `DEVFLOWCTL_LANG` | language for CLI wrapper messages and `--help` (`ru` or `en`; `--lang` takes precedence) |
| `DEVFLOWCTL_NO_PLUGINS` | set to `1` / `true` to disable discovery of `devflowctl.profiles` and `devflowctl.commands` plugins |
| `DEVFLOWCTL_NO_PROXY` | set to `1` / `true` to bypass environment and OS HTTP proxies for all API requests (`DEVFLOW_NO_PROXY` is also accepted; `[net] no-proxy = true` configures the same per profile) |
| `JIRA_BASE` | optional override for `[jira] base` (custom variable names can be listed in `base-env`) |
| `JIRA_USER` | default variable read for the Jira Basic-auth login (`user-env`, or `--user`) |
| `JIRA_PWD` | default variable read for the Jira Basic-auth password (`password-env`, or `--password-env`); for Bearer PATs configure `token-env` |
| `GITLAB_BASE` | optional override for `[gitlab] base` (`base-env`) |
| `GITLAB_TOKEN` | default variable read for the GitLab Personal Access Token (`token-env`, or `--token-env`) |
| `CONFLUENCE_BASE` | optional override for `[confluence] base` (`base-env`) |
| `CONFLUENCE_USER` | default variable read for the Confluence Basic-auth login (`user-env`) |
| `CONFLUENCE_PWD` | default variable read for the Confluence Basic-auth password (`password-env`); for Bearer PATs configure `token-env` |
| `CONFLUENCE_FALLBACK_HOST` | optional fallback IP or host (`fallback-env`) retried automatically with an explicit `Host` header when a corporate proxy blocks the primary Confluence hostname |

### Diagnosing CLI vs MCP environments

AI editors often start MCP servers with a different environment variable set or working directory than your interactive shell. Run `devflowctl doctor` in the terminal and call the `doctor` MCP tool from your agent: both return a side-by-side report showing which profile was loaded and which credential variables are present or missing, without making network calls or exposing secret values.

<!-- configuration:end -->

## Quick start

<!-- quickstart:start -->

```bash
# save a starter TOML profile and inspect environment diagnostics
devflowctl profile --example > devflowctl.toml
devflowctl doctor

# inspect a Jira issue and preview a status update (dry-run by default)
devflowctl issue-get WEB-42
devflowctl issue-update --issue WEB-42 --status "In Progress"
devflowctl issue-update --issue WEB-42 --status "In Progress" --apply --force

# create or update a GitLab merge request and inspect CI jobs
devflowctl mr-create --issue WEB-42 --apply
devflowctl ci-jobs --mr 128
devflowctl ci-trace 90451 --errors

# pull a Confluence document into per-section Markdown, check budgets, publish one section
devflowctl doc-pull 200156 --dir ./doc-web-42
devflowctl doc-check ./doc-web-42/02-analysis.md
devflowctl confluence-publish --page 200156 --section "Analysis" --from-md ./doc-web-42/02-analysis.md --issue WEB-42 --apply

# preview and execute end-to-end task closure (branch -> MR -> CI -> merge -> Jira status)
devflowctl task-close --issue WEB-42
devflowctl task-close --issue WEB-42 --apply --force
```

Every command writes a JSON object to stdout (or a compact step summary when `--brief` is passed), while progress lines and warnings go to stderr. Add `--quiet` in any position to silence stderr progress, or `--out report.json` (`--report report.json`) to save the full UTF-8 JSON report regardless of exit code.

<!-- quickstart:end -->

## Language

<!-- language:start -->

CLI wrapper messages, argument errors and top-level `--help` descriptions support English and Russian (`--lang en` or `--lang ru`, or `DEVFLOWCTL_LANG=en`). JSON output keys are always language-neutral ASCII identifiers.

<!-- language:end -->

## MCP server

<!-- mcp:start -->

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

<!-- mcp:end -->

## Plugins

<!-- plugins:start -->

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

<!-- plugins:end -->

## Use as a library

<!-- library:start -->

```python
from devflowctl import gitlabread, profile, taskstart

contour = profile.load("devflowctl.toml")

issue = taskstart.issue_get("WEB-42", profile=contour)
print(issue["status"], issue["summary"])

jobs = gitlabread.ci_jobs(profile=contour, project="acme/web-portal", mr="128", failed_only=True)
for job in jobs.get("jobs", []):
    print(job["id"], job["name"], job["status"])
```

<!-- library:end -->

## Limitations and status

<!-- limitations:start -->

- **Target server editions**: Jira commands target **Jira Server / Data Center REST API v2** (Wiki Markup fields and rendered HTML verification), GitLab commands target **GitLab REST API v4**, and Confluence commands target **Confluence Server / Data Center REST API v1** (Confluence Storage XHTML). Atlassian Cloud v3 ADF documents are not targeted.
- **Git CLI for local repository checks**: commands that inspect local branches, ancestry or `.gitlab-ci.yml` in a working copy (`task-close`, `mr-create`, `target-push`) invoke `git` from `PATH`. Read-only API commands (`issue-*`, `ci-*`, `repo-file`, `repo-tree`, `confluence-*`) work without a local clone.
- **Long pipeline waits and MCP timeouts**: MCP clients typically enforce a 1–3 minute per-call timeout. Tools that wait for CI pipelines (`task_close`, `mr_create` with `merge=true`, `target_push`, `wait`) cap MCP waits automatically and recommend launching `devflowctl` as a background CLI command for multi-minute runs.

<!-- limitations:end -->

## Origin and legal notes

Written from scratch against the documented public REST APIs of Jira Server / Data Center, GitLab and Confluence Server / Data Center. [ORIGIN.md](ORIGIN.md) describes the engineering principles and clean-room guarantees. Third-party trademarks and non-affiliation notices are covered in [NOTICE](NOTICE).

## License

[MIT](LICENSE)

---
title: "Profiles and setup"
description: "Configuring Jira, GitLab and Confluence contours with TOML profiles, project overrides, environment variables and diagnostics."
sidebar:
  label: Profiles and setup
  order: 2
---

## Configuration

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

## Language

CLI wrapper messages, argument errors and top-level `--help` descriptions support English and Russian (`--lang en` or `--lang ru`, or `DEVFLOWCTL_LANG=en`). JSON output keys are always language-neutral ASCII identifiers.

---
title: "Devflowctl"
description: "CLI, MCP server and Python library for Jira, GitLab and Confluence workflows: declarative TOML profiles, dry-run by default with post-write verification, end-to-end task closure, CI inspection and section-level Confluence publishing."
sidebar:
  label: Home
  order: 1
---

A command-line tool, stdio MCP server and Python library for running software development tasks across **Jira Server / Data Center**, **GitLab** and **Confluence Server / Data Center** from one declarative engine.

devflowctl connects all three systems without hardcoding server addresses, project keys, custom-field identifiers or workflow transition numbers in source code. Every environment is described by a TOML profile, credentials are read exclusively from environment variables by name, mutating commands return an execution plan by default unless `--apply` is passed, irreversible steps require `--force`, and every write is confirmed by re-reading server state.

The same engine serves terminal users and CI pipelines via `devflowctl`, AI coding agents over stdio MCP via `devflowctl mcp`, and Python automation scripts via the `devflowctl` package.

Development notes and updates (in Russian): the [1C × AI: engineering workshop](https://t.me/ceh_1c_ai) Telegram channel.

![The CLI, the MCP server and the Python library share one engine configured by TOML profiles. Every write across Jira, GitLab and Confluence runs as a dry-run plan by default and is confirmed by re-reading state after apply](https://raw.githubusercontent.com/keyfire/devflowctl/main/docs/architecture.svg)

## Features

- **Declarative TOML profiles**: describe Jira, GitLab and Confluence addresses, credential variable names, role-mapped fields (`stage-field`, `document-field`, `estimate-field`), multi-step status workflows and per-project `[projects.<KEY>]` overrides in one TOML file without touching code.
- **Dry-run and verified writes**: mutating commands inspect live state and return an execution plan unless `--apply` is passed. Irreversible actions (merging a merge request, closing an issue, overwriting another author's page) require `--force`, and every mutation re-reads server state instead of trusting HTTP 200 alone.
- **Jira issues and workflows**: create, inspect and update issues, attach files, manage issue links, post and edit comments with duplicate and base-text checks, normalize Markdown into safe Jira Wiki Markup with rendered HTML verification, and walk multi-step status routes automatically.
- **GitLab merge requests and task closure**: `mr-create` and `task-close` check branch synchronization with the target branch, block stray foreign issue keys unless `--allow-keys` is given, evaluate `.gitlab-ci.yml` rules locally before waiting on a pipeline that will never appear, verify merge completion via `git merge-base --is-ancestor`, and advance the Jira issue to its target status.
- **CI and repository inspection**: list pipelines, jobs, package and container registry artifacts, inspect job logs (`ci-trace`) with error extraction, regex filtering and section timings, download job artifacts, and read repository files or trees without a local clone.
- **Confluence pages and project documents**: export and publish Confluence Storage XHTML or edit structured documents section by section in Markdown (`doc-pull`, `confluence-publish --section --from-md`, `doc-journal`, `doc-cp`, `doc-check`) while preserving `ac:task-id`, `ac:macro-id`, inline comments and sibling sections byte-for-byte.
- **MCP server**: `devflowctl mcp` exposes 53 tools over stdio with compact token-efficient responses by default (`full=true` returns the full JSON report) and strict parameter validation with typo suggestions.
- **Plugins**: external Python packages register internal profiles (`devflowctl.profiles`) and extra CLI/MCP commands (`devflowctl.commands`) via `importlib.metadata` entry points without modifying the public core.

## Installation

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

## Quick start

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

## Nearby

- **[Elemctl](https://docs.keyfire.ru/elemctl/)** – CLI, MCP server and Python library for managing applications and builds on the 1C:Element cloud platform through Console API v2.
- **[XBSL](https://docs.keyfire.ru/xbsl/)** – static analyzer, autofixer, LSP server and VS Code extension for the 1C:Element language.
- **[EDT-Bridge](https://docs.keyfire.ru/edt-bridge/)** – MCP bridge into 1C:Enterprise Development Tools (1C:EDT) for live metadata, BSL analysis and debugging.

## Limitations and status

- **Target server editions**: Jira commands target **Jira Server / Data Center REST API v2** (Wiki Markup fields and rendered HTML verification), GitLab commands target **GitLab REST API v4**, and Confluence commands target **Confluence Server / Data Center REST API v1** (Confluence Storage XHTML). Atlassian Cloud v3 ADF documents are not targeted.
- **Git CLI for local repository checks**: commands that inspect local branches, ancestry or `.gitlab-ci.yml` in a working copy (`task-close`, `mr-create`, `target-push`) invoke `git` from `PATH`. Read-only API commands (`issue-*`, `ci-*`, `repo-file`, `repo-tree`, `confluence-*`) work without a local clone.
- **Long pipeline waits and MCP timeouts**: MCP clients typically enforce a 1–3 minute per-call timeout. Tools that wait for CI pipelines (`task_close`, `mr_create` with `merge=true`, `target_push`, `wait`) cap MCP waits automatically and recommend launching `devflowctl` as a background CLI command for multi-minute runs.

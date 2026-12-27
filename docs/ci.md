---
title: "CI and repository inspection"
description: "Inspecting GitLab CI pipelines, job logs, section timings, artifacts, registries and repository files without a local clone."
sidebar:
  label: CI and repository
  order: 5
---

CI and repository commands work against **GitLab REST API v4** without requiring a local clone of the repository (`--project` / `-p <id-or-group/project>`). Pipeline control commands (`ci-run`, `ci-retry`, `ci-cancel`, `ci-play`) and package file deletion follow the same dry-run-by-default contract (`--apply` to execute).

## Commands

| Command | Purpose |
|---|---|
| `ci-pipelines` | List pipelines of a project (optionally positional `[PROJECT]`, `--project` or `-p`) or merge request (`--mr`) with branch (`--ref`), `--status`, `--source`, `--sha` and `--limit` / `--per-page` filters. |
| `ci-jobs` | List jobs of a pipeline selected positionally (`[PIPELINE]`), by `--pipeline` / `--pipeline-id`, `--mr` (its current head pipeline) or `--branch` (latest pipeline on that branch), with optional `--failed`. |
| `ci-trace` | Read and analyze a job log (positional `[JOB]`, `--job` / `--job-id`, or `--name`): stripped ANSI escape codes, `--tail` / `--head`, `--errors` extraction, `--grep` regex search with context lines and GitLab section timing breakdown (`--sections`). |
| `ci-artifact` | Download a single artifact file (positional `[PATH]` or `--path`) or the entire job artifact archive (`--archive`, `--out`), or list archive paths (`--list-paths`) with optional `--path-prefix` filtering; accepts `--job` or `--job-id`. |
| `ci-run` | Start a new pipeline on `--ref` with optional `--var KEY=VALUE` variables (dry-run by default, executes with `--apply`). |
| `ci-retry` | Retry a failed or canceled job (`--job` / `--job-id`) or pipeline (`--pipeline` / `--pipeline-id`) (dry-run by default). |
| `ci-cancel` | Cancel a running pipeline (`--pipeline` / `--pipeline-id`) or job (`--job` / `--job-id`) (dry-run by default). |
| `ci-play` | Trigger a `manual` job (`--job` / `--job-id`) with optional `--var KEY=VALUE` variables (dry-run by default). |
| `ci-vars` | List project CI/CD variable metadata (`key`, `protected`, `masked`, `environment-scope`) strictly without secret values. |
| `ci-runners` | List project runners with `--status`, `--tag` and `--paused` filters. |
| `ci-packages` | List packages in the project Package Registry, inspect package files (`--files`), download (`--download`), upload a file to the Generic Package Registry (`--upload`) or delete (`--delete-file`). |
| `ci-registry` | List Container Registry repositories of a project or inspect image tags of `--repository-id`. |
| `ci-triggers` | List configured pipeline triggers while redacting secret trigger tokens (`token-masked`). |
| `repo-file` | Read a text or binary file from any branch, tag or commit (`--ref` / `--branch`, `--path` / `--file` / `--file-path`, `--out` / `--output`), reporting UTF-8 validity, BOM presence and line-ending style (`lf`, `crlf`, `mixed`). |
| `repo-tree` | List files and directories at `--ref` / `--branch` and `--path` with pagination, optional `--grep` / `--match` filtering before truncation (`total-entries`) and safety caps for `--recursive`. |

## Investigating a failed CI job

Instead of downloading megabytes of raw ANSI logs into an AI agent's context window, narrow down the failure in two calls:

```bash
# 1. List failed jobs on the merge request's head pipeline
devflowctl ci-jobs --project acme/web-portal --mr 128 --failed-only

# 2. Extract error blocks and collapsible section timings from the failing job
devflowctl ci-trace --project acme/web-portal 90451 --errors --timings

# 3. Search for a specific stack-trace pattern with surrounding context
devflowctl ci-trace --project acme/web-portal 90451 --grep "AssertionError|Traceback" --context 4
```

`ci-trace` parses GitLab's `section_start` / `section_end` markers automatically so slow runner stages (image pull, cache restore, test execution, artifact upload) are visible as structured durations in seconds.

## Reading repository files without cloning

```bash
# Inspect directory layout on main
devflowctl repo-tree --project acme/web-portal --ref main --path src

# Read .gitlab-ci.yml directly into JSON (or write raw bytes to --out)
devflowctl repo-file --project acme/web-portal --ref main --path .gitlab-ci.yml
devflowctl repo-file --project acme/web-portal --ref v1.4.0 --path docs/diagram.png --out ./diagram.png
```

Text files larger than `--max-chars` or binary files require `--out <path>` so accidental binary payloads never corrupt terminal or MCP JSON responses.

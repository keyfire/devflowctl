---
title: "Changelog"
description: "What changed in devflowctl from release to release, grouped by day."
sidebar:
  label: Changelog
  order: 8
---

<!-- Assembled from CHANGELOG.md; rebuilt by python scripts/rebuild-docs.py. Do not edit by hand. -->

Notable changes to devflowctl, newest first. Entries are grouped by day; the versions released that
day are named in the heading. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## 2026-12-13 – 0.2.0

### Added

- **Unified parameter aliases across CLI and MCP commands, plus positional issue keys.** Commands
  now accept `--name` in `ci-packages`, `--pipeline-id` in `ci-jobs` and `ci-trace`, `--job-id`
  and `--match` in `ci-trace`, `--output` in `ci-artifact`, `--query` in `confluence-search`,
  `--body-file` and `--version-message` in `confluence-publish`, `--id` in `confluence-template`,
  and `--file` in `issue-comment`. Conflicting values fail before any network call, and
  `issue-comment` and `issue-update` also accept a positional issue key in the CLI.

- **Mapping input for CI variables in MCP.** `ci_run` and `ci_play` now accept either a list of
  `KEY=VALUE` strings or a key-value JSON object for `var` and `variables`, normalizing and
  validating keys before sending the request.

- **Cloneless merge request creation and repository-path hints.** `mr-create` and `mr_create` can
  now open a merge request without a local git checkout when `--project`, `--source` and
  `--target` are given and the branch already exists in GitLab. Passing a GitLab project path in
  `--repo` now fails early with a direct hint to use `--project`.

### Fixed

- **Post-merge pipeline tracking in `mr-create --merge`.** After merging, the command now pins
  target-branch pipeline polling to `merge_commit_sha` and keeps the first pipeline ID for that
  commit, so concurrent manual runs on the target branch no longer hijack the wait.

## 2026-12-12 – 0.1.0

### Added

- **Initial public release of `devflowctl`: CLI, stdio MCP server and Python library.** Connects
  Jira Server/Data Center, GitLab and Confluence Server/Data Center through declarative TOML
  profiles without hardcoded server addresses or workflow transition numbers.

- **Dry-run by default and post-write verification across all mutating commands.** Write operations
  return an execution plan unless `--apply` is passed, irreversible steps require `--force`, and
  every mutation re-reads server state instead of trusting HTTP status codes alone.

- **End-to-end task workflow, CI analysis and section-level Confluence publishing.** Includes
  `task-close`, `mr-create` with `.gitlab-ci.yml` rule evaluation, job log and timing inspection,
  bidirectional Markdown-to-Confluence Storage synchronization with inline-comment and task-ID
  preservation, and `devflowctl.profiles` / `devflowctl.commands` plugin entry points.

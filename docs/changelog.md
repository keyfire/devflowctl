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

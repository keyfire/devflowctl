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

## 2026-12-30 – 0.12.2

### Added

- **`--mr-iid` (`mr_iid`) alias in `mr-get` / `mr_get`.** Both CLI and MCP now accept `--mr-iid`
  (`mr_iid`) alongside `mr` and `--iid` (`iid`). Conflicting MR numbers fail before any network
  request, while matching values such as `!62` and `62` resolve to the same merge request.

- **Report path conflict checks for `--out` and `--report` in `wait`.** Passing `--out <path>`
  (or `out` in MCP) writes the full UTF-8 JSON report to disk. Combining `--out` with a different
  global `--report` path now stops before any API call instead of silently overwriting one flag
  with the other, while identical paths continue to work without error.

### Fixed

- **Targeted `git fetch` fallback when `.git/config` keeps a deleted remote branch.** If
  `git fetch origin --prune` fails because a configured remote branch no longer exists on the
  server, `vcs.fetch` now fetches the known target branch directly so `mr-create`, `task-close`,
  and `target-push` keep working. Network, authentication, and missing-target errors still fail
  as before.

## 2026-12-27 – 0.12.0

### Added

- **Parameter aliases for common GitLab, Confluence, and Jira commands.** `repo-file` now accepts
  `--file-path` (`file_path` in MCP) alongside `--path` and `--file`, `issue-search` accepts
  `--max-results` (`max_results`) for `--limit`, and `mr-create` accepts `--source-branch` and
  `--target-branch` for `--source` and `--target`. Confluence page commands without an existing
  `--id` flag (`confluence-get`, `confluence-children`, `confluence-comments`,
  `confluence-versions`, `confluence-tasks`, `confluence-attach`, and `confluence-publish`) also
  accept `--id` (`id`) for `--page`. Conflicting values fail before any network request.

- **Pending status when `wait` hits the 120-second MCP cap.** When a synchronous MCP `wait` call
  stops because of the 120-second safety cap with no failed jobs, the response now keeps
  `ok: true` and sets `pending: true`, `mcp-wait-capped: true`, and `mcp-wait-budget` at the top
  level, matching `mr-create` and `task-close`. Regular timeouts and pipelines with failed jobs
  continue to return `ok: false`.

### Fixed

- **Escaping bare square brackets in Jira Wiki Markup.** Plain-text bracket fragments such as
  `[7 -> 0]`, `[0..15]`, and `[WIP]` outside code blocks are now escaped so Jira Server does not
  render them as broken wiki links. Valid Jira links (`[label|url]`, `[http://...]`,
  `[https://...]`, `[mailto:...]`, `[~user]`, `[#anchor]`, `[^attachment]`, `[!...]`) and
  already-escaped brackets remain untouched.

## 2026-12-26 – 0.11.1

### Added

- **Group hints for hyphenated CLI commands.** Running a bare group prefix such as `devflowctl ci`,
  `devflowctl mr`, or `devflowctl doc` now lists the matching hyphenated commands in a localized
  hint instead of stopping at `invalid choice`. Space-separated calls such as
  `devflowctl ci artifact --help` and single-command groups such as `task` and `target` point
  directly to the exact command.

- **Cleanup hint when `mr-create` stops on `__pycache__/` or `*.pyc`.** When the working tree is
  dirty only because of Python cache files, `mr-create` keeps the safety refusal and adds a
  localized `hint` advising to remove `__pycache__/` or add it to `.gitignore`.

## 2026-12-24 – 0.11.0

### Added

- **Safe in-place updates with `devflowctl self-update`.** The new CLI command updates only the
  `devflowctl` wheel from PyPI without reinstalling the environment, so injected plugins stay
  intact. It reads the PEP 691 simple index and version pages, renames the current package before
  unpacking with automatic rollback if a fresh child import fails, stops `devflowctl mcp` servers
  with `--stop-holders` (or running commands too with `--stop-holders=all`), and previews updates
  and holders via `--check` or `--dry-run`.

- **Automatic detection of compound branches in `task-close`.** When `--branch` is omitted,
  `task-close` now reuses the current `HEAD` branch of `--repo` whenever it contains the `--issue`
  key as a bounded token, including multi-issue branches such as `bugfix/WEB-10-WEB-11`. Partial
  prefixes, foreign project prefixes, and detached `HEAD` still fall back to the project template,
  and an explicit `--branch` always takes precedence.

- **Jira subtask creation with `--parent`.** `issue-create` and MCP `issue_create` now accept
  `--parent` (`parent`) to create subtasks under an existing issue. The command validates the key
  format up front, checks that the selected issue type supports subtasks in Jira metadata, sends
  the `issuelink` parent field, and reads the created issue back to confirm the link.

- **Better parameter hints for polling intervals and Confluence options.** Passing `--interval`
  or `interval` to `wait` and other polling commands now suggests `--poll` (`poll`) instead of
  `--insecure`. Unrecognized `id` in `confluence-get` now suggests `--page-id` (`page_id`), and
  `version_comment` in `confluence-publish` suggests `--version-message` (`version_message`).

### Fixed

- **Global `--json` and `--brief` flags colliding with local `--output`.** Using `--json` or
  `--brief` together with `ci-artifact`, `repo-file`, or `confluence-get` previously overwrote the
  local `output` alias destination and failed with a conflicting path error. Global output format
  flags now use a separate parser destination, so `--out`, `--output`, and `--json` work in any
  order.

## 2026-12-22 – 0.9.0

### Added

- **Common parameter aliases in `confluence-get`, `repo-file`, and `ci-pipelines`.**
  `confluence-get` and `repo-file` now accept `--output` (`output` in MCP) as an alias for
  `--out`, `repo-file` accepts `--file` (`file` in MCP) as an alias for `--path`, and
  `ci-pipelines` accepts `--per-page` (`per_page` in MCP) as an alias for `--limit`. Conflicting
  values fail before any network request.

- **Semantic "did you mean" hints in MCP and CLI errors.** MCP argument validation now checks
  common semantic synonyms (`artifact_path -> path`, `output_path -> out`, `file -> path`,
  `per_page -> limit`) before string-distance matching. CLI `argparse` errors also suggest joined
  subcommands (such as `confluence get` -> `confluence-get`) and close or semantic flags.

- **Top-level `pending` status when `mr-create` or `task-close` hits the MCP wait cap.** When a
  synchronous MCP call creates a merge request and stops waiting for a running pipeline only
  because of the 120-second MCP cap, the reply now keeps `ok: true` and sets `pending: true` and
  `mcp-wait-capped: true` alongside `stopped-at` and the resume command in `next`. Expiring the
  explicit `--pipeline-timeout` or hitting failed jobs still returns `ok: false`.

- **Non-blocking warning for `--message` on new Confluence pages.** Passing `--message` to
  `confluence-publish` without `--page` no longer fails before creating the page. Because the
  Confluence API accepts version comments only on updates, the command omits `version.message` on
  creation, reports `version-message-ignored` in JSON, and prints a warning in CLI output.

### Fixed

- **Preserving Jira `#` numbered lists around nested bullets and code blocks.** Jira markup
  conversion now keeps `# ` lines as numbered lists when followed by nested `**` / `***`
  bullets, indented Markdown sub-lists, or `{code}` / `{noformat}` and fenced code blocks instead
  of turning those lines into `h1.` headings.

- **Localized reference field values in `issue-create` and `issue-update`.** Jira Server and Data
  Center list localized names in `createmeta` and `editmeta` `allowedValues` for fields such as
  `priority`, while rejecting those localized names in `{"name": ...}` payloads on write. Both
  commands now send `{"id": ...}` whenever `allowedValues` provides an ID, and accept values
  either by name or by ID while preserving read-back verification.

## 2026-12-21 – 0.7.0

### Added

- **Short `-p` flag for `--project` and optional positional arguments in `ci-trace` and `ci-artifact`.**
  Every CLI command that accepts `--project` now accepts `-p` as its short alias. `ci-trace` also
  accepts an optional positional job ID `[JOB]`, and `ci-artifact` accepts an optional positional
  artifact path `[PATH]`. Passing conflicting positional and named flags fails before any network
  request, while MCP tool schemas stay unchanged.

- **Actionable hint on word-budget refusals in `confluence-publish`.** When `confluence-publish` or
  MCP `confluence_publish` rejects a page over a section word budget, the reply now includes a
  localized `hint` field in JSON and prints the hint in CLI text output. It explains that `--force`
  does not bypass word-budget checks and recommends tightening the section, moving details into an
  `expand` block, or raising the limit with `--budget`.

## 2026-12-19 – 0.6.0

### Added

- **Automatic worktree lookup in `mr-create` and `task-close`.** When you run either command from
  a checkout on another branch without pinning `--repo`, devflowctl checks `git worktree list` and
  switches to the linked worktree already checked out on the target branch. If `--repo` points to a
  different checkout while that branch is open in another worktree, the error now suggests retrying
  with that worktree path instead of a failing `git worktree add` command.

- **Explicit `--remove-source-branch` and `--keep-source-branch` flags.** Both `mr-create` and
  `task-close` now accept `--remove-source-branch` to confirm the default deletion behavior and
  `--keep-source-branch` to preserve the branch on creation and merge, skipping post-merge branch
  cleanup. Passing both flags fails immediately before any network call.

### Fixed

- **Word-budget counting in sliced Confluence sections.** `confluence-publish` now balances open
  wrapper tags when slicing storage markup into per-section fragments, preventing XML parse errors
  on pages whose headings sit inside layout or macro wrappers.

## 2026-12-18 – 0.5.0

### Added

- **Reading Jira issue comments with `issue-comments` and `issue-get --comments`.** The new
  `issue-comments` command and MCP tool `issue_comments` collect all comment pages automatically,
  filter by author login or display name, support `asc` and `desc` ordering with `--limit`, and
  trim long comment bodies in compact MCP responses unless `--body` is set. `issue-get --comments`
  includes the same comment list directly in the issue card.

- **Tree filtering in `repo-tree` with `--grep` and `--match`.** Filter repository entries by
  case-insensitive substring or regular expression against `path` and `name` before applying
  `--max-entries` truncation. The response reports `total-entries` alongside the matched `entries`,
  and invalid patterns fail before any network call.

- **Consistent `--branch` and `--save` flag aliases.** `repo-file` and `repo-tree` now accept
  `--branch` alongside `--ref`, `mr-create` accepts `--branch` alongside `--source`, and
  `confluence-get` accepts `--save` alongside `--out` in both CLI and MCP. Passing two different
  values fails immediately before contacting the server.

### Fixed

- **Clearer diagnostics in `issue-link` and `issue-update`.** When `issue-link` receives an
  unknown or ambiguous link type, the error message and `available-types` field now list the
  server's link types with names, IDs, inward and outward labels. When Jira rejects a transition in
  `issue-update` over an off-screen required field, the command resolves its readable name, allowed
  values and edit hint from `editmeta` or `/field`.

- **Cloneless `mr-create` without `--target` and clearer stop reasons.** Running `mr-create` from
  an unrelated git checkout with explicit `--project` and `--source` now switches to cloneless mode
  even when `--target` is omitted, reading the default branch from GitLab. Blocked step events now
  print the stop reason on the same line in stderr logs.

## 2026-12-16 – 0.4.0

### Added

- **Unified `--pipeline-id` and `--job-id` aliases across all CI commands and `wait`.** CLI flags
  and MCP parameters `pipeline_id` and `job_id` now work everywhere alongside `pipeline` and `job`:
  in `ci-cancel`, `ci-retry`, `ci-play`, `ci-artifact` and `wait`, matching `ci-jobs` and
  `ci-trace`. Passing two different values fails before any network call.

- **Prefix filtering in `ci-artifact --list-paths`.** Pass `--path-prefix` in the CLI or
  `path_prefix` in MCP to narrow large artifact archives before truncation. Backslashes are
  normalized to `/`, leading slashes are stripped, matching stays case-sensitive like ZIP entries,
  and the report includes `total-paths` alongside the filtered `paths` and `path-prefix`.

- **Optional positional arguments in `ci-jobs` and `ci-pipelines`.** The CLI now accepts
  `devflowctl ci-jobs [PIPELINE]` and `devflowctl ci-pipelines [PROJECT]` in addition to named
  flags. Passing both a positional argument and the corresponding flag fails immediately before any
  network call, while MCP tool schemas stay unchanged.

## 2026-12-15 – 0.3.1

### Fixed

- **`mr_update` without a title in MCP and CLI.** Leaving `title` omitted now passes `None` instead
  of an empty string, so marking a draft merge request ready, assigning reviewers, or replacing the
  description works without specifying a new title. Passing an explicit empty or whitespace-only
  `--title` still fails before any request.

- **Cloneless `mr-create` from an unrelated git checkout.** When `--project`, `--source`, and
  `--target` are given without `--repo` and the current directory belongs to a different GitLab
  project or server, `mr-create` now switches to cloneless mode automatically and notes why. When
  `--repo` is passed explicitly for a mismatched project and the branch is missing, the refusal
  calls out the mismatch.

## 2026-12-14 – 0.3.0

### Added

- **Generic Package Registry uploads in `ci-packages`.** Pass `--upload` with `--package-name`,
  `--package-version`, `--file` and optional `--remote-name` from the CLI or `ci_packages` in MCP.
  Without `--apply`, the command plans the upload and computes the file size and SHA-256 without
  calling GitLab; with `--apply`, it uploads the file and re-reads the package registry to confirm
  the stored entry.

- **Allowed-value previews for reference fields in `issue-create`.** Dry-run plans now include the
  last 10 allowed values from Jira `createmeta` for reference fields passed in `--fields` or marked
  required. When Jira rejects issue creation with HTTP 400 on a reference field such as `versions`,
  the error message and report include those allowed values too.

### Fixed

- **Structured JSON error responses across MCP tools.** Expected validation errors, API refusals,
  `SystemExit`, `ValueError` and `RuntimeError` failures in `devflowctl mcp` now return
  `{"ok": false, "error": ..., "hint": ...}` in the tool response body instead of failing with a
  bare `Error executing tool` exception.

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

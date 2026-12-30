---
title: "GitLab workflow"
description: "Merge requests, review discussions, .gitlab-ci.yml rule evaluation, target-branch pushes and end-to-end task closure in GitLab."
sidebar:
  label: GitLab workflow
  order: 4
---

devflowctl orchestrates **GitLab REST API v4** (`/api/v4`) together with your local `git` working tree so merge requests, code-review discussions and task closures follow deterministic guardrails. Every CLI command accepting `--project` also accepts `-p` as its short alias.

## Commands

| Command | Purpose |
|---|---|
| `task-close` | End-to-end task closure: verify branch sync and clean tree (without `--branch`, reuses the current `HEAD` branch of `--repo` when it contains the `--issue` key as a bounded token, including compound branches such as `bugfix/WEB-10-WEB-11`) -> push branch -> create/reuse merge request -> evaluate CI rules and wait for head pipeline -> merge -> confirm ancestry -> transition Jira issue. |
| `mr-create` | Create or reuse a merge request for the source branch (`--source` / `--branch` / `--source-branch`, `--target` / `--target-branch`, draft or ready, `--reviewer`, `--skip-ci`, `--remove-source-branch` / `--keep-source-branch`; resolves an existing linked worktree automatically when `--repo` is omitted, and works without a local clone when `--project` and `--source` are explicit, resolving the target branch automatically from GitLab when `--target` is omitted from an unrelated repo), validate issue keys and `.gitlab-ci.yml` rules, and optionally wait and merge when `--merge --force` is passed. |
| `mr-list` | List project merge requests with state, author, reviewer, source/target branch, search and draft filters. |
| `mr-get` | Read merge request state, draft flag, conflict status, discussion counters and head pipeline summary (`mr` / `--mr` / `--iid` / `--mr-iid`). |
| `mr-update` | Update title (`--title`), description (`--description` or `--description-file`), reviewer (`--reviewer`) or toggle `--draft` / `--ready` on an existing merge request. |
| `mr-ready` | Check whether one or more merge requests (`485`, `485,486` or repeated) satisfy every server and pipeline condition to merge right now. |
| `mr-discussions` | List general and inline diff discussion threads on a merge request with open/resolved filters and line coordinates. |
| `mr-comment` | Open a general or inline diff discussion (`--new-path`, `--new-line`, `--old-path`, `--old-line`), or reply to `--discussion` (optionally resolving it with `--resolve`). |
| `mr-discussion-resolve` | Resolve or reopen (`--reopen`) a single discussion thread (`--discussion`) or all open threads (`--all-open`) on a merge request. |
| `target-push` | Push a single-commit fast-forward update to the target branch only after active merge request pipelines finish so running jobs are not invalidated. |
| `wait` | Wait for merge request completion, target-branch unlock, head pipeline completion or an explicit `--pipeline` ID with wall-clock sleep compensation, optionally writing the full UTF-8 JSON report via `--out` (rejects conflicting `--out` and `--report` paths) and returning `ok: true` with `pending: true` when a synchronous MCP call hits the 120-second wait cap with no failed jobs. |

## Guardrails before merge

### Foreign issue-key detection

GitLab automatically cross-links every Jira issue key mentioned in commit messages, merge request titles or descriptions. Before pushing or opening a merge request, `mr-create` and `task-close` scan the branch's commit range (`target..source`), title and description for issue keys belonging to other tasks and stop with a clear list unless those keys are explicitly approved with `--allow-keys OTHER-12`.

### Local `.gitlab-ci.yml` rule evaluation

Waiting 45 minutes for a merge request pipeline when no job matches `rules:` wastes agent and CI time. Before entering the pipeline wait loop, devflowctl evaluates the repository's `.gitlab-ci.yml` against the merge request context (changed files, source/target branch names, `CI_PIPELINE_SOURCE="merge_request_event"`). If the configuration produces zero merge-request jobs (or CI is disabled on the project), devflowctl records the exact reason in the step report instead of hanging on a missing pipeline.

### Verified merge ancestry

GitLab's merge endpoint can return `200 OK` while an asynchronous merge fails seconds later due to a race on the target branch. After requesting a merge, devflowctl fetches the remote target branch and runs `git merge-base --is-ancestor <branch-sha> <target-sha>` (plus remote branch deletion cleanup when requested) before advancing the Jira issue.

## Example workflow

```bash
# 1. Preview what task-close will do (no network writes, no git push)
devflowctl task-close --issue WEB-42

# 2. Open or update a draft MR first while code review is in progress
devflowctl mr-create --issue WEB-42 --draft --description-file ./mr.md --apply

# 3. Inspect review comments and reply to an inline thread
devflowctl mr-discussions --mr 128 --open-only
devflowctl mr-comment --mr 128 --discussion 9f3a... --body "Fixed in e41b2c0." --resolve --apply

# 4. Run full verified closure once ready
devflowctl task-close --issue WEB-42 --apply --force
```

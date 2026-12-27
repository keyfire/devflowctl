---
title: "Jira issues and workflows"
description: "Creating, inspecting, linking and transitioning Jira Server / Data Center issues with role-mapped fields, Markdown normalization and post-write verification."
sidebar:
  label: Jira
  order: 3
---

devflowctl communicates with **Jira Server / Data Center REST API v2** (`/rest/api/2`). Mutating commands run as dry-run plans by default and apply changes only when `--apply` is passed; irreversible status transitions additionally require `--force`.

## Commands

| Command | Purpose |
|---|---|
| `issue-get` | Read an issue card: status, assignee, links, subtasks, comments (`--comments`), attachments (and `--download-attachments`), remote Confluence/GitLab links, custom fields, edit screen (`--editmeta`) and description. |
| `issue-search` | Search Jira issues by JQL query (`--jql`, `--limit` / `--max-results`, `--start`, `--fields`). |
| `issue-create` | Create an issue or subtask (`--parent`): resolve issue type by name, fill role-mapped fields (`--stage`, `--document`, `--estimate`) and arbitrary `--fields "Name=Value"` screen fields, normalize Markdown description and assign the issue. |
| `issue-update` | Update summary, description, assignee (`--assignee` or `--unassign`) or screen fields, or walk the configured status transition route (`--status`, `--transition`, `--resolution`). |
| `issue-transitions` | List currently available transitions from the server together with required transition-screen fields and allowed values. |
| `issue-comment` | Post a comment from `--body` or `--body-file`, skipping duplicates when an identical comment is already the latest entry and verifying rendered HTML. |
| `issue-comments` | Read issue comments (`--author`, `--limit`, `--order asc\|desc`, `--body`, `--out`) with automatic pagination and compact MCP output. |
| `issue-comment-edit` | Read or update an existing comment by `--comment-id` with author ownership check and optional `--base-text` optimistic lock. |
| `issue-attach` | Upload a file attachment to an issue (`--file`) and verify its presence and byte size on readback. |
| `issue-link` | Create a typed link between two issues (`--from`, `--to`, `--type`), listing available Jira link types on unknown or ambiguous names. |
| `issue-unlink` | Remove a link between two issues (`--from`, `--to`, optional `--type`). |

## Role-mapped fields and screen discovery

Different Jira installations name their milestone, design-document and estimate fields differently. Instead of hardcoding `customfield_*` identifiers in scripts, map them once in your TOML profile:

```toml
[jira]
stage-field = "Target Milestone"
document-field = "Design Document"
estimate-field = "Original Estimate"
```

Then use semantic flags across all projects:

```bash
devflowctl issue-create --project WEB --type Task \
  --summary "Add batch export endpoint" \
  --stage "2026.4" --estimate 4h \
  --description-file ./task.md --apply
```

For any other field on the create, edit or transition screen, pass `--fields "Component=Backend&Priority=High"` (or repeat `--fields`). Multi-value list fields accept `&` or comma-separated allowed values while preserving literal commas inside option names that contain a comma.

## Creating subtasks

Pass `--parent <KEY>` (or `parent` in MCP, or `--fields "parent=<KEY>"`) to create a subtask under an existing parent issue:

```bash
devflowctl issue-create --project WEB --type Sub-task \
  --parent WEB-42 --summary "Fix pagination offset" \
  --description-file ./subtask.md --apply
```

Before sending `POST /rest/api/2/issue`, devflowctl normalizes and validates the parent key format (`PROJ-123`) and checks `/issue/createmeta`: subtask types (`subtask: true`) require a parent key, non-subtask types without a `parent` field on the create screen reject `--parent`, and conflicting values between `--parent` and `--fields "parent=..."` fail early. After creation, readback verifies `created.parent.key` matches the requested parent.

## Markdown to Jira Wiki Markup safety

Jira Server 8 uses `atlassian-wiki-renderer`, where raw Markdown backticks, bare `{id}` placeholders, `--flag` inside `{{...}}` or unsupported `{code:lang}` names corrupt formatting or produce `<span class="error">` blocks.

Before writing descriptions or comments, devflowctl automatically normalizes Markdown and mixed Markdown/Jira text into safe Jira Wiki Markup (escaping `{...}`, bare non-link `[...]` fragments outside code, `--` and `[0]` inside `{{...}}`, and mapping code-fence languages) and inspects `renderedFields` / `renderedBody` returned by Jira to flag any renderer error block. Pass `--raw` only when you need to send unnormalized text verbatim.

## Multi-step workflow transitions

When a project requires walking several intermediate statuses (for example `Open -> In Progress -> In Review -> Ready -> Done`), declare the route under `[jira.workflows."..."]` in the profile. `issue-update --status Done --apply --force` (and `task-close`) computes the remaining path from the issue's current status, fills transition-screen resolutions or required fields at the appropriate hop, and re-reads the issue after every step to confirm the status actually changed.

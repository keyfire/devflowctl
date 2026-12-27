---
title: "Confluence pages and project documents"
description: "Reading, publishing and editing Confluence Server / Data Center pages section by section in Markdown while preserving inline comments, task IDs and macro IDs."
sidebar:
  label: Confluence
  order: 6
---

devflowctl works with **Confluence Server / Data Center REST API v1** (`/rest/api`). It provides both raw Storage XHTML page commands (`confluence-*`) and structured Markdown project-document commands (`doc-*`) designed so AI agents and developers never corrupt sibling sections, inline review comments or checklist task identifiers.

## Page commands

| Command | Purpose |
|---|---|
| `confluence-get` | Read a page in `storage`, `text`, `markdown` (`--format`) or rendered HTML (`--view`), inspect a historical `--version`, compute a unified diff against `--diff-version`, or save output via `--out` / `--save` / `--output`. |
| `confluence-search` | Search pages by CQL (`--cql`) or `--title`, `--text` and `--space` filters. |
| `confluence-versions` | List page version history or export Storage XHTML of a historical `--version`. |
| `confluence-template` | List templates of a Confluence space or export a template's Storage XHTML. |
| `confluence-children` | List direct child pages under a parent page (`--page` / `--page-id` / `--id`, also accepted by `confluence-get`, `confluence-versions`, `confluence-publish`, `confluence-attach`, `confluence-tasks`, and `confluence-comments`). |
| `confluence-publish` | Create or update a page from Storage XHTML or Markdown (`--from-md`), or patch a single `--section` in place with `--base-version` optimistic locking and ownership verification. |
| `confluence-attach` | List, upload (`--file`), download (`--download`, `--download-all`) or delete (`--delete`) file attachments on a page. |
| `confluence-tasks` | List and toggle (`--complete`, `--incomplete`) native Confluence checklist tasks by `ac:task-id`. |
| `confluence-comments` | Read inline and footer comments together with threaded replies and highlighted selection text. |
| `confluence-comment-resolve` | Resolve or reopen (`--reopen`) inline review comments (`--comment-id` or `--all-open`). |

## Structured project-document commands

| Command | Purpose |
|---|---|
| `doc-new` | Create a project document from a Confluence space template or Markdown file, populate header metadata and link the page back to the Jira issue (`document-field` and remote link). |
| `doc-pull` | Export a Confluence page into numbered per-section Markdown files (`01-summary.md`, `02-analysis.md`, ...) plus `manifest.json` and `base.xml`. |
| `doc-journal` | Append or update today's row in the document's work-log table without touching content sections. |
| `doc-cp` | Update approval checkpoint status (`--cp 1..4`, `--status`, `--attempts`, `--date`) and stage badges in the document header while keeping all `ac:task-id` and `ac:macro-id` attributes intact. |
| `doc-check` | Offline and online pre-publish validator: checks section word budgets (`[docs] budgets` and `expand-budgets`), typography, named HTML entities invalid in Confluence XHTML and missing image attachments. |

## Section-level Markdown workflow

Editing an entire 60 KB Confluence Storage XML document in one pass risks dropping `<ac:inline-comment-marker>` spans, resetting `<ac:task-id>` counters or breaking macros in untouched sections. Use the section-level cycle instead:

```bash
# 1. Pull the live document into per-section Markdown files
devflowctl doc-pull 200156 --dir ./doc-web-42

# 2. Edit ./doc-web-42/03-analysis.md locally, then validate budgets and XHTML safety
devflowctl doc-check ./doc-web-42/03-analysis.md

# 3. Preview and publish only the modified section (or pass --from-md ./doc-web-42 to patch changed files only)
devflowctl confluence-publish --page 200156 --section "Analysis" \
  --from-md ./doc-web-42/03-analysis.md --issue WEB-42 --apply

# 4. Record progress in the work log and mark checkpoint CP1 passed
devflowctl doc-journal 200156 --text "Completed architecture review." --issue WEB-42 --apply
devflowctl doc-cp 200156 --cp 1 --status PASSED --attempts +1 --issue WEB-42 --apply
```

### Supported Markdown dialect extensions

- **Status badges (lozenges)**: `{status:READY|Green}`
- **Jira issue macros**: `{jira:WEB-42}`
- **PlantUML diagrams**: fenced ` ```plantuml ... ``` ` blocks
- **Collapsible blocks**: `:::expand Details title` ... `:::` (counted separately against `expand-budgets`)
- **User mentions and page links**: `@alice`, `[page:SPACE:Page Title|Label]`
- **Checklists**: `- [ ]` / `- [x]` (existing `ac:task-id` numbers are matched and preserved on update)

### Page ownership and optimistic locking

When updating an existing page, devflowctl checks `--base-version` against the current server version to prevent lost updates. Writing to a page authored by another user (and not linked to `--issue`) is refused unless `--force` is explicitly provided. Note that `--force` does not bypass section word-budget checks: when a section exceeds its budget, `confluence-publish` and MCP `confluence_publish` return a `hint` explaining how to tighten the text, move details into an `expand` block, or raise the limit via `--budget "Section=N"` (`budget` in MCP).

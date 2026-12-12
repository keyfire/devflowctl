# Origin

devflowctl is an independent, **clean-room** implementation written from scratch.

## What it is built from

- the **publicly documented REST APIs** of:
  - Atlassian Jira Server / Data Center (REST API v2),
  - GitLab (REST API v4),
  - Atlassian Confluence Server / Data Center (REST API v1 and Storage XHTML format);
- the **git command-line interface**; and
- the **Python standard library** (with `tomli` on Python 3.10, and the MIT-licensed `mcp` SDK for the optional MCP server extra).

No proprietary SDKs, internal APIs or third-party client libraries were copied or ported.

## Excluded materials

- **No third-party source code.** Nothing was copied from any external repository.
- **No secrets and no ties to private infrastructure.** Environment addresses, project keys, target branches and field names are supplied at runtime through user-authored TOML profiles (`devflowctl.toml`), while tokens and passwords are read exclusively from environment variables named in the profile.

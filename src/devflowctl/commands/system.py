"""System and diagnostic commands: doctor, profile, plugins, mcp."""

from __future__ import annotations

from .. import doctor, i18n, plugins, selfupdate
from .. import profile as profiles
from .common import (
    PROFILE_HELP,
    Option,
    Spec,
    _profile,
    credentials,
    tls_choice,
)


def doctor_show(
    runtime, /, *, profile="", repo=".", token_env="", password_env="", user="",
    gitlab_base="", jira_base="", base="", fallback_host="", verify_tls=False, insecure=False,
):
    """Safe diagnostic report across CLI and MCP without secret values or network calls."""
    return doctor.diagnose(
        surface=runtime.surface, profile=profile, repo=repo,
        token_env=token_env, password_env=password_env, user=user,
        gitlab_base=gitlab_base, jira_base=jira_base, base=base, fallback_host=fallback_host,
        verify_tls=tls_choice(verify_tls, insecure),
    )


DOCTOR = Spec(
    name="doctor",
    help="сравнить источники настроек и наличие реквизитов CLI/MCP без значений и запросов в сеть",
    handler=doctor_show,
    arguments=[
        Option("--profile", help=PROFILE_HELP),
        Option("--repo", default=".", help="каталог, от которого ищется devflowctl.toml"),
        *credentials(gitlab=True, jira=True, confluence=True),
    ],
)


PROFILE_CMD_HELP = "показать разобранный профиль контура и то, откуда он взят"


def profile_show(runtime, /, *, profile="", repo=".", issue="", example=False):
    """Inspect the resolved contour profile or print an example TOML template."""
    if example:
        return {"ok": True, "example": profiles.example()}
    contour = _profile(profile, repo or ".")
    report = {
        "ok": True,
        **contour.card(),
        "available": profiles.available(),
        "jira": {
            "base": contour.jira.base,
            "done-status": list(contour.jira.done_status),
            "done-transition": contour.jira.done_transition or None,
            "stage-field": contour.jira.stage_field or None,
            "document-field": contour.jira.document_field or None,
            "estimate-field": contour.jira.estimate_field or None,
            "token-env": list(contour.jira.token_env),
            "user-env": list(contour.jira.user_env),
            "password-env": list(contour.jira.password_env),
        },
        "gitlab": {
            "base": contour.gitlab.base,
            "project": contour.gitlab.project or None,
            "target": contour.gitlab.target,
            "branch": contour.gitlab.branch,
            "token-env": list(contour.gitlab.token_env),
        },
        "confluence": {
            "base": contour.confluence.base,
            "space": contour.confluence.space,
            "fallback-host": contour.confluence.fallback_host,
            "token-env": list(contour.confluence.token_env),
            "user-env": list(contour.confluence.user_env),
            "password-env": list(contour.confluence.password_env),
            "jira-server": contour.confluence.jira_server or None,
            "jira-server-id": contour.confluence.jira_server_id or None,
        },
        "net": {
            "verify-tls": contour.net.verify_tls,
            "timeout": contour.net.timeout,
            "no-proxy": contour.net.no_proxy,
        },
        "docs": {
            "journal-section": contour.docs.journal_section,
            "budgets": dict(contour.docs.budgets) or None,
            "expand-budgets": dict(contour.docs.expand_budgets) or None,
        },
    }
    if issue:
        settings = contour.settings(issue)
        report["issue"] = issue
        report["settings"] = {
            **settings.card(),
            "branch": settings.branch_for(issue),
            "note": settings.note(),
        }
    return report


PROFILE_CMD = Spec(
    name="profile",
    help=PROFILE_CMD_HELP,
    handler=profile_show,
    cli_only=True,
    arguments=[
        Option("--profile", help=PROFILE_HELP),
        Option("--repo", default=".", help="каталог, от которого ищется devflowctl.toml"),
        Option(
            "--issue",
            help="ключ задачи – показать слитые настройки ее проекта (куда пойдет task-close)",
        ),
        Option("--example", type=bool, help="напечатать профиль-образец для своего контура"),
    ],
)


def plugins_show(runtime, /):
    """Report discovered profile and command plugins."""
    off = plugins.disabled()
    prof_entries, prof_failures = plugins.discover_profiles()
    cmd_entries, cmd_failures = plugins.discover_commands()
    failures = [
        {"source": item.source, "error": str(item.error)}
        for item in (*prof_failures, *cmd_failures)
    ]
    return {
        "ok": not failures,
        "disabled": off,
        "disable-env": plugins.ENV_DISABLE,
        "profiles": [
            {
                "name": entry.name,
                "path": str(entry.path),
                "default": entry.default,
                "source": entry.source,
            }
            for entry in prof_entries
        ],
        "commands": [
            {
                "name": entry.spec.name,
                "mcp": not bool(getattr(entry.spec, "cli_only", False)),
                "source": entry.source,
            }
            for entry in cmd_entries
        ],
        "failures": failures,
    }


PLUGINS_CMD = Spec(
    name="plugins",
    help=i18n.MESSAGES["plugins.help"]["ru"],
    handler=plugins_show,
    cli_only=True,
    arguments=[],
)


def self_update_run(runtime, /, *, version="", stop_holders="", check=False, dry_run=False):
    """Safely update devflowctl from PyPI by unpacking the wheel, or check availability."""
    if check or dry_run:
        return selfupdate.check_update(version=(version or None), log=runtime.say)
    before, after = selfupdate.self_update(
        version=(version or None),
        log=runtime.say,
        stop=stop_holders or "",
    )
    return {
        "ok": True,
        "updated": before != after,
        "from": before,
        "to": after,
    }


SELF_UPDATE_CMD = Spec(
    name="self-update",
    help=i18n.MESSAGES["selfupdate.help"]["ru"],
    handler=self_update_run,
    cli_only=True,
    arguments=[
        Option(
            "--version",
            help=i18n.MESSAGES["selfupdate.version-help"]["ru"],
            help_key="selfupdate.version-help",
        ),
        Option(
            "--stop-holders",
            nargs="?",
            const=selfupdate.STOP_SERVERS,
            choices=selfupdate.STOP_MODES,
            help=i18n.MESSAGES["selfupdate.stop-help"]["ru"],
            help_key="selfupdate.stop-help",
        ),
        Option(
            "--check",
            type=bool,
            help=i18n.MESSAGES["selfupdate.check-help"]["ru"],
            help_key="selfupdate.check-help",
        ),
        Option(
            "--dry-run",
            type=bool,
            help=i18n.MESSAGES["selfupdate.dry-run-help"]["ru"],
            help_key="selfupdate.dry-run-help",
        ),
    ],
)


def mcp_run(runtime, /, *, profile=""):
    """Run the built-in stdio MCP server."""
    from .. import mcp_server

    mcp_server.main(default_profile=profile or "", default_timeout=runtime.timeout)
    return None


MCP_CMD = Spec(
    name="mcp",
    help=i18n.MESSAGES["mcp.help"]["ru"],
    handler=mcp_run,
    cli_only=True,
    arguments=[
        Option("--profile", help=PROFILE_HELP),
    ],
)

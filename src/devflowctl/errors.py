"""devflow exception hierarchy.

All exceptions inherit from `DevflowError` so callers can catch any tool error with a single
`except`. Defined locally rather than imported to avoid pulling in external tool dependencies.
"""

from __future__ import annotations


class DevflowError(Exception):
    """Base exception for devflow."""


class ConfigError(DevflowError):
    """Configuration error: missing profile, missing credential/setting, or invalid argument."""


class TransportError(DevflowError):
    """Network error: server unreachable (no response, DNS failure, disconnect, or timeout)."""


class Refusal(TransportError):
    """Permanent server refusal (401/403/404) that retrying the poll tick will not resolve.
    Inherits from TransportError so generic error-reporting paths still handle it uniformly,
    while taskclose._poll catches it before TransportError to avoid treating it as a
    transient network failure. Shared base across backends: GitLab subclasses it as
    GitLabRefusal, while Jira raises it directly (e.g., workflow.SubtaskWait).
    """


class ServerError(TransportError):
    """Transient server error (5xx), distinct from access refusals and network drops. Inherits from
    TransportError for uniform error reporting, while taskclose._poll tracks it separately
    from network failures: 5xx responses do not count toward --poll-failures and are retried
    up to --pipeline-timeout. Shared base across backends (subclassed by GitLabServerError).
    """


class GitLabRefusal(Refusal):
    """Permanent GitLab refusal (401/403, or 404 when reading a specific MR or branch MR list,
    meaning the project is invisible to the token) that retrying the poll tick will not
    resolve. Inherits from TransportError for uniform error reporting, while taskclose._poll
    catches it before TransportError so it is not treated as a transient network failure.
    """


class GitLabServerError(ServerError):
    """Transient GitLab server error (5xx), distinct from access refusals and network drops.
    Inherits from TransportError for uniform error reporting (like GitLabRefusal), while
    taskclose._poll tracks it separately from network failures: 5xx responses do not count
    toward --poll-failures and are retried up to --pipeline-timeout.
    """


class Interrupted(KeyboardInterrupt):
    """Run interrupted by an OS signal (SIGTERM, SIGBREAK), handled like Ctrl+C with the signal
    name attached.

    Inherits from KeyboardInterrupt rather than DevflowError so generic DevflowError
    handlers do not catch it; workflows handle it alongside Ctrl+C and print a resume
    command. cli.catch_signals converts signals into this exception (hard kills like
    taskkill /F or TerminateProcess cannot be caught, so resume instructions are printed
    before long waits).
    """

    def __init__(self, signal_name: str = ""):
        super().__init__(signal_name)
        self.signal = signal_name


def interruption_words(stop: BaseException) -> str:
    """Human-readable interruption reason: "Ctrl+C" or the signal name."""
    name = getattr(stop, "signal", "") or ""
    if name == "SIGBREAK":
        return "Ctrl+Break"
    if name:
        return f"сигнал {name}"
    return "Ctrl+C"


__all__ = [
    "ConfigError",
    "DevflowError",
    "GitLabRefusal",
    "GitLabServerError",
    "Interrupted",
    "Refusal",
    "ServerError",
    "TransportError",
    "interruption_words",
]

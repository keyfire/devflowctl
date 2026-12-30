"""Close a task: branch -> MR -> pipeline -> merge -> Jira status.

The tool never invents text: MR descriptions come from a prepared file, and humans write the
task summary and project doc sections.

Core invariants:

1. Every step ends with verification, not just an API call: MR is re-read, pipeline jobs
are inspected, merge is confirmed via local `git merge-base --is-ancestor` (not the
API response), and Jira status is re-read.
2. Dry-run by default: changes nothing (not even `git fetch`) and prints the actual state
of each step.
3. Irreversible actions (merging to master, transitioning the issue) require `--force`
in addition to `--apply`; a missing flag halts cleanly rather than failing.
4. Step order is strict: merge master into the branch before creating the MR to avoid
`conflict`. Any conflict aborts the flow rather than auto-resolving.
5. GitLab returns stale data after a push: polling matches the pipeline for the expected
branch HEAD (re-queried each poll), because MR `sha` and `head_pipeline` lag behind
until diff recalculation finishes.
6. Environment comes from the profile; project settings (repo, target branch, Confluence
space) come from the issue key prefix (`APP-17309` -> `APP`). GitLab project ID is
usually inferred from the working directory remote.
7. Closing transitions are matched by target status name, not transition ID, since IDs
differ across workflow schemes (e.g. task vs. bug) and go stale silently.
"""

from __future__ import annotations

import difflib
import re
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .errors import (
    ConfigError,
    GitLabRefusal,
    GitLabServerError,
    Refusal,
    ServerError,
    TransportError,
    interruption_words,
)

from . import cirules, confluence, gitlab, i18n, jira, vcs, workflow
from .httpjson import read_text, save_json

STEPS = ("mr", "pipeline", "merge", "jira")
# Steps for branches without a Jira issue: follow the same closing flow with nothing to
# transition in Jira.
MR_STEPS = ("mr", "pipeline", "merge")
# Steps that cannot run with `--apply` alone because they are irreversible.
FORCE_STEPS = ("merge", "jira")

# Step statuses: done (already completed), planned (what a dry run would do), blocked (cannot
# run and why).
OK_STATUSES = ("ok", "done", "skip", "planned")
# Distinct pipeline step outcome when HEAD is marked [skip ci]: neither failed nor timeout -
# there is no pipeline to wait for, and recovery is either pushing a new commit or merging
# as-is.
SKIP_CI = "skip-ci"
# Outcome of a step aborted by Ctrl+C or a signal (errors.Interrupted): neither failed nor timed
# out - the step did not finish, and the report specifies how to resume.
INTERRUPTED = "interrupted"

DEFAULT_POLL = 15
# Full pipelines can take over 15 minutes, so the timeout includes headroom; expiring while a
# pipeline is still running yields a distinct status rather than failed.
DEFAULT_PIPELINE_TIMEOUT = 2700
# Safe wait cap for synchronous MCP calls (client timeout ~180s): leaves ~60s headroom for git
# fetch/merge/push, MR creation, and API calls so the tool returns a structured response (MR
# URL, pipeline ID, resume hint) instead of timing out over stdio. Does not apply to CLI
# invocations.
MCP_SAFE_WAIT_BUDGET = 120
# Consecutive poll network failures tolerated before aborting (see PollFailures). Sized for
# brief multi-tick outages (VPN reconnect, Wi-Fi drop), since single transient glitches are
# already absorbed by JsonApi's micro-retries (retries=2, 2s pause) before TransportError
# surfaces. At the default --poll (15s), 3 ticks allow ~45s of outage before failing rather than
# polling a dead network until --pipeline-timeout.
DEFAULT_POLL_FAILURES = 3

# Human-readable pipeline states, shared between dry-run output and the polling status line so
# their wording stays consistent.
PIPELINE_WORDS = {
    "absent": "конвейера нет",
    "running": "пайплайн идёт",
    "success": "пайплайн зелёный",
    "failed": "пайплайн не прошёл",
    "blocked": "пайплайн ждёт ручного запуска",
}
# Suffix for any expired wait message: resume with the same step, shared across all outcomes
# because the recovery action is identical.
WAIT_AGAIN = (
    "; продолжить ожидание – --from-step pipeline, ждать дольше – --pipeline-timeout"
)
# Same for the wait command: it has no sub-steps, so resuming means re-running the call.
WAIT_MORE = "; продолжить ожидание – тем же вызовом, ждать дольше – --pipeline-timeout"
# Same for waiting on workflow subtasks in the jira step: resume with the same step.
SUBTASKS_AGAIN = (
    "продолжить ожидание – шаг jira с --apply --force, ждать дольше – --pipeline-timeout"
)
# Output of the pipeline step on an already-merged MR: nothing left to check.
PIPELINE_BEHIND = "конвейер и слияние позади"

#: Flag allowing mr-create to merge an MR without a HEAD pipeline, for CI configs using
#: `changes` rules where doc-only MRs never trigger a pipeline.
NO_PIPELINE_KEY = "--no-pipeline-ok"
#: How long the pipeline step under NO_PIPELINE_KEY waits for a HEAD pipeline to appear before
#: accepting its absence (capped by --pipeline-timeout), avoiding a race where an immediate
#: merge overtakes a pipeline GitLab creates seconds after push.
NO_PIPELINE_GRACE = 60
#: Suffix for the "HEAD has no pipeline" failure when the bypass flag is not provided.
NO_PIPELINE_HINT = (
    f"; если CI для файлов MR конвейер не строит – слить без него: ключ {NO_PIPELINE_KEY}"
)
#: Placeholder MR URL ({mr} in transition field values) during a task-close dry run when the mr
#: step would create the MR; under --apply, the jira step uses the real URL.
MR_URL_PENDING = "<адрес MR – будет после его создания>"

#: How a step's wait concluded: ready (already done beforehand), waited (completed during
#: polling), or expired (hit timeout or poll failure limit). Recorded explicitly because a
#: pipeline ID alone cannot distinguish an already-finished run from one polled for 23 minutes.
WAIT_READY = "ready"
WAIT_WAITED = "waited"
WAIT_EXPIRED = "expired"

#: Commit position relative to target branch HEAD (target-push, Closing._one_on_top): push if
#: one commit ahead of HEAD, rebase onto fresh HEAD and push if one commit ahead of an older
#: base, otherwise reject.
PUSH = "push"
CARRY = "carry"
REFUSE = "refuse"
#: Error and warning messages for foreign issue keys in target-push (Closing._record_keys): the
#: commit must be single and the command has no --force flag.
RECORD_KEYS_WORDING = {
    "where": gitlab.IN_RECORD,
    "reword": gitlab.REWORD_RECORD,
    "unpushed": "запись не запушена",
    "force_note": False,
}

#: Supported wait conditions: merged (branch MR is merged), target-free (target branch is idle),
#: mr-pipelines (no project MR pipelines are active before pushing to target), and pipeline
#: (specific --pipeline ID reaches a terminal state without an MR). All wait modes are
#: read-only.
WAIT_KINDS = ("merged", "target-free", "mr-pipelines", "pipeline")
# Number of trailing log lines to show for a failed job (0 skips reading logs).
DEFAULT_LOG_LINES = gitlab.DEFAULT_LOG_LINES

# Maximum pagination pages fetched when listing child pages. Bounds pagination bugs against
# infinite loops; hitting the cap marks the listing as truncated in the report.
CHILDREN_PAGES_LIMIT = 20

#: How often polling emits a progress line when state is unchanged (applies to file and
#: pipe/agent output; interactive terminals overwrite the status line in place every tick via
#: Closing's live channel).
PROGRESS_HEARTBEAT = 300
#: Detect machine sleep during a wait. If the `--poll` pause exceeds twice the interval and
#: `SLEEP_GAP` seconds beyond it, the host was suspended. On Windows, `time.monotonic`
#: (`QueryPerformanceCounter`) counts sleep time, so excess pause duration is subtracted from
#: `Closing.clock` and reported separately in the progress line (unlike Linux `CLOCK_MONOTONIC`,
#: which pauses during sleep). Only the `time.sleep` pause itself is measured because `JsonApi`
#: requests with timeouts and retries can legitimately take minutes.
SLEEP_GAP = 30
#: Regex for the elapsed time counter in a poll line, excluded from state comparison; any
#: parenthesized sleep note sits inside it and is stripped together.
_ELAPSED_RE = re.compile(r"прошло [^,;]*")
#: Trailing suffix on an in-progress poll line, omitted from the final summary line.
_POLL_TAIL_RE = re.compile(r", опрос через \d+ с$")


def duration_words(seconds) -> str:
    """Format a duration for the progress line (e.g. "45 с", "6 мин 3 с", "1 ч 5 мин").

    Reports and step messages keep raw seconds; human-readable units are used only in the
    progress line to avoid mental arithmetic.
    """
    total = max(0, int(seconds or 0))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} ч {minutes} мин" if minutes else f"{hours} ч"
    if minutes:
        return f"{minutes} мин {secs} с" if secs else f"{minutes} мин"
    return f"{secs} с"


def asleep_words(seconds, lead: str = "; ") -> str:
    """Format the machine-sleep clause for the wait summary, or empty if no sleep occurred.

    `lead` is the prefix before the text (`"; "` after a poll count, `""` inside standalone
    parentheses). Duration is formatted in seconds like the adjacent wait time (see
    `duration_words`); only the progress line uses human-readable units.
    """
    total = max(0, int(seconds or 0))
    return f"{lead}сон машины {total} с не считается" if total else ""


def _stamp() -> str:
    """Format a report timestamp in local time with timezone offset, to second precision."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _error_words(error: BaseException) -> str:
    """Format a check failure concisely: plain message for network or file errors, prefixed with
    the class name otherwise.
    """
    if isinstance(error, (TransportError, OSError)):
        return str(error)
    return f"{type(error).__name__}: {error}"


def need_profile(profile):
    """Require an environment profile whenever a tool constructs its own client.

    Kept as a shared helper so first-time users see the exact same error message across all
    commands.
    """
    if profile is None:
        raise ConfigError(
            "не задан профиль контура: без него неизвестно, к каким серверам обращаться "
            "(--profile <имя|файл.toml>, переменная DEVFLOW_PROFILE либо devflow.toml "
            "рядом с репозиторием)"
        )
    return profile


def _named_step(value: str, available: tuple = STEPS) -> str:
    """Resolve a step name from the CLI argument, listing all valid steps on error."""
    name = (value or "").strip().lower()
    if name not in available:
        raise ConfigError(
            f"неизвестный шаг \"{value}\"; ожидается один из: "
            + ", ".join(available) + " (или all)"
        )
    return name


def _named_wait(value: str) -> str:
    """Parse the wait condition from the argument, listing valid options on error."""
    name = (value or "").strip().lower()
    if name not in WAIT_KINDS:
        raise ConfigError(
            f"неизвестное ожидание \"{value}\"; ожидается одно из: " + ", ".join(WAIT_KINDS)
        )
    return name


def _parse_pipeline_id(value, param_name: str = "--pipeline") -> int | None:
    """Validate the pipeline ID for wait --pipeline: positive integer or None."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ConfigError(
            f"некорректный номер конвейера ({param_name}={value!r}): ожидается положительное целое число"
        )
    if isinstance(value, int):
        if value <= 0:
            raise ConfigError(
                f"некорректный номер конвейера ({param_name}={value}): ожидается положительное целое число"
            )
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if not raw.isdigit():
            raise ConfigError(
                f"некорректный номер конвейера ({param_name}={value!r}): ожидается положительное целое число"
            )
        number = int(raw)
        if number <= 0:
            raise ConfigError(
                f"некорректный номер конвейера ({param_name}={value!r}): ожидается положительное целое число"
            )
        return number
    raise ConfigError(
        f"некорректный номер конвейера ({param_name}={value!r}): ожидается положительное целое число"
    )


def _resolve_pipeline_alias(pipeline, pipeline_id=None) -> int | None:
    """Resolve wait --pipeline and its alias --pipeline-id before any network call."""
    first = _parse_pipeline_id(pipeline, "--pipeline")
    second = _parse_pipeline_id(pipeline_id, "--pipeline-id")
    if first is not None and second is not None and first != second:
        raise ConfigError(
            f"указаны два разных номера конвейера: pipeline={first} и pipeline_id={second}; оставьте один"
        )
    return first if first is not None else second


def _resolve_wait_target(until: str, pipeline, pipeline_id=None) -> tuple[str, int | None]:
    """Resolve --until and --pipeline/--pipeline-id into (wait_kind, pipeline_id|None) before
    making network requests.
    """
    resolved_pipeline = _resolve_pipeline_alias(pipeline, pipeline_id)
    until_name = (until or "").strip().lower()
    if resolved_pipeline is not None:
        if until_name and until_name != "pipeline":
            raise ConfigError(
                f"ключ --pipeline не сочетается с --until {until_name}: уберите --until "
                "или используйте --until pipeline"
            )
        return "pipeline", resolved_pipeline
    if until_name == "pipeline":
        raise ConfigError(
            "для --until pipeline укажите номер конвейера ключом --pipeline <номер>"
        )
    if not until_name:
        raise ConfigError(
            "укажите, чего ждать: --until <merged|target-free|mr-pipelines> или --pipeline <номер>"
        )
    return _named_wait(until_name), None


def steps_to_run(
    step: str = "", from_step: str = "", available: tuple = STEPS, wanted: tuple = (), *,
    to_step: str = "",
) -> tuple:
    """Select which steps to run; empty or "all" runs all default steps in order.

    `--step` runs a single named step, `--from-step` runs from the named step onward, and
    `--to-step` stops after the named step (including ranges like `--from-step pipeline
    --to-step merge`). `available` defines all step names recognized by the command, while
    `wanted` defines steps included in a default run (for `mr-create` without `--merge`,
    `merge` is in `available` so it can be named explicitly, but excluded from `wanted`).
    The starting step always runs; subsequent steps run only if in `wanted` (up to
    `--to-step`, if given).
    """
    available = tuple(available) or STEPS
    wanted = tuple(wanted) or available
    named = (step or "").strip().lower()
    started = (from_step or "").strip().lower()
    ended = (to_step or "").strip().lower()
    if named and started and named not in ("all", "все"):
        raise ConfigError(
            "--step и --from-step вместе не задаются: первый выполняет один шаг, "
            "второй – названный и все следующие за ним"
        )
    if named and ended and named not in ("all", "все"):
        raise ConfigError(
            "--step и --to-step вместе не задаются: первый выполняет один шаг, "
            "второй ограничивает конец диапазона шагов"
        )
    last = None
    last_index = None
    if ended and ended not in ("all", "все"):
        last = _named_step(ended, available)
        last_index = available.index(last)
    if started:
        if started in ("all", "все"):
            if last_index is None:
                return wanted
            slice_steps = available[:last_index + 1]
            return tuple(name for name in slice_steps if name in wanted or name == last)
        first = _named_step(started, available)
        first_index = available.index(first)
        if last_index is not None and first_index > last_index:
            raise ConfigError(
                f"--from-step {first} идёт после --to-step {last}: порядок шагов – "
                + ", ".join(available)
            )
        tail = available[first_index + 1: (last_index + 1 if last_index is not None else None)]
        return (first,) + tuple(name for name in tail if name in wanted or name == last)
    if last_index is not None:
        slice_steps = available[:last_index + 1]
        return tuple(name for name in slice_steps if name in wanted or name == last)
    if named in ("", "all", "все"):
        return wanted
    return (_named_step(named, available),)


def single_step(step: str = "", from_step: str = "") -> bool:
    """Return True if the run targeted a single step via `--step`; False for `--from-step` or a
    full run.

    Retry hints use this flag to preserve scope (e.g. re-running `--step merge` with
    `--force` does not accidentally escalate to `--from-step merge` and transition the Jira
    issue).
    """
    named = (step or "").strip().lower()
    return bool(named) and named not in ("all", "все") and not (from_step or "").strip()


def force_needed(step: str, apply: bool, force: bool) -> str:
    """Return missing flags required for an irreversible step, or an empty string if satisfied."""
    if not apply or step not in FORCE_STEPS or force:
        return ""
    what = "Слияние в master необратимо" if step == "merge" else "Перевод задачи в Jira необратим"
    return f"{what} и требует --force вдобавок к --apply – шаг не выполнен"


def merge_needed(apply: bool, merge: bool, merge_key: str = "") -> str:
    """Return missing merge flags for commands with an opt-in merge flag, or an empty string if
    satisfied.

    For `mr-create`, `merge` requires `--merge`: invoking `--step merge` or `--from-step
    merge` without it is accepted by CLI parsing, allowing dry-run readiness checks while
    `--apply` stops and reports the required flags. Commands without a separate merge flag
    (empty `merge_key`, such as `task-close`) always allow the step.
    """
    if not apply or merge or not merge_key:
        return ""
    return f"Слияние идёт только по {merge_key} вместе с --force – шаг не выполнен"


def rerun_command(name: str, **given) -> str:
    """Build the command prefix for retry hints using the command name and explicitly provided
    options.

    Preserves exact values for branch, issue, directory, project, target branch, profile,
    credentials, and wait settings, while the caller appends step and mode flags (`--apply`,
    `--merge`, `--force`). Options with `None`, `False`, or `""` are omitted (`None` denotes
    an unset default, so `0` for `--pipeline-timeout` is preserved); `True` emits a bare
    flag; values with spaces, backslashes, or shell metacharacters are double-quoted.
    """
    parts = ["devflowctl", name]
    for key, value in given.items():
        if value is None or value is False or value == "":
            continue
        flag = "--" + key.replace("_", "-")
        parts.append(flag if value is True else f"{flag} {_word(str(value))}")
    return " ".join(parts)


def _rerun_tail(verify_tls, wait_target, poll, pipeline_timeout, poll_failures, log_lines) -> dict:
    """Append explicitly set TLS verification and wait options to the retry command.

    Unset wait defaults (`None`) are omitted, whereas explicit overrides (such as
    `--pipeline-timeout 0`) are preserved so retries do not silently revert to default
    timeouts.
    """
    return {
        "verify_tls": verify_tls is True,
        "insecure": verify_tls is False,
        "no_wait_target": not wait_target,
        "poll": None if poll == DEFAULT_POLL else poll,
        "pipeline_timeout": None if pipeline_timeout == DEFAULT_PIPELINE_TIMEOUT else pipeline_timeout,
        "poll_failures": None if poll_failures == DEFAULT_POLL_FAILURES else poll_failures,
        "log_lines": None if log_lines == DEFAULT_LOG_LINES else log_lines,
    }


# Characters that require quoting a CLI argument so the shell does not split words, interpret
# operators, or strip backslashes from Windows paths.
SHELL_SPECIAL = frozenset(" \t\"'\\&|;<>()$`*?!#%^")


def _word(value: str) -> str:
    """Quote a CLI argument in double quotes if it contains shell-special characters."""
    if value and not SHELL_SPECIAL.intersection(value):
        return value
    return "\"" + value.replace("\"", "\\\"") + "\""


#: Return the instruction string for removing the draft prefix, shared by `mr` and `merge` step
#: hints.
READY_HINT = "снять пометку – ключ --ready"


def _draft_note(card: dict) -> str:
    """Return a draft marker for the step message so unmergeable MRs stand out immediately."""
    return f" (черновик: {READY_HINT})" if (card or {}).get("draft") else ""


def _short_title(title, limit: int = 60) -> str:
    """Format a commit title as a single line truncated to at most `limit` characters."""
    text = " ".join(str(title or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def merged_target_words(step: dict, target: str = "") -> str:
    """Describe an in-place target-branch merge so the updated branch HEAD is clear, or return `""`
    if nothing was merged.

    Used in both step messages and `brief` summaries (alongside `merged-target` and
    `branch.target-merged-in`) so callers and pipeline watchers know the branch HEAD changed
    and which commit to track.
    """
    if not (step or {}).get("merged-target"):
        return ""
    head = str(((step or {}).get("branch") or {}).get("local-sha") or "")
    return f"в ветку влит {target or 'целевая ветка'}" + (
        f", новая голова {head[:8]}" if head else ""
    )


def _rename_words(card: dict, rename_to: str, change) -> str:
    """Format a title-change plan as text: unmarking draft, marking as draft, or renaming."""
    actual = (card or {}).get("title") or ""
    mr = f"MR !{(card or {}).get('iid')}"
    renamed = gitlab.ready_title(rename_to) != gitlab.ready_title(actual, legacy=True)
    if change and not change["to"]:
        what = f"снять пометку черновика и переименовать {mr}" if renamed else (
            f"снять пометку черновика с {mr}")
    elif change:
        what = f"пометить черновиком и переименовать {mr}" if renamed else (
            f"пометить {mr} черновиком")
    else:
        what = f"переименовать {mr}"
    return f"{what}: \"{actual}\" -> \"{rename_to}\""


class PollFailures:
    """Track transient failures for a single wait loop: network errors (total and consecutive,
    reset on success) and server 5xx responses (counted separately, excluded from the
    consecutive network-error limit; see `record_server_error`).

    Shared by `step_pipeline`, `_master_pipeline`, and `step_merge` (`detailed_merge_status
    == "waiting"`) so a single `httpjson.Transport` `TransportError` does not abort a
    `--poll` wait loop.
    """

    def __init__(self, limit: int = DEFAULT_POLL_FAILURES):
        self.limit = max(1, int(limit or DEFAULT_POLL_FAILURES))
        self.total = 0
        self.consecutive = 0
        self.max_consecutive = 0
        self.last_error = ""
        self.server_errors = 0
        self.last_server_error = ""

    def record_failure(self, error) -> bool:
        """Record a network poll failure; return True if consecutive failures reached the limit."""
        self.total += 1
        self.consecutive += 1
        self.max_consecutive = max(self.max_consecutive, self.consecutive)
        self.last_error = str(error)
        return self.consecutive >= self.limit

    def record_server_error(self, error):
        """Record a 5xx server response from GitLab without aborting the wait.

        Counted separately in `server_errors` so transient restarts or outages do not
        abort before `--pipeline-timeout`, and resets the consecutive network-failure
        counter since the network is reachable.
        """
        self.server_errors += 1
        self.last_server_error = str(error)
        self.consecutive = 0

    def record_success(self):
        """Reset the consecutive failure counter after a successful poll response."""
        self.consecutive = 0

    def any(self) -> bool:
        """Return True if any network failure or 5xx error occurred, deciding whether to include
        `poll-failures` in the report.
        """
        return bool(self.total or self.server_errors)

    def report(self) -> dict:
        """Return the `poll-failures` summary dict for the step report; callers include it only
        when `any()` is True.
        """
        report = {"total": self.total, "max-consecutive": self.max_consecutive}
        if self.server_errors:
            report["server-errors"] = self.server_errors
        return report

    @staticmethod
    def combine(a: dict, b: dict) -> dict:
        """Merge two `report()` dicts by summing `total` and `server-errors` and taking the max of
        `max-consecutive`.

        Used by `step_merge`, which runs two consecutive waits (merge status, then
        target-branch pipeline) so neither overwrites the other's failure counts.
        """
        combined = {
            "total": a.get("total", 0) + b.get("total", 0),
            "max-consecutive": max(a.get("max-consecutive", 0), b.get("max-consecutive", 0)),
        }
        server_errors = a.get("server-errors", 0) + b.get("server-errors", 0)
        if server_errors:
            combined["server-errors"] = server_errors
        return combined


class PollOutcome:
    """Result of the `_poll` wait loop: normal completion (condition met or deadline reached) or
    network exhaustion.

    `exhausted` is True when `PollFailures.record_failure` returns True (consecutive poll
    failures hit the limit); the caller must stop immediately without further unguarded
    network calls (e.g., fetching jobs) to avoid losing the collected report to an uncaught
    exception. `failures` always holds poll statistics (when `failures.any()` is False, omit
    `poll-failures` from the report).

    `waited` and `ticks` record elapsed awake time and poll count so callers can tell
    whether waiting occurred (`ticks == 0` means no wait was needed) instead of inferring it
    from pipeline ID changes. Machine sleep during the wait is excluded from `waited` and
    tracked separately in `slept` (see `SLEEP_GAP`).
    """

    def __init__(self, *, expired: bool = False, exhausted: bool = False, failures=None,
                 waited: float = 0.0, ticks: int = 0, slept: float = 0.0,
                 mcp_capped: bool = False):
        self.expired = bool(expired)
        self.exhausted = bool(exhausted)
        self.failures = failures if failures is not None else PollFailures()
        self.waited = max(0.0, float(waited))
        self.ticks = max(0, int(ticks))
        self.slept = max(0.0, float(slept))
        self.mcp_capped = bool(mcp_capped)

    @property
    def seconds(self) -> int:
        """Wait duration in whole seconds, for reports and messages."""
        return int(self.waited)


def _branch_contains_issue(branch: str, issue_key: str) -> bool:
    """Return whether `branch` contains `issue_key` as a bounded token.

    Matches both exact suffix branches (`bugfix/WEB-133`) and compound or annotated
    branches (`bugfix/WEB-133-WEB-134-WEB-135`, `feature/WEB-133-fix-cache`), while
    rejecting partial prefixes (`WEB-13` must not match `bugfix/WEB-133`) and foreign
    project prefixes (`MY_WEB-133` or `MYWEB-133` must not match `WEB-133`).
    """
    name = (branch or "").strip()
    key = (issue_key or "").strip()
    if not name or not key:
        return False
    pattern = rf"(?<![A-Za-z0-9_]){re.escape(key)}(?![A-Za-z0-9])"
    return re.search(pattern, name, re.IGNORECASE) is not None


class Closing:
    """State of a single run: parameters, response cache, and accumulated report."""

    def __init__(
        self,
        issue_key: str,
        branch: str,
        *,
        profile,
        repo: str = ".",
        repo_explicit: bool | None = None,
        project=0,
        target: str = "",
        apply: bool = False,
        force: bool = False,
        title: str = "",
        description: str = "",
        description_file: str = "",
        allow_keys: str = "",
        reviewer: str = "",
        draft: bool = False,
        ready: bool = False,
        skip_ci: bool = False,
        remove_source_branch: bool = True,
        transition="",
        resolution: str = "",
        fields: str = "",
        transitions_out: str = "",
        done_status: str = "",
        wait_target: bool = True,
        poll: int = DEFAULT_POLL,
        pipeline_timeout: int = DEFAULT_PIPELINE_TIMEOUT,
        mcp_budget: float | None = None,
        poll_failures: int = DEFAULT_POLL_FAILURES,
        log_lines: int = DEFAULT_LOG_LINES,
        report_path: str = "",
        gitlab_client=None,
        jira_client=None,
        log=None,
        sleep=time.sleep,
        clock=time.monotonic,
        merge: bool = True,
        merge_key: str = "",
        no_pipeline_ok: bool = False,
        allow_cloneless: bool = False,
        allow_auto_cloneless: bool = False,
        command: str = "",
        command_keys: dict | None = None,
        branch_source: str = "",
        events=None,
        live=None,
    ):
        # Three progress channels: `log` receives all lines; `events` receives only key
        # milestones (step markers, wait status, merge), which the brief MCP mode prints
        # immediately (otherwise they fall back to `log`). `live(text, changed)` updates an
        # in-place terminal wait line on each tick, suppressing wait lines from `log` and
        # `events`.
        self._events = events
        self._live = live
        self.profile = profile
        self.issue_key = issue_key.strip()
        # Settings for this issue: profile defaults overridden by its project section.
        self.settings = profile.settings(self.issue_key)
        self.repo = repo or "."
        self.repo_explicit = (
            bool(str(repo or "").strip() not in ("", "."))
            if repo_explicit is None
            else bool(repo_explicit)
        )
        self.allow_cloneless = bool(allow_cloneless)
        self.allow_auto_cloneless = bool(allow_auto_cloneless)
        self.project = str(project or self.settings.gitlab_project or "")
        self.project_source = "аргумент --project" if project else "профиль контура"
        self._repo_mismatch_checked = False
        self._repo_mismatch_value = ""
        self.cloneless = False
        self.cloneless_reason = ""
        if self.allow_cloneless and not vcs.is_repo(self.repo) and Path(self.repo).is_dir():
            self.cloneless = True
        elif (self.allow_cloneless or self.allow_auto_cloneless) and not self.repo_explicit:
            mismatch = self._repo_project_mismatch()
            if mismatch:
                self.cloneless = True
                self.cloneless_reason = (
                    f"{mismatch} – включён режим без локального клона"
                )
        self.branch, self.branch_source = self._resolve_branch(branch)
        # For `mr-create`, the source branch comes from `--source` or the working directory; the
        # caller knows its origin directly without parsing another command's `--branch` flag.
        if branch_source:
            self.branch_source = branch_source
        # When `--repo` was not explicitly pinned and the current checkout stands on another
        # branch, automatically switch to the existing worktree checked out on `self.branch`
        # instead of failing or touching the current checkout.
        self.worktree_resolved = ""
        if (
            not self.cloneless
            and not self.repo_explicit
            and self.branch
            and vcs.is_repo(self.repo)
            and vcs.current_branch(self.repo) != self.branch
        ):
            existing_wt = vcs.find_branch_worktree(self.repo, self.branch)
            if existing_wt and Path(existing_wt).resolve() != Path(self.repo).resolve():
                self.repo = existing_wt
                self.worktree_resolved = existing_wt
        # Target branch: `--target` flag, then profile project section, then GitLab project
        # default branch (`settle_target`), falling back to profile default until resolved.
        given_target = (target or "").strip()
        own = profile.projects.get(self.settings.project_key) if self.settings.described else None
        self.target = given_target or self.settings.target
        if given_target:
            self.target_source = "аргумент --target"
        elif own is not None and own.target:
            self.target_source = f"секция [projects.{self.settings.project_key}] профиля"
        else:
            self.target_source = "умолчание контура: [gitlab] target"
        # No need to query GitLab when the target is specified via flag or project profile.
        self.target_settled = bool(given_target) or self.settings.described
        self.apply = bool(apply)
        self.force = bool(force)
        # Whether merge is requested and which flag enables it: `task-close` always merges (no
        # flag), while `mr-create` merges only with `--merge`.
        self.merge = bool(merge)
        self.merge_key = (merge_key or "").strip()
        # Allow merging a head commit with no pipeline (`NO_PIPELINE_KEY`) when project CI skips
        # MR files; without this flag, a missing pipeline fails.
        self.no_pipeline_ok = bool(no_pipeline_ok)
        # Base command prefix for rerun suggestions; `next` appends the step and flags (see
        # `rerun_command`). `command_keys` (in `task-close`) preserves original flags so the
        # `jira` step prompt can prefill missing fields in `--fields`.
        self.command_keys = dict(command_keys) if command_keys is not None else None
        if self.command_keys is not None:
            command = rerun_command(*self.command_keys["name"], **self.command_keys["keys"])
        self.command = (command or "").strip()
        self.title = (title or "").strip()
        self.description = "" if description is None else str(description)
        self.description_file = (description_file or "").strip()
        if self.description.strip() and self.description_file:
            raise ConfigError("укажите либо --description, либо --description-file, не оба сразу")
        # Foreign issue keys explicitly allowed for MR linking (`--allow-keys`); under
        # `--apply`, the `mr` step rejects text containing other foreign keys. Parsed before the
        # first request.
        self.allowed_keys = gitlab.allowed_keys(allow_keys)
        self.reviewer = (reviewer or "").strip()
        self.draft = bool(draft)
        # Clear the draft marker: the `mr` step updates an open MR title, and `merge` unmarks it
        # before merging. Without this flag, draft status is preserved and never cleared
        # silently.
        self.ready = bool(ready)
        self.skip_ci = bool(skip_ci)
        self.remove_source_branch = bool(remove_source_branch)
        # Transition name or ID (needed when multiple transitions lead to the target status);
        # resolution name or ID is passed as a transition screen field.
        self.transition = str(transition or self.settings.done_transition or "").strip()
        self.resolution = str(resolution or "").strip()
        # Transition screen fields as "name=value&..."; flag values override both existing issue
        # values and profile defaults.
        self.fields = str(fields or "").strip()
        self.transitions_out = transitions_out
        self.done_status = (
            (done_status,) if isinstance(done_status, str) and done_status
            else (tuple(done_status) if done_status else self.settings.done_status)
        )
        # Closing status specified via flag overrides both the profile setting and the workflow
        # end status.
        self.done_status_given = bool(done_status)
        # MR pipeline waiting cannot be disabled by a flag (that is the sole purpose of the
        # `pipeline` step, and `--apply` stops if jobs are still running). Use
        # `--pipeline-timeout 0` to skip waiting.
        self.wait_target = bool(wait_target)
        self.poll = max(1, int(poll or DEFAULT_POLL))
        requested_timeout = max(0, int(pipeline_timeout or 0))
        self.mcp_budget = None if mcp_budget is None else max(0.0, float(mcp_budget))
        self.mcp_timeout_capped = bool(
            self.mcp_budget is not None and requested_timeout > self.mcp_budget
        )
        self.pipeline_timeout = (
            min(requested_timeout, int(self.mcp_budget))
            if self.mcp_budget is not None
            else requested_timeout
        )
        # Maximum consecutive network poll failures to tolerate (see `PollFailures`).
        self.poll_failures = max(1, int(poll_failures or DEFAULT_POLL_FAILURES))
        self.log_lines = max(0, int(log_lines or 0))
        # Path for incremental progress reports during a run (empty disables live writes; the
        # CLI still writes the final file, so this covers interrupted runs).
        self.report_path = (report_path or "").strip()
        self.report = {}
        self.gitlab = gitlab_client
        self.jira = jira_client
        self._log = log or (lambda message: None)
        if self.cloneless_reason:
            self.event(f"режим без локального клона: {self._repo_mismatch_value}")
        if self.worktree_resolved:
            self.event(f"найден worktree ветки {self.branch}: {self.worktree_resolved}")
        self.sleep = sleep
        # Wait clock paired with the sleep function so mocked-sleep tests measure simulated time
        # rather than wall time. Callers read it via `clock()`, which subtracts machine sleep.
        self._clock = clock
        # Machine sleep detected by poll pauses (`_pause`), tracked as total and per-event
        # `(awake_time_at_pause_start, sleep_seconds)` pairs so each wait computes its own sleep
        # via `_slept_since`.
        self._slept = 0.0
        self._naps = []
        # Overall wait deadline for a synchronous MCP call, capping the combined duration of all
        # wait phases (MR lookup, MR pipeline, merge status, target pipeline).
        self._mcp_deadline = (
            self.clock() + self.mcp_budget if self.mcp_budget is not None else None
        )
        self.branch_state = {}
        self.mr = None
        self.issue = None
        self.expected_sha = ""
        # Commit verified by the `pipeline` step; the `merge` step merges this exact SHA so only
        # the pipeline-validated head is merged.
        self.verified_sha = ""
        # Steps in the current run, allowing `merge` to check whether `pipeline` already ran or
        # whether it must verify the head and pipeline itself.
        self.steps_in_run = ()
        # Reason string if project CI is disabled (no MR pipelines exist to wait for; see
        # `step_wait_pipelines`), or empty if CI is enabled or unchecked.
        self.ci_off = ""
        # Per-head cache of MR file matching against CI `changes` rules (`cirules.check`) so git
        # is not re-queried on every poll tick.
        self._ci_checks = {}
        # CI config path and default branch from the project card (`_ci_project`), fetched once
        # per run solely for CI rule evaluation.
        self._ci_card = None
        # Commit SHA of `target-push` whose message was already checked against issue keys
        # (`_record_keys`); `push` re-checks only if the commit changes.
        self._record_keys_head = ""
        # How an interrupted run is resumed (`_resume`): uses `--step` for single-step runs,
        # `--from-step` otherwise, or no step flag for `wait` and `target-push`.
        self._single = False
        self._stepwise = False
        self._to_step = ""
        # Single-tick cache of pipeline jobs `(pipeline_id, jobs)` so early failure checks and
        # progress formatting avoid duplicate `GET /jobs` requests.
        self._tick_jobs = None
        # Interim step result `(fields, message, status)` after an irreversible action (e.g., MR
        # merged, now waiting on target pipeline); `_partial_outcome` uses it for incremental
        # report writes (`_flush`) and signal/Ctrl+C interruption responses
        # (`_interrupted_outcome`).
        self._partial = None
        # Jira workflow walk (`workflow.Walk`) tracking completed transitions so an interrupted
        # run reports intermediate progress during long subtask waits.
        self._walk = None

    def _repo_project_mismatch(self) -> str:
        """Lazily check whether `self.repo`'s origin points to a different GitLab host/project."""
        if not self._repo_mismatch_checked:
            self._repo_mismatch_checked = True
            self._repo_mismatch_value = _repo_project_mismatch(
                self.repo, self.project, self.profile
            )
        return self._repo_mismatch_value

    def _resolve_branch(self, given: str | None) -> tuple[str, str]:
        """Issue branch name and its source.

        A current branch containing the issue key as a bounded token takes precedence
        over the project template (including compound branches such as
        `bugfix/WEB-10-WEB-11`); when checking a Jira bug without a matching current
        branch, a `feature` template is replaced with `bugfix`.
        """
        named = (given or "").strip()
        if named:
            return named, "аргумент --branch"
        template = self.settings.branch_for(self.issue_key)
        current = vcs.current_branch(self.repo)
        if _branch_contains_issue(current, self.issue_key):
            return current, "текущая ветка репозитория"
        return template, "шаблон проекта"

    def log(self, message):
        """Verbose progress line (suppressed in brief MCP output)."""
        self._log(str(message))

    def event(self, message):
        """Key progress line (step marker, wait status, merge, head change).

        Shown even in brief MCP mode so background runs emit output before final
        completion.
        """
        (self._events or self._log)(str(message))

    def _flush(self, *, step: str = "", complete: bool = False, waiting: str = ""):
        """Write progress reports incrementally during a run rather than only at the end.

        The file is rewritten after each step and poll cycle with completed work,
        `running-step`, `updated`, and `complete` so interrupted runs do not lose
        created state (such as a new MR ID). Write errors do not abort the run and are
        recorded in `report-error`.
        """
        if not self.report_path or not self.report:
            return
        self.report["running-step"] = step or None
        self.report["complete"] = bool(complete)
        self.report["updated"] = _stamp()
        # Current wait status text (e.g., "pipeline N running, 12 min elapsed") saved alongside
        # `updated` so an interrupted run records what it was waiting on.
        if waiting:
            self.report["waiting"] = waiting
        else:
            self.report.pop("waiting", None)
        # Rerun command stored in the report file in advance so if the process is forcefully
        # killed (e.g., `taskkill /F`) during a wait, the continuation command is already
        # preserved.
        resume = "" if complete else self._resume(step)
        if resume:
            self.report["resume"] = resume
        else:
            self.report.pop("resume", None)
        self.report["report-file"] = str(Path(self.report_path).resolve())
        payload = self.report
        if self._partial and step and not complete:
            # Records an interim outcome in the report while a step is still waiting after an
            # irreversible action, so an interrupted run reflects that the merge already
            # happened.
            payload = {
                **self.report,
                "steps": [*self.report.get("steps", []), self._partial_outcome()],
            }
        try:
            save_json(self.report_path, payload)
        except OSError as error:
            self.report["report-file"] = None
            self.report["report-error"] = f"отчёт не записан в {self.report_path}: {error}"

    def _resume(self, step: str = "") -> str:
        """Command to resume an interrupted run, or empty if none.

        Resumes from the interrupted step using `--step` (single-step run) or
        `--from-step` with the original mode flags (`wait` and `target-push` have no
        step flags and repeat the same call). Safe after merge because `merge` skips
        re-merging an already-merged MR and waits on the target pipeline; `mr` retains
        title and description in case creation did not complete.
        """
        if not self.command:
            return ""
        flags = ["--apply"] if self.apply else []
        if not self._stepwise:
            return " ".join([self.command, *flags])
        if not step or step not in STEPS:
            return ""
        key = "--step" if self._single else "--from-step"
        range_parts = [key, step]
        if self._to_step and not self._single:
            range_parts.extend(["--to-step", self._to_step])
        if self.merge and self.merge_key:
            flags.append(self.merge_key)
        if self.force:
            flags.append("--force")
        if self.ready:
            flags.append("--ready")
        if step == "mr":
            if self.draft:
                flags.append("--draft")
            if self.title:
                flags.append(f"--title {_word(self.title)}")
            if self.description_file:
                flags.append(f"--description-file {_word(self.description_file)}")
            elif self.description.strip():
                flags.append(f"--description {_word(self.description)}")
        return " ".join([self.command, *range_parts, *flags])

    def _worktree_commands(self, repo_path: str, existing_worktree: str = "") -> tuple[str, str]:
        """Ready-to-run commands for creating a temporary branch worktree (or reusing an
        already checked-out worktree) and retrying inside it.
        """
        repo_dir = Path(repo_path or self.repo or ".")
        if existing_worktree:
            wt_path = str(existing_worktree)
            worktree_cmd = ""
        else:
            slug = re.sub(r"[^0-9A-Za-z._-]+", "-", str(self.branch or "")).strip("-._")[:40] or "branch"
            wt_path = str(repo_dir.parent / f"{repo_dir.name}-wt-{slug}")
            worktree_cmd = f"git -C {_word(str(repo_dir))} worktree add {_word(wt_path)} {_word(self.branch)}"
        repeat = self._resume("mr")
        if repeat:
            old_repo = f"--repo {_word(str(self.repo))}" if self.repo not in ("", ".") else ""
            new_repo = f"--repo {_word(wt_path)}"
            if old_repo and old_repo in repeat:
                repeat = repeat.replace(old_repo, new_repo, 1)
            else:
                parts = repeat.split(" ", 2)
                if len(parts) >= 2:
                    tail = f" {parts[2]}" if len(parts) == 3 else ""
                    repeat = f"{parts[0]} {parts[1]} {new_repo}{tail}"
                else:
                    repeat = f"{repeat} {new_repo}"
        else:
            sub = "mr-create" if (self.merge_key or not self.issue_key) else "task-close"
            parts = ["devflowctl", sub, "--repo", _word(wt_path)]
            if sub == "mr-create":
                parts.extend(["--source", _word(self.branch)])
                if self.issue_key:
                    parts.extend(["--issue", _word(self.issue_key)])
            else:
                parts.extend(["--issue", _word(self.issue_key), "--branch", _word(self.branch)])
            if self.apply:
                parts.append("--apply")
            if self.merge and self.merge_key:
                parts.append(self.merge_key)
            if self.force:
                parts.append("--force")
            repeat = " ".join(parts)
        return worktree_cmd, repeat

    def _resume_line(self, step: str, note: str = "") -> str:
        """Progress line with continuation at the start of a long wait; empty if there is nothing
        to report.

        Printed before the first poll line so a process killed mid-wait still leaves it
        in output. `note` describes what is already done and what the continuation will
        skip.
        """
        resume = self._resume(step)
        if not resume:
            return ""
        return f"если прогон снимут, продолжить – {resume}" + (f" ({note})" if note else "")

    def _has_description(self) -> bool:
        """Whether the MR description is provided via `--description-file` or `--description`."""
        return bool(self.description_file or self.description.strip())

    def _description_text(self) -> str:
        """MR description text from `--description-file` or `--description`."""
        if self.description_file:
            return read_text(self.description_file)
        return self.description if self.description.strip() else ""

    def _description_source(self) -> str:
        """Source of the MR description for plan lines."""
        return f"из {self.description_file}" if self.description_file else "из --description"

    # -- helpers ---------------------------------------------------------------

    def load_branch_state(self):
        """Branch state, read once per run and updated after actions."""
        if self.cloneless:
            project = self.need_project()
            card, reply = gitlab.branch_card(self.gitlab, project, self.branch)
            if not reply.ok and reply.status != 404:
                gitlab._refuse(reply, f"ветка {self.branch}")
            remote_sha = str(((card or {}).get("commit") or {}).get("id") or "")
            self.branch_state = {
                "repo": self.repo,
                "cloneless": True,
                **({"cloneless-reason": self.cloneless_reason} if self.cloneless_reason else {}),
                "local-sha": "",
                "remote-sha": remote_sha,
                "pushed": bool(remote_sha),
                "clean": True,
                "changed-files": [],
                "current-branch": self.branch if remote_sha else "",
                "target-merged-in": None,
            }
            self.expected_sha = remote_sha
            return self.branch_state
        if not vcs.is_repo(self.repo):
            hint = (
                "укажите каталог ветки в --repo либо задайте --project, --source и --target "
                "для работы без локального клона"
                if self.merge_key == "--merge"
                else "укажите каталог ветки задачи в --repo"
            )
            raise ConfigError(f"каталог {self.repo} не является рабочим деревом git ({hint})")
        self.branch_state = vcs.branch_state(self.repo, self.branch, self.target)
        self.expected_sha = self.branch_state.get("local-sha") or self.branch_state.get("remote-sha") or ""
        return self.branch_state

    def load_issue(self):
        """Jira issue; `None` if absent or inaccessible (reason is recorded in the step report)."""
        if self.issue is not None:
            return self.issue, None
        data, reply = jira.issue(self.jira, self.issue_key)
        self.issue = data
        return data, reply

    def need_project(self):
        """GitLab project ID or "group/project" path.

        Resolution order: CLI argument -> profile project section -> working directory
        remote. The remote is the usual source since a cloned repo already knows its
        origin and needs no explicit project ID. Resolved lazily so running only the
        `jira` step does not require GitLab.
        """
        if self.project:
            return self.project
        self.project, self.project_source = gitlab.project_from_remote(
            self.profile, self.repo, section=self.settings.project_key
        )
        return self.project

    def settle_target(self) -> None:
        """Fallback MR target when neither `--target` nor a profile project section specifies one.

        Because individual repositories may use a different default branch (e.g. `main`)
        than the profile default (e.g. `master`), the target is read from the GitLab
        project metadata (`default_branch`). For branches without an issue, the profile
        section is first matched by `gitlab-project`. If project metadata cannot be
        fetched, the profile default is kept with the reason recorded in
        `target-source`; errors here do not abort the run since later steps report
        project errors themselves.
        """
        if self.target_settled or self.gitlab is None:
            return
        self.target_settled = True
        try:
            project = self.need_project()
        except ConfigError as error:
            self.target_source = f"умолчание контура: проект GitLab не определён ({error})"
            return
        found, source = self.profile.target_for_gitlab(project) if not self.issue_key else ("", "")
        if found:
            self.target, self.target_source = found, source
        else:
            try:
                card, reply = gitlab.project_card(self.gitlab, project)
                reason = "" if card else gitlab.explain(reply, f"проект {project}")
            except TransportError as error:
                card, reason = None, str(error)
            branch = str((card or {}).get("default_branch") or "").strip()
            if branch:
                self.target = branch
                self.target_source = f"ветка по умолчанию проекта GitLab {project}"
            else:
                self.target_source = (
                    f"умолчание контура: ветка по умолчанию проекта {project} не прочитана"
                    + (f" ({reason})" if reason else "")
                )
        self.log(f"целевая ветка: {self.target} ({self.target_source})")

    def project_card(self) -> dict:
        """Project settings for the report, using the active run target."""
        return {**self.settings.card(), "target": self.target}

    def load_mr(self, refresh: bool = False):
        """Current MR for the source branch.

        Reads strictly (`strict=True`): auth failures (401/403), invisible projects (404
        on branch MR listing), or a missing MR (404 on a resolved `iid`) fail
        immediately instead of collapsing into `[]`/`None` like "no MR yet" (which
        returns 200 `[]` and passes `strict`). Distinguishing these prevents `pipeline`
        from waiting until `--pipeline-timeout` and prevents `step_mr` from creating a
        duplicate MR when an existing one is unreachable.
        """
        if self.mr is not None and not refresh:
            return self.mr
        found = gitlab.merge_requests(
            self.gitlab, self.need_project(), self.branch, self.target, strict=True
        )
        picked = gitlab.pick_merge_request(found, self.target)
        if picked and picked.get("iid"):
            # The list endpoint returns a truncated MR object; `head_pipeline` and
            # `detailed_merge_status` are only present in the single-MR response.
            full = gitlab.merge_request(self.gitlab, self.project, picked["iid"], strict=True)
            picked = full or picked
        self.mr = picked
        return picked

    def _read_mr_for_wait(self, *, refresh: bool, flush_step: str) -> tuple:
        """Initial MR lookup for waiting steps (`pipeline`, `merge`), retrying on the `--poll`
        interval until a definitive response arrives (an MR object or 200 `[]`), with
        the first attempt executed immediately. Unlike `load_mr` (which `step_mr` calls
        once strictly), transient 5xx/network errors are tracked via `PollFailures`
        under `--poll-failures` and a dedicated `--pipeline-timeout` budget separate
        from the subsequent readiness poll (see `commands.py`). Auth errors (401/403)
        and 404 on the MR listing still fail immediately; once a response arrives, the
        caller applies normal initial-read checks (`[skip ci]`, draft, merged, or
        absent) before starting its own readiness wait.

        Returns `(mr, PollOutcome)`. When `PollOutcome.exhausted` or `.expired` is set,
        `mr` is `None` and the caller must stop without an unguarded re-read; otherwise
        `PollOutcome.failures` holds this phase's failure stats for the step report.
        """
        polling = PollFailures(self.poll_failures)
        try:
            return self.load_mr(refresh=refresh), PollOutcome(failures=polling)
        except GitLabRefusal:
            raise
        except GitLabServerError as error:
            polling.record_server_error(error)
            self.log(f"первое чтение MR (сервер): {error}; опрос продолжится")
        except TransportError as error:
            if polling.record_failure(error):
                return None, PollOutcome(exhausted=True, failures=polling)
            self.log(f"первое чтение MR не удалось: {error}; опрос продолжится")

        started = self.clock()
        deadline = started + self.pipeline_timeout
        box: dict = {}

        def refresh_mr():
            box["mr"] = self.load_mr(refresh=True)

        def is_waiting():
            return "mr" not in box

        def wait_line():
            # Include elapsed time here too so the terminal line updates instead of looking
            # frozen.
            return (
                f"MR ветки {self.branch} ещё не прочитан, {self._spent_words(started)}, "
                f"опрос через {self.poll} с"
            )

        outcome = self._poll(
            refresh=refresh_mr, is_waiting=is_waiting, wait_line=wait_line,
            flush_step=flush_step, deadline=deadline, poll_failures=polling,
        )
        if outcome.exhausted or outcome.expired:
            return None, outcome
        return box.get("mr"), outcome

    # -- step 1: branch and merge request -------------------------------------

    def step_mr(self) -> dict:
        if self.branch == self.target:
            # Checking out the target branch defaults it as the source branch too, and GitLab
            # rejects same-branch MRs; abort before pushing or making API calls.
            from_repo = self.branch_source.startswith(CURRENT_BRANCH_SOURCE)
            return {
                "step": "mr",
                "status": "blocked",
                "message": (
                    f"ветка {self.branch} и есть целевая: MR из неё в неё же не заводится"
                    + (
                        f"; каталог {self.repo} стоит на целевой ветке – назовите ветку MR "
                        "ключом --source либо запустите команду из рабочего дерева этой ветки"
                        if from_repo
                        else ""
                    )
                ),
            }
        state = self.load_branch_state()
        mr = self.load_mr()
        card = gitlab.mr_card(mr)
        result = {
            "step": "mr",
            "branch": {
                **({"cloneless": True} if state.get("cloneless") else {}),
                **(
                    {"cloneless-reason": state["cloneless-reason"]}
                    if state.get("cloneless-reason")
                    else {}
                ),
                "local-sha": state["local-sha"],
                "remote-sha": state["remote-sha"],
                "pushed": state["pushed"],
                "clean": state["clean"],
                "current-branch": state["current-branch"],
                "target-merged-in": state["target-merged-in"],
            },
            "merge-request": card,
        }

        if mr and mr.get("state") == "merged":
            # A merged MR reflects branch history: if HEAD matches what was merged (or is
            # already in target), nothing remains to close. However, follow-up work on the same
            # branch may advance HEAD past the merged commit, so a new MR must be created rather
            # than treating the branch as already done.
            head = state["local-sha"] or state["remote-sha"] or ""
            merged_sha = mr.get("sha") or ""
            if not head or head == merged_sha or self._already_in_target():
                self.expected_sha = merged_sha or self.expected_sha
                return {
                    **result,
                    **self._merged_head_changes(state),
                    "status": "done",
                    "message": f"MR !{card['iid']} уже слит",
                }
            self.log(f"MR !{card['iid']} слит, но ветка ушла вперёд – нужен новый MR")
            result["previous-merge-request"] = card
            result["merge-request"] = None
            self.mr = mr = None
            card = {}

        if not mr and not state["local-sha"] and not state["remote-sha"]:
            if state.get("cloneless"):
                absence = (
                    f"ветка {self.branch} не найдена в удалённом GitLab проекта {self.project} "
                    "(проверьте имя ветки и что она запушена)"
                )
            else:
                absence = vcs.branch_absence_reason(state)
                mismatch = self._repo_project_mismatch()
                if mismatch:
                    absence += (
                        f"; {mismatch} – укажите каталог проекта {self.project} "
                        "в --repo либо не передавайте --repo при явных --project и --source"
                    )
            return {
                **result,
                "status": "blocked",
                "message": absence + "; MR по этой ветке тоже не найден – закрывать нечего",
            }

        # No MR found, yet the branch is already in target (merged, closed, and deleted); stop
        # instead of planning a duplicate MR. Exception: a dirty working tree, since a fresh
        # branch before its first commit also points to an ancestor of `origin/<target>` while
        # local changes await commit.
        if not mr:
            merged_already = self._already_in_target()
            if merged_already:
                uncommitted = self._uncommitted_before_mr(state, merged_already)
                if uncommitted:
                    return {**result, **uncommitted}
                return {**result, **merged_already, **self._merged_head_changes(state)}

        # MR title combines the Jira issue key and summary so GitLab links the MR to the issue;
        # for branches without an issue, the author provides the title manually.
        title = self.title
        title_note = ""
        if not title and self.issue_key:
            data, reply = self.load_issue()
            if data:
                title = gitlab.expected_title(self.issue_key, jira.issue_card(data)["summary"])
            else:
                title_note = jira.explain(reply, self.issue_key) if reply else "задача не прочитана"
        elif not title:
            title_note = "заголовок задаётся аргументом --title: задачи, из которой его взять, нет"
        if self.draft and title:
            title = gitlab.draft_title(title)
        result["expected-title"] = title
        # Validate `--title` before creating the MR so an invalid title format is rejected
        # upfront rather than failing verification right after creation.
        if self.issue_key and self.title and not gitlab.title_matches(self.title, self.issue_key):
            return {
                **result,
                "status": "blocked",
                "message": (
                    f"заголовок из --title \"{self.title}\" не начинается ключом задачи "
                    f"{self.issue_key} – GitLab не свяжет MR с задачей; исправьте --title, "
                    f"например \"{gitlab.expected_title(self.issue_key, self.title)}\""
                ),
            }

        # Existing MR titles are updated only via explicit MR edits: `--title` always overwrites
        # the title, whereas without `--title` it is updated only if missing the issue key
        # (preserving custom titles that already start with the key). Draft status changes only
        # when explicitly requested.
        rename_to, draft_change = self._title_change(mr, title)

        # For an existing open MR, update the description only when one is explicitly provided
        # and differs from the current MR description, so re-runs do not overwrite manual edits.
        rewrite_description = ""
        if mr and mr.get("state") == "opened" and self._has_description():
            wanted = self._description_text()
            if wanted.strip() and wanted.strip() != (mr.get("description") or "").strip():
                rewrite_description = wanted

        resolved_reviewers = []
        reviewer_ids = None
        update_reviewers = False
        if self.reviewer:
            resolved_reviewers, rev_error = gitlab.resolve_reviewers(self.gitlab, self.reviewer)
            if rev_error:
                return {**result, "status": "blocked", "message": rev_error}
            reviewer_ids = [item["id"] for item in resolved_reviewers]
            result["reviewers"] = resolved_reviewers
            if mr and mr.get("state") == "opened":
                current_ids = gitlab.mr_reviewer_ids(mr)
                update_reviewers = set(current_ids) != set(reviewer_ids)

        # Foreign issue keys in the MR text cause GitLab-Jira integration to attach permanent
        # links and comments to those issues. Dry runs warn on them, while `--apply` aborts
        # before any git or MR write unless allowed via `--allow-keys` (`--force` intentionally
        # does not bypass this check).
        texts = self._mr_texts(mr, title, rename_to)
        written = self._written_texts(mr, texts, rename_to, rewrite_description)
        mentioned = self._mentioned_keys(texts)
        blocked = [
            key for key in self._foreign_keys_to_write(written) if key not in self.allowed_keys
        ]
        if mentioned:
            permitted = [key for key in mentioned["foreign"] if key in self.allowed_keys]
            if permitted:
                mentioned["allowed"] = permitted
            result["description-keys"] = mentioned
        if blocked and self.apply:
            # No retry command is suggested here intentionally: foreign keys are usually
            # accidental and should be removed from the description rather than allowlisted.
            return {
                **result,
                "status": "blocked",
                "message": gitlab.foreign_keys_refusal(
                    blocked, where=gitlab.keys_place(blocked, **written)
                ) + self._summary_title_note(blocked, written),
            }
        unallowed = [
            key for key in (mentioned or {}).get("foreign", []) if key not in self.allowed_keys
        ]
        warning = gitlab.foreign_keys_warning(
            unallowed, stops=bool(blocked), where=gitlab.keys_place(unallowed, **texts)
        )
        if warning:
            warning += self._summary_title_note(unallowed, texts)
            result["warning"] = warning
            self.event(f"внимание: {warning}")

        if not self.apply:
            # Commit messages to be pushed are scanned by the integration just like the
            # description; dry runs warn on any foreign issue keys found in them.
            self._commit_keys_outcome(result, self._commit_keys(state))
            plan = []
            if state["local-sha"] and state["target-merged-in"] is False:
                plan.append(f"влить {self.target} в ветку задачи")
            if state["local-sha"] and not state["pushed"]:
                plan.append("запушить ветку в origin")
            if not mr:
                rev_tail = (
                    f" (ревьюер: {', '.join(item['username'] for item in resolved_reviewers)})"
                    if resolved_reviewers else ""
                )
                plan.append(
                    (f"создать MR с заголовком \"{title}\"" if title else "создать MR") + rev_tail
                )
            if rename_to:
                plan.append(_rename_words(card, rename_to, draft_change))
            if rewrite_description:
                plan.append(
                    f"перенести описание {self._description_source()} в MR !{card.get('iid')}"
                )
            if update_reviewers:
                plan.append(
                    f"назначить ревьюером MR !{card.get('iid')}: "
                    + ", ".join(item["username"] for item in resolved_reviewers)
                )
            if not plan:
                if mr and state.get("cloneless"):
                    done_msg = f"MR !{card.get('iid')} открыт{_draft_note(card)}, ветка есть в GitLab"
                elif mr:
                    done_msg = (
                        f"MR !{card.get('iid')} открыт{_draft_note(card)}, ветка запушена "
                        f"и {self.target} в ней есть"
                    )
                else:
                    done_msg = "делать нечего"
                return {**result, "status": "done", "message": done_msg}
            # Unmarking draft together with merging the target branch triggers a fresh MR
            # pipeline after the merge commit; the plan calls out the no-merge option before
            # making changes.
            undraft_only = ""
            if (
                draft_change and not draft_change["to"]
                and state["local-sha"] and state["target-merged-in"] is False
            ):
                undraft_only = (
                    f". Снять только пометку, не вливая {self.target} и не запуская конвейер "
                    f"заново, – mr-update {card.get('iid')} --ready --apply"
                )
            return {
                **result,
                # Dry runs report a stop rather than a plan when a new MR has no title, since
                # `--apply` cannot create an untitled MR and a downstream `pipeline` plan would
                # look falsely valid.
                "status": "blocked" if (not mr and not title) else "planned",
                "message": "; ".join(plan) + (f". {title_note}" if title_note else "")
                + undraft_only,
                "plan": plan,
            }

        # -- execution -------------------------------------------------------------
        if self.cloneless:
            state = self.load_branch_state()
            if not state["remote-sha"]:
                return {
                    **result,
                    "status": "failed",
                    "message": f"ветка {self.branch} не найдена в удалённом GitLab проекта {self.project}",
                }
            result["branch"] = {
                "cloneless": True,
                **({"cloneless-reason": self.cloneless_reason} if self.cloneless_reason else {}),
                "local-sha": "",
                "remote-sha": state["remote-sha"],
                "pushed": True,
                "target-merged-in": None,
            }
            self.expected_sha = state["remote-sha"]
        else:
            if not state["clean"]:
                outcome = {
                    **result,
                    "status": "failed",
                    "message": "рабочее дерево не чисто – закоммитьте или спрячьте правки: "
                    + ", ".join(state["changed-files"]),
                }
                if _only_pycache_changes(state["changed-files"], repo=self.repo):
                    outcome["hint"] = i18n.t("mr.dirty-pycache-hint")
                return outcome
            if state["current-branch"] != self.branch:
                existing_wt = vcs.find_branch_worktree(state["repo"], self.branch)
                if existing_wt and Path(existing_wt).resolve() == Path(state["repo"]).resolve():
                    existing_wt = ""
                worktree_cmd, repeat_cmd = self._worktree_commands(
                    state["repo"], existing_worktree=existing_wt
                )
                if existing_wt:
                    return {
                        **result,
                        "status": "failed",
                        "worktree-hint": {
                            "existing-worktree": existing_wt,
                            "repeat": repeat_cmd,
                        },
                        "message": (
                            f"каталог {state['repo']} стоит на ветке \"{state['current-branch']}\", "
                            f"а закрывается \"{self.branch}\". Переключение веток инструмент не делает; "
                            f"ветка уже открыта в worktree {existing_wt} – повторите команду с её "
                            f"каталогом: {repeat_cmd}"
                        ),
                    }
                return {
                    **result,
                    "status": "failed",
                    "worktree-hint": {"worktree": worktree_cmd, "repeat": repeat_cmd},
                    "message": (
                        f"каталог {state['repo']} стоит на ветке \"{state['current-branch']}\", "
                        f"а закрывается \"{self.branch}\". Переключение веток инструмент не делает: "
                        "каталог может быть чужим worktree; "
                        f"поднимите временный worktree: {worktree_cmd}; "
                        f"затем повторите: {repeat_cmd}"
                    ),
                }

            self.log(f"git fetch origin в {state['repo']}")
            fetched, message = vcs.fetch(self.repo, target=self.target)
            if not fetched:
                return {**result, "status": "failed", "message": f"git fetch не выполнился: {message}"}

            state = self.load_branch_state()
            # Check commit messages for foreign issue keys against fresh `origin` refs before
            # merging or pushing, since pushed commits immediately trigger GitLab-Jira links.
            refused = self._commit_keys_outcome(result, self._commit_keys(state))
            if refused:
                return refused
            if state["target-merged-in"] is False:
                self.log(f"git merge origin/{self.target}")
                merged, message, conflicts = vcs.merge(self.repo, f"origin/{self.target}")
                if not merged:
                    return {
                        **result,
                        "status": "failed",
                        "conflicts": conflicts,
                        "message": (
                            f"конфликт при вливании {self.target} в ветку задачи: "
                            + ", ".join(conflicts or ["файлы не определены"])
                            + ". Инструмент конфликты НЕ разрешает: в общем файле хэндоффа надо "
                            "сохранить разделы соседних задач, а не выбрать сторону. Дерево "
                            "оставлено в конфликте – разрешите, закоммитьте и повторите "
                            "с --step mr"
                        ),
                    }
                state = self.load_branch_state()
                result["merged-target"] = message[:300]

            if not state["pushed"]:
                self.log(f"git push origin {self.branch}")
                pushed, message = vcs.push(self.repo, self.branch)
                if not pushed:
                    return {**result, "status": "failed", "message": f"git push не выполнился: {message}"}
                state = self.load_branch_state()
                # Verify by comparing SHAs rather than relying on the `push` exit code.
                if not state["pushed"]:
                    return {
                        **result,
                        "status": "failed",
                        "message": (
                            f"после push SHA в origin ({state['remote-sha'][:8]}) не совпал с локальным "
                            f"({state['local-sha'][:8]})"
                        ),
                    }
            result["branch"] = {
                "local-sha": state["local-sha"],
                "remote-sha": state["remote-sha"],
                "pushed": state["pushed"],
                "target-merged-in": state["target-merged-in"],
            }
            self.expected_sha = state["local-sha"]

        # Title sent to GitLab in this run (create or rename) to verify against the re-read MR;
        # untouched MRs are not checked so user-chosen key-prefixed titles remain valid.
        sent_title = ""
        if not mr:
            if not title:
                # The previous MR for this branch was merged and the branch advanced, so a new
                # MR is being created and requires a title.
                previous = result.get("previous-merge-request") or {}
                merged_note = (
                    f"MR !{previous.get('iid')} этой ветки уже слит, а ветка ушла вперед – "
                    "нужен новый MR; " if previous else ""
                )
                return {
                    **result,
                    "status": "failed",
                    "message": merged_note + "нечем озаглавить MR: "
                    + (title_note or "не задан --title"),
                }
            description = self._description_text()
            self.log(f"создание MR \"{title}\"")
            mr_diag = {}
            created, reply = gitlab.create_merge_request(
                self.gitlab,
                self.project,
                source=self.branch,
                target=self.target,
                title=title,
                description=description,
                reviewer_ids=reviewer_ids,
                remove_source_branch=self.remove_source_branch,
                sleep=self.sleep,
                diagnose=True,
                expected_sha=state["remote-sha"] or state["local-sha"] or "",
                diagnostics=mr_diag,
                log=self.log,
            )
            if not created:
                failure = {
                    **result,
                    "status": "failed",
                    "message": f"GitLab не создал MR (HTTP {reply.status}): {reply.text[:300]}",
                }
                if mr_diag:
                    failure["mr-create-diagnostic"] = mr_diag
                    verdict = mr_diag.get("verdict") or ""
                    url = mr_diag.get("request-url") or ""
                    extra = ", ".join(
                        part for part in (
                            f"запрос {url}" if url else "",
                            f"вердикт: {verdict}" if verdict else "",
                        )
                        if part
                    )
                    if extra:
                        failure["message"] += f" ({extra})"
                return failure
            if mr_diag and (mr_diag.get("verdict") or mr_diag.get("attempts")):
                result["mr-create-diagnostic"] = mr_diag
            used_project = mr_diag.get("project-used") or self.project
            mr = gitlab.merge_request(self.gitlab, used_project, created["iid"]) or created
            self.mr = mr
            sent_title = title
            if not self._has_description():
                result["note"] = (
                    "описание MR пустое – текст пишет человек (--description или --description-file)"
                )
        elif rename_to or rewrite_description or update_reviewers:
            renamed = bool(rename_to) and gitlab.ready_title(rename_to) != gitlab.ready_title(
                card.get("title") or "", legacy=True
            )
            what = " и ".join(
                part
                for part, wanted in (
                    ("пометки черновика", bool(draft_change)),
                    ("заголовка", renamed),
                    ("описания", bool(rewrite_description)),
                    ("ревьюеров", bool(update_reviewers)),
                )
                if wanted
            )
            self.log(f"обновление {what} MR !{mr.get('iid')}")
            updated, reply = gitlab.update_merge_request(
                self.gitlab, self.project, mr.get("iid"),
                title=rename_to or None,
                description=rewrite_description if rewrite_description else None,
                reviewer_ids=reviewer_ids if update_reviewers else None,
            )
            if not updated:
                return {
                    **result,
                    "status": "failed",
                    "message": (
                        f"GitLab не обновил MR !{mr.get('iid')} ({what}, "
                        f"HTTP {reply.status}): {reply.text[:300]}"
                    ),
                }
            # Verify by re-reading rather than trusting the PUT response.
            mr = gitlab.merge_request(self.gitlab, self.project, mr.get("iid")) or updated
            self.mr = mr
            if rename_to:
                sent_title = rename_to
                result["renamed-from"] = card.get("title")
            if draft_change:
                result["draft-change"] = draft_change
            if rewrite_description:
                result["description-written"] = True

        card = gitlab.mr_card(mr)
        result["merge-request"] = card
        # Verify that the re-read MR targets the expected branch from our source branch and
        # starts with the issue key.
        problems = []
        if mr.get("source_branch") != self.branch:
            problems.append(f"источник MR – {mr.get('source_branch')}, а не {self.branch}")
        if mr.get("target_branch") != self.target:
            problems.append(f"цель MR – {mr.get('target_branch')}, а не {self.target}")
        actual_title = (card.get("title") or "").strip()
        if sent_title and actual_title != sent_title.strip():
            problems.append(
                f"GitLab сохранил MR с заголовком \"{actual_title}\", а отправлен "
                f"\"{sent_title}\""
            )
        elif self.issue_key and not gitlab.title_matches(actual_title, self.issue_key):
            problems.append(
                f"заголовок MR – \"{actual_title}\" – не начинается с ключа "
                f"{self.issue_key}, и Jira не свяжет MR с задачей; сам заголовок не "
                "исправится – задайте --title"
            )
        # Rely on the server's draft flag rather than the title text, as draft markers vary
        # across GitLab versions.
        if draft_change and card.get("draft") != draft_change["to"]:
            problems.append(
                f"GitLab оставил MR !{card['iid']} черновиком: заголовок \"{actual_title}\", "
                "поле draft – true"
                if not draft_change["to"]
                else f"GitLab не пометил MR !{card['iid']} черновиком: заголовок \"{actual_title}\""
            )
        if reviewer_ids:
            actual_rev_ids = set(gitlab.mr_reviewer_ids(mr))
            missing_rev = [
                item["username"] for item in resolved_reviewers if item["id"] not in actual_rev_ids
            ]
            if missing_rev:
                result["verified"] = False
                problems.append(
                    f"GitLab не сохранил ревьюера MR !{card['iid']}: {', '.join(missing_rev)}"
                )
            else:
                result["verified"] = True
        if problems:
            return {**result, "status": "failed", "message": "; ".join(problems)}
        undrafted = bool(draft_change) and not draft_change["to"]
        # Target branch merged in this same step is a material change: the branch head moves, so
        # the pipeline will run on the NEW commit.
        merged_target = merged_target_words(result, self.target)
        return {
            **result,
            "status": "ok",
            "message": f"MR !{card['iid']} открыт"
            + (", пометка черновика снята" if undrafted else _draft_note(card))
            + f": {card['url']}"
            + (f"; {merged_target}" if merged_target else ""),
        }

    def _mr_texts(self, mr, title: str, rename_to: str) -> dict:
        """MR text proposed by this run: {"title", "description"}.

        Description comes from --description-file. Title is what will be sent to GitLab:
        creation title for a new MR, rename title for an open MR, or --title as-is
        otherwise. A title derived from the issue summary is checked the same way as
        --title, because a summary like "Work on PROJ-123" links the MR to that issue
        just like the description does.
        """
        if not mr:
            wanted_title = title or ""
        else:
            wanted_title = rename_to or self.title
        return {
            "title": wanted_title or "",
            "description": self._description_text(),
        }

    def _own_keys(self) -> list:
        """Own issue keys: from the branch name and the current run's issue key."""
        return gitlab.jira_keys(self.branch) + ([self.issue_key] if self.issue_key else [])

    def _summary_title_note(self, keys, texts: dict) -> str:
        """Hint for an issue key in a title derived from the issue summary, since there is no file
        to edit it out of.

        Empty if the title was set via --title or contains no issue keys.
        """
        if self.title or not set(keys) & set(gitlab.jira_keys(texts["title"])):
            return ""
        return "; заголовок собран из темы задачи – свой заголовок задается ключом --title"

    def _mentioned_keys(self, texts: dict) -> dict:
        """Issue keys in the text that the mr step writes to the MR: description from file and
        title.

        Empty dict if there is no text or no keys at all.
        """
        text = "\n".join(part for part in (texts["description"], texts["title"]) if part)
        if not text:
            return {}
        found = gitlab.mentioned_keys(text, own=self._own_keys(), projects=self.profile.projects)
        return found if any(found.values()) else {}

    @staticmethod
    def _written_texts(mr, texts: dict, rename_to: str, rewrite_description: str) -> dict:
        """Subset of MR text this run will send to GitLab: {"title", "description"}.

        A new MR receives both the file description and title; an open MR sends only
        what changed (a differing description and/or rename title). An unchanged
        description already in the MR is not rewritten and should not block the step.
        """
        creating = not mr
        return {
            "title": texts["title"] if creating or rename_to else "",
            "description": texts["description"] if creating or rewrite_description else "",
        }

    def _foreign_keys_to_write(self, written: dict) -> list:
        """Foreign issue keys in the text this run will send to the MR (_written_texts).

        Excludes own keys and out-of-scope project keys (gitlab.mentioned_keys).
        """
        text = "\n".join(part for part in (written["description"], written["title"]) if part)
        if not text:
            return []
        found = gitlab.mentioned_keys(text, own=self._own_keys(), projects=self.profile.projects)
        return found["foreign"]

    def _commit_keys(self, state: dict) -> dict:
        """Issue keys in branch commit messages, from the merge base with the target branch to
        HEAD.

        When the mr step pushes commits, GitLab-Jira integration links and comments on
        every referenced issue just like an MR description; parsing uses
        gitlab.mentioned_keys with own keys from the branch name and run issue. Commits
        already on origin were seen when pushed and are marked pushed.

        Returns {} if no keys are found, or checked: false with reason if commits could
        not be read.
        """
        head = state.get("local-sha") or ""
        if not head:
            return {}
        target_ref = f"refs/remotes/origin/{self.target}"
        base = vcs.merge_base(self.repo, target_ref, head)
        if not base:
            return {
                "checked": False,
                "reason": f"общий предок {target_ref} и головы {head[:8]} не найден",
            }
        commits, error = vcs.commit_log(self.repo, f"{base}..{head}")
        if error:
            return {"checked": False, "reason": f"сообщения коммитов не прочитаны: {error}"}
        remote = state.get("remote-sha") or ""
        pushed = set()
        if remote and vcs.commit_exists(self.repo, remote):
            known, _ = vcs.commit_log(self.repo, f"{base}..{remote}")
            pushed = {item["sha"] for item in known}
        found = {"own": [], "foreign": [], "key-like": [], "commits": []}
        for commit in commits:
            keys = gitlab.mentioned_keys(
                commit["message"], own=self._own_keys(), projects=self.profile.projects
            )
            for kind in ("own", "foreign", "key-like"):
                for key in keys[kind]:
                    if key not in found[kind]:
                        found[kind].append(key)
            if keys["foreign"]:
                found["commits"].append({
                    "sha": commit["sha"][:8],
                    "title": commit["title"],
                    "keys": keys["foreign"],
                    "pushed": commit["sha"] in pushed,
                })
        if not any(found[kind] for kind in ("own", "foreign", "key-like")):
            return {}
        if not found["commits"]:
            del found["commits"]
        return found

    def _commit_keys_outcome(self, result: dict, found: dict, *, wording=None):
        """Foreign issue keys in branch commits: fail before push under --apply, or warn in
        dry-run.

        Unpushed commits with keys not allowed by --allow-keys block the step before
        pushing under --apply, since GitLab-Jira links and comments cannot be undone by
        rewriting history. Commits already on origin are only reported; returns a step
        failure or None to continue, storing the analysis in result['commit-keys']. Pass
        wording to customize messages for non-branch record flows (target-push,
        RECORD_KEYS_WORDING).
        """
        wording = wording or {}
        where = {key: wording[key] for key in ("where", "reword") if key in wording}
        if not found:
            return None
        allowed = [key for key in found.get("foreign") or [] if key in self.allowed_keys]
        if allowed:
            found["allowed"] = allowed
        result["commit-keys"] = found

        def unallowed(items) -> list:
            keys = []
            for item in items:
                for key in item["keys"]:
                    if key not in self.allowed_keys and key not in keys:
                        keys.append(key)
            return keys

        commits = [item for item in found.get("commits") or [] if unallowed([item])]
        fresh = [item for item in commits if not item["pushed"]]
        pushed = [item for item in commits if item["pushed"]]
        if fresh and self.apply:
            return {
                **result,
                "status": "blocked",
                "message": gitlab.commit_keys_refusal(unallowed(fresh), fresh, **wording),
            }
        for warning in (
            gitlab.commit_keys_warning(unallowed(fresh), fresh, stops=True, **where),
            gitlab.commit_keys_warning(unallowed(pushed), pushed, pushed=True, **where),
        ):
            if warning:
                result["warning"] = "; ".join(part for part in (result.get("warning"), warning) if part)
                self.event(f"внимание: {warning}")
        return None

    def _wanted_draft(self, was_draft: bool) -> bool:
        """Target draft state for the MR.

        --ready clears draft status, a draft prefix in an explicit --title sets it, and
        otherwise the MR keeps its current state. --draft applies only to creation so
        re-running mr-create --draft to update the description does not re-mark an
        already readied MR as draft.
        """
        if self.ready:
            return False
        if self.title and gitlab.is_draft(self.title):
            return True
        return was_draft

    def _title_change(self, mr, title: str) -> tuple:
        """Compute the new title and draft-state transition for an open MR.

        Returns (title_to_write, draft_change), where "" leaves the title unchanged and
        None means no draft state change. Titles are compared without draft prefixes
        (e.g. "[Draft] topic" equals "Draft: topic"), and an explicit --title without a
        prefix preserves an existing draft state unless --ready is set.
        """
        if not mr or mr.get("state") != "opened":
            return "", None
        was_draft = gitlab.mr_is_draft(mr)
        actual = (mr.get("title") or "").strip()
        base = gitlab.undrafted_title(mr) if was_draft else actual
        wanted_base = base
        if self.title:
            wanted_base = gitlab.ready_title(self.title)
        elif title and self.issue_key and not gitlab.title_matches(base, self.issue_key):
            wanted_base = gitlab.ready_title(title)
        draft = self._wanted_draft(was_draft)
        if wanted_base == base and draft == was_draft:
            return "", None
        if draft and self.title and gitlab.is_draft(self.title):
            # User wrote the draft prefix explicitly in their chosen format.
            wanted = self.title
        else:
            wanted = gitlab.draft_title(wanted_base) if draft else wanted_base
        if not wanted:
            # Nothing remains after stripping the draft prefix; there is nothing to write, and
            # the merge step will report the failure.
            return "", None
        return wanted, ({"from": was_draft, "to": draft} if draft != was_draft else None)

    def _undraft(self, mr) -> tuple:
        """Clear draft status by editing the MR title: returns (refetched_mr, "") or (None, error).

        The GitLab REST API has no draft field on MR update, so the prefix is stripped
        via gitlab.ready_title and verified by re-reading the MR; if the server still
        reports it as draft, return an error.
        """
        iid = mr.get("iid")
        actual = (mr.get("title") or "").strip()
        wanted = gitlab.undrafted_title(mr)
        if not wanted:
            return None, (
                f"MR !{iid} – черновик, а без пометки от заголовка \"{actual}\" ничего не "
                "остаётся: задайте заголовок ключом --title шагом mr"
            )
        self.log(f"снятие пометки черновика с MR !{iid}: \"{actual}\" -> \"{wanted}\"")
        updated, reply = gitlab.update_merge_request(self.gitlab, self.project, iid, title=wanted)
        if not updated:
            return None, (
                f"GitLab не снял пометку черновика с MR !{iid} (HTTP {reply.status}): "
                f"{reply.text[:300]}"
            )
        fresh = gitlab.merge_request(self.gitlab, self.project, iid) or updated
        self.mr = fresh
        if gitlab.mr_is_draft(fresh):
            return None, (
                f"GitLab оставил MR !{iid} черновиком и после правки заголовка на "
                f"\"{fresh.get('title')}\": снимите пометку кнопкой Mark as ready или быстрым "
                "действием /ready в комментарии"
            )
        return fresh, ""

    # -- step 2: pipeline -----------------------------------------------------

    def _pipeline_report(self, pipeline) -> dict:
        if not pipeline:
            return {"pipeline": None, "jobs": {}}
        try:
            jobs, reply, _ = gitlab.pipeline_jobs_listing(self.gitlab, self.project, pipeline.get("id"))
            jobs_ok = reply.ok
        except TransportError as error:
            # Handle network failures as well as bad responses here: if the network drops at the
            # end of an expired wait, we should not lose the already collected report to an
            # unhandled exception.
            jobs, jobs_ok = [], False
            self.log(f"чтение джоб пайплайна не удалось: {error}")
        report = {"pipeline": self._pipeline_card(pipeline), "jobs": gitlab.summarize_jobs(jobs)}
        if not jobs_ok:
            # summarize_jobs([]) returns the same zero-count summary as a truly empty pipeline,
            # so without this field a read failure (e.g., 5xx after timeout) would silently look
            # like "pipeline has no jobs".
            report["jobs-error"] = "джобы не прочитаны"
        return report

    def _pipeline_card(self, pipeline):
        """Build a pipeline summary card without fetching jobs (pure function, no network I/O).

        Kept separate from _pipeline_report so that when polling retries are exhausted
        (see step_pipeline), the report still includes known pipeline details without
        querying jobs.
        """
        if not pipeline:
            return None
        return {
            "id": pipeline.get("id"),
            "status": pipeline.get("status"),
            "sha": pipeline.get("sha"),
            "url": pipeline.get("web_url"),
        }

    def _failed_jobs(self, summary: dict) -> list:
        """Collect failed jobs with the tail of each job's log.

        Logs are diagnostic only: a read failure attaches a note to the job without
        changing the step verdict, and 0 lines disables log fetching completely.
        """
        items = []
        for job in (summary or {}).get("failed") or []:
            card = {key: job.get(key) for key in ("id", "name", "stage", "failure-reason", "url")}
            if self.log_lines and job.get("id"):
                try:
                    text, reply = gitlab.job_trace(self.gitlab, self.project, job["id"])
                    card["log-tail"] = gitlab.log_tail(text, self.log_lines)
                    if not reply.ok:
                        card["log-error"] = f"лог не прочитан: HTTP {reply.status}"
                except TransportError as error:
                    card["log-tail"] = []
                    card["log-error"] = f"лог не прочитан: {error}"
            items.append(card)
        return items

    def _report_failed_jobs(self, summary: dict, result: dict, key: str = "failed-jobs") -> None:
        """Attach failed jobs to the step report and print their log tails to progress output.

        Progress output is for the human at the console, while the structured JSON
        report is for machine consumption.
        """
        failed = self._failed_jobs(summary) if (summary or {}).get("failed") else []
        if not failed:
            return
        result[key] = failed
        for job in failed:
            where = f" – {job['url']}" if job.get("url") else ""
            self.event(f"упала джоба {job.get('name')} ({job.get('stage')}){where}")
            if job.get("log-error"):
                self.log("  " + job["log-error"])
            tail = job.get("log-tail") or []
            if tail:
                self.log(f"  последние {len(tail)} строк лога:")
                for line in tail:
                    self.log("  | " + line)

    def _merged_before(self, mr) -> dict:
        """Check if the MR is already merged and the local branch has not advanced since.

        GitLab deletes the remote branch on merge, which otherwise makes
        _local_branch_divergence suggest re-pushing via --step mr; when already merged
        and unchanged, pipeline has nothing to verify (just as merge reports already
        merged). If the branch has new commits, a new MR is needed so the divergence
        stop remains. Returns {} if the MR is not merged or the branch moved ahead.
        """
        if (mr or {}).get("state") != "merged":
            return {}
        state = self.branch_state or (self.load_branch_state() if vcs.is_repo(self.repo) else {})
        head = state.get("local-sha") or state.get("remote-sha") or ""
        if head and head != (mr.get("sha") or "") and not self._already_in_target():
            return {}
        card = gitlab.mr_card(mr)
        return {
            "status": "done",
            "merge-request": card,
            "message": f"MR !{card.get('iid')} уже слит – {PIPELINE_BEHIND}",
        }

    def _local_branch_divergence(self):
        """Detect unpushed local commits so the pipeline step does not evaluate a stale remote
        head.

        The check is lenient when the local branch is absent (e.g. run outside the task
        repo), deferring to GitLab. Since this read-only step does not push, any
        divergence stops with a hint to run the mr step.
        """
        if self.cloneless or not vcs.is_repo(self.repo):
            return None
        state = self.load_branch_state()
        if not state["local-sha"] or state["pushed"]:
            return None
        remote = (state["remote-sha"] or "")[:8] or "ветки там нет"
        return {
            "status": "blocked",
            "branch": {
                "local-sha": state["local-sha"],
                "remote-sha": state["remote-sha"],
                "pushed": False,
            },
            "message": (
                f"локальная голова ветки {self.branch} – {state['local-sha'][:8]}, "
                f"в origin – {remote}: пайплайн MR проверял бы не ту версию; "
                "начните с --step mr – он запушит ветку и обновит MR"
            ),
        }

    def _branch_head(self, mr=None, *, fallback=None) -> tuple[str, str]:
        """Resolve the source branch head commit to be merged and record where it came from.

        Querying the branch endpoint (GET /repository/branches/<name>) takes priority
        over the MR object, whose sha reflects the last computed diff and can
        temporarily lag after a push along with head_pipeline. If the branch is gone
        (e.g. deleted after merge) or the network blips, fall back to local git and
        report that source explicitly.
        """
        try:
            head = gitlab.branch_head(self.gitlab, self.need_project(), self.branch)
        except (ConfigError, TransportError):
            head = ""
        if head:
            return head, "ветка GitLab"
        if fallback is not None:
            return fallback
        state = self.branch_state or {}
        local = state.get("remote-sha") or self.expected_sha
        if local:
            return local, "локальный git"
        return (mr or {}).get("sha") or "", "карточка MR"

    def _reread_head(
        self, mr, previous: str, previous_source: str, observed: dict
    ) -> tuple[str, str, str]:
        """Poll the current branch head; returns a third value recording if it changed.

        If a new commit is pushed while waiting for CI, the tracked head is updated to
        follow the new pipeline rather than timing out against a stale SHA. A transient
        read failure preserves the previous head instead of clearing it.
        """
        mr = mr or {}
        mr_sha = mr.get("sha") or ""
        mr_moved = mr_sha and mr_sha != observed["mr"]
        if mr_sha:
            observed["mr"] = mr_sha
        head, source = self._branch_head(mr, fallback=("", ""))
        if not head:
            head, source = (mr_sha, "карточка MR") if mr_moved else (previous, previous_source)
            # Track origin movement only for this MR's project; an unchanged origin may lag
            # behind the already observed MR head.
            url, _, _ = (mr.get("web_url") or "").partition("/-/merge_requests/")
            if (
                self.branch_state and url
                and not self.cloneless
                and vcs.is_repo(self.repo)
                and mr.get("source_project_id") == mr.get("target_project_id")
                and vcs.split_remote(url) == vcs.split_remote(vcs.remote_url(self.repo))
            ):
                remote = vcs.remote_sha(self.repo, self.branch)
                if remote and remote != observed["origin"]:
                    head, source = remote, "origin"
                    observed["origin"] = remote
        moved = ""
        if previous and head and head != previous:
            moved = f"{previous[:8]} -> {head[:8]}"
            self.event(
                f"голова ветки {self.branch} сменилась: {moved} (источник: {source}); "
                "дальше сторожим конвейер новой головы"
            )
        return head, source, moved

    def _pipeline_for(self, head: str, mr) -> tuple:
        """Pipeline for this exact head commit and the source that matched it.

        The MR card's `head_pipeline` is valid only when its `sha` matches the branch
        head; otherwise it reflects a stale run while GitLab recalculates the MR. In
        that case, query pipelines directly by commit (`?sha=...`): evaluate it if
        found, or keep waiting without acting on stale state.
        """
        pipeline = (mr or {}).get("head_pipeline")
        if not head or gitlab.pipeline_fresh(pipeline, head):
            return pipeline, "карточка MR"
        try:
            found = gitlab.pipelines_for_sha(self.gitlab, self.need_project(), head)
        except (ConfigError, TransportError):
            found = []
        picked = gitlab.pick_pipeline(found, head)
        return (picked, "поиск по коммиту") if picked else (pipeline, "карточка MR")

    @staticmethod
    def _waiting_tail(outcome, ready_words: str) -> str:
        """Wait-status suffix for a step message: whether it waited or was already ready.

        Shared by the `pipeline` and `merge` steps so their phrasing stays consistent,
        differing only in the zero-wait phrase (pipeline run already ready vs. merge
        immediately available).
        """
        if not outcome.ticks:
            return f"; {ready_words}"
        return (
            f"; дождались за {outcome.seconds} с (тактов опроса: {outcome.ticks}"
            f"{asleep_words(outcome.slept)})"
        )

    @staticmethod
    def _wait_outcome(outcome) -> dict:
        """Wait-summary report fields: outcome, elapsed wait time, and poll count.

        `slept` records host sleep duration in seconds during the wait (excluded from
        `waited`) and is present only when sleep occurred.
        """
        if outcome.expired or outcome.exhausted:
            kind = WAIT_EXPIRED
        elif outcome.ticks:
            kind = WAIT_WAITED
        else:
            kind = WAIT_READY
        fields = {"wait-outcome": kind, "waited": outcome.seconds, "ticks": outcome.ticks}
        if int(outcome.slept):
            fields["slept"] = int(outcome.slept)
        return fields

    def _waited(self, outcome=None) -> str:
        """Human-readable description of actual wait time, based on elapsed duration rather than
        timeout limit.

        Reporting the configured timeout only tells what was allowed, not whether the
        step finished immediately or waited for several minutes.
        """
        if not self.pipeline_timeout:
            return "ожидание выключено: --pipeline-timeout 0"
        if outcome is None or not outcome.ticks:
            return f"ожидание не потребовалось, предел {self.pipeline_timeout} с"
        return (
            f"ждали {outcome.seconds} с из {self.pipeline_timeout} "
            f"(тактов опроса: {outcome.ticks}{asleep_words(outcome.slept)})"
        )

    def _head_card(self, head: str, source: str, moves: list) -> dict:
        """Report fields for the branch head: resolved SHA and whether it changed while waiting."""
        return {"sha": head, "source": source, "moved": list(moves)}

    # -- head commit marked with [skip ci] ---------------------------------------

    def _skip_ci_case(self, pipeline, head: str) -> bool:
        """Return whether `[skip ci]` markers should be inspected.

        Commit markers are checked only when the head has no pipeline or only an empty
        (`skipped`) one; passing or failed runs are self-explanatory and do not need an
        extra MR commits request.
        """
        if not pipeline:
            return True
        return (pipeline.get("status") or "") == "skipped" and gitlab.pipeline_fresh(
            pipeline, head
        )

    def _skip_ci_marks(self, mr, head: str) -> dict:
        """`[skip ci]` markers across MR commits; empty dict if unreadable."""
        iid = (mr or {}).get("iid")
        if not iid:
            return {}
        try:
            commits, _, complete = gitlab.merge_request_commits(
                self.gitlab, self.need_project(), iid
            )
        except (ConfigError, TransportError):
            return {}
        return gitlab.skip_ci_state(commits, head, complete)

    def _last_green(self, marks: dict) -> dict:
        """Latest green pipeline on the branch for the newest commit without `[skip ci]`.

        A `[skip ci]` head (such as a handoff commit) often sits on top of tested code
        commits, so surfacing that prior run saves manual GitLab lookups. Inspects only
        the newest unmarked commit; if it is missing or not green, returns an explicit
        negative result rather than an empty dict.
        """
        plain = (marks or {}).get("last-plain") or {}
        sha = plain.get("id") or ""
        if not sha:
            return {}
        try:
            found = gitlab.pipelines_for_sha(self.gitlab, self.need_project(), sha)
        except (ConfigError, TransportError):
            return {}
        picked = gitlab.pick_pipeline(found, sha)
        card = gitlab.pipeline_card(picked) if picked else None
        green = bool(card and card.get("status") == "success")
        return {"commit": plain, "pipeline": card, "green": green}

    def _last_green_note(self, checked: dict) -> str:
        """Format the discovered run as text for the step message."""
        if not checked:
            return ""
        commit = checked["commit"]
        where = f"{(commit.get('id') or '')[:8]} (\"{commit.get('title') or ''}\")"
        if checked["green"]:
            return (
                f"; последний коммит без метки {where} проверен: конвейер "
                f"{checked['pipeline']['id']} зелёный"
            )
        if checked["pipeline"]:
            return (
                f"; у последнего коммита без метки {where} конвейер "
                f"{checked['pipeline']['id']} в состоянии \"{checked['pipeline']['status']}\""
            )
        return f"; у последнего коммита без метки {where} конвейера нет вовсе"

    def _skip_ci_outcome(self, mr, head: str, pipeline, base: dict) -> dict:
        """Handle a head commit marked with `[skip ci]` separately from a CI failure.

        GitLab either creates an empty `skipped` pipeline (zero jobs) or none at all,
        and retrying via the API reproduces the same `skipped` state rather than fixing
        it. If every commit in the MR carries `[skip ci]` (handoff, skills, docs), treat
        the step as ready; if code commits exist below the head, stop with status
        `skip-ci` (distinct from `failed` or `timeout`) and cite the latest pre-marker
        branch run so a human can decide whether to merge as is.
        """
        if not self._skip_ci_case(pipeline, head):
            return {}
        marks = self._skip_ci_marks(mr, head)
        if not marks or not marks.get("head-marked"):
            return {}
        title = marks["head"].get("title") or ""
        result = {**base, "skip-ci": marks}
        # Cite an empty run by ID and no run as absent; do not conflate GitLab's two responses
        # in the report.
        empty = (
            f"конвейер {pipeline.get('id')} пуст (skipped), другого не будет"
            if pipeline
            else "конвейера не будет"
        )
        marked_head = f"голова ветки {head[:8]} помечена [skip ci] (\"{title}\")"
        if marks.get("all-marked"):
            if self.apply:
                self.verified_sha = head
            return {
                **result,
                "status": "ok" if self.apply else "done",
                "message": (
                    f"{empty}: {marked_head}, и помечены все коммиты MR "
                    f"({marks['total']} шт.) – проверять нечего"
                ),
            }
        # Only the head is marked `[skip ci]`: cite the underlying code run to inform a
        # merge-as-is decision.
        checked = self._last_green(marks)
        plain = marks["total"] - marks["marked"]
        return {
            **result,
            "status": SKIP_CI,
            "last-green": checked or None,
            "message": (
                f"{empty}: {marked_head}, а ниже лежат коммиты без метки "
                f"({plain} из {marks['total']})"
                + self._last_green_note(checked)
                + "; перезапуск конвейера через API даёт тот же skipped, лечится "
                "обычным коммитом поверх (дальше --from-step mr) либо сознательным "
                "слиянием как есть (--from-step merge)"
            ),
        }

    # -- pipeline canceled because the target branch moved ahead -----------------

    def _target_moved_since(self, pipeline) -> dict:
        """Check whether commits were pushed to the target branch after the pipeline started.

        Pushing to the target branch (even with `[skip ci]`) cancels an active MR
        pipeline; push timestamps come from project events rather than commit dates,
        which can predate pipeline creation. Returns `{"checked": True, "moved",
        "since", "pushes"}` or `{"checked": False, "reason"}`; if events cannot be read,
        the step keeps its normal response and records the reason in the report.
        """
        since = gitlab.parse_time((pipeline or {}).get("created_at"))
        if since is None:
            return {"checked": False, "reason": "у карточки конвейера нет времени запуска"}
        # The API date filter is exclusive, so subtract one day to cover midnight boundaries and
        # timezones.
        after = (since.astimezone(timezone.utc) - timedelta(days=1)).date().isoformat()
        try:
            events, reply, complete = gitlab.push_events(
                self.gitlab, self.need_project(), after=after
            )
        except (ConfigError, TransportError) as error:
            return {"checked": False, "reason": f"события пушей не прочитаны: {error}"}
        if reply is not None and not reply.ok:
            return {"checked": False, "reason": gitlab.explain(reply, "события пушей проекта")}
        pushes = gitlab.target_pushes(events, self.target, since)
        moved = {
            "checked": True,
            "moved": bool(pushes),
            "since": pipeline.get("created_at"),
            "pushes": pushes,
        }
        if not complete:
            moved["listing-complete"] = False
        return moved

    def restart_flags(self) -> str:
        """Rerun flags starting from the `mr` step, matching the current run's options.

        Always includes `--apply` so the `mr` step merges the target branch and pushes,
        while preserving merge and `--ready` flags only if requested in this run.
        """
        flags = (
            "--apply",
            self.merge_key if self.merge and self.merge_key else "",
            "--force" if self.force else "",
            "--ready" if self.ready else "",
        )
        return " ".join(flag for flag in flags if flag)

    def _canceled_by_target(self, pipeline, result: dict) -> dict:
        """Handle a pipeline canceled after the target branch moved ahead; returns `{}` otherwise.

        Always records `target-moved` details in `result`, even when canceled without a
        target push or when events could not be read. Stops with `blocked` rather than
        `failed` since no jobs failed, and suggests rerunning from the `mr` step to
        merge the target branch and push.
        """
        if (pipeline or {}).get("status") != "canceled":
            return {}
        moved = self._target_moved_since(pipeline)
        result["target-moved"] = moved
        if not moved.get("moved"):
            return {}
        pushes = moved["pushes"]
        shown = ", ".join(
            f"{str(item.get('at') or '')[11:19]} {str(item.get('sha') or '')[:8]}"
            + (f" \"{_short_title(item.get('title'))}\"" if item.get("title") else "")
            for item in pushes[:3]
        ) + (f" и ещё {len(pushes) - 3}" if len(pushes) > 3 else "")
        started = str(moved.get("since") or "")[11:19]
        return {
            **result,
            "status": "blocked",
            "restart-from": "mr",
            "needs": self.restart_flags(),
            "message": (
                f"{self.target} ушёл вперёд, конвейер {pipeline.get('id')} снят: после "
                f"его запуска ({started}) в {self.target} "
                + ("пришёл пуш " if len(pushes) == 1 else f"пришли пуши ({len(pushes)}): ")
                + f"{shown} – влить {self.target} и перезапустить --from-step mr"
            ),
        }

    def _unread_mr_detail(self, outcome: PollOutcome) -> tuple:
        """`(reason, poll-failures report)` when the initial MR read gets no response - see
        `_read_mr_for_wait`.
        """
        if outcome.exhausted:
            reason = (
                f"сеть недоступна: сбоев опроса подряд: {outcome.failures.consecutive} "
                f"({outcome.failures.last_error})"
            )
        else:
            reason = f"истёк предел ожидания {self.pipeline_timeout} с, MR так и не прочитан"
        return reason, outcome.failures.report()

    def _mr_planned(self) -> bool:
        """Return whether the `mr` step in this dry run planned to create a new MR.

        During dry runs without an existing MR, `pipeline` and `merge` treat this
        planned MR as pending rather than failing with `blocked` (unless `mr` is
        excluded via `--step pipeline` or `--from-step merge`). Similarly, `task-close`
        supplies `MR_URL_PENDING` to the dry-run `jira` step via `_mr_url` before
        `--apply` produces the real URL.
        """
        if self.apply:
            return False
        return any(
            item.get("step") == "mr" and item.get("status") == "planned"
            and not item.get("merge-request")
            for item in (self.report or {}).get("steps") or []
        )

    def _headless(self, pipeline, head: str) -> bool:
        """Allow merging a head commit without its own pipeline when `NO_PIPELINE_KEY` permits it.

        Applies when no pipeline exists for the head commit (or only a stale run from
        another commit is on the MR), unless an MR file matches a job `changes` pattern
        that still requires a pipeline (`_ci_demand`).
        """
        return self.no_pipeline_ok and not gitlab.pipeline_fresh(pipeline, head)

    def _ci_project(self) -> dict:
        """Fetch project `ci_config_path` and default branch once per run for CI rule evaluation.

        Reads `GET /projects/<id>` and defaults to `.gitlab-ci.yml` when
        `ci_config_path` is unset; if the project request fails, falls back to
        `.gitlab-ci.yml` and records the reason in report caveats.
        """
        if self._ci_card is None:
            try:
                card, reply = gitlab.project_card(self.gitlab, self.need_project())
                error = "" if card else gitlab.explain(reply, "карточка проекта")
            except (ConfigError, TransportError) as failure:
                card, error = None, str(failure)
            card = card or {}
            if error or "ci_config_path" not in card:
                self._ci_card = {
                    "ci_config_path": None,
                    "ci_config_error": error or "поля ci_config_path в карточке проекта нет",
                }
            else:
                self._ci_card = {"ci_config_path": card.get("ci_config_path") or ""}
            self._ci_card["default_branch"] = str(card.get("default_branch") or "")
        return self._ci_card

    def _ci_rules(self, head: str) -> dict:
        """Match MR changed files at `head` against CI `changes` patterns (`cirules.check`), cached
        per head.

        Evaluates rule `if` conditions for an MR pipeline from the run's source branch
        into the target branch using the project's `ci_config_path` (`_ci_project`).
        """
        if head not in self._ci_checks:
            if self.cloneless:
                self._ci_checks[head] = cirules._unchecked("режим без локального клона")
                return self._ci_checks[head]
            project = self._ci_project()
            self._ci_checks[head] = cirules.check(
                self.repo, head, self.target, source=self.branch,
                ci_config_path=project["ci_config_path"],
                ci_config_error=project.get("ci_config_error", ""),
                default_branch=project["default_branch"],
            )
        return self._ci_checks[head]

    def _ci_demand(self, head: str) -> str:
        """Return a denial reason if CI rules require a pipeline for this head, or an empty string
        otherwise.

        This check is one-sided: matching a job `changes` pattern proves a pipeline is
        required even with `NO_PIPELINE_KEY`, whereas no match does not prove no
        pipeline is needed (noted in `_without_pipeline`).
        """
        return cirules.demand_words(self._ci_rules(head)) if head else ""

    def _no_pipeline_hint(self, head: str = "") -> str:
        """Hint suffix for a missing head pipeline: suggest `NO_PIPELINE_KEY` or explain why it
        cannot override.

        Only `mr-create` (identified by its `merge_key`) supports `NO_PIPELINE_KEY`,
        while `task-close` omits it; if an MR file matches a `changes` pattern, the
        suffix explains that the override does not apply.
        """
        if not self.merge_key:
            return ""
        demand = self._ci_demand(head)
        if demand:
            return f"; {demand}" + (
                f" – {NO_PIPELINE_KEY} слияния без него не дает" if self.no_pipeline_ok else ""
            )
        return "" if self.no_pipeline_ok else NO_PIPELINE_HINT

    def _no_pipeline_plan(self, head: str) -> str:
        """Describe what the `pipeline` step will do under `--apply` when accepting a pipeline-less
        head via `NO_PIPELINE_KEY`.

        Used in dry-run step messages; a standalone `merge` step skips planning and
        accepts or rejects immediately (`_head_pipeline_check`).
        """
        demand = self._ci_demand(head)
        grace = min(self.pipeline_timeout, NO_PIPELINE_GRACE)
        if demand:
            return (
                f"; {demand} – {NO_PIPELINE_KEY} здесь не действует: шаг под --apply "
                + (
                    f"ждет появления конвейера до {grace} с, а не дождавшись, останавливается "
                    "без слияния"
                    if grace
                    else "без конвейера останавливается сразу, без слияния"
                )
            )
        rules = self._ci_rules(head)
        return f"; по {NO_PIPELINE_KEY} шаг под --apply " + (
            f"ждет появления конвейера до {grace} с, а не дождавшись – принимает "
            "голову без конвейера"
            if grace
            else "принимает голову без конвейера сразу"
        ) + "; " + (
            cirules.passed_words(rules) if rules.get("checked") else cirules.unchecked_words(rules)
        )

    def _without_pipeline(self, head: str, pipeline, waited: str = "") -> dict:
        """Step report fields for a head commit without a pipeline accepted via NO_PIPELINE_KEY.

        The summary includes a warning line (the `warning` field) even on a passed step,
        since merging without a pipeline is a manual decision and must not be hidden in
        details. MR files are checked against `changes` patterns in the head's
        `.gitlab-ci.yml` (`cirules`), and the summary states what was checked and what
        was skipped (cross-project `include`, `only`/`except`, branch push rules, and
        unresolved conditions); if the file or parse fails, the summary notes that and
        only the key confirms the missing pipeline.
        """
        short = head[:8] if head else "неизвестна"
        other = (pipeline or {}).get("id")
        found = (
            f"; найден только конвейер {other} коммита {((pipeline or {}).get('sha') or '')[:8]}"
            if other
            else ""
        )
        words = f"конвейера у головы {short} нет{found}" + (f", {waited}" if waited else "")
        rules = self._ci_rules(head)
        checked = bool(rules.get("checked"))
        ci_words = (
            cirules.passed_words(rules)
            if checked
            else cirules.unchecked_words(rules) + " – что CI их не строит, подтверждает ключ"
        )
        self.verified_sha = head
        # Human-readable reason from CI rule check explaining why no pipeline exists: `workflow`
        # rules do not trigger an MR pipeline, or MR files do not match `changes` patterns.
        why = ""
        if checked:
            why = (
                "; правила workflow конвейер MR не заводят"
                if (rules.get("workflow") or {}).get("creates") is False
                else "; шаблоны changes файлы MR не задевают"
            )
        return {
            "no-pipeline": {
                "accepted": True,
                "head": head,
                "other-pipeline": other,
                "ci-rules-checked": checked,
            },
            "ci-rules": rules,
            "message": f"{words}; слияние без конвейера по {NO_PIPELINE_KEY}{why}",
            "warning": f"слияние без конвейера по {NO_PIPELINE_KEY}: {words}; {ci_words}",
        }

    def step_pipeline(self) -> dict:
        if self.apply:
            # Under `--apply`, this read retries until a valid response arrives (see
            # `_read_mr_for_wait`) rather than failing the step on the first transient error.
            mr, mr_outcome = self._read_mr_for_wait(refresh=False, flush_step="pipeline")
            if mr_outcome.exhausted or mr_outcome.expired:
                reason, report = self._unread_mr_detail(mr_outcome)
                return {
                    "step": "pipeline",
                    "status": "timeout",
                    "poll-failures": report,
                    "message": f"MR не прочитан: {reason}" + WAIT_AGAIN,
                }
            polling = mr_outcome.failures
        else:
            polling = PollFailures(self.poll_failures)
            mr = self.load_mr()
        if not mr:
            # No MR was found, but the branch is already in the target branch (merged and
            # deleted). Prompting to run the `mr` step here would open a duplicate MR.
            merged_already = (
                self._already_in_target(PIPELINE_BEHIND) if vcs.is_repo(self.repo) else {}
            )
            if merged_already:
                return {"step": "pipeline", **merged_already}
            if self._mr_planned():
                planned = {
                    "step": "pipeline",
                    "status": "planned",
                    "message": (
                        "MR еще нет – его создаст шаг mr под --apply, и шаг дождется "
                        "конвейера головы ветки"
                    ),
                }
                if self.no_pipeline_ok and self.expected_sha:
                    # Whether a new MR will trigger a pipeline can already be checked from the
                    # branch files and the head's `.gitlab-ci.yml` in the repo.
                    planned["message"] += self._no_pipeline_plan(self.expected_sha)
                    planned["ci-rules"] = self._ci_rules(self.expected_sha)
                return planned
            return {
                "step": "pipeline",
                "status": "blocked",
                "message": "MR не найден – ждать нечего (сначала шаг mr)",
            }
        merged = self._merged_before(mr)
        if merged:
            return {"step": "pipeline", **merged}
        divergence = self._local_branch_divergence()
        if divergence:
            return {"step": "pipeline", **divergence}
        expected, source = self._branch_head(mr)
        pipeline, found_by = self._pipeline_for(expected, mr)
        # Pipeline already present before this step started; used to distinguish waiting for a
        # new run from accepting an existing green one, which is the exact risk this step guards
        # against.
        before = (pipeline or {}).get("id")
        moves = []
        short = expected[:8] if expected else "неизвестна"

        if not self.apply:
            facts = self._pipeline_report(pipeline)
            state = gitlab.pipeline_state(pipeline)
            fresh = gitlab.pipeline_fresh(pipeline, expected)
            verdict = facts.get("jobs-error") or gitlab.job_verdict(facts["jobs"])
            if not pipeline:
                message = f"конвейера у головы ветки {short} ещё нет"
            elif not fresh:
                message = PIPELINE_WORDS[state] + (
                    f"; но он относится к коммиту {(pipeline.get('sha') or '')[:8]}, "
                    f"а голова ветки – {short} (GitLab ещё не пересчитал)"
                )
            else:
                message = f"{PIPELINE_WORDS[state]} у головы {short}"
            if verdict:
                message += "; " + verdict
            headless = self._headless(pipeline, expected)
            if headless:
                message += self._no_pipeline_plan(expected)
            outcome = {
                "step": "pipeline",
                "status": "done" if (state == "success" and fresh and not verdict) else "planned",
                "expected-sha": expected,
                "head": self._head_card(expected, source, moves),
                "pipeline-found-by": found_by,
                "fresh": fresh,
                **facts,
                "message": message,
            }
            if headless:
                outcome["ci-rules"] = self._ci_rules(expected)
            marked = self._skip_ci_outcome(mr, expected, pipeline, outcome)
            if marked:
                return marked
            # Head pipeline was canceled by a push to the target branch; visible even without
            # `--apply`, so dry-run reports the same next action as a real run.
            canceled = self._canceled_by_target(pipeline, outcome) if fresh else {}
            if canceled:
                return canceled
            self._report_failed_jobs(facts["jobs"], outcome)
            return outcome

        # Check `[skip ci]` before waiting so we do not waste a full timeout waiting for a
        # pipeline GitLab will never create; commit parsing runs only in this case to avoid
        # extra requests normally.
        if self._skip_ci_case(pipeline, expected):
            early = self._skip_ci_outcome(mr, expected, pipeline, {
                "step": "pipeline",
                "expected-sha": expected,
                "head": self._head_card(expected, source, moves),
                "pipeline-found-by": found_by,
                "fresh": gitlab.pipeline_fresh(pipeline, expected),
                **self._pipeline_report(pipeline),
                "merge-request": gitlab.mr_card(mr),
            })
            if early:
                return early

        started = self.clock()
        deadline = started + self.pipeline_timeout
        # Under NO_PIPELINE_KEY, a head without a pipeline waits at most this grace period for
        # one to appear, while an already running pipeline still waits up to
        # `--pipeline-timeout`. If none appears, the step either accepts the absence
        # (`_without_pipeline`) or stops with `timeout` without merging when CI rules require a
        # pipeline (`_ci_demand`), because GitLab creates MR pipelines within seconds and
        # waiting the full timeout is pointless if CI skipped or failed to create it.
        grace = min(self.pipeline_timeout, NO_PIPELINE_GRACE)

        observed = {
            "mr": mr.get("sha") or "",
            "origin": self.branch_state.get("remote-sha") or "",
        }

        def refresh():
            nonlocal mr, expected, source, pipeline, found_by
            mr = self.load_mr(refresh=True)
            new_expected, new_source, moved = self._reread_head(mr, expected, source, observed)
            if moved:
                moves.append(moved)
            expected, source = new_expected, new_source
            pipeline, found_by = self._pipeline_for(expected, mr)

        def is_waiting():
            if self._headless(pipeline, expected) and self.clock() - started >= grace:
                return False
            return (
                gitlab.pipeline_state(pipeline) in ("absent", "running")
                or not gitlab.pipeline_fresh(pipeline, expected)
            )

        def wait_line(jobs=None, ongoing=True):
            return self._wait_line(
                pipeline, gitlab.pipeline_state(pipeline), started,
                fresh=gitlab.pipeline_fresh(pipeline, expected), head=expected,
                jobs=jobs, polling=ongoing,
            )

        def typical():
            # Pipeline kind (source): MR event when configured, or branch push for projects
            # without MR pipelines; when no pipeline exists yet, query MR pipelines.
            return self._typical_words(
                source=(pipeline or {}).get("source") or "merge_request_event"
            )

        early_failed_keys = set()
        early_failed = []

        def check_early_failed():
            if gitlab.pipeline_fresh(pipeline, expected):
                early_failed.extend(self._check_early_failed_jobs(pipeline, early_failed_keys))

        outcome = self._poll(
            refresh=refresh, is_waiting=is_waiting, wait_line=wait_line,
            flush_step="pipeline", deadline=deadline, poll_failures=polling, started=started,
            shown=lambda: wait_line(jobs=self._jobs_now(pipeline)),
            final=lambda: wait_line(ongoing=False),
            typical=typical,
            resume=self._resume_line("pipeline"),
            on_tick=check_early_failed,
        )
        state = gitlab.pipeline_state(pipeline)
        fresh = gitlab.pipeline_fresh(pipeline, expected)
        expired = outcome.expired
        polling = outcome.failures
        short = expected[:8] if expected else "неизвестна"
        # Outcome of the wait loop recorded explicitly rather than inferred from the pipeline
        # ID.
        waiting = self._wait_outcome(outcome)

        if outcome.exhausted:
            # Network is down, so fetching jobs via `_pipeline_report` would hit the same
            # failure; return a report using only the already-fetched pipeline summary without
            # issuing another unguarded network call.
            return {
                "step": "pipeline",
                "expected-sha": expected,
                "head": self._head_card(expected, source, moves),
                "pipeline-found-by": found_by,
                "pipeline-before": before,
                "fresh": fresh,
                "pipeline": self._pipeline_card(pipeline),
                "jobs": {},
                "merge-request": gitlab.mr_card(mr),
                "poll-failures": polling.report(),
                **waiting,
                "status": "timeout",
                "message": (
                    f"сеть недоступна у головы {short}: сбоев опроса подряд: "
                    f"{polling.consecutive} ({polling.last_error}); джобы не прочитаны, "
                    f"конвейер мог тем временем закончиться ({self._waited(outcome)})"
                    + WAIT_AGAIN
                ),
            }

        mcp_fields = (
            {"mcp-wait-capped": True, "mcp-wait-budget": int(self.mcp_budget)}
            if outcome.expired and outcome.mcp_capped and self.mcp_budget is not None
            else {}
        )
        mcp_prefix = (
            f"ожидание в синхронном вызове MCP ограничено {int(self.mcp_budget)} с "
            "(защита от 3-минутного таймаута MCP); "
            if mcp_fields
            else ""
        )

        facts = self._pipeline_report(pipeline)
        # The wait loop may observe a transient status, so jobs decide the final state;
        # `summarize_jobs([])` returns a non-empty dict for both zero jobs and a read failure,
        # while `facts["jobs"]` stays accurate and `jobs-error` distinguishes them.
        verdict = facts.get("jobs-error") or gitlab.job_verdict(facts["jobs"])
        # Record explicitly in the report whether the step waited for a new run or accepted an
        # already-finished one, rather than leaving it to be guessed from the ID.
        new_run = bool(pipeline) and (pipeline.get("id") != before)
        result = {
            "step": "pipeline",
            "expected-sha": expected,
            "head": self._head_card(expected, source, moves),
            "pipeline-found-by": found_by,
            "pipeline-before": before,
            "new-run": new_run,
            "fresh": fresh,
            **waiting,
            **facts,
            "merge-request": gitlab.mr_card(mr),
        }
        if polling.any():
            # Report transient failures even when the step eventually succeeded; omitting them
            # when empty would hide the resilience evidence.
            result["poll-failures"] = polling.report()
        marked = self._skip_ci_outcome(mr, expected, pipeline, result)
        if marked:
            return marked
        # No head pipeline appeared and the key allows merging without one, unless MR files miss
        # `changes` patterns when a pipeline is required - in which case the outcome matches
        # running without the key.
        headless = self._headless(pipeline, expected)
        if headless:
            if not self._ci_demand(expected):
                return {
                    **result,
                    "status": "ok",
                    **self._without_pipeline(expected, pipeline, self._waited(outcome)),
                }
            result["ci-rules"] = self._ci_rules(expected)
        # When CI rules require a pipeline, the step under this key waits at most the grace
        # period (see `is_waiting`), and the continuation hint explains that running without the
        # key waits up to `--pipeline-timeout`.
        again = WAIT_AGAIN
        if headless and grace and not outcome.expired:
            again = (
                f"; по {NO_PIPELINE_KEY} появления конвейера шаг ждет не дольше {grace} с – "
                "GitLab заводит конвейер MR за секунды после пуша; продолжить ожидание – "
                f"--from-step pipeline, ждать до --pipeline-timeout – тот же шаг без "
                f"{NO_PIPELINE_KEY}"
            )
        # Both outcomes below are wait timeouts rather than job failures, because no pipeline
        # for the target head finished in time; both recover by waiting longer and share status
        # `timeout`, distinguished by the message (no pipeline on head vs. an unrelated run).
        if not pipeline:
            return {
                **result,
                **mcp_fields,
                "status": "timeout",
                "message": f"{mcp_prefix}конвейера у головы ветки {short} так и не появилось "
                f"({self._waited(outcome)})" + again + self._no_pipeline_hint(expected),
            }
        if not fresh:
            return {
                **result,
                **mcp_fields,
                "status": "timeout",
                "message": (
                    f"{mcp_prefix}пайплайн {pipeline.get('id')} относится к коммиту "
                    f"{(pipeline.get('sha') or '')[:8]}, а не к голове ветки {short}; "
                    f"конвейера этой головы не видно ({self._waited(outcome)})" + again
                    + self._no_pipeline_hint(expected)
                ),
            }
        # A canceled pipeline is not necessarily a job failure: if canceled by a push to the
        # target branch, report that and prompt restarting from step `mr`; otherwise proceed to
        # `failed`.
        canceled = self._canceled_by_target(pipeline, result)
        if canceled:
            return canceled
        # Determine whether we waited from the wait duration rather than pipeline ID: a run that
        # was still in progress on entry and turned green later counts as waited-for, not
        # pre-existing.
        waited = self._waiting_tail(
            outcome, "прогон был готов до начала шага, ожидание не потребовалось"
        )
        if outcome.ticks and new_run:
            waited += (
                f"; это новый прогон – на старте шага у головы был {before}"
                if before
                else "; это новый прогон – на старте шага у головы конвейера не было"
            )
        moved_note = ""
        if moves:
            moved_note = "; голова ветки менялась за время ожидания: " + ", ".join(moves)
        if state == "success" and not verdict:
            self.verified_sha = expected
            return {
                **result,
                "status": "ok",
                "message": f"пайплайн {pipeline.get('id')} зелёный у головы {short}"
                + waited + moved_note,
            }
        # Timeout reached while the pipeline or its jobs are still running; treat this as
        # `timeout` rather than `failed` (even if the pipeline already reports `success` while
        # the final job is still running) so users are not sent to inspect nonexistent failure
        # logs, and stop without merging.
        jobs = facts.get("jobs") or {}
        jobs_running = bool(jobs.get("running")) and not jobs.get("failed")
        if state == "running" or jobs_running:
            if mcp_fields:
                unfinished = (
                    f"{mcp_prefix}пайплайн {pipeline.get('id')} у головы {short} ещё идёт "
                    f"({self._waited(outcome)})"
                )
            elif expired:
                unfinished = (
                    f"предел ожидания {self.pipeline_timeout} с исчерпан ({self._waited(outcome)}), "
                    f"пайплайн {pipeline.get('id')} у головы {short} ещё идёт"
                )
            else:
                unfinished = (
                    f"пайплайн {pipeline.get('id')} у головы {short} ещё не закончен "
                    f"({self._waited(outcome)})"
                )
            return {
                **result,
                **mcp_fields,
                "status": "timeout",
                "message": (
                    unfinished
                    + (f": {verdict}" if verdict else "")
                    + moved_note
                    + WAIT_AGAIN
                ),
            }
        self._report_failed_jobs(facts["jobs"], result)
        return {
            **result,
            "status": "failed",
            "message": f"пайплайн {pipeline.get('id')} у головы {short} в состоянии "
            f"\"{pipeline.get('status')}\""
            + (f": {verdict}" if verdict else "")
            + moved_note
            + (
                f"; какая джоба упала и последние {self.log_lines} строк её лога – в failed-jobs"
                if result.get("failed-jobs") and self.log_lines
                else ""
            ),
        }

    # -- step 3: merge ----------------------------------------------------------

    def _merged_locally(self, sha: str):
        """Verify merge via local git: branch is an ancestor of `origin/<target>`."""
        if not sha or self.cloneless or not vcs.is_repo(self.repo):
            return None
        return vcs.is_ancestor(self.repo, sha, f"refs/remotes/origin/{self.target}")

    def _already_in_target(self, tail: str = "заводить новый не нужно") -> dict:
        """Check via local git whether the feature branch is already merged into the target.

        After a merge, GitLab closes the MR and deletes the remote branch, so an MR
        lookup returns empty and looks identical to an uncreated MR unless commit
        history is checked (`HEAD` is an ancestor of `origin/<target>`). `tail` is the
        caller-specific message: the `mr` step needs no new MR, and the `pipeline` step
        has nothing to check.
        """
        if self.cloneless or not vcs.is_repo(self.repo):
            return {}
        state = self.branch_state or self.load_branch_state()
        sha = state.get("local-sha") or state.get("remote-sha") or self.expected_sha
        if not sha:
            return {}
        # `origin/<target>` may be stale; without a fresh fetch, a teammate's merge is
        # invisible.
        vcs.fetch(self.repo, target=self.target)
        if self._merged_locally(sha) is not True:
            return {}
        return {
            "status": "done",
            "already-merged": True,
            "sha": sha,
            "message": (
                f"ветка {self.branch} уже влита в {self.target} (её голова {sha[:8]} – "
                f"предок origin/{self.target}), MR закрыт и удалён вместе с веткой – {tail}"
            ),
        }

    def _uncommitted_before_mr(self, state: dict, merged_already: dict) -> dict:
        """Uncommitted changes when no MR is found and HEAD is an ancestor of `origin/<target>`.

        Before its first commit, a new branch matches an ancestor of the target, so
        without this guard a dry run falsely treated the `mr` step as already merged and
        buried uncommitted edits in a warning.
        """
        if state.get("clean", True):
            return {}
        files = list(state.get("changed-files") or [])
        tracked = vcs.tracked_changes(self.repo)
        if not files and not tracked:
            return {}
        shown = files or tracked
        listed = ", ".join(shown[:10]) + (f" и ещё {len(shown) - 10}" if len(shown) > 10 else "")
        sha = merged_already.get("sha") or ""
        outcome = {
            "status": "blocked",
            "sha": sha,
            "changed-files": shown,
            "message": (
                f"MR по ветке {self.branch} не найден, её голова {sha[:8]} – предок "
                f"origin/{self.target}, но в рабочем дереве есть незакоммиченные правки: "
                f"{listed}. Закоммитьте изменения перед созданием MR"
            ),
        }
        if tracked:
            outcome["tracked-changes"] = len(tracked)
        if _only_pycache_changes(shown, repo=self.repo):
            outcome["hint"] = i18n.t("mr.dirty-pycache-hint")
        return outcome

    def _merged_head_changes(self, state: dict) -> dict:
        if state["clean"] or self.cloneless or not vcs.is_repo(self.repo):
            return {}
        count = len(vcs.tracked_changes(self.repo))
        if not count:
            return {}
        return {
            "tracked-changes": count,
            "warning": f"Незакоммиченных отслеживаемых файлов: {count}. Эти правки остались локальными",
        }

    def clock(self) -> float:
        """Wait clock in seconds of awake machine time.

        Measures elapsed wall time minus host sleep gaps detected between polling ticks
        (`SLEEP_GAP`). All wait starts, deadlines, and durations use this clock so host
        sleep neither advances timeouts nor inflates the reported elapsed time.
        """
        return self._clock() - self._slept

    def _slept_since(self, started: float) -> float:
        """Total host sleep time since `started` (awake time is given by `clock()`)."""
        return sum(seconds for moment, seconds in self._naps if moment >= started)

    def _pause(self, max_wait: float | None = None):
        """Pause between polling ticks; an oversized gap is treated as host sleep (`SLEEP_GAP`).

        Sleep is recorded as an event and immediately subtracted from `clock`, and the
        main progress line reports it upon wakeup instead of waiting for a state change
        or `PROGRESS_HEARTBEAT`.
        """
        pause = self.poll if max_wait is None else min(self.poll, max(0.0, float(max_wait)))
        if pause <= 0:
            return
        before = self._clock()
        moment = before - self._slept
        self.sleep(pause)
        overshoot = self._clock() - before - pause
        if overshoot <= max(pause, SLEEP_GAP):
            return
        self._slept += overshoot
        self._naps.append((moment, overshoot))
        self.event(
            f"опрос прерывался на {duration_words(overshoot)} – машина спала; в предел "
            "ожидания это время не входит"
        )

    def _poll(self, *, refresh, is_waiting, wait_line, flush_step: str, deadline: float,
              poll_failures=None, started: float | None = None, shown=None, final=None,
              typical=None, resume: str = "", on_tick=None) -> PollOutcome:
        """Shared `--poll` wait loop for all three GitLab polling paths (see `PollFailures`),
        avoiding duplicated failure-handling logic. `refresh()` performs one poll tick
        and mutates caller state via a `nonlocal` closure without returning values;
        `is_waiting()` checks whether to keep waiting, and `wait_line()` formats the
        progress line (with `shown()` adding display-only job details only when
        printed). Transient `TransportError` ticks are skipped until consecutive network
        failures reach the limit, returning `PollOutcome.exhausted` before
        `--pipeline-timeout` (the caller must make no further network calls);
        `GitLabRefusal` (401/403 or 404 from `strict=True`) propagates immediately,
        `GitLabServerError` (5xx) is counted separately in `PollFailures.server_errors`
        without exhausting network retries, and empty 200 responses keep waiting. Live
        terminals overwrite the status line each tick starting with `typical()`, whereas
        file/channel output emits on state changes and every `PROGRESS_HEARTBEAT`
        seconds, preceded once by `_resume_line` (`resume`), ending with `final()`, and
        measuring awake `clock()` time (`deadline`, `started`) separately from machine
        sleep (`_pause`, `PollOutcome.slept`).
        """
        polling = poll_failures if poll_failures is not None else PollFailures(self.poll_failures)
        started = self.clock() if started is None else started
        ticks = 0
        shown = shown or wait_line
        effective_deadline = (
            min(deadline, self._mcp_deadline)
            if self._mcp_deadline is not None
            else deadline
        )
        if resume and is_waiting() and self.clock() < effective_deadline:
            self.event(resume)

        def spent(**outcome) -> PollOutcome:
            """Loop outcome with timing metrics: wait duration, sleep duration, and poll count."""
            return PollOutcome(
                failures=polling, waited=self.clock() - started, ticks=ticks,
                slept=self._slept_since(started), **outcome
            )

        shown_state = None
        shown_at = 0.0
        while is_waiting():
            if self.clock() >= effective_deadline:
                capped = bool(
                    self._mcp_deadline is not None
                    and (self.mcp_timeout_capped or self._mcp_deadline <= deadline)
                )
                return spent(expired=True, mcp_capped=capped)
            self._tick_jobs = None
            if on_tick is not None:
                on_tick()
            line = wait_line()
            state = _ELAPSED_RE.sub("", line)
            now = self.clock()
            changed = state != shown_state
            text = line
            if self._live is not None:
                # Interactive terminal: overwrite the line each tick after printing the first
                # line and typical duration estimate to history.
                text = shown()
                if shown_state is None:
                    usual = typical() if typical else ""
                    self.event(text + (f"; {usual}" if usual else ""))
                else:
                    self._live(text, changed)
                shown_state = state
            elif changed or now - shown_at >= PROGRESS_HEARTBEAT:
                # File/channel mode: print only when state text changes or every
                # `PROGRESS_HEARTBEAT` seconds to avoid duplicate log spam.
                text = shown()
                self.event(text)
                shown_state, shown_at = state, now
            # Record each poll tick in the report file so a killed run leaves behind its last
            # wait target and timestamp.
            self._flush(step=flush_step, waiting=_POLL_TAIL_RE.sub("", text))
            remaining = (
                max(0.0, effective_deadline - self.clock())
                if self._mcp_deadline is not None
                else None
            )
            self._pause(max_wait=remaining)
            # Count every poll attempt, including failed ticks, since each still consumes
            # `--poll` seconds and keeps the poll count aligned with elapsed time.
            ticks += 1
            try:
                refresh()
            except Refusal:
                # Propagate non-retryable refusals immediately without counting them in
                # `PollFailures` (shared base for `GitLabRefusal` and Jira subtask waits).
                raise
            except ServerError as error:
                # Server 5xx errors are tracked separately and do not count toward the
                # consecutive network failure limit.
                polling.record_server_error(error)
                self.event(
                    f"сбой опроса (сервер): {error}; пропуск такта, повтор через "
                    f"{self.poll} с (всего таких: {polling.server_errors})"
                )
                continue
            except TransportError as error:
                if polling.record_failure(error):
                    return spent(exhausted=True)
                self.event(
                    f"сбой опроса (сеть): {error}; пропуск такта, повтор через "
                    f"{self.poll} с ({polling.consecutive} подряд из {polling.limit})"
                )
                continue
            polling.record_success()
        if ticks and final is not None:
            # Print the terminal status in a final line so output does not end on "running".
            closing_line = final()
            if self._live is not None:
                self._live(closing_line, True)
            else:
                self.event(closing_line)
        return spent()

    def _spent_words(self, started: float) -> str:
        """Format elapsed and limit time for the progress line (e.g. "прошло 6 мин из 45 мин").
        Machine sleep is excluded from elapsed time and noted in parentheses when
        nonzero (e.g. "прошло 12 мин из 45 мин (сон машины 1 ч 48 мин не считается)").
        """
        budget = f" из {duration_words(self.pipeline_timeout)}" if self.pipeline_timeout else ""
        slept = self._slept_since(started)
        asleep = f" (сон машины {duration_words(slept)} не считается)" if int(slept) else ""
        return f"прошло {duration_words(self.clock() - started)}{budget}{asleep}"

    def _wait_line(self, pipeline, state: str, started: float, fresh: bool = True,
                   ref: str = "", head: str = "", jobs=None, polling: bool = True) -> str:
        """Format a pipeline poll status line showing pipeline ID, commit/head, GitLab status
        (`pending`, `running`, not a generic wrapper), and elapsed time. Keep the raw
        GitLab status because waiting for a runner and actively running convey different
        progress. `jobs` is the formatted active-jobs suffix for display (see `_poll`);
        `polling=False` omits the "опрос через" suffix for the final line.
        """
        ident = pipeline.get("id") if pipeline else None
        name = " ".join(str(part) for part in ("конвейер", ref, ident) if part)
        status = (pipeline.get("status") or state) if pipeline else "ещё нет"
        stale = "" if fresh else " (данные ещё старые)"
        whose = f" у головы {head[:8]}" if head else ""
        tail = f", опрос через {self.poll} с" if polling else ""
        return (
            f"{name}{whose}: {status}{stale}{self._jobs_words(jobs)}, {self._spent_words(started)}"
            + tail
        )

    @staticmethod
    def _jobs_words(jobs, *, bare: bool = False) -> str:
        """Format running jobs in parentheses, e.g. " (джоба build-app 12 мин 5 с)", or
        return empty string if none. Set `bare=True` to omit the leading space and
        parentheses when embedding inside outer parentheses.
        """
        if not jobs:
            return ""
        parts = []
        for job in jobs[:3]:
            if job.get("status") == "running":
                spent = job.get("seconds")
                parts.append(
                    f"{job.get('name')}" + (f" {duration_words(spent)}" if spent is not None else "")
                )
            else:
                parts.append(f"{job.get('name')} ждёт раннера")
        more = f" и ещё {len(jobs) - 3}" if len(jobs) > 3 else ""
        word = "джоба" if len(jobs) == 1 else "джобы"
        listed = f"{word} " + ", ".join(parts) + more
        return listed if bare else f" ({listed})"

    def _read_running_jobs(self, pipeline) -> list:
        """Fetch jobs for the active pipeline, cached within a single poll tick."""
        ident = (pipeline or {}).get("id")
        if not ident or gitlab.pipeline_state(pipeline) != "running":
            return []
        if self._tick_jobs and self._tick_jobs[0] == ident:
            return self._tick_jobs[1]
        try:
            jobs, reply, _ = gitlab.pipeline_jobs_listing(self.gitlab, self.need_project(), ident)
            items = jobs if reply.ok else []
            self._tick_jobs = (ident, items)
            return items
        # Catch all errors, not just network failures: progress lines and early alerts are
        # informational and malformed responses must not abort pipeline polling.
        except Exception:  # noqa: BLE001 - See comment above.
            self._tick_jobs = (ident, [])
            return []

    def _jobs_now(self, pipeline) -> list:
        """Return a summary of currently running pipeline jobs for the progress line, or empty if
        none or unreadable. This is an informational lookup performed only when printing
        a line, so failures do not affect the poll tick or wait loop.
        """
        jobs = self._read_running_jobs(pipeline)
        return gitlab.jobs_in_progress(jobs) if jobs else []

    def _check_early_failed_jobs(self, pipeline, seen: set, *, ref: str = "") -> list:
        """Report each newly failed non-`allow_failure` job in a parallel pipeline immediately.
        Prints the failed job's name and URL once (deduplicated via `seen`) without
        interrupting the wait for remaining jobs or the final SHA status check.
        """
        ident = (pipeline or {}).get("id")
        if not ident or gitlab.pipeline_state(pipeline) != "running":
            return []
        jobs = self._read_running_jobs(pipeline)
        if not jobs:
            return []
        announced = []
        which = " ".join(str(part) for part in ("конвейер", ref, ident) if part)
        for job in jobs:
            if job.get("status") != "failed" or job.get("allow_failure"):
                continue
            key = (ident, job.get("id") or job.get("name"))
            if key in seen:
                continue
            seen.add(key)
            card = {
                "pipeline-id": ident,
                "id": job.get("id"),
                "name": job.get("name") or "",
                "stage": job.get("stage") or "",
                "failure-reason": job.get("failure_reason") or "",
                "url": job.get("web_url") or "",
            }
            announced.append(card)
            reason = f" ({card['failure-reason']})" if card["failure-reason"] else ""
            url = f" {card['url']}" if card["url"] else ""
            self.event(
                f"{which} ещё идёт, но уже упало задание \"{card['name']}\"{reason}{url} – "
                "ожидание остальных заданий продолжается"
            )
        return announced

    def _typical_words(self, *, source: str = "", ref: str = "") -> str:
        """Estimate typical pipeline duration from the median of recent successful runs, or return
        empty if unavailable. Uses the same metric as `ci-trace --sections --last` to
        smooth out runner variance, fetched once per wait only in interactive terminals.
        """
        try:
            cards = gitlab.recent_pipelines(self.gitlab, self.need_project(), source=source, ref=ref)
        # Informational estimate (like `_jobs_now`): on any failure, omit it.
        except Exception:  # noqa: BLE001 - See comment above.
            return ""
        seconds = [value for value in map(gitlab.pipeline_seconds, cards) if value is not None]
        if not seconds:
            return ""
        return (
            f"такие конвейеры обычно идут {duration_words(statistics.median(seconds))} "
            f"(медиана {len(seconds)} последних успешных)"
        )

    def _master_pipeline(self, sha: str, resume: str = "") -> dict:
        """Wait for the post-merge target branch pipeline (distinct from the MR pipeline); resume
        is the continuation command printed by _poll before the first poll line (see
        _resume_line).

        Pins the pipeline lookup to `sha=merge_commit_sha` (and `ref=self.target`) and remembers
        the first resolved post-merge `pipeline_id` so a manually triggered pipeline on the same
        branch/SHA cannot hijack the wait.

        Uses _poll with strict=True so auth errors (401/403 raising GitLabRefusal)
        propagate directly to step_merge, while a transient TransportError before _poll
        or on a poll tick is treated as "not visible yet" (like is_waiting()) and
        tracked via PollFailures (record_failure). If retries exhaust (including
        immediately under --poll-failures 1), no ticks run (--no-wait-target or
        --pipeline-timeout 0 before refresh()), or the full --pipeline-timeout elapses
        with only 5xx responses (had_success remains false), emit target-wait-exhausted
        so step_merge sets post-check.ok = false rather than reporting no pipeline.
        Exhausted network failures (record_failure returning True) report "network
        unavailable: ...", whereas early 5xx exits report only the server response text.
        """
        if not sha:
            return {}
        polling = PollFailures(self.poll_failures)
        first_read_failed = False
        exhausted_at_start = False
        had_success = False
        pinned_id = None

        def _fetch_target_pipeline():
            nonlocal pinned_id
            found = gitlab.pipelines_for_sha(
                self.gitlab, self.project, sha, ref=self.target, strict=True
            )
            if pinned_id is not None:
                matched = _pick_target_pipeline(found, pinned_id=pinned_id)
                if matched is not None:
                    return matched
                direct, _ = gitlab.pipeline(self.gitlab, self.project, pinned_id, strict=True)
                return direct
            chosen = _pick_target_pipeline(found)
            if chosen and chosen.get("id") is not None:
                pinned_id = chosen.get("id")
            return chosen

        try:
            pipeline = _fetch_target_pipeline()
            had_success = True
        except GitLabRefusal:
            raise
        except GitLabServerError as error:
            pipeline = None
            first_read_failed = True
            polling.record_server_error(error)
            self.log(f"первое чтение конвейера целевой ветки (сервер): {error}; опрос продолжится")
        except TransportError as error:
            pipeline = None
            first_read_failed = True
            exhausted_at_start = polling.record_failure(error)
            self.log(f"первое чтение конвейера целевой ветки не удалось: {error}; опрос продолжится")

        report = {"target-pipeline": None, "target-jobs": {}}
        no_wait = not self.wait_target or self.pipeline_timeout <= 0
        if first_read_failed and (exhausted_at_start or no_wait):
            report["poll-failures"] = polling.report()
            reason = polling.last_server_error or polling.last_error
            report["target-wait-exhausted"] = (
                f"сеть недоступна: сбоев опроса подряд: {polling.consecutive} ({reason})"
                if exhausted_at_start
                else reason
            )
            return report

        deadline = (
            self.clock() + self.pipeline_timeout if self.wait_target else self.clock()
        )
        started = self.clock()

        def refresh():
            nonlocal pipeline, had_success
            pipeline = _fetch_target_pipeline()
            had_success = True

        def is_waiting():
            return self.wait_target and gitlab.pipeline_state(pipeline) in ("absent", "running")

        def wait_line(jobs=None, ongoing=True):
            return self._wait_line(
                pipeline, gitlab.pipeline_state(pipeline), started, ref=self.target,
                jobs=jobs, polling=ongoing,
            )

        target_early_failed = set()
        outcome = self._poll(
            refresh=refresh, is_waiting=is_waiting, wait_line=wait_line,
            flush_step="merge", deadline=deadline, poll_failures=polling,
            shown=lambda: wait_line(jobs=self._jobs_now(pipeline)),
            final=lambda: wait_line(ongoing=False),
            typical=lambda: self._typical_words(ref=self.target),
            resume=resume,
            on_tick=lambda: self._check_early_failed_jobs(
                pipeline, target_early_failed, ref=self.target
            ),
        )
        # Track this wait in its own fields: step waited and ticks belong to merge-status
        # polling, so reporting "no wait" made it look like the target branch pipeline was never
        # awaited.
        report["target-waited"] = outcome.seconds
        report["target-ticks"] = outcome.ticks
        if int(outcome.slept):
            report["target-slept"] = int(outcome.slept)
        if outcome.failures.any():
            report["poll-failures"] = outcome.failures.report()
        if outcome.expired and outcome.mcp_capped and self.mcp_budget is not None:
            report["mcp-wait-capped"] = True
            report["mcp-wait-budget"] = int(self.mcp_budget)
        if outcome.exhausted:
            # Network is persistently down, so fetching jobs would fail the same way; step_merge
            # converts this into post-check.ok = false with its own reason rather than
            # pretending the check passed.
            report["target-wait-exhausted"] = (
                f"сеть недоступна: сбоев опроса подряд: {outcome.failures.consecutive} "
                f"({outcome.failures.last_error})"
            )
            return report
        if not had_success:
            # Deadline expired (or waiting is disabled) without a single meaningful response
            # (only 5xx errors, which do not exhaust poll failures); the check never succeeded
            # rather than the branch having no pipeline.
            report["target-wait-exhausted"] = "ни одного удачного чтения"
            return report
        if pipeline:
            report["target-pipeline"] = {
                "id": pipeline.get("id"),
                "status": pipeline.get("status"),
                "url": pipeline.get("web_url"),
            }
            try:
                jobs, jobs_reply, _ = gitlab.pipeline_jobs_listing(
                    self.gitlab, self.project, pipeline.get("id")
                )
                jobs_ok = jobs_reply.ok
            except TransportError as error:
                jobs, jobs_ok = [], False
                self.log(f"чтение джоб конвейера целевой ветки не удалось: {error}")
            report["target-jobs"] = gitlab.summarize_jobs(jobs)
            if not jobs_ok:
                # See _pipeline_report: summarize_jobs([]) is indistinguishable from having zero
                # jobs, which at timeout could also indicate a read failure.
                report["target-jobs-error"] = "джобы не прочитаны"
            self._report_failed_jobs(report["target-jobs"], report, key="target-failed-jobs")
        return report

    def _merge_sha(self, mr) -> str:
        """Commit SHA to merge: prefer the verified head over the MR card's sha field.

        The MR card can lag behind a push and the branch head can advance past what the
        pipeline verified; passing sha lets GitLab reject the merge on a race.
        """
        return self.verified_sha or (mr or {}).get("sha") or self.expected_sha

    def _head_pipeline_check(self, mr, result: dict) -> tuple:
        """Check the branch head pipeline once without waiting when the run omits the pipeline step
        (--step merge, --from-step merge).

        Fetches the branch head, its pipeline, and jobs via the API (waiting belongs to
        the pipeline step, which failures point to), while allowing [skip ci] heads to
        merge as-is. Stores details under pipeline-check and returns (step_failure,
        message_line), recording the head in verified_sha when step_failure is None.
        """
        head, source = self._branch_head(mr)
        pipeline, found_by = self._pipeline_for(head, mr)
        short = head[:8] if head else "неизвестна"
        facts = self._pipeline_report(pipeline)
        check = {
            "head": self._head_card(head, source, []),
            "pipeline-found-by": found_by,
            "fresh": gitlab.pipeline_fresh(pipeline, head),
            **facts,
        }
        result["pipeline-check"] = check
        marked = self._skip_ci_outcome(mr, head, pipeline, {})
        if marked:
            check["skip-ci"] = marked["skip-ci"]
            self.verified_sha = head
            if marked["skip-ci"].get("all-marked"):
                return None, f"голова {short} и все коммиты MR помечены [skip ci] – проверять нечего"
            check["last-green"] = marked.get("last-green")
            return None, (
                f"голова {short} помечена [skip ci], конвейера у неё нет – слияние как есть"
                + self._last_green_note(marked.get("last-green") or {})
            )
        state = gitlab.pipeline_state(pipeline)
        jobs = facts.get("jobs") or {}
        verdict = (facts.get("jobs-error") or gitlab.job_verdict(jobs)) if pipeline else ""
        if pipeline and check["fresh"] and state == "success" and not verdict:
            self.verified_sha = head
            return None, f"конвейер {pipeline.get('id')} зелёный у головы {short}"
        # Head has no pipeline and the flag allows merging without one: skip waiting and emit a
        # warning line in the summary. MRs matching the task's changes pattern still require a
        # pipeline (checked below).
        if self._headless(pipeline, head):
            if not self._ci_demand(head):
                accepted = self._without_pipeline(head, pipeline)
                check["no-pipeline"] = accepted["no-pipeline"]
                check["ci-rules"] = accepted["ci-rules"]
                result["warning"] = accepted["warning"]
                return None, accepted["message"]
            check["ci-rules"] = self._ci_rules(head)
        wait = "; дождаться его – --from-step pipeline"
        # A pipeline cancelled by a push to the target branch requires restarting from the mr
        # step rather than waiting, using the same message and hint as the pipeline step.
        restart = {}
        if not pipeline:
            reason = f"конвейера у головы ветки {short} нет" + wait + self._no_pipeline_hint(head)
        elif not check["fresh"]:
            reason = (
                f"пайплайн {pipeline.get('id')} относится к коммиту "
                f"{(pipeline.get('sha') or '')[:8]}, а голова ветки – {short}; конвейера "
                "этой головы не видно" + wait + self._no_pipeline_hint(head)
            )
        elif state in ("running", "blocked") or (jobs.get("running") and not jobs.get("failed")):
            reason = (
                f"пайплайн {pipeline.get('id')} у головы {short} не закончен: "
                + (verdict or PIPELINE_WORDS[state]) + wait
            )
        else:
            canceled = self._canceled_by_target(pipeline, check)
            if canceled:
                reason = canceled["message"]
                restart = {"restart-from": "mr", "needs": canceled["needs"]}
            else:
                reason = (
                    f"пайплайн {pipeline.get('id')} у головы {short} в состоянии "
                    f"\"{pipeline.get('status')}\"" + (f": {verdict}" if verdict else "")
                )
        refusal = {**result, "status": "blocked", "message": f"слить нельзя: {reason}", **restart}
        self._report_failed_jobs(jobs, refusal)
        return refusal, ""

    def step_merge(self) -> dict:
        if self.apply:
            # Under --apply, this read polls until a successful response (see _read_mr_for_wait)
            # rather than failing the step on a single transient error.
            mr, mr_outcome = self._read_mr_for_wait(refresh=True, flush_step="merge")
            if mr_outcome.exhausted or mr_outcome.expired:
                reason, report = self._unread_mr_detail(mr_outcome)
                return {
                    "step": "merge",
                    "status": "blocked",
                    "poll-failures": report,
                    "message": f"слить нельзя: MR не прочитан: {reason}",
                }
            polling = mr_outcome.failures
        else:
            polling = PollFailures(self.poll_failures)
            mr = self.load_mr(refresh=False)
        readiness = gitlab.merge_readiness(mr)
        card = gitlab.mr_card(mr)
        result = {"step": "merge", "merge-request": card, "readiness": readiness}
        merge_commit_message = ""
        if self.skip_ci:
            result["skip-ci"] = True
            if mr:
                merge_commit_message = gitlab.skip_ci_merge_message(mr)
                result["merge-commit-message"] = merge_commit_message

        if readiness["state"] == "merged":
            ancestor = self._merged_locally(self._merge_sha(mr))
            result["ancestor-of-target"] = ancestor
            message = f"MR !{card['iid']} уже слит" + (
                ""
                if (ancestor or self.cloneless)
                else "; локально это не подтверждается – сделайте git fetch origin"
            )
            merge_commit = (mr or {}).get("merge_commit_sha") or ""
            if not self.apply or not merge_commit:
                return {**result, "status": "done", "message": message}
            result["merge-commit"] = merge_commit
            if self.skip_ci:
                result["post-check"] = {"ok": True, "skipped": "skip-ci"}
                return {**result, "status": "done", "message": message}
            # Under --apply, also check the post-merge target branch pipeline regardless of when
            # or who merged the MR, so re-running after an interrupted wait still reports the
            # pipeline verdict instead of just "already merged".
            self._partial = (result, message, "done")
            return self._target_verdict(
                result, merge_commit, message, status="done",
                resume=self._resume_line("merge", note=self._merged_note(card)),
            )
        if readiness["state"] == "absent":
            merged_already = self._already_in_target()
            if merged_already:
                return {**result, **merged_already}
            if self._mr_planned():
                return {
                    **result,
                    "status": "planned",
                    "message": (
                        "MR еще нет – его создаст шаг mr под --apply; слияние – после "
                        "зеленого конвейера его головы"
                    ),
                    "needs": self.merge_flags(),
                }
            return {**result, "status": "blocked", "message": "MR не найден – сливать нечего"}

        # Without a pipeline step (--step merge, --from-step merge), verify the head and its
        # pipeline here; otherwise the pipeline step already stored verified_sha for --apply and
        # dry runs skip re-checking.
        checked = ""
        if not self.verified_sha and "pipeline" not in self.steps_in_run:
            refusal, checked = self._head_pipeline_check(mr, result)
            if refusal:
                return refusal
        sha = self._merge_sha(mr)
        draft = bool(readiness.get("draft"))

        missing = merge_needed(self.apply, self.merge, self.merge_key) or force_needed(
            "merge", self.apply, self.force
        )
        # Draft status blocks merging until cleared; --ready clears it only when a merge will
        # actually run (stopping for missing flags leaves the MR untouched, while the mr step
        # with --ready clears draft status without merging).
        if draft and (not self.apply or missing or not self.ready):
            return self._draft_stop(mr, result, checked, missing)
        if draft:
            undrafted, failure = self._undraft(mr)
            if failure:
                return {**result, "status": "failed", "message": failure}
            result["draft-change"] = {"from": True, "to": False}
            mr = undrafted
            readiness = gitlab.merge_readiness(mr)
            card = gitlab.mr_card(mr)
            result.update({"merge-request": card, "readiness": readiness})
            if self.skip_ci:
                merge_commit_message = gitlab.skip_ci_merge_message(mr)
                result["merge-commit-message"] = merge_commit_message
        if not self.apply or missing:
            ready = readiness["state"] == "ready"
            skip_note = " (с [skip ci])" if self.skip_ci else ""
            outcome = {
                **result,
                "status": "planned" if (ready and not missing) else "blocked",
                "message": (
                    f"MR !{card.get('iid')} готов к слиянию{skip_note}"
                    if ready
                    else f"слить нельзя: {readiness['reason']}"
                )
                + (f"; {checked}" if checked else "")
                + (f". {missing}" if missing else ""),
            }
            # Only flags block the step here, and the hint injects them into the runnable
            # command; runs with flags also wait if GitLab is still computing merge status (dry
            # runs stop on readiness).
            if ready or (self.apply and readiness["state"] == "waiting"):
                outcome["needs"] = self.merge_flags()
            return outcome

        # Track wait metrics like the pipeline step (see _wait_outcome: duration and ticks);
        # initialize an empty outcome before branching to distinguish an immediate merge from a
        # long wait.
        outcome = PollOutcome(failures=polling)
        if readiness["state"] == "waiting":
            started = self.clock()
            deadline = started + self.pipeline_timeout

            def refresh():
                nonlocal mr, readiness
                mr = self.load_mr(refresh=True)
                readiness = gitlab.merge_readiness(mr)

            def is_waiting():
                return readiness["state"] == "waiting"

            def counting():
                return (mr or {}).get("detailed_merge_status") or "checking"

            outcome = self._poll(
                refresh=refresh, is_waiting=is_waiting,
                # Include elapsed time here so the terminal progress line visibly updates.
                wait_line=lambda: (
                    f"GitLab считает статус MR !{card.get('iid')} ({counting()}), "
                    f"{self._spent_words(started)}, опрос через {self.poll} с"
                ),
                final=lambda: (
                    f"GitLab досчитал статус MR !{card.get('iid')}: {counting()}, "
                    f"{self._spent_words(started)}"
                ),
                flush_step="merge", deadline=deadline, poll_failures=polling,
            )
            result["readiness"] = readiness
            if outcome.failures.any():
                result["poll-failures"] = outcome.failures.report()
        result.update(self._wait_outcome(outcome))
        if outcome.exhausted:
            return {
                **result,
                "status": "blocked",
                "message": (
                    "слить нельзя: сеть недоступна, статус слияния GitLab не "
                    f"досчитан – сбоев опроса подряд: {outcome.failures.consecutive} "
                    f"({outcome.failures.last_error})"
                ),
            }
        if readiness["state"] != "ready":
            mcp_extra = (
                {"mcp-wait-capped": True, "mcp-wait-budget": int(self.mcp_budget)}
                if outcome.expired and outcome.mcp_capped and self.mcp_budget is not None
                else {}
            )
            mcp_note = (
                f"ожидание в синхронном вызове MCP ограничено {int(self.mcp_budget)} с; "
                if mcp_extra
                else ""
            )
            return {
                **result,
                **mcp_extra,
                "status": "timeout" if mcp_extra else "blocked",
                # Report elapsed wait time on timeout with the same wording as the pipeline step
                # so "GitLab still checking merge status" does not look like an immediate
                # failure.
                "message": f"{mcp_note}слить нельзя: {readiness['reason']}"
                + (
                    f"; {self._waited(outcome)}"
                    if (outcome.ticks or outcome.expired)
                    else ""
                ),
            }

        if self.skip_ci and mr:
            merge_commit_message = gitlab.skip_ci_merge_message(mr)
            result["merge-commit-message"] = merge_commit_message
        self.event(f"слияние MR !{card['iid']}" + (" [skip ci]" if self.skip_ci else ""))
        merged, reply = gitlab.accept(
            self.gitlab,
            self.project,
            card["iid"],
            sha=sha,
            merge_commit_message=merge_commit_message,
            remove_source_branch=self.remove_source_branch,
        )
        if not merged:
            raced = (
                f"; сливался коммит {sha[:8]}, проверенный шагом pipeline – если GitLab "
                "жалуется на несовпадение SHA, голова ветки уехала, и проверять надо "
                "заново (--from-step pipeline)"
                if self.verified_sha
                else ""
            )
            return {
                **result,
                "status": "failed",
                "message": f"GitLab отказал в слиянии (HTTP {reply.status}): "
                f"{reply.text[:300]}" + raced,
            }
        result["merge-request"] = gitlab.mr_card(merged)
        merge_commit = merged.get("merge_commit_sha") or ""
        result["merge-commit"] = merge_commit
        message = (
            f"слито в {self.target}"
            + (" с [skip ci]" if self.skip_ci else "")
            + f", merge-коммит {merge_commit[:8]}"
            + (self._waiting_tail(outcome, "слияние было возможно сразу"))
        )
        # Print and persist (_partial) the irreversible merge immediately so that if post-merge
        # checks hang, fail, or get interrupted, the merge step still records as done rather
        # than in progress.
        self.event(message)
        self._partial = (result, message, "ok")

        # Post-merge checks follow and must never mark a completed merge as failed (which could
        # cause a re-run to retry merging); step status reflects only the merge itself, while
        # check outcomes live in post-check.
        if self.cloneless:
            result["ancestor-of-target"] = None
        else:
            try:
                # Local git check, not an API response.
                vcs.fetch(self.repo, target=self.target)
                ancestor = self._merged_locally(sha)
                result["ancestor-of-target"] = ancestor
                if ancestor is not True:
                    return self._unchecked(
                        result, message,
                        f"GitLab ответил state={merged.get('state')}, но локально "
                        f"git merge-base --is-ancestor {sha[:8]} origin/{self.target} "
                        "этого не подтверждает",
                    )
            # Catch any exception (not only network errors) so an unexpected check failure neither
            # marks the merge failed nor aborts before the jira step.
            except Exception as error:  # noqa: BLE001 - See comment above.
                return self._unchecked(result, message, _error_words(error))
        if self.remove_source_branch:
            self._confirm_source_branch_removed(result, sha)
        elif self.branch and self.branch != self.target:
            result["source-branch"] = {"name": self.branch, "removed": False, "kept": True}
        if self.skip_ci:
            result["post-check"] = {"ok": True, "skipped": "skip-ci"}
            return {**result, "status": "ok", "message": message}
        return self._target_verdict(
            result, merge_commit, message, status="ok",
            resume=self._resume_line("merge", note=self._merged_note(result["merge-request"])),
        )

    def _confirm_source_branch_removed(self, result: dict, merged_sha: str) -> None:
        """Verify source branch deletion after merge and safely remove the merged branch tip.

        GitLab sometimes leaves the source branch in origin even with
        should_remove_source_branch=True; deletes it only if unprotected, pointing to
        merged_sha, and not targeted by open MRs. Failures here do not invalidate the
        merge.
        """
        if not self.branch or self.branch == self.target:
            return

        def add_warning(text: str) -> None:
            existing = result.get("warning")
            result["warning"] = f"{existing}; {text}" if existing else text

        try:
            br_card, br_reply = gitlab.branch_card(self.gitlab, self.project, self.branch)
        except Exception as error:  # noqa: BLE001 - Merge already completed.
            result["source-branch"] = {
                "name": self.branch, "removed": None, "error": _error_words(error),
            }
            return
        if br_reply.status == 404:
            result["source-branch"] = {"name": self.branch, "removed": True}
            return
        if not br_reply.ok or not br_card:
            result["source-branch"] = {
                "name": self.branch, "removed": None, "http-status": br_reply.status,
            }
            return

        branch_sha = str((br_card.get("commit") or {}).get("id") or "")
        info = {
            "name": self.branch,
            "removed": False,
            "sha": branch_sha,
            "merged-sha": merged_sha,
        }
        if br_card.get("protected"):
            info["kept-reason"] = "protected"
            result["source-branch"] = info
            note = f"исходная ветка {self.branch} осталась в origin: ветка защищена и не удалялась"
            add_warning(note)
            self.event(f"внимание: {note}")
            return
        if not merged_sha or branch_sha != merged_sha:
            info["kept-reason"] = "new-commits"
            result["source-branch"] = info
            note = (
                f"исходная ветка {self.branch} осталась в origin на другом коммите "
                f"({branch_sha[:8] or 'неизвестен'} != влитого {merged_sha[:8] or 'неизвестен'}) – "
                "не удалялась"
            )
            add_warning(note)
            self.event(f"внимание: {note}")
            return
        try:
            targeted = gitlab.open_merge_requests(
                self.gitlab, self.project, target=self.branch, strict=True
            )
        except Exception as error:  # noqa: BLE001 - Do not delete branch without confirmation.
            info["kept-reason"] = "target-check-failed"
            info["error"] = _error_words(error)
            result["source-branch"] = info
            note = (
                f"исходная ветка {self.branch} осталась в origin после слияния "
                f"(не удалось проверить открытые MR на неё: {_error_words(error)})"
            )
            add_warning(note)
            self.event(f"внимание: {note}")
            return
        if targeted:
            iids = [item.get("iid") for item in targeted if item.get("iid") is not None]
            info["kept-reason"] = "targeted-by-open-mr"
            info["open-mrs"] = iids
            result["source-branch"] = info
            listed = ", ".join(f"!{iid}" for iid in iids)
            note = (
                f"исходная ветка {self.branch} осталась в origin: на неё нацелены открытые MR "
                f"({listed}) – не удалялась"
            )
            add_warning(note)
            self.event(f"внимание: {note}")
            return

        # All checks passed: branch points to merged_sha and has no targeting MRs.
        try:
            _deleted, del_reply = gitlab.delete_branch(self.gitlab, self.project, self.branch)
            _after_card, after_reply = gitlab.branch_card(self.gitlab, self.project, self.branch)
        except Exception as error:  # noqa: BLE001 - Merge already completed.
            info["delete-attempted"] = True
            info["error"] = _error_words(error)
            result["source-branch"] = info
            note = (
                f"исходная ветка {self.branch} осталась в origin после слияния "
                f"(удаление не подтверждено: {_error_words(error)})"
            )
            add_warning(note)
            self.event(f"внимание: {note}")
            return
        if after_reply.status == 404:
            result["source-branch"] = {
                "name": self.branch,
                "removed": True,
                "deleted-by-devflow": True,
                "sha": merged_sha,
            }
            self.event(
                f"исходная ветка {self.branch} осталась в origin на влитой вершине "
                f"{merged_sha[:8]} – удалена"
            )
            return
        info["delete-attempted"] = True
        info["http-status"] = del_reply.status
        result["source-branch"] = info
        note = (
            f"исходная ветка {self.branch} осталась в origin после слияния "
            f"(удалить не удалось: HTTP {del_reply.status})"
        )
        add_warning(note)
        self.event(f"внимание: {note}")

    def _merged_note(self, card: dict) -> str:
        """Post-merge resume-line caveat: re-running will not merge the MR a second time."""
        return (
            f"MR !{(card or {}).get('iid')} уже слит: второй раз шаг его не сольет, а дождется "
            f"конвейера {self.target}"
        )

    def _unchecked(self, result: dict, message: str, reason: str, *, status: str = "ok") -> dict:
        """Outcome of a merge step whose post-merge check did not run: the merge itself happened.
        """
        return {
            **result,
            "status": status,
            "post-check": {"ok": False, "reason": reason},
            "message": f"{message}; последующая проверка НЕ выполнена: {reason}",
        }

    def _partial_outcome(self, interrupted: str = "") -> dict:
        """Merge step interrupted while waiting on the target branch pipeline: the merge happened.

        Without `interrupted`, represents the in-progress state for report flushing
        (`_flush`) while the check is still running. With `interrupted`, represents a
        run aborted via Ctrl+C or a signal: the merge is done, with no pipeline verdict.
        """
        result, message, status = self._partial
        if interrupted:
            return self._unchecked(
                result, message,
                f"ожидание конвейера {self.target} прервано ({interrupted})", status=status,
            )
        return {
            **result,
            "status": status,
            "post-check": {
                "ok": False,
                "reason": f"не закончена: шаг ждет конвейер {self.target} после слияния",
            },
            "message": (
                f"{message}; проверка после слияния не закончена: шаг ждет конвейер {self.target}"
            ),
        }

    def _target_verdict(self, result: dict, merge_commit: str, message: str, *,
                        status: str, resume: str = "") -> dict:
        """Post-merge target branch pipeline and resulting merge step outcome.

        Shared between a merge performed by this run (`status` ok) and a previously
        merged MR (`status` done): re-running the same command after an interruption
        resumes watching the merge commit pipeline instead of just reporting already
        merged.
        """

        def unchecked(reason: str) -> dict:
            return self._unchecked(result, message, reason, status=status)

        try:
            # Two consecutive independent waits (merge status, then target branch pipeline) each
            # track `poll-failures`; save both first and sum them if needed so `result.update()`
            # does not overwrite the earlier count.
            merge_wait_failures = result.get("poll-failures")
            master = self._master_pipeline(merge_commit, resume=resume)
            target_wait_failures = master.get("poll-failures")
            result.update(master)
            if merge_wait_failures and target_wait_failures:
                result["poll-failures"] = PollFailures.combine(merge_wait_failures, target_wait_failures)
            exhausted = result.pop("target-wait-exhausted", None)
            if exhausted:
                # `_master_pipeline` already stopped before reading jobs (consecutive failure
                # limit hit, waiting disabled, or no read succeeded) and provides the
                # ready-to-use reason without adding another prefix here; `poll-failures` stays
                # in `result` (combined above if both waits failed).
                return unchecked(exhausted)
            if result.get("target-jobs-error"):
                # Target branch pipeline was read, but its jobs were not: cannot report `ok`
                # without inspecting jobs, though the pipeline card remains in `result` and the
                # report (`unchecked` keeps it).
                return unchecked(result["target-jobs-error"])
        # Catch ANY exception, not just network errors - see `step_merge`. Cancellation (Ctrl+C
        # or signal) is not a check exception; it propagates to the run, which returns
        # `_partial`.
        except Exception as error:  # noqa: BLE001 - See comment above.
            return unchecked(_error_words(error))

        result["post-check"] = {"ok": True}
        target_jobs = result.get("target-jobs") or {}
        verdict = gitlab.job_verdict(target_jobs) if target_jobs else ""
        target_card = result.get("target-pipeline")
        if target_card:
            # Consistent phrasing for any outcome: "конвейер master N success, ждали M с", with
            # zero seconds also written numerically.
            slept = result.get("target-slept")
            message += (
                f"; конвейер {self.target} {target_card['id']} {target_card['status']}, "
                f"ждали {result.get('target-waited', 0)} с"
                + (f" ({asleep_words(slept, lead='')})" if slept else "")
            )
        if verdict:
            message += f" – {verdict}"
        if result.get("target-pipeline") and result["target-pipeline"]["status"] != "success":
            # The merge already happened; a failing master pipeline does not undo it, but must
            # still be reported.
            message += ". ВНИМАНИЕ: пайплайн целевой ветки не зелёный"
        return {**result, "status": status, "message": message}

    def merge_flags(self, draft: bool = False) -> str:
        """Flags used to execute the merge step: `--apply`, the command's merge flag, and
        `--force`.

        For a draft MR, `--ready` is also included; otherwise the merge would hit the
        draft status again on retry.
        """
        flags = ("--apply", self.merge_key, "--force", "--ready" if draft else "")
        return " ".join(flag for flag in flags if flag)

    def _draft_stop(self, mr, result: dict, checked: str, missing: str) -> dict:
        """Merge step outcome for a draft MR that will not be merged right now.

        Stops and recommends `--ready` in the `next` hint. Under `--ready`, a dry run
        plans unmarking the draft and merging without modifying anything, since GitLab
        only recomputes merge readiness after the title is updated.
        """
        card = result.get("merge-request") or {}
        wanted = gitlab.undrafted_title(mr)
        if self.ready:
            status = "blocked" if missing else "planned"
            message = (
                f"MR !{card.get('iid')} – черновик: снять пометку (\"{card.get('title')}\" -> "
                f"\"{wanted}\") и слить; готовность без пометки GitLab посчитает после правки "
                "заголовка"
            )
        else:
            status = "blocked"
            message = (
                f"слить нельзя: MR !{card.get('iid')} помечен черновиком "
                f"(\"{card.get('title')}\"); {READY_HINT} (шаг снимет её перед слиянием)"
            )
        return {
            **result,
            "status": status,
            "message": message
            + (f"; {checked}" if checked else "")
            + (f". {missing}" if missing else ""),
            "needs": self.merge_flags(draft=True),
        }

    # -- step 4: Jira issue --------------------------------------------------

    def _jira_targets(self, data: dict) -> tuple:
        """Workflow and target issue statuses derived from the profile and `--done-status`."""
        kind = (data.get("fields") or {}).get("issuetype") or {}
        own = self.settings.workflow_for(str(kind.get("id") or ""), str(kind.get("name") or ""))
        flow = own
        targets = self.done_status
        if flow and self.done_status_given:
            # The status given by the flag ends the path if present on it; otherwise perform a
            # single transition directly to it, as without a workflow.
            if all(flow.position(name) < 0 for name in targets):
                flow = None
        elif flow:
            targets = flow.finished()
        return own, flow, targets

    def _issue_already_finished(self) -> bool:
        """Return whether the already-fetched issue status matches the profile's target state."""
        if not self.issue_key or not self.issue:
            return False
        _own, flow, targets = self._jira_targets(self.issue)
        if not targets:
            return False
        status = jira.status_name(self.issue)
        wanted = str(status or "").strip().casefold()
        if any(wanted == str(name).strip().casefold() for name in targets):
            return True
        if flow is None:
            return False
        index = flow.position(status)
        ends = [flow.position(name) for name in targets if flow.position(name) >= 0]
        return index >= 0 and bool(ends) and index >= min(ends)

    def step_jira(self) -> dict:
        """Transition the Jira issue along its workflow (`workflow.Walk`).

        Selects the workflow by issue type from `[projects.<KEY>.workflow."<workflow>"]`
        and steps through transitions from the current status to the closing status (or
        performs a single transition to the project's closing status if no path is
        defined). `--transition` disambiguates multiple transitions by name or index,
        `--resolution` sets the transition screen resolution (disambiguated via the
        workflow's `values`), and `wait-subtasks` are awaited until removed manually via
        `_await_subtasks` up to `--pipeline-timeout` per wave.
        """
        data, reply = self.load_issue()
        if not data:
            return {
                "step": "jira",
                "status": "blocked",
                "message": jira.explain(reply, self.issue_key) if reply else "задача не прочитана",
            }
        own, flow, targets = self._jira_targets(data)
        # Closing status names are only needed by this step, so they are required here rather
        # than at run creation.
        if not targets:
            raise ConfigError(
                f"не задано имя закрывающего статуса: допишите в профиль \"{self.profile.name}\" "
                f"[jira] done-status (или [projects.{self.settings.project_key}] done-status) "
                "либо укажите --done-status"
            )
        walk = workflow.Walk(
            self.jira,
            self.issue_key,
            targets=targets,
            flow=flow,
            given=workflow.given_fields(self.fields, self.resolution),
            fields=self.fields,
            transition=self.transition,
            apply=self.apply,
            blocked_by=force_needed("jira", self.apply, self.force),
            context=self._jira_context,
            subtask_targets=self.settings.done_status,
            log=self.log,
            waiter=self._await_subtasks,
            # The issue type's workflow disambiguates duplicate names in the allowed list even
            # for a single-transition path (`--done-status` off-path).
            preferred=own,
            skip_off_path=True,
            transitions_out=self.transitions_out,
        )
        # A run interrupted mid-workflow (waiting on subtasks can take minutes) reports
        # completed transitions; see `_interrupted_outcome`.
        self._walk = walk
        result = walk.run()
        if walk.snapshots:
            result["transition-snapshots"] = walk.snapshots
        if walk.data:
            # Issue state changed after transition; refresh the cached card with the fetched
            # data.
            self.issue = walk.data
        if result.get("missing-fields") and self.command_keys is not None:
            # The prompt continues with a run command where `--fields` carries previously
            # supplied values plus placeholders for missing fields, and `--resolution` carries a
            # resolution placeholder.
            keys = dict(self.command_keys["keys"])
            keys["fields"] = result.get("rerun-fields") or keys.get("fields")
            if result.get("rerun-resolution"):
                keys["resolution"] = "<номер>"
            self.command = rerun_command(*self.command_keys["name"], **keys)
            result["needs"] = "--apply --force"
        return {"step": "jira", **result}

    def _jira_context(self, name: str) -> tuple:
        """Substitute placeholders in a profile field value, returning `(value, empty_reason)`.

        Supports `{issue}`, `{login}` (run's Jira user), `{stage}` (from the project
        section), and `{mr}` (branch MR URL, known after `mr`/`merge` steps or queried
        from GitLab when running only `jira`).
        """
        if name == "issue":
            return self.issue_key, ""
        if name == "login":
            login = str(getattr(self.jira, "login", "") or "")
            return login, "" if login else "учётная запись Jira прогона неизвестна (--user)"
        if name == "stage":
            return self.settings.stage, (
                "" if self.settings.stage
                else f"у проекта нет этапа – ключа stage в секции [projects.{self.settings.project_key}]"
            )
        if name == "mr":
            return self._mr_url()
        return "", "подстановку прогон не знает"

    def _mr_url(self) -> tuple:
        """Return the issue branch's MR URL as `(url, empty_reason)`.

        In a dry run where an earlier `mr` step would create the MR, no URL exists yet;
        returning `MR_URL_PENDING` lets the plan show it in transition fields without
        prompting or blocking, and nothing is written to Jira without `--apply`.
        """
        if not self.apply and self._mr_planned():
            return MR_URL_PENDING, ""
        mr = self.mr
        if mr is None and self.gitlab is not None:
            try:
                mr = self.load_mr()
            except (ConfigError, GitLabRefusal, GitLabServerError, TransportError) as error:
                return "", f"MR ветки {self.branch} не прочитан: {error}"
        if mr is None and self.gitlab is None:
            return "", "GitLab прогону не подключён (нет токена)"
        url = gitlab.mr_card(mr).get("url") if mr else ""
        return (url, "") if url else ("", f"у ветки {self.branch} нет MR")

    def _await_subtasks(self, wait) -> dict:
        """Wait for workflow subtasks during the `jira` step (`workflow.SubtaskWait`) via `_poll`.

        Polls up to `--pipeline-timeout` per subtask wave with progress on state changes
        and every `PROGRESS_HEARTBEAT`, excluding system sleep, skipping transient
        network errors, and counting Jira 5xx separately. Emits a resume line before
        waiting so an interrupted run can be continued with the same `jira` step, and
        returns the wait metric for `workflow.Walk`.
        """
        started = self.clock()
        outcome = self._poll(
            refresh=wait.refresh,
            is_waiting=wait.waiting,
            wait_line=lambda: wait.line(self._spent_words(started), self.poll),
            flush_step="jira",
            deadline=started + self.pipeline_timeout,
            started=started,
            final=lambda: wait.final(self._spent_words(started)),
            resume=self._resume_line("jira"),
        )
        measure = {
            **self._wait_outcome(outcome),
            "limit": self.pipeline_timeout,
            "again": SUBTASKS_AGAIN,
        }
        if outcome.failures.any():
            measure["poll-failures"] = outcome.failures.report()
        if outcome.exhausted:
            measure["exhausted"] = True
            measure["network"] = (
                f"сбоев опроса подряд: {outcome.failures.consecutive} "
                f"({outcome.failures.last_error})"
            )
        return measure

    # -- run -------------------------------------------------------------------

    def preflight(self) -> dict:
        """Check whether the Jira issue exists, separately from the step pipeline.

        Running this upfront prevents a nonexistent issue key from failing later with a
        misleading missing-branch error before Jira is ever reached.
        """
        if not self.issue_key:
            # A branch without a Jira issue is valid (docs, infra), so skip issue lookup and
            # omit the `jira` step.
            return {
                "step": "issue",
                "status": "skip",
                "message": f"ветка {self.branch} ведётся без задачи Jira",
            }
        try:
            data, reply = self.load_issue()
        except TransportError as error:
            return {"step": "issue", "status": "blocked", "message": str(error)}
        if not data:
            return {
                "step": "issue",
                "status": "blocked",
                "message": jira.explain(reply, self.issue_key) if reply else "задача не прочитана",
            }
        card = jira.issue_card(data)
        if self.branch_source == "шаблон проекта" and self.branch == f"feature/{self.issue_key}":
            kind = (data.get("fields") or {}).get("issuetype") or {}
            if str(kind.get("id")) == "1" or str(card["type"]).strip().casefold() in ("bug", "ошибка"):
                self.branch = f"bugfix/{self.issue_key}"
                self.branch_source = "тип задачи Jira"
        # A project without its own config section is valid, but emit a note so inherited
        # defaults are not mistaken for project-specific settings and the GitLab-derived target
        # (`settle_target`) source is clear.
        note = self.settings.note(target=self.target, target_source=self.target_source)
        return {
            "step": "issue",
            "status": "ok",
            "issue": card,
            "project": self.project_card(),
            "warning": note,
            "message": f"{card['key']}: \"{card['summary']}\", статус \"{card['status']}\""
            + (f". ВНИМАНИЕ: {note}" if note else ""),
        }

    @staticmethod
    def _failed_step(name: str, error: Exception) -> dict:
        """Format a failed step for the report: use the message directly for expected failures, and
        include the exception class name for everything else so empty messages stay
        distinguishable.
        """
        text = (
            str(error)
            if isinstance(error, (TransportError, ConfigError, OSError))
            else f"{type(error).__name__}: {error}"
        )
        return {"step": name, "status": "failed", "message": text}

    # -- waiting on external work ----------------------------------------------

    def step_wait_merged(self) -> dict:
        """Wait until the branch's MR is merged.

        Succeeds once the MR reaches `merged` regardless of who merged it, recording who
        performed the merge so own vs. external merges are never confused in session
        logs. Uses `_read_mr_for_wait` for the initial read, then polls via `_poll`
        (skipping transient network errors, aborting immediately on permission errors).
        """
        mr, mr_outcome = self._read_mr_for_wait(refresh=True, flush_step="wait")
        if mr_outcome.exhausted or mr_outcome.expired:
            reason, report = self._unread_mr_detail(mr_outcome)
            return {
                "step": "wait",
                "wait": "merged",
                "status": "timeout",
                "poll-failures": report,
                "message": f"MR не прочитан: {reason}" + WAIT_MORE,
            }
        if not mr:
            return {
                "step": "wait",
                "wait": "merged",
                "status": "blocked",
                "message": f"MR ветки {self.branch} не найден – ждать нечего",
            }
        already = (mr.get("state") or "") == "merged"
        started = self.clock()
        outcome = PollOutcome(failures=mr_outcome.failures)
        if not already:
            deadline = started + self.pipeline_timeout

            def refresh():
                nonlocal mr
                # An MR missing from the listing is not a state update; keep the last known card
                # and continue waiting.
                found = self.load_mr(refresh=True)
                mr = found or mr

            def is_waiting():
                return (mr.get("state") or "") != "merged"

            def wait_line(ongoing=True):
                return (
                    f"MR !{mr.get('iid')}: состояние \"{mr.get('state')}\", "
                    f"{self._spent_words(started)}"
                    + (f", опрос через {self.poll} с" if ongoing else "")
                )

            outcome = self._poll(
                refresh=refresh, is_waiting=is_waiting, wait_line=wait_line,
                flush_step="wait", deadline=deadline, poll_failures=outcome.failures,
                final=lambda: wait_line(ongoing=False),
            )
        card = gitlab.mr_card(mr)
        merger = gitlab.merged_by(mr)
        result = {
            "step": "wait",
            "wait": "merged",
            "merge-request": card,
            "already": already,
            **self._wait_outcome(outcome),
        }
        if outcome.failures.any():
            result["poll-failures"] = outcome.failures.report()
        if (mr.get("state") or "") != "merged":
            mcp_fields = (
                {"mcp-wait-capped": True, "mcp-wait-budget": int(self.mcp_budget)}
                if not outcome.exhausted and outcome.expired and outcome.mcp_capped and self.mcp_budget is not None
                else {}
            )
            mcp_prefix = (
                f"ожидание в синхронном вызове MCP ограничено {int(self.mcp_budget)} с "
                "(защита от 3-минутного таймаута MCP); "
                if mcp_fields
                else ""
            )
            return {
                **result,
                **mcp_fields,
                "status": "timeout",
                "message": mcp_prefix + self._not_merged_words(card, outcome),
            }
        result["merged-by"] = (
            {"username": merger["username"], "name": merger["name"]} if merger else None
        )
        result["merged-at"] = merger.get("at") or None
        result["mine"] = self._merged_by_me(merger)
        return {
            **result,
            "status": "done" if already else "ok",
            "message": self._merged_words(card, merger, result),
        }

    def _not_merged_words(self, card: dict, outcome: PollOutcome) -> str:
        """Format the outcome of a wait that did not observe a merge."""
        if outcome.exhausted:
            return (
                f"MR !{card.get('iid')} не слит: сеть недоступна, сбоев опроса подряд: "
                f"{outcome.failures.consecutive} ({outcome.failures.last_error})" + WAIT_MORE
            )
        asleep = asleep_words(outcome.slept, lead="")
        return (
            f"MR !{card.get('iid')} не слит за {self.pipeline_timeout} с"
            + (f" ({asleep})" if asleep else "")
            + f", состояние \"{card.get('state')}\"" + WAIT_MORE
        )

    def _merged_words(self, card: dict, merger: dict, result: dict) -> str:
        """Format merge details in plain text: who merged, when, and whether it was awaited."""
        if not merger:
            who = "кто влил, GitLab не назвал"
        else:
            who = f"влит: {merger['name']} ({merger['username']})".replace(" ()", "")
        when = f", {merger['at']}" if merger.get("at") else ""
        how = (
            "уже был слит до начала ожидания"
            if result["already"]
            else (
                f"дождались за {result['waited']} с (тактов: {result['ticks']}"
                f"{asleep_words(result.get('slept'))})"
            )
        )
        return f"MR !{card.get('iid')} {how}; {who}{when}"

    def _merged_by_me(self, merger: dict):
        """Return whether the merge was performed by our token's user, or `None` if unknown.

        A failing `/user` read does not abort the wait; it only leaves own-vs-external
        attribution unknown without invalidating the merge itself.
        """
        if not merger or not merger.get("username"):
            return None
        try:
            account = gitlab.account(self.gitlab)
        except TransportError as error:
            self.log(f"учётная запись токена не прочитана: {error}")
            return None
        username = (account or {}).get("username") or ""
        return username.lower() == merger["username"].lower() if username else None

    def step_wait_free(self) -> dict:
        """Wait for active target branch pipelines and external merges to finish."""
        polling = PollFailures(self.poll_failures)
        pipeline = own = project_path = None
        opened, drafts, active = [], [], []
        pipeline_active = False
        started = self.clock()
        read_at_all = False

        def read():
            nonlocal pipeline, pipeline_active, opened, drafts, active, own, project_path, read_at_all
            read_at_all = False
            project = self.need_project()
            if project_path is None:
                project_path = gitlab.target_project_path(self.gitlab, project)
            found = gitlab.target_merge_requests(self.gitlab, project_path, self.target)
            pipeline, pipeline_active = gitlab.target_pipeline(self.gitlab, project, self.target)
            ours = {
                item["iid"] for item in found if item.get("sourceBranch") == self.branch
                and (item.get("sourceProject") or {}).get("fullPath") == project_path
            }
            own = min(ours, default=None)
            others = [item for item in found if item["iid"] not in ours]
            drafts = [item for item in others if item["draft"]]
            opened = [item for item in others if not item["draft"]]
            active = [item for item in others if item["mergeOngoing"] or item["autoMergeEnabled"]]
            read_at_all = True

        first = self._first_read(read, polling, what="состояние целевой ветки")
        if first is not None:
            return {"step": "wait", "wait": "target-free", **first}

        def refresh():
            read()

        def is_waiting():
            return not read_at_all or pipeline_active or bool(active)

        def wait_line():
            holders = "состояние неизвестно"
            if read_at_all:
                holders = ", ".join(self._target_holders(pipeline, pipeline_active, active))
            return (
                f"ветка {self.target} занята: {holders}, {self._spent_words(started)}, "
                f"опрос через {self.poll} с"
            )

        outcome = self._poll(
            refresh=refresh, is_waiting=is_waiting, wait_line=wait_line,
            flush_step="wait", deadline=started + self.pipeline_timeout, poll_failures=polling,
            final=lambda: f"ветка {self.target} свободна, {self._spent_words(started)}",
        )
        holders = self._target_holders(pipeline, pipeline_active, active)
        result = {
            "step": "wait",
            "wait": "target-free",
            "target-pipeline": gitlab.pipeline_card(pipeline) if pipeline else None,
            "target-pipeline-active": pipeline_active,
            "open-merge-requests": [self._holder_card(item) for item in opened],
            "active-merge-requests": [self._holder_card(item) for item in active],
            "drafts": [self._holder_card(item) for item in drafts],
            "own-merge-request": own,
            **self._wait_outcome(outcome),
        }
        if outcome.failures.any():
            result["poll-failures"] = outcome.failures.report()
        if outcome.exhausted:
            return {
                **result,
                "status": "timeout",
                "message": (
                    f"ветка {self.target}: сеть недоступна, сбоев опроса подряд: "
                    f"{outcome.failures.consecutive} ({outcome.failures.last_error})" + WAIT_MORE
                ),
            }
        if not read_at_all:
            return {
                **result,
                "status": "timeout",
                "message": f"состояние ветки {self.target} так и не прочитано" + WAIT_MORE,
            }
        if holders:
            mcp_fields = (
                {"mcp-wait-capped": True, "mcp-wait-budget": int(self.mcp_budget)}
                if outcome.expired and outcome.mcp_capped and self.mcp_budget is not None
                else {}
            )
            mcp_prefix = (
                f"ожидание в синхронном вызове MCP ограничено {int(self.mcp_budget)} с "
                "(защита от 3-минутного таймаута MCP); "
                if mcp_fields
                else ""
            )
            return {
                **result,
                **mcp_fields,
                "status": "timeout",
                "message": (
                    f"{mcp_prefix}ветка {self.target} занята за {result['waited']} с (тактов: "
                    f"{result['ticks']}{asleep_words(result.get('slept'))}): "
                    + "; ".join(holders) + WAIT_MORE
                ),
            }
        return {
            **result,
            "status": "ok",
            "message": (
                f"ветка {self.target} свободна по данным GitLab – активных конвейеров и чужих слияний нет"
                + (f" (свой MR !{own} не в счёт)" if own else "")
                + (
                    f"; ждали {result['waited']} с (тактов: {result['ticks']}"
                    f"{asleep_words(result.get('slept'))})"
                    if result["ticks"]
                    else ""
                )
            ),
        }

    @staticmethod
    def _target_holders(pipeline, pipeline_active, active) -> list:
        holders = []
        if pipeline_active:
            holders.append(f"конвейер {pipeline['id']} активен ({pipeline['status']})")
        for item in active:
            reason = "слияние началось" if item["mergeOngoing"] else "включено автослияние"
            holders.append(f"MR !{item['iid']} из {item.get('sourceBranch')} – {reason}")
        return holders

    @staticmethod
    def _holder_card(mr) -> dict:
        return {
            "iid": mr["iid"],
            "title": mr.get("title"),
            "source-branch": mr.get("sourceBranch"),
            "url": mr.get("webUrl"),
            "merge-ongoing": mr["mergeOngoing"],
            "auto-merge-enabled": mr["autoMergeEnabled"],
        }

    def _first_read(self, read, polling: PollFailures, *, what: str):
        """Perform the initial wait read, treating a failure as the first poll tick rather than
        crashing.

        Prevents a single transient error (such as GitLab 5xx or DNS blip) from failing
        before entering the poll loop. Returns `None` if reading succeeded or polling
        should continue, or a dict if consecutive failures immediately hit the limit.
        """
        try:
            read()
            return None
        except GitLabRefusal:
            raise
        except GitLabServerError as error:
            polling.record_server_error(error)
            self.log(f"первое чтение ({what}, сервер): {error}; опрос продолжится")
            return None
        except TransportError as error:
            if not polling.record_failure(error):
                self.log(f"первое чтение ({what}) не удалось: {error}; опрос продолжится")
                return None
            return {
                "status": "timeout",
                "poll-failures": polling.report(),
                "message": (
                    f"сеть недоступна: сбоев опроса подряд: {polling.consecutive} "
                    f"({polling.last_error})" + WAIT_MORE
                ),
            }

    # -- project MR pipelines: pushing to target cancels them ----------------------

    @staticmethod
    def _mr_pipeline_card(pipeline) -> dict:
        """Format an active MR pipeline for the report: ID, author, status, commit, timestamp, and
        URL.
        """
        return {
            "id": (pipeline or {}).get("id"),
            "merge-request": gitlab.merge_request_of(pipeline),
            "status": (pipeline or {}).get("status"),
            "sha": (pipeline or {}).get("sha"),
            "created": (pipeline or {}).get("created_at"),
            "url": (pipeline or {}).get("web_url"),
        }

    @staticmethod
    def _mr_pipeline_words(card: dict, jobs: str = "") -> str:
        """Format an MR pipeline for display: "175588 (MR !551, running)"; with jobs (running
        jobs): "175588 (MR !551, running; job build-app 12 min)".
        """
        whose = f"MR !{card['merge-request']}, " if card.get("merge-request") else ""
        return f"{card.get('id')} ({whose}{card.get('status')}" + (f"; {jobs}" if jobs else "") + ")"

    def step_wait_pipelines(self, *, wait: bool = True) -> dict:
        """Wait until no project MR pipelines are running so the target branch can be pushed.

        Pushing to the target branch (even with [skip ci]) cancels active MR pipelines.
        Uses the shared _poll loop: single transient network errors are skipped, while
        permission errors abort immediately.

        Waits for ALL running MR pipelines, including own ones, re-fetching the list
        every tick so newly started pipelines are also awaited. With wait=False, runs a
        one-shot dry-run check for target-push and reports what --apply would wait for.
        """
        polling = PollFailures(self.poll_failures)
        running, seen, last = [], {}, {}
        started = self.clock()
        read_at_all = False

        def read():
            nonlocal running, read_at_all
            found = gitlab.merge_request_pipelines(self.gitlab, self.need_project(), strict=True)
            running = [item for item in found if gitlab.pipeline_state(item) == "running"]
            for item in running:
                seen.setdefault(item.get("id"), item)
            # Final status of each awaited pipeline from the same list (it includes completed
            # ones).
            for item in found:
                if item.get("id") in seen:
                    last[item.get("id")] = item
            read_at_all = True

        try:
            first = self._first_read(read, polling, what="конвейеры MR проекта")
        except GitLabRefusal:
            # Projects with CI disabled return 403 for the pipeline list and have nothing to
            # wait for; only a 403 on a CI-enabled project is a failure.
            self.ci_off = self._ci_off()
            if not self.ci_off:
                raise
            return {
                "step": "wait",
                "wait": "mr-pipelines",
                "running": [],
                "ci": "disabled",
                "status": "done",
                "message": f"CI у проекта выключен ({self.ci_off}) – конвейеров MR нет, ждать нечего",
            }
        if first is not None:
            return {"step": "wait", "wait": "mr-pipelines", **first}
        at_start = [self._mr_pipeline_card(item) for item in running]
        if not wait:
            words = "; ".join(self._mr_pipeline_words(card) for card in at_start)
            return {
                "step": "wait",
                "wait": "mr-pipelines",
                "running": at_start,
                "status": "planned" if at_start else "done",
                "message": (
                    f"идут конвейеры MR: {words} – с --apply команда дождётся их вердикта "
                    f"(до {self.pipeline_timeout} с) и только потом запушит"
                    if at_start
                    else "конвейеров MR не идёт – ждать нечего"
                ),
            }

        def is_waiting():
            return not read_at_all or bool(running)

        def wait_line(with_jobs=False):
            words = "; ".join(
                self._mr_pipeline_words(
                    self._mr_pipeline_card(item),
                    self._jobs_words(self._jobs_now(item), bare=True) if with_jobs else "",
                )
                for item in running
            ) or "состояние неизвестно"
            return (
                f"идут конвейеры MR: {words}, {self._spent_words(started)}, "
                f"опрос через {self.poll} с"
            )

        def final():
            verdicts = ", ".join(
                self._mr_pipeline_words(self._mr_pipeline_card(last.get(number) or item))
                for number, item in seen.items()
            )
            return (
                f"конвейеры MR закончились: {verdicts}, {self._spent_words(started)}"
                if verdicts
                else f"конвейеров MR не идёт, {self._spent_words(started)}"
            )

        wait_early_failed = set()
        outcome = self._poll(
            refresh=read, is_waiting=is_waiting, wait_line=wait_line,
            flush_step="wait", deadline=started + self.pipeline_timeout, poll_failures=polling,
            shown=lambda: wait_line(with_jobs=True),
            final=final,
            typical=lambda: self._typical_words(source="merge_request_event"),
            on_tick=lambda: [
                self._check_early_failed_jobs(item, wait_early_failed) for item in running
            ],
        )
        cards = [self._mr_pipeline_card(item) for item in running]
        waited_for = [self._mr_pipeline_card(last.get(number) or item) for number, item in seen.items()]
        result = {
            "step": "wait",
            "wait": "mr-pipelines",
            "running": cards,
            "at-start": at_start,
            "waited-for": waited_for,
            **self._wait_outcome(outcome),
        }
        if outcome.failures.any():
            result["poll-failures"] = outcome.failures.report()
        if outcome.exhausted:
            return {
                **result,
                "status": "timeout",
                "message": (
                    "конвейеры MR: сеть недоступна, сбоев опроса подряд: "
                    f"{outcome.failures.consecutive} ({outcome.failures.last_error})" + WAIT_MORE
                ),
            }
        if not read_at_all:
            return {
                **result,
                "status": "timeout",
                "message": "конвейеры MR проекта так и не прочитаны" + WAIT_MORE,
            }
        if cards:
            mcp_fields = (
                {"mcp-wait-capped": True, "mcp-wait-budget": int(self.mcp_budget)}
                if outcome.expired and outcome.mcp_capped and self.mcp_budget is not None
                else {}
            )
            mcp_prefix = (
                f"ожидание в синхронном вызове MCP ограничено {int(self.mcp_budget)} с "
                "(защита от 3-минутного таймаута MCP); "
                if mcp_fields
                else ""
            )
            return {
                **result,
                **mcp_fields,
                "status": "timeout",
                "message": (
                    f"{mcp_prefix}за {result['waited']} с (тактов: {result['ticks']}"
                    f"{asleep_words(result.get('slept'))}) конвейеры MR не "
                    "закончились: " + "; ".join(self._mr_pipeline_words(card) for card in cards)
                    + WAIT_MORE
                ),
            }
        verdicts = ", ".join(self._mr_pipeline_words(card) for card in waited_for)
        return {
            **result,
            "status": "ok",
            "message": (
                f"конвейеры MR закончились: {verdicts}; ждали {result['waited']} с "
                f"(тактов: {result['ticks']}{asleep_words(result.get('slept'))})"
                if waited_for
                else "конвейеров MR не идёт – ждать не пришлось"
            ),
        }

    # -- push record to target branch ---------------------------------------------

    def step_access(self) -> dict:
        """Check whether the record can be pushed to target: push permission and foreign issue
        keys.

        Both checks run before waiting for MR pipelines or git fetch to fail fast on a
        locked branch or unpushable commit. Delegates push permission to _push_access
        and commit message key checks to _record_keys.
        """
        result = self._push_access()
        if result["status"] not in OK_STATUSES:
            return result
        refused = self._record_keys(result)
        return refused or result

    def _record_keys(self, result: dict, head: str = ""):
        """Check for foreign issue keys in the record commit message: fails under --apply or warns
        in dry-run.

        GitLab-Jira integration links any commit pushed to the target branch to every
        Jira issue key in its message (via gitlab.mentioned_keys, ignoring key-like
        tokens such as "UTF-8"), same as _commit_keys. Because a record commit has no
        own issue, any key from a configured project is treated as foreign unless
        permitted by --allow-keys; under --apply this fails before waiting or pushing.
        Returns a step refusal or None, storing parsed details in the commit-keys field
        of result.
        """
        if not vcs.is_repo(self.repo):
            return None
        head = head or vcs.local_sha(self.repo, "HEAD")
        if not head:
            return None
        self._record_keys_head = head
        message = vcs.commit_message(self.repo, head)
        keys = gitlab.mentioned_keys(message, projects=self.profile.projects)
        if not any(keys.values()):
            return None
        found = dict(keys)
        if keys["foreign"]:
            title = (message.splitlines() or [""])[0]
            found["commits"] = [
                {"sha": head[:8], "title": title, "keys": keys["foreign"], "pushed": False}
            ]
        return self._commit_keys_outcome(result, found, wording=RECORD_KEYS_WORDING)

    def _push_access(self) -> dict:
        """Check before waiting for pipelines whether the token account can push to the target
        branch.

        Reads the branch record first: can_push reflects the token account's effective
        access (protection rules and project role), and GET /protected_branches/<target>
        lists who is allowed to push (e.g. when "Allowed to push" is "No one"). This
        read-only check also runs in dry-run mode; if the branch record cannot be
        fetched, permission remains unverified and git decides.
        """
        project = self.need_project()
        target = self.target
        result = {"step": "access"}
        try:
            card, reply = gitlab.branch_card(self.gitlab, project, target)
        except TransportError as error:
            card, reply, failure = None, None, str(error)
        else:
            failure = "" if card else gitlab.explain(reply, f"ветка {target}")
        if card is None:
            return {
                **result,
                "status": "skip",
                "message": f"право пуша в {target} не проверено: {failure}",
            }
        protected = bool(card.get("protected"))
        can_push = card.get("can_push")
        result.update({"protected": protected, "can-push": can_push})
        rule = None
        if protected and can_push is not True:
            try:
                rule, _ = gitlab.protected_branch(self.gitlab, project, target)
            except TransportError as error:
                self.log(f"правило защиты {target} не прочитано: {error}")
        if rule:
            result["push-access"] = gitlab.push_levels(rule)
        rule_words = (
            f"\"Allowed to push\" – {', '.join(result['push-access'])}"
            if result.get("push-access") else "правило защиты не прочитано"
        )
        if can_push is True:
            return {
                **result,
                "status": "ok",
                "message": f"push в {target} открыт учётной записи токена"
                + (" (ветка защищена)" if protected else ""),
            }
        closed_for_all = gitlab.push_closed_for_all(rule)
        if can_push is None and not closed_for_all:
            return {
                **result,
                "status": "skip",
                "message": (
                    f"право пуша в {target} не проверено: GitLab не назвал can_push в карточке "
                    "ветки" + (f"; {rule_words}" if protected else "")
                ),
            }
        whom = "для всех" if closed_for_all else "учётной записи токена"
        return {
            **result,
            "status": "blocked",
            "message": (
                f"push в {target} закрыт {whom}: ветка защищена, {rule_words}. Запись в "
                f"{target} идёт только через MR (devflowctl mr-create --source <ветка записи> "
                "--title ... --apply --merge --force) либо ведётся в отдельном репозитории, куда "
                "push открыт (target-push --repo <его каталог>)"
            ),
        }

    def _target_head(self) -> tuple:
        """Get the target branch head without git fetch for dry-run: returns (sha, source).

        Dry-run must not mutate remote-tracking refs, so it queries GitLab first and
        falls back to read-only git ls-remote. Local origin/<target> is a last resort
        (reflected in source) since it may be stale.
        """
        try:
            head = gitlab.branch_head(self.gitlab, self.need_project(), self.target)
        except (ConfigError, TransportError):
            head = ""
        if head:
            return head, "ветка GitLab"
        head = vcs.remote_sha(self.repo, self.target)
        if head:
            return head, "git ls-remote"
        return (
            vcs.local_sha(self.repo, f"refs/remotes/origin/{self.target}"),
            f"локальная ссылка origin/{self.target} без git fetch – может отставать",
        )

    def _one_on_top(self, head: str, target_sha: str) -> tuple:
        """Determine how HEAD relates to the target branch head: returns (verdict, message,
        details).

        PUSH means HEAD is a single commit directly on top of the target head and is
        ready to push. CARRY means HEAD is a single commit based on an older target
        commit that can be rebased onto the fresh head (see _carry_over). REFUSE means
        pushing is disallowed (e.g. multiple commits ahead, merge commit, or root
        commit).

        If the target head is not yet fetched locally (dry-run without git fetch),
        evaluates against local origin/<target> to check whether carry-over is possible
        once git fetch runs.
        """
        target = self.target
        family = vcs.parents(self.repo, head)
        facts = {"parents": family}
        parent = family[0] if family else ""
        if not target_sha:
            return REFUSE, f"голова {target} не прочитана – сверять HEAD~1 не с чем", facts
        if not family:
            return REFUSE, "у HEAD нет родителя – пушить поверх целевой ветки нечего", facts
        if len(family) > 1:
            return REFUSE, (
                f"HEAD {head[:8]} – коммит слияния ({len(family)} родителя): пушится не одна "
                "запись, а вся влитая ветка"
            ), facts
        if not vcs.commit_exists(self.repo, target_sha):
            tracking = vcs.local_sha(self.repo, f"refs/remotes/origin/{target}")
            if tracking:
                ahead, _ = vcs.count_commits(self.repo, tracking, head)
                facts.update({"ahead": ahead, "unknown-target": True})
                if ahead == 1:
                    return CARRY, (
                        f"{target} ушёл вперёд: его голова {target_sha[:8]} каталогу ещё не "
                        "известна"
                    ), facts
                return REFUSE, (
                    f"поверх origin/{target} {tracking[:8]} лежит коммитов: {ahead}, а пушится "
                    f"ровно один; голова {target} {target_sha[:8]} каталогу ещё не известна"
                ), facts
            return REFUSE, (
                f"голова {target} {target_sha[:8]} каталогу не известна, а ссылки "
                f"origin/{target} в нём нет – git fetch и повторить"
            ), facts
        ahead, _ = vcs.count_commits(self.repo, target_sha, head)
        behind, _ = vcs.count_commits(self.repo, head, target_sha)
        facts.update({"ahead": ahead, "behind": behind})
        if parent == target_sha and ahead == 1:
            return PUSH, "", facts
        if ahead == 1 and behind:
            # The record's parent is an ancestor of target (otherwise there would be more
            # commits ahead): target moved forward, so this single commit can be carried over.
            return CARRY, (
                f"{target} ушёл вперёд – коммитов в нём, которых нет под записью: {behind}"
            ), facts
        return REFUSE, (
            f"поверх {target} {target_sha[:8]} лежит коммитов: {ahead}, а пушится ровно один – "
            f"HEAD~1 {parent[:8]} не голова {target}"
        ), facts

    def _carry_forecast(self, head: str, target_sha: str) -> tuple:
        """Check whether carrying the record onto the target head would succeed cleanly: returns
        (clean, files, refusal).

        Uses a working-tree-free trial merge (vcs.trial_merge): for a single commit over
        an older base, its parent is the merge base, so merging equals rebasing it. A
        None first element means the check could not run (target head unknown locally or
        git failed), with the reason in the third element.
        """
        if not vcs.commit_exists(self.repo, target_sha):
            return None, [], f"голова {self.target} {target_sha[:8]} каталогу ещё не известна"
        clean, conflicts, error = vcs.trial_merge(self.repo, target_sha, head)
        return clean, conflicts, error

    def _carry_blockers(self) -> str:
        """Check working tree blockers for carry-over: unfinished rebase or uncommitted changes."""
        if vcs.rebase_in_progress(self.repo):
            return (
                f"в каталоге {self.repo} не закончен rebase – закончите его (git rebase "
                "--continue) или отмените (git rebase --abort) и повторите"
            )
        dirty = vcs.tracked_changes(self.repo)
        if dirty:
            return (
                f"в каталоге {self.repo} незакоммиченные правки: " + ", ".join(dirty[:10])
                + (f" и ещё {len(dirty) - 10}" if len(dirty) > 10 else "")
                + " – перенос записи их не трогает: закоммитьте их или уберите и повторите"
            )
        return ""

    def _carry_over(self, head: str, target_sha: str, why: str) -> dict:
        """Carry the record commit onto the fresh target head: returns {"sha", "from", "onto"} or
        {"refusal"}.

        If merged MRs advance the target branch during pipeline waiting, this step runs
        git rebase onto the updated remote branch (e.g. origin/master) instead of
        failing. It proceeds only if the trial merge is clean (reporting conflicting
        files without touching the working tree) and refuses upfront on an unfinished
        rebase or dirty working tree.
        """
        blockers = self._carry_blockers()
        if blockers:
            return {"refusal": f"{why}; {blockers}"}
        clean, conflicts, error = self._carry_forecast(head, target_sha)
        if clean is None:
            return {"refusal": f"{why}; перенос записи не проверен: {error}"}
        if not clean:
            return {
                "refusal": self._carry_conflict_words(why, conflicts),
                "conflicts": conflicts,
            }
        self.log(f"git rebase {target_sha[:8]} в {self.repo}")
        moved, answer, conflicts = vcs.rebase_onto(self.repo, target_sha)
        if not moved:
            return {
                "refusal": (
                    self._carry_conflict_words(why, conflicts)
                    if conflicts
                    else f"{why}; git rebase не выполнился ({answer[:300]}), каталог возвращён "
                    "как был (git rebase --abort)"
                ),
                "conflicts": conflicts,
            }
        new_head = vcs.local_sha(self.repo, "HEAD")
        verdict, words, _ = self._one_on_top(new_head, target_sha)
        if verdict != PUSH:
            return {
                "refusal": (
                    f"после переноса записи HEAD {new_head[:8]} не лежит одним коммитом поверх "
                    f"{self.target} {target_sha[:8]}: {words}"
                )
            }
        self.event(
            f"запись перенесена на свежий origin/{self.target} {target_sha[:8]}: "
            f"{head[:8]} -> {new_head[:8]}"
        )
        return {"sha": new_head, "from": head, "onto": target_sha}

    def _carry_conflict_words(self, why: str, conflicts) -> str:
        """Carry-over conflict refusal: list conflicting files and manual resolution path."""
        files = ", ".join(conflicts or []) or "файлы не названы"
        return (
            f"{why}; перенос записи на свежий origin/{self.target} конфликтует: {files}. "
            "Каталог не тронут. Разрешить руками: git rebase "
            f"origin/{self.target}, правка, git add, git rebase --continue – и повторить команду"
        )

    def _ci_off(self) -> str:
        """Check whether project CI is disabled from its project metadata: returns
        "builds_access_level: disabled", or empty string if enabled or unreadable.
        """
        try:
            card, _ = gitlab.project_card(self.gitlab, self.need_project())
        except TransportError:
            return ""
        card = card or {}
        if str(card.get("builds_access_level") or "").strip() == "disabled":
            return "builds_access_level: disabled"
        if card.get("jobs_enabled") is False:
            return "jobs_enabled: false"
        return ""

    def _mr_pipelines_now(self) -> tuple:
        """Fetch currently running MR pipelines right before pushing: returns (items, refusal).

        Re-checks in a single request after git fetch and carry-over in case a new MR
        pipeline started during those steps (which a push would cancel). Fails if the
        list cannot be read to avoid pushing blindly; skips projects with CI disabled.
        """
        if self.ci_off:
            return [], ""
        try:
            found = gitlab.merge_request_pipelines(self.gitlab, self.need_project(), strict=True)
        except TransportError as error:
            return [], str(error)
        running = [item for item in found if gitlab.pipeline_state(item) == "running"]
        return [self._mr_pipeline_card(item) for item in running], ""

    def step_push(self) -> dict:
        """Push a single record commit directly on top of the current target branch, and nothing
        else.

        Verifies HEAD~1 matches the target head (after git fetch under --apply, or via
        GitLab in dry-run without modifying the working tree). Never uses --force: any
        mismatch refuses with an explanation rather than failing fast-forward or
        overwriting others' work; post-push state is verified against the GitLab branch
        head.
        """
        if not vcs.is_repo(self.repo):
            raise ConfigError(
                f"каталог {self.repo} не является рабочим деревом git (укажите каталог записи "
                "в --repo)"
            )
        head = vcs.local_sha(self.repo, "HEAD")
        if not head:
            return {"step": "push", "status": "blocked", "message": "в каталоге нет коммитов"}
        message = vcs.commit_message(self.repo, head)
        title = (message.splitlines() or [""])[0]
        result = {
            "step": "push",
            "commit": {"sha": head, "title": title, "skip-ci": gitlab.skip_ci_marked(message)},
        }
        if self.apply and head != self._record_keys_head:
            # The access step checked a different commit (HEAD changed while waiting) or did not
            # check one; only a verified commit message may be pushed.
            refused = self._record_keys(result, head)
            if refused:
                return refused
        if self.apply:
            self.log(f"git fetch origin в {self.repo}")
            fetched, answer = vcs.fetch(self.repo, target=self.target)
            if not fetched:
                return {**result, "status": "failed", "message": f"git fetch не выполнился: {answer}"}
            target_sha = vcs.local_sha(self.repo, f"refs/remotes/origin/{self.target}")
            source = f"origin/{self.target} после git fetch"
        else:
            target_sha, source = self._target_head()
        result["target-head"] = {"sha": target_sha, "source": source}
        # HEAD is already in the target branch (at its head or an ancestor), so there is nothing
        # to push - not a failure, just an already-pushed workspace. Dry-run also checks against
        # local origin/<target>: since target only moves forward, an ancestor of its older head
        # is still in target even before fetching.
        tracking = vcs.local_sha(self.repo, f"refs/remotes/origin/{self.target}")
        inside = [
            ref for ref in dict.fromkeys((target_sha, tracking))
            if ref and (
                ref == head
                or (vcs.commit_exists(self.repo, ref) and vcs.is_ancestor(self.repo, head, ref) is True)
            )
        ]
        if inside:
            where = "голова" if inside[0] == head else f"предок {inside[0][:8]}"
            return {
                **result,
                "status": "done",
                "message": f"HEAD {head[:8]} уже в {self.target} ({where}) – пушить нечего",
            }
        verdict, words, facts = self._one_on_top(head, target_sha)
        result.update(facts)
        if verdict == REFUSE:
            return {**result, "status": "blocked", "message": words}
        skip_note = (
            "" if result["commit"]["skip-ci"]
            else f"; метки [skip ci] у коммита нет – пуш запустит конвейер {self.target}"
        )
        if verdict == CARRY and not self.apply:
            return self._carry_plan(result, head, title, target_sha, words, skip_note)
        if verdict == CARRY:
            carried = self._carry_over(head, target_sha, words)
            if carried.get("conflicts"):
                result["conflicts"] = carried["conflicts"]
            if carried.get("refusal"):
                return {**result, "status": "blocked", "message": carried["refusal"]}
            result["carried"] = {
                "from": carried["from"],
                "to": carried["sha"],
                "onto": carried["onto"],
                "behind": facts.get("behind"),
            }
            head = carried["sha"]
            result["commit"] = {**result["commit"], "sha": head}
        plan = (
            f"коммит {head[:8]} \"{_short_title(title)}\" поверх {self.target} {target_sha[:8]}"
        )
        if not self.apply:
            return {
                **result,
                "status": "planned",
                "needs": "--apply",
                "message": f"запушить {plan}: git push origin HEAD:{self.target}" + skip_note,
            }
        # Waiting finished with no running MR pipelines, but git fetch and carry-over took time
        # during which a new MR pipeline may have started and would be cancelled by pushing.
        fresh, unread = self._mr_pipelines_now()
        if unread or fresh:
            carried_words = (
                f"; запись уже перенесена на свежий {self.target} ({head[:8]}), повтор её "
                "запушит" if result.get("carried") else ""
            )
            if fresh:
                result["new-mr-pipelines"] = fresh
            return {
                **result,
                "status": "blocked",
                "message": (
                    (
                        "пока шли git fetch и перенос записи, завелись конвейеры MR: "
                        + "; ".join(self._mr_pipeline_words(card) for card in fresh)
                        + " – пуш снял бы их"
                        if fresh
                        else f"конвейеры MR перед пушем не прочитаны ({unread}) – пушить вслепую "
                        "нельзя"
                    )
                    + carried_words
                    + (f"; повторить: {self.command} --apply" if self.command else "")
                ),
            }
        self.event(f"git push origin HEAD:{self.target}")
        pushed, answer = vcs.push_head(self.repo, self.target)
        if not pushed:
            raced = any(word in answer for word in ("rejected", "non-fast-forward", "fetch first"))
            return {
                **result,
                "status": "failed",
                "message": f"git push не выполнился: {answer[:300]}"
                + (
                    f"; {self.target} ушёл вперёд за время пуша – повторить команду"
                    if raced
                    else ""
                ),
            }
        result["pushed"] = True
        # Verify by reading the branch head in GitLab, not just the push exit code.
        try:
            after = gitlab.branch_head(self.gitlab, self.need_project(), self.target)
            checked_by = "ветка GitLab"
        except (ConfigError, TransportError):
            after = ""
        if not after:
            after = vcs.local_sha(self.repo, f"refs/remotes/origin/{self.target}")
            checked_by = f"локальная ссылка origin/{self.target}"
        result["target-after"] = {"sha": after, "source": checked_by}
        if after != head:
            return {
                **result,
                "status": "failed",
                "message": (
                    f"git push ответил успехом, но голова {self.target} ({checked_by}) – "
                    f"{(after or 'не прочитана')[:8]}, а не {head[:8]}"
                ),
            }
        carried = result.get("carried") or {}
        return {
            **result,
            "status": "ok",
            "message": (
                (
                    f"запись перенесена на свежий {self.target} ({carried['from'][:8]} -> "
                    f"{head[:8]}"
                    + (f", {self.target} ушёл вперёд на {carried['behind']}" if carried.get("behind")
                       else "")
                    + ") и "
                    if carried else ""
                )
                + f"запушен {plan}; голова {self.target} ({checked_by}) – {head[:8]}"
            ),
        }

    def _carry_plan(self, result: dict, head: str, title: str, target_sha: str, why: str,
                    skip_note: str) -> dict:
        """Dry-run plan when the record is based on an older target commit: carry-over then push.

        Because --apply now rebases automatically, dry-run returns a plan and only
        refuses if carry-over would be blocked by an unfinished rebase, uncommitted
        changes, or a detectable merge conflict.
        """
        blockers = self._carry_blockers()
        if blockers:
            return {**result, "status": "blocked", "message": f"{why}; {blockers}"}
        clean, conflicts, error = self._carry_forecast(head, target_sha)
        if clean is False:
            return {
                **result,
                "status": "blocked",
                "conflicts": conflicts,
                "message": self._carry_conflict_words(why, conflicts),
            }
        result["carry-forecast"] = (
            "перенос пройдёт без конфликтов" if clean
            else f"конфликты проверятся после git fetch ({error})"
        )
        return {
            **result,
            "status": "planned",
            "needs": "--apply",
            "message": (
                f"{why}. С --apply команда сделает git fetch, перенесёт запись {head[:8]} "
                f"\"{_short_title(title)}\" на свежий origin/{self.target} (git rebase; "
                f"{result['carry-forecast']}) и запушит её: git push origin HEAD:{self.target}; "
                "конфликт при переносе остановит пуш, каталог останется как был"
                + skip_note
            ),
        }

    def run_push(self) -> dict:
        """Execute target-push: check push access, wait for MR pipelines, verify HEAD~1, and push.

        Uses the standard procedure report format shared by CLI and MCP summaries. Runs
        the push step only after waiting succeeds, preventing pushes from cancelling
        active MR pipelines.
        """
        self.settle_target()
        report = {
            "ok": True,
            "mode": "apply" if self.apply else "dry-run",
            "profile": self.profile.card(),
            "project": self.project_card(),
            "branch": "HEAD",
            "target": self.target,
            "target-source": self.target_source,
            "repo": self.repo,
            "started": _stamp(),
            "steps": [],
        }
        self.report = report
        # Check push access first to avoid waiting for pipelines on a locked branch.
        runners = (
            ("access", self.step_access),
            ("wait", lambda: self.step_wait_pipelines(wait=self.apply)),
            ("push", self.step_push),
        )
        interrupted = ""
        for name, runner in runners:
            self._flush(step=name)
            try:
                outcome = runner()
            # Handle Ctrl+C or signals with a report containing reason and next steps (see
            # run()). Re-running the same command after a completed push is safe and reports
            # "HEAD is already in target".
            except KeyboardInterrupt as stop:
                interrupted = interruption_words(stop)
                report["interrupted"] = interrupted
                outcome = {
                    "step": name,
                    "status": INTERRUPTED,
                    "message": f"шаг снят ({interrupted}) до своего итога; продолжить – "
                    + (self._resume() or "тем же вызовом"),
                }
            except Exception as error:  # noqa: BLE001 - structured report takes priority over traceback, see run()
                outcome = self._failed_step(name, error)
            report["steps"].append(outcome)
            self.event(_step_event_line(name, outcome))
            if outcome["status"] not in OK_STATUSES:
                _record_step_stop(report, name, outcome, interrupted=interrupted)
                break
            self._flush()
        report["summary"] = [
            f"{item['step']}: {item['status']} – {item.get('message', '')}" for item in report["steps"]
        ]
        report["next"] = self._push_next(report)
        self._flush(complete=True)
        return report

    def _push_next(self, report: dict) -> str:
        """Next action after target-push, in one line."""
        steps = report.get("steps") or []
        last = steps[-1] if steps else {}
        if report.get("stopped-at"):
            return last.get("message", "")
        if last.get("status") == "done":
            return f"делать нечего: HEAD уже в {self.target}"
        if not self.apply:
            return f"запушить: {self.command} --apply" if self.command else "повторить с --apply"
        return f"запись в {self.target} запушена, конвейеры MR не тронуты"

    def _wait_next(self, kind: str, outcome: dict) -> str:
        """Next action after waiting: failed waits already include reason and continuation in their
        message; completed waits prompt the next step.
        """
        if outcome["status"] not in OK_STATUSES:
            return outcome.get("message", "")
        if kind == "pipeline":
            return f"конвейер {outcome.get('pipeline-id')} завершен успешно"
        if kind == "mr-pipelines":
            return (
                f"конвейеры MR не идут; пуш записи в {self.target} с той же проверкой – "
                "devflowctl target-push --apply"
            )
        if kind == "merged":
            if not self.issue_key:
                return "MR влит; задача не указана – закрывать в Jira нечего"
            return (
                f"MR влит; перевести задачу в Jira – devflowctl task-close --issue "
                f"{self.issue_key} --from-step jira --apply --force"
            )
        return (
            f"ветка {self.target} свободна; слить свой MR – шагом merge у task-close "
            "или mr-create"
        )

    def step_wait_pipeline(self, pipeline_id: int) -> dict:
        """Wait for a specific pipeline by ID (--pipeline) to reach a terminal state without an MR.
        """
        polling = PollFailures(self.poll_failures)
        current = None
        read_at_all = False
        started = self.clock()

        def read():
            nonlocal current, read_at_all
            found, _ = gitlab.pipeline(self.gitlab, self.need_project(), pipeline_id, strict=True)
            current = found
            read_at_all = True

        first = self._first_read(read, polling, what=f"конвейер {pipeline_id}")
        if first is not None:
            return {"step": "wait", "wait": "pipeline", "pipeline-id": pipeline_id, **first}

        def is_waiting():
            return not read_at_all or gitlab.pipeline_state(current) == "running"

        def wait_line(jobs=None, ongoing=True):
            return self._wait_line(
                current, gitlab.pipeline_state(current), started,
                fresh=True, jobs=jobs, polling=ongoing,
            )

        early_failed_keys = set()
        early_failed = []

        def check_early_failed():
            if current:
                early_failed.extend(self._check_early_failed_jobs(current, early_failed_keys))

        outcome = self._poll(
            refresh=read,
            is_waiting=is_waiting,
            wait_line=wait_line,
            flush_step="wait",
            deadline=started + self.pipeline_timeout,
            poll_failures=polling,
            started=started,
            shown=lambda: wait_line(jobs=self._jobs_now(current)),
            final=lambda: wait_line(ongoing=False),
            typical=lambda: self._typical_words(
                source=(current or {}).get("source") or "",
                ref=(current or {}).get("ref") or "",
            ),
            resume=self._resume_line("wait"),
            on_tick=check_early_failed,
        )
        waiting = self._wait_outcome(outcome)
        result = {
            "step": "wait",
            "wait": "pipeline",
            "pipeline-id": pipeline_id,
            **waiting,
        }
        if polling.any():
            result["poll-failures"] = polling.report()
        if early_failed:
            result["early-failed-jobs"] = early_failed

        if outcome.exhausted:
            return {
                **result,
                "pipeline": self._pipeline_card(current),
                "status": "timeout",
                "message": (
                    f"конвейер {pipeline_id}: сеть недоступна, сбоев опроса подряд: "
                    f"{outcome.failures.consecutive} ({outcome.failures.last_error})" + WAIT_MORE
                ),
            }
        if not read_at_all or not current:
            return {
                **result,
                "status": "timeout",
                "message": f"конвейер {pipeline_id} так и не прочитан" + WAIT_MORE,
            }

        mcp_fields = (
            {"mcp-wait-capped": True, "mcp-wait-budget": int(self.mcp_budget)}
            if outcome.expired and outcome.mcp_capped and self.mcp_budget is not None
            else {}
        )
        mcp_prefix = (
            f"ожидание в синхронном вызове MCP ограничено {int(self.mcp_budget)} с "
            "(защита от 3-минутного таймаута MCP); "
            if mcp_fields
            else ""
        )

        facts = self._pipeline_report(current)
        result.update(facts)
        state = gitlab.pipeline_state(current)
        raw_status = str(current.get("status") or "")
        verdict = facts.get("jobs-error") or gitlab.job_verdict(facts["jobs"])
        waited = self._waiting_tail(
            outcome, "конвейер уже был завершен до начала ожидания"
        )
        jobs = facts.get("jobs") or {}
        jobs_running = bool(jobs.get("running")) and not jobs.get("failed")

        if state == "running" or (jobs_running and outcome.expired):
            if mcp_fields:
                unfinished = (
                    f"{mcp_prefix}конвейер {pipeline_id} еще идет ({self._waited(outcome)})"
                )
            elif outcome.expired:
                unfinished = (
                    f"предел ожидания {self.pipeline_timeout} с исчерпан ({self._waited(outcome)}), "
                    f"конвейер {pipeline_id} еще идет"
                )
            else:
                unfinished = f"конвейер {pipeline_id} еще не завершен ({self._waited(outcome)})"
            return {
                **result,
                **mcp_fields,
                "status": "timeout",
                "message": unfinished + (f": {verdict}" if verdict else "") + WAIT_MORE,
            }
        if state == "success":
            already = outcome.ticks == 0
            return {
                **result,
                "status": "done" if already else "ok",
                **({"already": True} if already else {}),
                "message": f"конвейер {pipeline_id} завершен со статусом \"success\"" + waited,
            }
        if state == "blocked":
            return {
                **result,
                "status": "blocked",
                "message": (
                    f"конвейер {pipeline_id} ждет ручного запуска (status: \"{raw_status}\")"
                    + waited
                    + "; запустить джобу – devflowctl ci-play --job <id> --apply"
                ),
            }
        self._report_failed_jobs(facts["jobs"], result)
        return {
            **result,
            "status": "failed",
            "message": (
                f"конвейер {pipeline_id} завершен со статусом \"{raw_status}\""
                + (f": {verdict}" if verdict else "")
                + waited
                + (
                    f"; какая джоба упала и последние {self.log_lines} строк ее лога – в failed-jobs"
                    if result.get("failed-jobs") and self.log_lines
                    else ""
                )
            ),
        }

    def run_wait(self, until: str = "", *, pipeline_id: int | None = None) -> dict:
        """Single wait run: returns a one-step report with the same shape as procedures.

        A wait has no separate procedure and needs neither --apply nor --force because
        it mutates neither GitLab nor the working directory. Sharing the report shape
        lets CLI and MCP summary formatters parse steps and render the step line with
        the same code as task-close.
        """
        kind, pid = _resolve_wait_target(until, pipeline_id)
        if kind != "pipeline":
            self.settle_target()
        report = {
            "ok": True,
            "mode": "wait",
            "wait": kind,
            **({"pipeline-id": pid} if pid is not None else {}),
            "profile": self.profile.card(),
            "project": self.project_card(),
            "issue": self.issue_key,
            "branch": "" if kind == "pipeline" else self.branch,
            "target": "" if kind == "pipeline" else self.target,
            "target-source": "" if kind == "pipeline" else self.target_source,
            "repo": self.repo,
            "started": _stamp(),
            "steps": [],
        }
        self.report = report
        self._flush(step="wait")
        runners = {
            "merged": self.step_wait_merged,
            "target-free": self.step_wait_free,
            "mr-pipelines": self.step_wait_pipelines,
            "pipeline": lambda: self.step_wait_pipeline(pid),
        }
        try:
            outcome = runners[kind]()
        # Return a report with the reason and resume command on Ctrl+C or signal; see run().
        except KeyboardInterrupt as stop:
            interrupted = interruption_words(stop)
            report["interrupted"] = interrupted
            outcome = {
                "step": "wait",
                "wait": kind,
                "status": INTERRUPTED,
                "message": f"ожидание снято ({interrupted}); продолжить – "
                + (self._resume() or "тем же вызовом"),
            }
        except Exception as error:  # noqa: BLE001 - report is more valuable than a traceback; see run()
            outcome = self._failed_step("wait", error)
        report["steps"].append(outcome)
        self.event(f"ожидание {kind}: {outcome['status']}")
        if outcome["status"] not in OK_STATUSES:
            _record_step_stop(
                report,
                "wait",
                outcome,
                interrupted=str(report.get("interrupted") or ""),
            )
        report["summary"] = [f"wait {kind}: {outcome['status']} – {outcome.get('message', '')}"]
        report["next"] = self._wait_next(kind, outcome)
        self._flush(complete=True)
        return report

    def run(
        self, step: str = "", from_step: str = "", available: tuple = (), wanted: tuple = (), *,
        to_step: str = "",
    ) -> dict:
        """Run: available lists known steps, wanted lists steps selected when none are specified.
        """
        available = available or (STEPS if self.issue_key else MR_STEPS)
        wanted = tuple(wanted) or tuple(available)
        to_run = steps_to_run(step, from_step, available, wanted, to_step=to_step)
        self.steps_in_run = to_run
        # Resuming an interrupted run names the step using the same flag as this run.
        self._stepwise = True
        self._single = single_step(step, from_step)
        ended = (to_step or "").strip().lower()
        self._to_step = _named_step(ended, available) if ended and ended not in ("all", "все") else ""
        self.settle_target()
        report = {
            "ok": True,
            "mode": "apply" if self.apply else "dry-run",
            "profile": self.profile.card(),
            "project": self.project_card(),
            "issue": self.issue_key,
            "branch": self.branch,
            # Record where the branch came from so a run started in the wrong directory reports
            # "wrong directory" rather than "branch not found".
            "branch-source": self.branch_source,
            "target": self.target,
            # Record where the target came from: for a project without a profile section, this
            # is its default branch.
            "target-source": self.target_source,
            "repo": self.repo,
            "started": _stamp(),
            "steps": [],
        }
        # Initialize the report BEFORE the first step: every flush overwrites it completely so
        # an interrupted run preserves recorded facts.
        self.report = report
        checked = self.preflight()
        if not self.apply and available == STEPS:
            checked.pop("project", None)
        report["branch"] = self.branch
        report["branch-source"] = self.branch_source
        report["steps"].append(checked)
        self.event(f"шаг issue: {checked['status']}")
        if checked["status"] not in ("ok", "skip"):
            report["ok"] = False
            report["stopped-at"] = "issue"
            report["summary"] = [f"issue: {checked['status']} – {checked['message']}"]
            report["next"] = checked["message"]
            self._flush(complete=True)
            return report
        self._flush()
        runners = {
            "mr": self.step_mr,
            "pipeline": self.step_pipeline,
            "merge": self.step_merge,
            "jira": self.step_jira,
        }
        interrupted = resume = ""
        for name in to_run:
            # Record the step in the file BEFORE starting it so a run interrupted while waiting
            # preserves both completed work and what it was waiting for.
            self._flush(step=name)
            try:
                outcome = runners[name]()
            # Ctrl+C and termination signals (errors.Interrupted) are not step failures: return
            # completed work, the reason, and the resume command instead of a traceback.
            except KeyboardInterrupt as stop:
                interrupted = interruption_words(stop)
                resume = self._resume(name)
                outcome = self._interrupted_outcome(name, interrupted)
            # Catch any exception because a report with completed steps is more valuable than a
            # traceback. An irreversible step may have already succeeded, so its outcome must
            # reach the summary regardless of subsequent failures.
            except Exception as error:  # noqa: BLE001 - see comment above
                outcome = self._failed_step(name, error)
            self._partial = None
            report["steps"].append(outcome)
            # Keep step progress markers SHORT and avoid emitting a duplicate summary to stderr.
            # Progress updates appear inline while the final summary is printed once at the end.
            self.event(_step_event_line(name, outcome))
            stopped = bool(interrupted) or outcome["status"] not in OK_STATUSES
            if stopped:
                _record_step_stop(report, name, outcome, interrupted=interrupted)
            if interrupted:
                report["interrupted"] = interrupted
            self._flush()
            if stopped:
                break
        report["summary"] = [
            f"{item['step']}: {item['status']} – {item.get('message', '')}" for item in report["steps"]
        ]
        if interrupted:
            report["next"] = (
                f"прогон снят ({interrupted}) на шаге {report['stopped-at']}; "
                + (f"продолжить – {resume}" if resume else "продолжить – тот же шаг с --from-step")
            )
            self._flush(complete=True)
            return report
        report["next"] = next_hint(
            report,
            apply=self.apply,
            force=self.force,
            available=available,
            wanted=wanted,
            command=self.command,
            merge_key=self.merge_key,
            single=single_step(step, from_step),
            # Whether the MR is merged is determined from the fetched MR details. If the MR was
            # deleted with its merged branch, the step records already-merged in its report.
            merged=(self.mr or {}).get("state") == "merged"
            or any(item.get("already-merged") for item in report["steps"]),
            draft=(self.mr or {}).get("state") == "opened" and gitlab.mr_is_draft(self.mr),
            jira_done=self._issue_already_finished(),
            to_step=self._to_step,
            resume=self._resume(report.get("stopped-at") or "") if report.get("stopped-at") else "",
        )
        self._flush(complete=True)
        return report

    def _interrupted_outcome(self, name: str, interrupted: str) -> dict:
        """Record completed work and the interruption reason for a step stopped by Ctrl+C or a
        signal.

        If interrupted while waiting for the target branch pipeline, merge remains done
        and the post-merge check is marked failed with the reason; an interrupted jira
        step reports completed transitions, while other steps return status interrupted.
        """
        if name == "merge" and self._partial:
            return self._partial_outcome(interrupted)
        words = f"шаг снят ({interrupted}) до своего итога"
        if name == "jira" and self._walk is not None and (self._walk.hops or self._walk.snapshots):
            # Return already completed transitions and saved snapshots.
            walk = self._walk
            outcome = {
                "step": name,
                "status": INTERRUPTED,
                "issue": jira.issue_card(walk.data),
                "hops": walk.hops,
                "message": walk.walked(words),
            }
            if walk.waits:
                outcome["subtasks-waits"] = walk.waits
            if walk.snapshots:
                outcome["transition-snapshots"] = walk.snapshots
            return outcome
        return {"step": name, "status": INTERRUPTED, "message": words}


def _is_pycache_path(path: str) -> bool:
    """Return whether a `git status --porcelain` path belongs to `__pycache__/` or `*.pyc`."""
    raw = str(path or "").strip()
    if not raw:
        return False
    for part in raw.split(" -> "):
        normalized = part.strip().strip('"').replace("\\", "/").strip("/")
        if not normalized:
            return False
        segments = normalized.split("/")
        if "__pycache__" in segments or segments[-1].lower().endswith(".pyc"):
            continue
        return False
    return True


def _only_pycache_changes(paths, repo: str = "") -> bool:
    """Return True when the dirty list is non-empty and every path is `__pycache__/` or `*.pyc`.

    When `git status --porcelain` collapses an untracked parent directory (e.g. `pkg/`),
    expand that directory with `-uall` so a tree dirty solely with nested `__pycache__/`
    files is still recognized without falsely matching real untracked files inside it.
    """
    items = [str(p or "").strip() for p in (paths or ()) if str(p or "").strip()]
    if not items:
        return False
    for item in items:
        if _is_pycache_path(item):
            continue
        unquoted = item.strip('"')
        if repo and unquoted.endswith("/"):
            code, out, _ = vcs.run(
                repo,
                *vcs.QUOTE_PATH_OFF,
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--",
                unquoted,
                strip=False,
            )
            if code != 0:
                return False
            nested = [line[3:].strip() for line in out.splitlines() if line.strip()]
            if nested and all(_is_pycache_path(entry) for entry in nested):
                continue
        return False
    return True


def _record_step_stop(
    report: dict, name: str, outcome: dict, *, interrupted: str = ""
) -> None:
    """Update top-level report fields when a step stops further procedure execution.

    Hitting the synchronous MCP wait cap (`status == "timeout"` with `mcp-wait-capped` and no
    failed jobs) pauses waiting without failing completed steps: keep `ok = True` and expose
    `pending` / `mcp-wait-capped` at the top level while still recording `stopped-at`.
    """
    has_failed_jobs = bool(
        outcome.get("failed-jobs")
        or outcome.get("early-failed-jobs")
        or (outcome.get("jobs") or {}).get("failed")
    )
    if (
        not interrupted
        and outcome.get("status") == "timeout"
        and outcome.get("mcp-wait-capped")
        and not has_failed_jobs
    ):
        report["pending"] = True
        report["mcp-wait-capped"] = True
        if outcome.get("mcp-wait-budget") is not None:
            report["mcp-wait-budget"] = outcome["mcp-wait-budget"]
    else:
        report["ok"] = False
    report["stopped-at"] = name
    if outcome.get("hint"):
        report["hint"] = outcome["hint"]


def _step_event_line(name: str, outcome: dict) -> str:
    """Short progress line emitted when a step finishes.

    For the mr step (ok/done), prints the MR ID, URL, and short head SHA immediately to
    stderr/logs before waiting on a long pipeline. For blocked steps, includes a concise
    reason so stderr explains the stop immediately.
    """
    status = outcome.get("status")
    base = f"шаг {name}: {status}"
    if status == "blocked" and outcome.get("message"):
        msg = " ".join(str(outcome["message"]).split())
        if len(msg) > 220:
            msg = msg[:217].rstrip() + "..."
        return f"{base} – {msg}"
    if name != "mr" or status not in ("ok", "done"):
        return base
    card = outcome.get("merge-request") or {}
    iid = card.get("iid")
    if not iid:
        return base
    url = str(card.get("url") or "").strip()
    branch = outcome.get("branch") or {}
    head = str(branch.get("local-sha") or branch.get("remote-sha") or card.get("sha") or "").strip()
    detail = f"MR !{iid}" + (f" {url}" if url else "")
    if head:
        detail += f", голова {head[:8]}"
    return f"{base} – {detail}"


def next_hint(
    report: dict,
    *,
    apply: bool,
    force: bool,
    available: tuple = STEPS,
    wanted: tuple = (),
    command: str = "",
    merge_key: str = "",
    single: bool = False,
    merged: bool = False,
    draft: bool = False,
    jira_done: bool = False,
    to_step: str = "",
    resume: str = "",
) -> str:
    """Build a single-line next-step hint so callers do not have to read the entire report.

    Appends step flags from needs and the step selector (--step when single, otherwise
    --from-step) to the caller-built command prefix so the suggested command is directly
    runnable. Parameters: wanted lists default steps, merge_key is the merge flag (None for
    task-close), merged indicates the MR is already merged, and draft adds --ready when
    merging a draft MR.
    """
    wanted = tuple(wanted) or tuple(available)
    steps = report.get("steps") or []
    stopped = report.get("stopped-at")
    if stopped:
        blocked = steps[-1]
        needs = blocked.get("needs") or ""
        # When recovery requires restarting from an earlier step (e.g., pipeline canceled by a
        # push to the target branch restarts from mr), use --from-step for that earlier step
        # rather than re-running the failed step.
        restart = blocked.get("restart-from") or ""
        end_flag = f" --to-step {to_step}" if (to_step and not single) else ""
        if blocked["status"] == "blocked" and restart:
            if command:
                return f"повторить командой: {command} --from-step {restart}{end_flag} {needs}".rstrip()
            return f"повторить с --from-step {restart}{end_flag} {needs}".rstrip() + (
                f": {blocked.get('message', '')}"
            )
        if blocked["status"] == "blocked" and needs:
            if command:
                key = "--step" if single else "--from-step"
                # Steps before the stop point that a dry run only planned are not done yet, so
                # the resume command starts from the first planned step (e.g., avoid --from-step
                # jira after planning create MR and merge).
                start = stopped if single else next(
                    (item["step"] for item in steps[:-1] if item.get("status") == "planned"),
                    stopped,
                )
                return f"повторить командой: {command} {key} {start}{end_flag} {needs}"
            return f"повторить с {needs}: {blocked.get('message', '')}"
        if blocked["status"] == "timeout" and blocked.get("mcp-wait-capped"):
            mr_card = blocked.get("merge-request") or {}
            mr_iid = mr_card.get("iid")
            mr_url = mr_card.get("url") or ""
            pipe = blocked.get("pipeline") or {}
            pipe_id = pipe.get("id")
            parts = []
            if mr_iid:
                parts.append(f"MR !{mr_iid}" + (f" ({mr_url})" if mr_url else ""))
            if pipe_id:
                parts.append(f"конвейер #{pipe_id}")
            head = ", ".join(parts) + ": " if parts else ""
            if resume:
                return (
                    f"{head}синхронный вызов MCP остановлен по безопасному пределу ожидания; "
                    f"продолжить в CLI (в фоне): {resume} либо devflowctl wait --until merged"
                )
            return (
                f"{head}синхронный вызов MCP остановлен по безопасному пределу ожидания; "
                f"продолжить в CLI (в фоне) с --from-step {stopped} --apply либо devflowctl wait"
            )
        wt = blocked.get("worktree-hint")
        if isinstance(wt, dict) and wt.get("existing-worktree") and wt.get("repeat"):
            return f"ветка уже открыта в worktree {wt['existing-worktree']}; повторить: {wt['repeat']}"
        if isinstance(wt, dict) and wt.get("worktree") and wt.get("repeat"):
            return f"поднять временный worktree: {wt['worktree']}; затем повторить: {wt['repeat']}"
        return f"разобраться с шагом {stopped}: {blocked.get('message', '')}"
    planned = [s for s in steps if s["status"] == "planned"]
    if planned:
        # Collect required flags from the furthest planned step, since irreversible steps
        # require more flags (e.g., merge in mr-create requires --merge).
        needs = [s["needs"] for s in planned if s.get("needs")]
        if needs:
            return f"повторить с {needs[-1]}"
        irreversible = {s["step"] for s in planned} & set(FORCE_STEPS)
        return "повторить с --apply" + (" --force" if irreversible else "")
    # A single-step run (--step) leaves subsequent steps undone, so list only the remaining
    # steps AFTER the last completed one by name. Earlier steps skipped intentionally (e.g., mr
    # and pipeline when running --from-step merge) must not be suggested again.
    ran = {item["step"] for item in steps}
    done = [available.index(name) for name in available if name in ran]
    following = available[max(done) + 1:] if done else available
    remaining = [name for name in following if name not in ran and name in wanted]
    if jira_done:
        remaining = [name for name in remaining if name != "jira"]
    if remaining:
        # Suggest ONE resume command (using --from-step rather than --step) since the remaining
        # steps run sequentially.
        return (
            "выполнялись только названные шаги; осталось: " + ", ".join(remaining)
            + f" (запустить: --from-step {remaining[0]})"
        )
    # When merge was not requested (mr-create without --merge), suggest the command to merge the
    # ready MR unless it is already merged.
    if "merge" in following and "merge" not in ran and merge_key and command and not merged:
        return (
            f"MR не слит: слияние – по {merge_key} вместе с --force"
            + ("; MR – черновик, пометку перед слиянием снимет --ready" if draft else "")
            + f"; слить – {command} --from-step merge --apply {merge_key} --force"
            + (" --ready" if draft else "")
        )
    if not apply:
        return "делать нечего: все шаги уже выполнены"
    if not report.get("issue"):
        # Branches without a Jira issue (docs, infra) have no project document, so skip
        # suggesting Confluence after merging.
        return "процедура выполнена; остались записи для следующей сессии"
    return "процедура выполнена; остались документы Confluence и записи для следующей сессии"


# -- command ------------------------------------------------------------------


#: Prefix for the source origin when --repo supplied the MR branch, letting the mr step detect
#: that the target branch came from the directory rather than explicit user input.
CURRENT_BRANCH_SOURCE = "текущая ветка каталога"


_MANUAL_TARGET_PIPELINE_SOURCES = frozenset(
    {"web", "api", "trigger", "schedule", "chat", "webide"}
)


def _pick_target_pipeline(found: list, *, pinned_id=None):
    """Select the post-merge target-branch pipeline for `merge_commit_sha` and keep it pinned."""
    items = [item for item in (found or ()) if isinstance(item, dict)]
    if not items:
        return None
    if pinned_id is not None:
        for item in items:
            if item.get("id") == pinned_id:
                return item
        return None

    def _earliest(candidates: list) -> dict:
        return min(
            candidates,
            key=lambda item: (item.get("id") if isinstance(item.get("id"), int) else float("inf")),
        )

    push = [item for item in items if str(item.get("source") or "").lower() == "push"]
    if push:
        return _earliest(push)
    non_manual = [
        item for item in items
        if str(item.get("source") or "").lower() not in _MANUAL_TARGET_PIPELINE_SOURCES
    ]
    if non_manual:
        return _earliest(non_manual)
    return _earliest(items)


def _repo_project_mismatch(repo: str, project: str, profile) -> str:
    """Return a mismatch reason if `repo` is a git checkout whose origin points to a different
    GitLab host or project than `project`, or "" if compatible or indeterminate.
    """
    if not vcs.is_repo(repo):
        return ""
    host, origin_path = vcs.split_remote(vcs.remote_url(repo))
    if not origin_path:
        return ""
    expected_host = urlsplit(profile.gitlab.base or "").netloc.split("@")[-1].split(":")[0]
    if expected_host and host and host.casefold() != expected_host.casefold():
        return (
            f"origin каталога {repo} ведёт на {host}/{origin_path}, "
            f"а профиль \"{profile.name}\" описывает GitLab {expected_host}"
        )
    wanted = str(project or "").strip().strip("/")
    if wanted.endswith(".git"):
        wanted = wanted[:-4]
    if wanted and not wanted.isdigit() and origin_path.casefold() != wanted.casefold():
        return f"origin каталога {repo} указывает на проект {origin_path}, а не на {wanted}"
    return ""


def _reject_repo_slug(repo: str, project="") -> None:
    """Fail fast when --repo receives a GitLab project slug instead of a local directory."""
    slug = gitlab.project_path_from_repo(repo)
    if not slug:
        return
    if str(project or "").strip():
        raise ConfigError(
            f"параметр --repo \"{repo}\" не существует как локальный каталог и похож на путь "
            "проекта GitLab – передавайте в --repo локальный путь рабочего дерева git "
            "(или не указывайте --repo для создания MR без локального каталога при заданных "
            "--project, --source и --target)"
        )
    raise ConfigError(
        f"параметр --repo \"{repo}\" не существует как локальный каталог и похож на путь "
        f"проекта GitLab – укажите проект параметром --project {slug} и локальный путь "
        f"рабочего дерева в --repo <путь> (либо создайте MR без локального каталога, задав "
        f"--project {slug} --source <ветка> --target <цель>)"
    )


def _current_source(repo: str) -> tuple[str, str]:
    """Resolve the default MR branch from the current branch in --repo, returning (branch, origin).

    Fails before making any API requests if the directory is not a git repo or HEAD is
    detached, because guessing the source branch is unsafe.
    """
    folder = repo or "."
    if not vcs.is_repo(folder):
        raise ConfigError(
            f"не указана ветка (--source), а каталог {folder} не рабочее дерево git: "
            "ветку по умолчанию взять неоткуда (укажите --repo <путь> или задайте "
            "--project, --source и --target для работы без локального клона)"
        )
    current = vcs.current_branch(folder)
    if not current:
        raise ConfigError(
            f"не указана ветка (--source), а голова каталога {folder} отцеплена: "
            "назовите ветку ключом --source"
        )
    return current, f"{CURRENT_BRANCH_SOURCE} {folder}"


def _ready_conflict(ready: bool, *, draft: bool, title: str) -> None:
    """Reject --ready combined with flags that mark the MR as draft before making any API requests.

    Since --ready clears draft status while --draft or a draft prefix in --title sets it,
    conflicting intent cannot be guessed.
    """
    if not ready:
        return
    if draft:
        raise ConfigError("--ready снимает пометку черновика, а --draft её ставит – выберите одно")
    if gitlab.is_draft(title or ""):
        raise ConfigError(
            f"--ready снимает пометку черновика, а заголовок из --title \"{title}\" её несёт – "
            "уберите пометку из --title или ключ --ready"
        )


def _resolve_source_branch_removal(remove_source_branch: bool, keep_source_branch: bool) -> bool:
    """Resolve whether the source branch should be deleted on MR creation and merge.

    Deletion is enabled by default; `--remove-source-branch` confirms the default explicitly,
    while `--keep-source-branch` disables it. Passing both flags is rejected before any network
    or git call.
    """
    if remove_source_branch and keep_source_branch:
        raise ConfigError(
            "укажите либо --remove-source-branch, либо --keep-source-branch, не оба сразу"
        )
    return not bool(keep_source_branch)


def close(
    issue: str,
    *,
    profile=None,
    branch: str = "",
    repo: str = ".",
    project: str = "",
    target: str = "",
    apply: bool = False,
    force: bool = False,
    step: str = "",
    from_step: str = "",
    to_step: str = "",
    title: str = "",
    description: str = "",
    description_file: str = "",
    allow_keys: str = "",
    ready: bool = False,
    skip_ci: bool = False,
    remove_source_branch: bool = False,
    keep_source_branch: bool = False,
    transition="",
    resolution: str = "",
    fields: str = "",
    transitions_out: str = "",
    done_status: str = "",
    wait_target: bool = True,
    poll: int = DEFAULT_POLL,
    pipeline_timeout: int = DEFAULT_PIPELINE_TIMEOUT,
    mcp_budget: float | None = None,
    poll_failures: int = DEFAULT_POLL_FAILURES,
    log_lines: int = DEFAULT_LOG_LINES,
    out: str = "",
    report_path: str = "",
    gitlab_base: str = "",
    jira_base: str = "",
    user: str = "",
    token_env: str = "",
    password_env: str = "",
    verify_tls=None,
    timeout=None,
    gitlab_client=None,
    jira_client=None,
    log=None,
    sleep=time.sleep,
    clock=time.monotonic,
    events=None,
    live=None,
) -> dict:
    """Run the procedure and return a report suitable for both CLI and MCP.

    When ready is set, the mr step updates the open MR title and the merge step clears the
    draft status before merging. Parameters: transition and resolution specify the target
    transition and screen resolution by name or ID, fields passes transition screen fields
    as "name=value&..." (see workflow), and transitions_out specifies a directory for full
    Jira transition metadata.
    """
    if not (issue or "").strip():
        raise ConfigError("не указан ключ задачи (--issue), например WEB-33")
    if str(description or "").strip() and (description_file or "").strip():
        raise ConfigError("укажите либо --description, либо --description-file, не оба сразу")
    _ready_conflict(ready, draft=False, title=title)
    delete_source = _resolve_source_branch_removal(remove_source_branch, keep_source_branch)
    profile = need_profile(profile)
    # A GitLab token is optional when running only the jira step.
    needs_gitlab = bool(set(steps_to_run(step, from_step, to_step=to_step)) - {"jira"})
    if gitlab_client is None and needs_gitlab:
        gitlab_client = gitlab.api(
            profile, gitlab_base, token_env=token_env, verify_tls=verify_tls, timeout=timeout
        )
    elif gitlab_client is None:
        # A single-step jira run only uses GitLab to resolve the MR URL ({mr} in workflow field
        # values): without a token, the step proceeds and any field containing {mr} becomes a
        # prompt.
        try:
            gitlab_client = gitlab.api(
                profile, gitlab_base, token_env=token_env, verify_tls=verify_tls, timeout=timeout
            )
        except ConfigError:
            gitlab_client = None
    if jira_client is None:
        jira_client = jira.api(
            profile,
            jira_base,
            user=user,
            password_env=password_env,
            verify_tls=verify_tls,
            timeout=timeout,
        )
    closing = Closing(
        issue,
        branch,
        profile=profile,
        repo=repo,
        project=project,
        target=target,
        apply=apply,
        force=force,
        title=title,
        description=description,
        description_file=description_file,
        allow_keys=allow_keys,
        ready=ready,
        skip_ci=skip_ci,
        remove_source_branch=delete_source,
        transition=transition,
        resolution=resolution,
        fields=fields,
        transitions_out=transitions_out,
        done_status=done_status,
        wait_target=wait_target,
        poll=poll,
        pipeline_timeout=pipeline_timeout,
        mcp_budget=mcp_budget,
        poll_failures=poll_failures,
        log_lines=log_lines,
        # Write the report incrementally during the run so an interrupted run preserves
        # completed steps.
        report_path=report_path or out,
        gitlab_client=gitlab_client,
        jira_client=jira_client,
        log=log,
        events=events,
        live=live,
        sleep=sleep,
        clock=clock,
        command_keys={
            "name": ("task-close",),
            "keys": dict(
                issue=issue,
                branch=branch,
                repo=repo if repo not in ("", ".") else None,
                project=project or None,
                target=target,
                profile=profile.argument,
                done_status=done_status if isinstance(done_status, str) else None,
                transition=transition or None,
                resolution=resolution or None,
                fields=fields or None,
                transitions_out=transitions_out or None,
                # Preserve the foreign-issue key allowlist on resume just like mr-create and
                # target-push, otherwise the mr step would fail on the same keys.
                allow_keys=",".join(gitlab.allowed_keys(allow_keys)) or None,
                skip_ci=bool(skip_ci),
                keep_source_branch=bool(keep_source_branch),
                gitlab_base=gitlab_base,
                token_env=token_env,
                jira_base=jira_base,
                user=user,
                password_env=password_env,
                **_rerun_tail(verify_tls, wait_target, poll, pipeline_timeout, poll_failures, log_lines),
            ),
        },
    )
    report = closing.run(step, from_step, to_step=to_step)
    if out:
        report["out"] = save_json(out, report)
    return report


def _resolve_report_out(report_path: str, out: str) -> str:
    """Resolve report_path and out before any network call, rejecting conflicting paths."""
    rep = (report_path or "").strip()
    out_path = (out or "").strip()
    if rep and out_path and rep != out_path:
        try:
            same = Path(rep).resolve() == Path(out_path).resolve()
        except OSError:
            same = False
        if not same:
            raise ConfigError(
                f"указаны два разных пути отчёта: report={rep} и out={out_path}; оставьте один"
            )
    return rep or out_path


def wait(
    until: str = "",
    *,
    pipeline=None,
    pipeline_id=None,
    profile=None,
    issue: str = "",
    branch: str = "",
    repo: str = ".",
    project: str = "",
    target: str = "",
    poll: int = DEFAULT_POLL,
    pipeline_timeout: int = DEFAULT_PIPELINE_TIMEOUT,
    mcp_budget: float | None = None,
    poll_failures: int = DEFAULT_POLL_FAILURES,
    log_lines: int = DEFAULT_LOG_LINES,
    out: str = "",
    report_path: str = "",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    gitlab_client=None,
    log=None,
    sleep=time.sleep,
    clock=time.monotonic,
    events=None,
    live=None,
) -> dict:
    """Wait for external progress: MR merge, target branch availability, active MR pipelines, or a
    --pipeline ID.

    This is read-only (no --apply or --force) and independent of a Jira issue or task
    branch. Polling options (--poll, --pipeline-timeout, --poll-failures) match task-close
    and mr-create: transient single failures are tolerated, consecutive failures abort, and
    permission errors fail immediately.

    Tests inject sleep and clock together so mocked sleeps advance simulated time without
    blocking until timeout.
    """
    effective_report = _resolve_report_out(report_path, out)
    out_path = (out or "").strip()
    kind, resolved_pipeline = _resolve_wait_target(until, pipeline, pipeline_id)
    profile = need_profile(profile)
    resolved_project = str(project or "").strip()
    if not resolved_project:
        repo_project = gitlab.project_path_from_repo(repo)
        if repo_project:
            resolved_project = repo_project
    if gitlab_client is None:
        gitlab_client = gitlab.api(
            profile, gitlab_base, token_env=token_env, verify_tls=verify_tls, timeout=timeout
        )
    rerun_kwargs = (
        {"pipeline": resolved_pipeline}
        if kind == "pipeline"
        else {"until": kind, "issue": (issue or "").strip(), "branch": branch, "target": target}
    )
    waiting = Closing(
        (issue or "").strip(),
        branch,
        profile=profile,
        repo=repo,
        project=resolved_project,
        target=target,
        poll=poll,
        pipeline_timeout=pipeline_timeout,
        mcp_budget=mcp_budget,
        poll_failures=poll_failures,
        log_lines=log_lines,
        report_path=effective_report,
        gitlab_client=gitlab_client,
        log=log,
        events=events,
        live=live,
        sleep=sleep,
        clock=clock,
        command=rerun_command(
            "wait",
            **rerun_kwargs,
            repo=repo if repo not in ("", ".") and not gitlab.project_path_from_repo(repo) else None,
            project=resolved_project or None,
            profile=profile.argument,
            gitlab_base=gitlab_base,
            token_env=token_env,
        ),
    )
    report = waiting.run_wait(kind, pipeline_id=resolved_pipeline)
    if out_path:
        report["out"] = save_json(out_path, report)
    return report


def target_push(
    *,
    profile=None,
    repo: str = ".",
    project: str = "",
    target: str = "",
    apply: bool = False,
    allow_keys: str = "",
    poll: int = DEFAULT_POLL,
    pipeline_timeout: int = DEFAULT_PIPELINE_TIMEOUT,
    poll_failures: int = DEFAULT_POLL_FAILURES,
    out: str = "",
    report_path: str = "",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    gitlab_client=None,
    log=None,
    sleep=time.sleep,
    clock=time.monotonic,
    events=None,
    live=None,
) -> dict:
    """Push a commit (handoff, skills, docs) directly to the target branch without canceling active
    MR pipelines.

    Lists active project MR pipelines, waits for them (--poll, --pipeline-timeout,
    --poll-failures as in wait), runs git fetch, verifies HEAD~1 matches the target branch
    head, and then runs git push origin HEAD:<target>. Foreign Jira issue keys in the commit
    message are checked against allow_keys (--allow-keys): --apply rejects disallowed keys
    before waiting, while dry runs emit a warning. Runs in dry-run mode by default
    (read-only GitLab queries, no git fetch or local changes); --apply performs the push
    without ever force-pushing.
    """
    profile = need_profile(profile)
    if gitlab_client is None:
        gitlab_client = gitlab.api(
            profile, gitlab_base, token_env=token_env, verify_tls=verify_tls, timeout=timeout
        )
    pushing = Closing(
        "",
        "HEAD",
        profile=profile,
        repo=repo,
        project=project,
        target=target,
        apply=apply,
        allow_keys=allow_keys,
        poll=poll,
        pipeline_timeout=pipeline_timeout,
        poll_failures=poll_failures,
        report_path=report_path or out,
        gitlab_client=gitlab_client,
        log=log,
        events=events,
        live=live,
        sleep=sleep,
        clock=clock,
        command=rerun_command(
            "target-push",
            repo=repo if repo not in ("", ".") else None,
            project=project or None,
            target=target,
            profile=profile.argument,
            # Include the allowlist when retrying after waiting, otherwise the commit is
            # rejected again.
            allow_keys=",".join(gitlab.allowed_keys(allow_keys)) or None,
            gitlab_base=gitlab_base,
            token_env=token_env,
            verify_tls=verify_tls is True,
            insecure=verify_tls is False,
            poll=None if poll == DEFAULT_POLL else poll,
            pipeline_timeout=(
                None if pipeline_timeout == DEFAULT_PIPELINE_TIMEOUT else pipeline_timeout
            ),
            poll_failures=None if poll_failures == DEFAULT_POLL_FAILURES else poll_failures,
        ),
    )
    report = pushing.run_push()
    if out:
        report["out"] = save_json(out, report)
    return report


def mr_create(
    source: str = "",
    *,
    branch: str = "",
    source_branch: str = "",
    profile=None,
    issue: str = "",
    draft: bool = False,
    ready: bool = False,
    title: str = "",
    description: str = "",
    description_file: str = "",
    allow_keys: str = "",
    reviewer: str = "",
    repo: str = ".",
    repo_explicit: bool | None = None,
    project: str = "",
    target: str = "",
    target_branch: str = "",
    apply: bool = False,
    force: bool = False,
    merge: bool = False,
    skip_ci: bool = False,
    remove_source_branch: bool = False,
    keep_source_branch: bool = False,
    no_pipeline_ok: bool = False,
    step: str = "",
    from_step: str = "",
    wait_target: bool = True,
    poll: int = DEFAULT_POLL,
    pipeline_timeout: int = DEFAULT_PIPELINE_TIMEOUT,
    mcp_budget: float | None = None,
    poll_failures: int = DEFAULT_POLL_FAILURES,
    log_lines: int = DEFAULT_LOG_LINES,
    out: str = "",
    report_path: str = "",
    gitlab_base: str = "",
    token_env: str = "",
    jira_base: str = "",
    user: str = "",
    password_env: str = "",
    verify_tls=None,
    timeout=None,
    gitlab_client=None,
    jira_client=None,
    log=None,
    sleep=time.sleep,
    clock=time.monotonic,
    events=None,
    live=None,
) -> dict:
    """Create and optionally merge a GitLab MR for a branch without closing a Jira issue.

    Runs the standard flow (merge target branch, push, create/update MR, wait for
    pipeline, optionally merge) without requiring an issue key or touching Jira state.
    Merging requires both --merge and --force. With --draft, the MR title gets a
    `Draft:` prefix (preserving any issue key after it for Jira linking) and the
    workflow stops right after MR creation; --ready removes the draft mark (either
    standalone via `--step mr --ready --apply` or before merging in `merge`). With
    --issue, the summary is fetched from Jira using the same credentials (`jira_base`,
    `user`, `password_env`) as `task-close`, while leaving issue transitions untouched.
    The `merge` step is always recognized for `--step`/`--from-step` (and requires
    `--merge --force` to execute). `--no-pipeline-ok` (`no_pipeline_ok`) allows
    merging when the head commit has no pipeline (waiting up to `NO_PIPELINE_GRACE`
    seconds in `pipeline` or accepting absence immediately in `merge`), unless CI
    rules (`include: local`, `cirules`) match changed files with an MR-pipeline job,
    in which case `pipeline` times out after `NO_PIPELINE_GRACE` seconds.
    """
    raw_source = (source or "").strip()
    raw_branch = (branch or "").strip()
    raw_source_branch = (source_branch or "").strip()
    source = _resolve_str_aliases(
        (("source", raw_source), ("branch", raw_branch), ("source_branch", raw_source_branch)),
        label="ветки MR",
    )
    target = _resolve_str_alias(
        target,
        target_branch,
        primary_name="target",
        alias_name="target_branch",
        label="целевой ветки",
    )
    _reject_repo_slug(repo, project)
    explicit_source = bool(source)
    explicit_project = bool(str(project or "").strip())
    explicit_target = bool((target or "").strip())
    if raw_source:
        source_note = "аргумент --source"
    elif raw_branch:
        source_note = "аргумент --branch"
    elif raw_source_branch:
        source_note = "аргумент --source-branch"
    else:
        source_note = "аргумент --source"
    if not source:
        source, source_note = _current_source(repo)
        if log:
            log(f"ветка MR: {source} ({source_note})")
    # Validate mutually incompatible flags before loading credentials so invalid combinations
    # fail fast rather than reporting missing tokens.
    if draft and merge:
        raise ConfigError(
            "черновик не сливают: --draft и --merge вместе не имеют смысла. MR, открытый "
            "черновиком, сливает отдельный прогон с --ready: он снимет пометку перед слиянием"
        )
    if str(description or "").strip() and (description_file or "").strip():
        raise ConfigError("укажите либо --description, либо --description-file, не оба сразу")
    _ready_conflict(ready, draft=draft, title=title)
    delete_source = _resolve_source_branch_removal(remove_source_branch, keep_source_branch)
    profile = need_profile(profile)
    if gitlab_client is None:
        gitlab_client = gitlab.api(
            profile, gitlab_base, token_env=token_env, verify_tls=verify_tls, timeout=timeout
        )
    # Validate the issue key in Jira using the same credentials as `task-close` (or profile
    # defaults) so typos do not silently produce an unlinked MR title.
    if jira_client is None and (issue or "").strip():
        jira_client = jira.api(
            profile,
            jira_base,
            user=user,
            password_env=password_env,
            verify_tls=verify_tls,
            timeout=timeout,
        )
    closing = Closing(
        (issue or "").strip(),
        source,
        profile=profile,
        repo=repo,
        repo_explicit=repo_explicit,
        project=project,
        target=target,
        apply=apply,
        force=force,
        title=title,
        description=description,
        description_file=description_file,
        allow_keys=allow_keys,
        reviewer=reviewer,
        draft=draft,
        ready=ready,
        skip_ci=skip_ci,
        remove_source_branch=delete_source,
        jira_client=jira_client,
        wait_target=wait_target,
        poll=poll,
        pipeline_timeout=pipeline_timeout,
        mcp_budget=mcp_budget,
        poll_failures=poll_failures,
        log_lines=log_lines,
        report_path=report_path or out,
        gitlab_client=gitlab_client,
        log=log,
        events=events,
        live=live,
        sleep=sleep,
        clock=clock,
        merge=merge,
        merge_key="--merge",
        no_pipeline_ok=no_pipeline_ok,
        allow_cloneless=bool(explicit_source and explicit_project and explicit_target),
        allow_auto_cloneless=bool(explicit_source and explicit_project),
        branch_source=source_note,
        command=rerun_command(
            "mr-create",
            source=source,
            issue=(issue or "").strip(),
            repo=repo if repo not in ("", ".") and not gitlab.project_path_from_repo(repo) else None,
            project=project or None,
            target=target,
            profile=profile.argument,
            # Propagate the `--no-pipeline-ok` flag to the resumed merge command so a head
            # without a pipeline does not fail again.
            no_pipeline_ok=bool(no_pipeline_ok),
            # Propagate foreign issue-key allowance so retrying the `mr` step does not stop on
            # the same keys again.
            allow_keys=",".join(gitlab.allowed_keys(allow_keys)) or None,
            reviewer=reviewer or None,
            skip_ci=bool(skip_ci),
            keep_source_branch=bool(keep_source_branch),
            gitlab_base=gitlab_base,
            token_env=token_env,
            jira_base=jira_base,
            user=user,
            password_env=password_env,
            **_rerun_tail(verify_tls, wait_target, poll, pipeline_timeout, poll_failures, log_lines),
        ),
    )
    # Without --merge, stop after the pipeline passes (or right after MR creation for --draft).
    # The `merge` step remains registered for `--step`/`--from-step` and prompts for the
    # required flags when invoked without --merge.
    if draft:
        available = wanted = MR_STEPS[:1]
    else:
        available, wanted = MR_STEPS, (MR_STEPS if merge else MR_STEPS[:2])
    report = closing.run(step, from_step, available, wanted)
    if out:
        report["out"] = save_json(out, report)
    return report


# -- Confluence: export baseline and publish prepared file ---------------------


def _resolve_str_aliases(pairs, *, label: str) -> str:
    """Resolve a string parameter and one or more aliases before making network calls."""
    given: list[tuple[str, str]] = []
    for name, value in pairs:
        text = "" if value is None else str(value).strip()
        if text:
            given.append((name, text))
    if not given:
        return ""
    unique = dict.fromkeys(text for _, text in given)
    if len(unique) == 1:
        return next(iter(unique))
    if len(given) == 2:
        raise ConfigError(
            f"указаны два разных {label}: {given[0][0]}={given[0][1]} и {given[1][0]}={given[1][1]}; оставьте один"
        )
    details = ", ".join(f"{name}={text}" for name, text in given)
    raise ConfigError(f"указаны разные {label}: {details}; оставьте один")


def _resolve_str_alias(
    primary="",
    alias="",
    *,
    primary_name: str,
    alias_name: str,
    label: str,
) -> str:
    """Resolve a string parameter and its alias before making network calls."""
    return _resolve_str_aliases(((primary_name, primary), (alias_name, alias)), label=label)


def _resolve_page_id(
    page="",
    page_id="",
    *,
    id_alias="",
    required: bool = True,
    label: str = "страницы Confluence",
) -> str:
    """Resolve `page` and its aliases (`page_id`, `id`) to a single ID, raising ConfigError on
    conflict before making network calls.
    """
    resolved = _resolve_str_aliases(
        (("page", page), ("page_id", page_id), ("id", id_alias)),
        label="идентификатора страницы",
    )
    if required and not resolved:
        raise ConfigError(f"не указан идентификатор {label}")
    return resolved


PAGE_FORMATS = ("storage", "text", "markdown")
PAGE_FORMAT_ALIASES = {"md": "markdown"}
DIFF_PREVIEW = 4000


def _normalize_page_format(raw: str) -> str:
    """Validate and normalize the confluence-get output format (empty selects mode default)."""
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return ""
    resolved = PAGE_FORMAT_ALIASES.get(cleaned, cleaned)
    if resolved not in PAGE_FORMATS:
        raise ConfigError(
            f"неизвестный формат \"{raw}\"; ожидается один из: storage, text, markdown, md"
        )
    return resolved


def _positive_version(value, label: str) -> int | None:
    """Validate a Confluence page version number (None if unset, otherwise integer > 0)."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ConfigError(f"{label} должен быть положительным целым числом, получено: {value}")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{label} должен быть положительным целым числом, получено: {value}") from exc
    if number <= 0:
        raise ConfigError(f"{label} должен быть положительным целым числом, получено: {number}")
    return number


def _fetch_page_version(client, page_id: str, ver: int | None, current_cache=None, expand: str = ""):
    """Fetch the current (ver=None) or a specific page version, falling back to current on 404."""
    if ver is None:
        return confluence.page(client, page_id, expand=expand) if expand else confluence.page(client, page_id)
    if current_cache is not None and (current_cache.get("version") or {}).get("number") == ver:
        return current_cache, None
    data, reply = (
        confluence.historical_page(client, page_id, ver, expand=expand)
        if expand
        else confluence.historical_page(client, page_id, ver)
    )
    if not data and reply.status == 404 and current_cache is None:
        cur_data, cur_reply = (
            confluence.page(client, page_id, expand=expand) if expand else confluence.page(client, page_id)
        )
        if cur_data and (cur_data.get("version") or {}).get("number") == ver:
            return cur_data, cur_reply
    return data, reply


def _render_page_content(storage: str, fmt: str) -> str:
    """Convert storage XHTML to the requested format (storage, markdown, or text)."""
    if fmt == "storage":
        return storage
    from . import pdoc

    if fmt == "markdown":
        return pdoc.storage_to_md(storage, heading_shift=0)
    return pdoc.storage_to_text(storage)


def page_export(
    page_id: str = "",
    *,
    page: str = "",
    profile=None,
    out: str = "",
    save: str = "",
    output: str = "",
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    body: bool = False,
    format: str = "",  # noqa: A002 - parameter name matches CLI --format
    version=None,
    diff_version=None,
    view: bool = False,
    client=None,
) -> dict:
    """Fetch a Confluence page (storage / text / markdown / body.view) or a unified diff between
    two versions.
    """
    page_id = _resolve_page_id(page, page_id, label="страницы Confluence")
    out = _resolve_str_aliases(
        (("out", out), ("save", save), ("output", output)), label="пути сохранения"
    )
    norm_fmt = _normalize_page_format(format)
    target_ver = _positive_version(version, "номер версии (--version)")
    base_ver = _positive_version(diff_version, "номер базовой версии (--diff-version)")
    if view and norm_fmt:
        raise ConfigError(
            "--view нельзя сочетать с --format: --view возвращает отрендеренный HTML (body.view)"
        )
    if view and base_ver is not None:
        raise ConfigError(
            "--view нельзя сочетать с --diff-version: сравнение версий работает со storage/text/markdown"
        )
    effective_fmt = norm_fmt or ("markdown" if base_ver is not None else "storage")

    if client is None:
        client = confluence.api(
            need_profile(profile),
            base,
            user=user,
            password_env=password_env,
            fallback_host=fallback_host,
            verify_tls=verify_tls,
            timeout=timeout,
        )
    if base_ver is not None:
        to_data, to_reply = _fetch_page_version(client, page_id, target_ver)
        if not to_data:
            what = (
                f"версия {target_ver} страницы {page_id}"
                if target_ver is not None
                else f"страница {page_id}"
            )
            return {
                "ok": False,
                "page": page_id,
                **({"to-version": target_ver} if target_ver is not None else {}),
                **(to_reply.brief() if to_reply else {}),
                "error": confluence.explain(to_reply, what) if to_reply else f"{what} не найдена",
            }
        to_ver_num = int((to_data.get("version") or {}).get("number") or (target_ver or 0))
        from_data, from_reply = _fetch_page_version(
            client, page_id, base_ver, current_cache=to_data if target_ver is None else None
        )
        if not from_data:
            return {
                "ok": False,
                "page": page_id,
                "from-version": base_ver,
                "to-version": to_ver_num,
                **(from_reply.brief() if from_reply else {}),
                "error": confluence.explain(from_reply, f"версия {base_ver} страницы {page_id}")
                if from_reply
                else f"версия {base_ver} страницы {page_id} не найдена",
            }
        from_ver_num = int((from_data.get("version") or {}).get("number") or base_ver)
        from_rendered = _render_page_content(confluence.storage_of(from_data), effective_fmt)
        to_rendered = _render_page_content(confluence.storage_of(to_data), effective_fmt)
        diff_lines = list(
            difflib.unified_diff(
                from_rendered.splitlines(),
                to_rendered.splitlines(),
                fromfile=f"page-{page_id}@v{from_ver_num}",
                tofile=f"page-{page_id}@v{to_ver_num}",
                lineterm="",
            )
        )
        diff_text = "\n".join(diff_lines)
        added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
        removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
        card = confluence.page_card(to_data)
        via = (to_reply.via if to_reply else "") or (from_reply.via if from_reply else "") or ""
        report = {
            "ok": True,
            **card,
            "format": effective_fmt,
            "from-version": from_ver_num,
            "to-version": to_ver_num,
            "from-version-info": confluence.version_card(from_data.get("version") or {}),
            "to-version-info": confluence.version_card(to_data.get("version") or {}),
            "changed": bool(diff_lines),
            "added-lines": added,
            "removed-lines": removed,
            "diff-length": len(diff_text),
            "via": via,
        }
        if out:
            from .httpjson import save_text

            report["out"] = save_text(out, diff_text)
        if body or not out:
            report["diff"] = diff_text if body else diff_text[:DIFF_PREVIEW]
            report["diff-truncated"] = not body and len(diff_text) > DIFF_PREVIEW
        return report

    expand = "body.view,version,space,ancestors" if view else ""
    data, reply = _fetch_page_version(client, page_id, target_ver, expand=expand)
    if not data:
        what = (
            f"версия {target_ver} страницы {page_id}"
            if target_ver is not None
            else f"страница {page_id}"
        )
        return {
            "ok": False,
            "page": page_id,
            **({"selected-version": target_ver} if target_ver is not None else {}),
            **(reply.brief() if reply else {}),
            "error": confluence.explain(reply, what) if reply else f"{what} не найдена",
        }
    card = confluence.page_card(data)
    if view:
        rendered = confluence.view_of(data)
        report = {
            "ok": True,
            **card,
            "base-version": card.get("version"),
            "representation": "view",
            "length": len(rendered),
            "headings": confluence.headings(rendered),
            "via": (reply.via if reply else "") or "",
        }
        if target_ver is not None:
            report["selected-version"] = target_ver
        if out:
            from .httpjson import save_text

            report["out"] = save_text(out, rendered)
        if body or not out:
            report["view"] = rendered if body else rendered[:1000]
            report["view-truncated"] = not body and len(rendered) > 1000
        return report
    storage = confluence.storage_of(data)
    if effective_fmt == "storage":
        report = {
            "ok": True,
            **card,
            # Base version of the exported copy; pass it back to `confluence-publish` via
            # `--base-version` to reject stale updates if the page was edited concurrently.
            "base-version": card.get("version"),
            "length": len(storage),
            "headings": confluence.headings(storage),
            "typography": confluence.typography(storage),
            "via": (reply.via if reply else "") or "",
        }
        if target_ver is not None:
            report["selected-version"] = target_ver
        if out:
            from .httpjson import save_text

            report["out"] = save_text(out, storage)
        if body or not out:
            report["storage"] = storage if body else storage[:1000]
            report["storage-truncated"] = not body and len(storage) > 1000
        return report

    rendered = _render_page_content(storage, effective_fmt)
    report = {
        "ok": True,
        **card,
        "base-version": card.get("version"),
        "format": effective_fmt,
        "length": len(rendered),
        "storage-length": len(storage),
        "headings": confluence.headings(storage),
        "typography": confluence.typography(storage),
        "via": (reply.via if reply else "") or "",
    }
    if target_ver is not None:
        report["selected-version"] = target_ver
    if out:
        from .httpjson import save_text

        report["out"] = save_text(out, rendered)
    if body or not out:
        report["content"] = rendered if body else rendered[:1000]
        report["content-truncated"] = not body and len(rendered) > 1000
    return report


def page_versions(
    page_id: str,
    *,
    profile=None,
    version=None,
    out: str = "",
    limit: int = 100,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Read a page's version history or export the storage content of a specific version."""
    page_id = str(page_id or "").strip()
    if not page_id:
        raise ConfigError("не указан идентификатор страницы Confluence")
    if out and version is None:
        raise ConfigError("ключ --out требует номер выбранной версии (--version)")
    if client is None:
        client = confluence.api(
            need_profile(profile), base, user=user, password_env=password_env,
            fallback_host=fallback_host, verify_tls=verify_tls, timeout=timeout,
        )
    if version is not None:
        data, reply = confluence.historical_page(client, page_id, version)
        if not data:
            return {
                "ok": False, "page": page_id, "selected-version": int(version),
                **reply.brief(),
                "error": confluence.explain(reply, f"версия {version} страницы {page_id}"),
            }
        storage = confluence.storage_of(data)
        report = {
            "ok": True, "page": page_id, "selected-version": int(version),
            "version": confluence.version_card(data.get("version") or {}),
            "length": len(storage), "headings": confluence.headings(storage),
            "typography": confluence.typography(storage), "via": reply.via or "",
        }
        if out:
            from .httpjson import save_text
            report["out"] = save_text(out, storage)
        if not out:
            report["storage"] = storage[:1000]
            report["storage-truncated"] = len(storage) > 1000
        return report
    step = max(1, min(int(limit or 100), 200))
    rows, start, truncated = [], 0, False
    for _ in range(CHILDREN_PAGES_LIMIT):
        found, reply = confluence.versions(client, page_id, limit=step, start=start)
        if not reply.ok:
            return {
                "ok": False, "page": page_id, **reply.brief(),
                "error": confluence.explain(reply, f"история версий страницы {page_id}"),
            }
        rows.extend(confluence.version_card(item) for item in found)
        if not confluence.has_more(reply):
            break
        start += step
    else:
        truncated = True
    return {"ok": True, "page": page_id, "count": len(rows), "truncated": truncated, "versions": rows}


def template_export(
    template_id: str = "",
    *,
    id: str = "",  # noqa: A002 - alias of template
    profile=None,
    space: str = "",
    out: str = "",
    body: bool = False,
    limit: int = 100,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Fetch a Confluence space template or list templates in a space (via
    `confluence.TEMPLATE_REST`).

    When an ID is provided, exports the template's storage markup to a UTF-8 file (`out`),
    returns its headers and the first 1000 characters of storage (or the full content with
    `body`). Without an ID, lists templates in `space` (defaulting to the profile space).
    """
    template_id = _resolve_str_alias(
        template_id, id, primary_name="template", alias_name="id", label="идентификатора шаблона"
    )
    space = (space or "").strip() or (profile.confluence.space if profile else "")
    if not template_id and not space:
        raise ConfigError(
            "не указан шаблон: без идентификатора команда перечисляет шаблоны пространства, "
            "а пространства нет ни в --space, ни в профиле контура"
        )
    if client is None:
        client = confluence.api(
            need_profile(profile),
            base,
            user=user,
            password_env=password_env,
            fallback_host=fallback_host,
            verify_tls=verify_tls,
            timeout=timeout,
        )
    if not template_id:
        return _space_templates(client, space, limit)
    data, reply = confluence.template(client, template_id)
    if not data:
        return {
            "ok": False,
            "template": template_id,
            **reply.brief(),
            "error": confluence.template_explain(reply, template_id),
        }
    storage = confluence.storage_of(data)
    report = {
        "ok": True,
        **confluence.template_card(data),
        "length": len(storage),
        "headings": confluence.headings(storage),
        "typography": confluence.typography(storage),
        "via": reply.via or "",
    }
    if out:
        from .httpjson import save_text

        report["out"] = save_text(out, storage)
    if body or not out:
        report["storage"] = storage if body else storage[:1000]
        report["storage-truncated"] = not body and len(storage) > 1000
    return report


def _space_templates(client, space: str, limit: int) -> dict:
    """Paginate space templates, returning each template's ID, name, description, and URL."""
    step = max(1, min(int(limit or 100), 200))
    rows, start, truncated, base = [], 0, False, ""
    for _ in range(CHILDREN_PAGES_LIMIT):
        found, reply = confluence.space_templates(client, space, limit=step, start=start)
        if not reply.ok:
            return {
                "ok": False,
                "space": space,
                **reply.brief(),
                "error": confluence.explain(reply, f"перечень шаблонов пространства {space}"),
            }
        base = base or (((reply.data or {}).get("_links") or {}).get("base") or "")
        rows.extend(confluence.template_card(item, base=base) for item in found)
        if not confluence.has_more(reply):
            break
        start += step
    else:
        truncated = True
    return {
        "ok": True,
        "space": space,
        "count": len(rows),
        "truncated": truncated,
        "templates": rows,
        "url": f"{base}/pages/templates2/listpagetemplates.action?key={space}" if base else None,
    }


def _base_version(value):
    """Parse expected page version as `(version, "")` or `(None, reason)`; an empty input returns
    `(None, "")` to skip version checks.
    """
    text = str(value or "").strip()
    if not text:
        return None, ""
    try:
        number = int(text)
    except ValueError:
        number = 0
    if number < 1:
        return None, (
            f"--base-version это номер версии страницы (целое от 1), а не \"{text}\": "
            "его печатает confluence-get полем base-version"
        )
    return number, ""


def _own_page(issue: str, current: dict, login: str) -> tuple[bool, str]:
    """Check whether the page is owned by the caller and return the matching criterion.

    Supports two criteria:
    - `issue-key`: the page title starts with the issue key explicitly supplied in this
    call (same matching rule as `gitlab.title_matches`).
    - `last-version-author`: the latest page version was authored by the current account;
    when Confluence omits author metadata, falls back to requiring `--force` rather
    than failing.
    """
    issue = (issue or "").strip()
    if issue and gitlab.title_matches((current or {}).get("title") or "", issue):
        return True, "issue-key"
    author = (current or {}).get("version-by") or ""
    if confluence.same_account(author, login):
        return True, "last-version-author"
    return False, ""


def _foreign_page_refusal(issue: str, title: str) -> str:
    """Format an error explaining why updating a non-owned page requires `--force`, hinting at the
    issue key found in the page title if present.
    """
    issue = (issue or "").strip().upper()
    at_start = confluence.title_issue_key(title)
    inside = confluence.title_issue_key(title, anywhere=True)
    if at_start and at_start != issue:
        hint = (
            f"заголовок страницы начинается ключом {at_start}"
            + (f", а в --issue передан {issue}" if issue else "")
            + f": передайте ключ из заголовка (--issue {at_start})"
        )
    elif inside:
        hint = (
            f"ключ {inside} в заголовке есть, но не в начале – своей страница "
            "считается по ключу в начале заголовка"
        )
    else:
        hint = "в заголовке страницы ключа задачи нет"
    return (
        "обновление затирает содержимое страницы и требует --force вдобавок к --apply. "
        "Без --force обновляется только своя страница: её заголовок начинается ключом "
        "задачи из --issue либо её последнюю версию записала текущая учётная запись. "
        + hint
    )


def page_children(
    page_id: str = "",
    *,
    page: str = "",
    profile=None,
    limit: int = 200,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """List child pages under a parent page to check for existing documents before publishing.

    Paginates until all results are fetched or `PAGES_LIMIT` requests are reached, marking
    `truncated` in the output if the limit is hit.
    """
    page_id = _resolve_page_id(page, page_id, label="родительской страницы")
    if client is None:
        client = confluence.api(
            need_profile(profile),
            base,
            user=user,
            password_env=password_env,
            fallback_host=fallback_host,
            verify_tls=verify_tls,
            timeout=timeout,
        )
    parent, reply = confluence.page(client, page_id, expand="version,space")
    if not parent:
        return {
            "ok": False,
            "page": page_id,
            **reply.brief(),
            "error": confluence.explain(reply, f"страница {page_id}"),
        }

    step = max(1, min(int(limit or 200), 200))
    rows, start, truncated = [], 0, False
    for _ in range(CHILDREN_PAGES_LIMIT):
        found, reply = confluence.children(client, page_id, limit=step, start=start)
        if not reply.ok:
            return {
                "ok": False,
                "page": page_id,
                "title": parent.get("title"),
                **reply.brief(),
                "error": confluence.explain(reply, f"дочерние страницы {page_id}"),
            }
        rows.extend(confluence.page_card(item) for item in found)
        if not confluence.has_more(reply):
            break
        start += step
    else:
        truncated = True

    return {
        "ok": True,
        "page": page_id,
        "title": parent.get("title"),
        "space": (parent.get("space") or {}).get("key"),
        "count": len(rows),
        "truncated": truncated,
        "children": rows,
    }


def page_attach(
    page_id: str,
    *,
    out: str = "",
    **options,
) -> dict:
    """Manage page attachments; this wrapper handles writing the full report to out.

    For download and download_all, out specifies the target file or directory path rather
    than a JSON report file.
    """
    is_download = bool(_delete_specs(options.get("download"))) or bool(options.get("download_all"))
    report = _page_attach(page_id, out=out if is_download else "", **options)
    if out and not is_download:
        report["out"] = save_json(out, report)
    return report


def _delete_specs(values) -> list[str]:
    """Deduplicate attachment names or IDs to delete, dropping empty values while preserving order.
    """
    items = [values] if isinstance(values, (str, int)) else list(values or ())
    found: list[str] = []
    for item in items:
        text = str(item if item is not None else "").strip()
        if text and text not in found:
            found.append(text)
    return found


def _page_attach(
    page_id: str,
    *,
    files=(),
    pattern=(),
    delete=(),
    download=(),
    download_all: bool = False,
    out: str = "",
    comment: str = "",
    apply: bool = False,
    profile=None,
    limit: int = 200,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Page attachments: list, upload (--file / --pattern), or delete (--delete).

    Dry-run by default (prints plan unless --apply is set); uploading a filename that
    already exists updates it as a new version instead of creating a duplicate, and the
    attachment list is re-read after upload/delete to verify state.

    `files` are file paths and `pattern` is a glob (e.g. "images/*.png") or list of globs.
    `delete` accepts attachment names or IDs (mutually exclusive with `files`, `pattern`,
    and `comment`). Without `files`, `pattern`, or `delete`, lists existing attachments.

    The report marks each file as `uploaded`, `deleted`, `failed` (with reason), or
    `skipped`.
    """
    if not (page_id or "").strip():
        raise ConfigError("не указан идентификатор страницы")
    to_delete = _delete_specs(delete)
    to_download = _delete_specs(download)
    is_download = bool(to_download) or bool(download_all)
    raw_files = [files] if isinstance(files, str) else list(files or ())
    raw_patterns = [pattern] if isinstance(pattern, str) else list(pattern or ())
    has_upload = any(str(item or "").strip() for item in (*raw_files, *raw_patterns))
    if to_download and download_all:
        raise ConfigError("укажите либо --download, либо --download-all, не оба сразу")
    if is_download and (has_upload or to_delete):
        raise ConfigError(
            "скачивание (--download / --download-all) не сочетается с загрузкой "
            "(--file / --pattern) и удалением (--delete)"
        )
    if is_download and (comment or "").strip():
        raise ConfigError(
            "ключ --comment относится только к загрузке вложений и не сочетается со скачиванием"
        )
    if is_download and not (out or "").strip():
        raise ConfigError(
            "для скачивания вложений укажите путь назначения ключом --out (файл или каталог)"
        )
    if to_delete and has_upload:
        raise ConfigError(
            "удаление (--delete) не сочетается с загрузкой (--file / --pattern); "
            "выполните их отдельными вызовами"
        )
    if to_delete and (comment or "").strip():
        raise ConfigError(
            "ключ --comment относится только к загрузке вложений и не сочетается с --delete"
        )
    chosen, repeated = ([], []) if (to_delete or is_download) else _attachment_files(files, pattern)
    if client is None:
        client = confluence.api(
            need_profile(profile),
            base,
            user=user,
            password_env=password_env,
            fallback_host=fallback_host,
            verify_tls=verify_tls,
            timeout=timeout,
        )
    page, reply = confluence.page(client, page_id, expand="version,space")
    if not page:
        return {
            "ok": False,
            "page": page_id,
            **reply.brief(),
            "error": confluence.explain(reply, f"страница {page_id}"),
        }

    def listing():
        found, answer = confluence.attachments(client, page_id, limit=limit)
        if not answer.ok:
            return None, {
                "ok": False,
                "page": page_id,
                "title": page.get("title"),
                **answer.brief(),
                "error": confluence.explain(answer, f"вложения страницы {page_id}"),
            }
        return [confluence.attachment_card(item) for item in found], None

    have, failure = listing()
    if failure:
        return failure
    by_name = {card.get("title"): card for card in have}
    by_id = {str(card.get("id")): card for card in have if card.get("id") is not None}

    facts = {
        "page": page_id,
        "title": page.get("title"),
        "space": (page.get("space") or {}).get("key"),
        "url": confluence.page_card(page).get("url"),
        "count": len(have),
        "attachments": have,
    }
    if is_download:
        from . import searchops

        return searchops.download_page_attachments(
            client,
            page_id,
            have,
            facts,
            download=to_download,
            download_all=bool(download_all),
            out=out,
        )
    if to_delete:
        planned, missing, seen_ids = [], [], set()
        for spec in to_delete:
            if spec in by_id:
                card, matched_by = by_id[spec], "id"
            elif spec in by_name:
                card, matched_by = by_name[spec], "title"
            else:
                missing.append(spec)
                continue
            att_id = str(card.get("id") or "")
            if att_id and att_id in seen_ids:
                continue
            if att_id:
                seen_ids.add(att_id)
            planned.append(
                {
                    "id": card.get("id"),
                    "name": card.get("title"),
                    "size": card.get("size"),
                    "version": card.get("version"),
                    "how": "удаление",
                    "matched-by": matched_by,
                    "query": spec,
                }
            )
        if missing:
            error = f"вложения не найдены на странице {page_id}: {', '.join(missing)}"
            return {
                "ok": False,
                "apply": bool(apply),
                "action": "delete",
                "planned": planned,
                "missing": missing,
                "problems": [error],
                "error": error,
                **facts,
            }
        if not apply:
            return {
                "ok": True,
                "apply": False,
                "action": "delete",
                "planned": planned,
                "missing": [],
                **facts,
            }
        deleted, failed, problems = [], [], []
        for step in planned:
            ok, answer = confluence.delete_attachment(client, step["id"])
            if not ok:
                reason = confluence.explain(answer, f"вложение {step['name']} ({step['id']})")
                problems.append(reason if step["name"] in reason else f"{step['name']}: {reason}")
                failed.append({**step, "error": reason})
                continue
            deleted.append(dict(step))
        have, failure = listing()
        if failure:
            return {
                **failure,
                "action": "delete",
                "apply": True,
                "deleted": deleted,
                **({"failed": failed} if failed else {}),
                "verified": False,
            }
        remaining_ids = {str(card.get("id") or "") for card in have}
        still_present = [
            item["name"] for item in deleted if str(item.get("id") or "") in remaining_ids
        ]
        if still_present:
            problems.append("после удаления на странице остались вложения: " + ", ".join(still_present))
        verified = not still_present and not failed
        return {
            "ok": not problems,
            "apply": True,
            "action": "delete",
            "deleted": deleted,
            **({"failed": failed} if failed else {}),
            "verified": verified,
            "problems": problems,
            **{**facts, "count": len(have), "attachments": have},
        }

    if not chosen:
        return {"ok": True, "apply": False, **facts}

    plan = [
        {
            "file": str(item),
            "name": item.name,
            "size": item.stat().st_size,
            "how": "обновление" if item.name in by_name else "создание",
            "attachment-id": (by_name.get(item.name) or {}).get("id"),
        }
        for item in chosen
    ]
    skipped = [
        {
            "file": str(item),
            "name": item.name,
            "size": item.stat().st_size,
            "how": "пропуск",
            "reason": f"имя уже у файла {first} этого вызова",
        }
        for item, first in repeated
    ]
    extra = {"skipped": skipped} if skipped else {}
    if not apply:
        return {"ok": True, "apply": False, "planned": plan, **extra, **facts}

    uploaded, failed, problems = [], [], []
    for step in plan:
        data, answer = confluence.attach(
            client,
            page_id,
            step["file"],
            attachment_id=step["attachment-id"] or "",
            comment=comment,
        )
        if not answer.ok:
            reason = confluence.explain(answer, f"вложение {step['name']}")
            # Error details do not always include the filename (e.g., HTTP 413), so attach it
            # explicitly.
            problems.append(reason if step["name"] in reason else f"{step['name']}: {reason}")
            failed.append({**step, "error": reason})
            continue
        results = (data or {}).get("results") if isinstance(data, dict) else None
        card = confluence.attachment_card((results or [data])[0] if (results or data) else None)
        uploaded.append({**step, "id": card.get("id") or step["attachment-id"], "url": card.get("url")})

    have, failure = listing()
    if failure:
        return failure
    names = {card.get("title"): card for card in have}
    # Verify only accepted uploads; rejected files already have their own error entries.
    missing = [step["name"] for step in uploaded if step["name"] not in names]
    if missing:
        problems.append("после загрузки страница не показывает: " + ", ".join(missing))
    # Read version from the refreshed list to confirm an update created a new version rather
    # than a duplicate.
    for item in uploaded:
        stored = names.get(item["name"]) or {}
        if stored.get("version") is not None:
            item["version"] = stored.get("version")

    return {
        "ok": not problems,
        "apply": True,
        "uploaded": uploaded,
        **({"failed": failed} if failed else {}),
        **extra,
        "problems": problems,
        **{**facts, "count": len(have), "attachments": have},
    }


def _attachment_files(files, patterns):
    """Resolve files to upload from explicit paths and globs; returns `(to_upload, skipped)`.

    Globs are expanded here (MCP calls have no shell), failing before any network request if
    a path is missing or a glob matches nothing.

    Duplicate references to the same file are deduplicated without skipping; distinct files
    sharing a basename keep the first and return the rest as `(file, colliding_path)`.
    """
    chosen, repeated, seen, names = [], [], set(), {}

    def take(item: Path):
        key = str(item.resolve())
        if key in seen:
            return
        seen.add(key)
        if item.name in names:
            repeated.append((item, names[item.name]))
            return
        names[item.name] = item
        chosen.append(item)

    for name in files or ():
        item = Path(str(name).strip())
        if not str(name).strip():
            continue
        if not item.is_file():
            raise ConfigError(f"нет файла: {item}")
        take(item)
    masks = [patterns] if isinstance(patterns, str) else list(patterns or ())
    for mask in (str(value or "").strip() for value in masks):
        if not mask:
            continue
        root = Path(mask).parent
        found = sorted(Path(root if str(root) else ".").glob(Path(mask).name))
        matched = [item for item in found if item.is_file()]
        if not matched:
            raise ConfigError(f"маска не нашла файлов: {mask}")
        for item in matched:
            take(item)
    return chosen, repeated


def page_tasks(
    page_id: str,
    *,
    out: str = "",
    **options,
) -> dict:
    """Manage page checklist tasks; this wrapper always writes the full report to `out`.

    The report file is written on any outcome (mirroring `page_attach`), so the full task
    list remains available even when selection validation fails.
    """
    report = _page_tasks(page_id, **options)
    if out:
        report["out"] = save_json(out, report)
    return report


def _task_ids(values) -> list[str]:
    """Parse unique task IDs from a flag value, preserving order.

    Accepts a list (repeatable CLI flag or MCP param) or a string; items are split on commas
    and whitespace.
    """
    items = [values] if isinstance(values, (str, int)) else list(values or ())
    found: list[str] = []
    for item in items:
        for part in re.split(r"[,\s]+", str(item if item is not None else "")):
            if part and part not in found:
                found.append(part)
    return found


def _task_texts(values) -> list[str]:
    """Normalize text match queries from a list or string; commas are preserved as literal
    characters.
    """
    items = [values] if isinstance(values, str) else list(values or ())
    found: list[str] = []
    for item in items:
        text = " ".join(str(item if item is not None else "").split())
        if text and text not in found:
            found.append(text)
    return found


def _folded(text) -> str:
    """Normalize text for matching: lowercase, replace "ё" with "е", and collapse whitespace."""
    return " ".join(str(text or "").casefold().replace("ё", "е").split())


def _task_label(card: dict) -> str:
    """Label used to identify a task: task text, or the containing row text for empty table
    checkboxes.
    """
    return card.get("text") or card.get("row-text") or ""


def _in_column(card: dict, column: str) -> bool:
    """Return True if the task is in a column matching `column` (empty `column` matches any task).
    """
    wanted = _folded(column)
    return not wanted or wanted in _folded(card.get("column-name"))


def _task_brief(card: dict) -> dict:
    """Compact task summary for selection output: ID, status, label, and location."""
    item = {"id": card.get("id"), "status": card.get("status"), "label": _task_label(card)}
    for key in ("section", "table", "row", "row-name", "column", "column-name"):
        if card.get(key) not in (None, ""):
            item[key] = card[key]
    return item


def _pick_tasks(cards, *, done_ids, open_ids, done_texts, open_texts, column):
    """Select checklist tasks: returns `({task_index: (status, matched_by)}, failures_by_kind)`.

    IDs match exact tasks regardless of `--column`. Text queries match task text (or row
    text for empty table checkboxes) case-insensitively, filtered by `--column` when set;
    ambiguous matches fail with the candidate list.
    """
    chosen: dict[int, tuple[str, str]] = {}
    refused: dict[str, list] = {
        "unknown-ids": [], "duplicate-ids": [], "not-found": [], "ambiguous": [], "conflicts": [],
    }

    def choose(index, status, how):
        earlier = chosen.get(index)
        if earlier and earlier[0] != status:
            refused["conflicts"].append({**_task_brief(cards[index]), "by": f"{earlier[1]} и {how}"})
            return
        chosen.setdefault(index, (status, how))

    for status, ids in ((confluence.TASK_DONE, done_ids), (confluence.TASK_OPEN, open_ids)):
        for task_id in ids:
            found = [i for i, card in enumerate(cards) if card.get("id") == task_id]
            if not found:
                refused["unknown-ids"].append(task_id)
            elif len(found) > 1:
                refused["duplicate-ids"].append(task_id)
            else:
                choose(found[0], status, f"ид {task_id}")
    pool = [i for i, card in enumerate(cards) if _in_column(card, column)]
    for status, queries in ((confluence.TASK_DONE, done_texts), (confluence.TASK_OPEN, open_texts)):
        for query in queries:
            found = [i for i in pool if _folded(query) in _folded(_task_label(cards[i]))]
            if not found:
                refused["not-found"].append(query)
            elif len(found) > 1:
                refused["ambiguous"].append({
                    "query": query, "candidates": [_task_brief(cards[i]) for i in found],
                })
            else:
                choose(found[0], status, f"текст \"{query}\"")
    return chosen, {key: value for key, value in refused.items() if value}


def _pick_refusal(refused: dict, column: str) -> str:
    """Format selection failures into a readable message: missing, ambiguous, or conflicting
    targets.
    """
    parts = []
    where = f" в колонке \"{column}\"" if column else ""
    if refused.get("unknown-ids"):
        parts.append("нет флажков с ид " + ", ".join(refused["unknown-ids"]))
    if refused.get("duplicate-ids"):
        parts.append(
            "ид " + ", ".join(refused["duplicate-ids"])
            + " носят несколько флажков – выберите их по тексту"
        )
    for query in refused.get("not-found") or []:
        parts.append(f"текст \"{query}\" не нашелся ни у одного флажка{where}")
    for item in refused.get("ambiguous") or []:
        count = len(item["candidates"])
        parts.append(
            f"текст \"{item['query']}\" подходит к {count} флажкам{where} – уточните текст, "
            "добавьте --column или назовите ид (кандидаты – в поле ambiguous)"
        )
    for item in refused.get("conflicts") or []:
        parts.append(f"флажок {item.get('id')} выбран и отметить, и снять")
    return "; ".join(parts)


def _page_tasks(
    page_id: str,
    *,
    tick=(),
    untick=(),
    tick_text=(),
    untick_text=(),
    column: str = "",
    apply: bool = False,
    base_version: str = "",
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """List, check, or uncheck Confluence page checklist tasks.

    Without selection flags, lists tasks (`ac:task-id`, status, text, section, plus table
    context) without dumping raw page storage. With `--tick`/`--untick` or
    `--tick-text`/`--untick-text`, prints a plan by default and updates only selected task
    statuses when `--apply` is set, then re-reads the page to verify all task statuses and
    page text.

    `base_version` (from `base-version` in list output) guards against concurrent edits even
    during dry runs, matching `confluence-publish`.
    """
    if not str(page_id or "").strip():
        raise ConfigError("не указан идентификатор страницы")
    done_ids, open_ids = _task_ids(tick), _task_ids(untick)
    done_texts, open_texts = _task_texts(tick_text), _task_texts(untick_text)
    column = " ".join(str(column or "").split())
    selecting = bool(done_ids or open_ids or done_texts or open_texts)
    wanted, wrong_version = _base_version(base_version)
    if wrong_version:
        return {"ok": False, "page": page_id, "error": wrong_version}
    if client is None:
        client = confluence.api(
            need_profile(profile),
            base,
            user=user,
            password_env=password_env,
            fallback_host=fallback_host,
            verify_tls=verify_tls,
            timeout=timeout,
        )
    data, reply = confluence.page(client, page_id)
    if not data:
        return {
            "ok": False,
            "page": page_id,
            **reply.brief(),
            "error": confluence.explain(reply, f"страница {page_id}"),
        }
    storage = confluence.storage_of(data)
    card = confluence.page_card(data)
    version = card.get("version") or 0
    cards = confluence.tasks(storage)
    report = {
        "ok": True,
        "mode": ("apply" if apply else "dry-run") if selecting else "list",
        "page": page_id,
        "title": card.get("title"),
        "space": card.get("space"),
        "url": card.get("url"),
        "version": version,
        # Page version used to build the task list; pass back via `--base-version`.
        "base-version": version,
        **_task_counts(cards),
    }
    if column:
        report["column"] = column
    if wanted is not None and wanted != version:
        return {
            **report,
            "ok": False,
            "base-version-mismatch": {"expected": wanted, "actual": version},
            "error": (
                f"страница {page_id} на сервере версии {version}, а выбор готовился по версии "
                f"{wanted}: ее правили после перечня. Перечитайте флажки (confluence-tasks "
                f"{page_id}) и повторите с --base-version {version}"
            ),
        }
    if not selecting:
        if apply:
            report["note"] = "без ключей выбора --apply ничего не пишет: это перечень"
        return {**report, "tasks": [c for c in cards if _in_column(c, column)]}

    chosen, refused = _pick_tasks(
        cards,
        done_ids=done_ids,
        open_ids=open_ids,
        done_texts=done_texts,
        open_texts=open_texts,
        column=column,
    )
    if refused:
        return {**report, "ok": False, **refused, "error": _pick_refusal(refused, column)}
    changes, unchanged, targets = [], [], {}
    for index, (status, how) in sorted(chosen.items()):
        item = {**_task_brief(cards[index]), "by": how}
        if cards[index]["status"] == status:
            item["why"] = "уже отмечен" if status == confluence.TASK_DONE else "уже снят"
            unchanged.append(item)
            continue
        item.update({"from": item.pop("status"), "to": status})
        changes.append(item)
        targets[index] = status
    report["changes"] = changes
    report["unchanged"] = unchanged
    if wanted is None:
        report["base-version-note"] = (
            f"версия не сверялась: на сервере {version}. Если выбор сделан по перечню другой "
            "версии, повторите с --base-version <версия перечня>"
        )
    if not changes:
        return {
            **report,
            "status": "nothing",
            "message": "менять нечего: выбранные флажки уже в нужном состоянии",
        }
    ticked = sum(1 for status in targets.values() if status == confluence.TASK_DONE)
    unticked = len(targets) - ticked

    def counted(tick_word, untick_word):
        return ", ".join(
            part for part in (
                f"{tick_word} {ticked}" if ticked else "",
                f"{untick_word} {unticked}" if unticked else "",
            ) if part
        )

    words = counted("отметить", "снять")
    if not apply:
        return {
            **report,
            "status": "planned",
            "message": (
                f"{words} на странице {page_id} \"{card.get('title')}\" версии {version} "
                f"(станет {version + 1})"
            ),
            "needs": "--apply",
        }

    try:
        sent = confluence.with_task_statuses(storage, targets)
    except ValueError as error:
        return {**report, "ok": False, "error": str(error)}
    updated, reply = confluence.update(
        client, page_id=page_id, title=card.get("title") or "", storage=sent, version=version
    )
    if not updated:
        return {**report, "ok": False, "error": confluence.explain(reply, f"страница {page_id}")}
    saved, reply = confluence.page(client, page_id)
    if not saved:
        return {
            **report,
            "ok": False,
            "status": "written",
            "error": (
                "статусы записаны, но страницу не удалось перечитать для проверки: "
                + confluence.explain(reply, f"страница {page_id}")
            ),
        }
    stored = confluence.storage_of(saved)
    after = confluence.tasks(stored)
    saved_version = confluence.page_card(saved).get("version")
    problems = _task_check(cards, after, targets)
    check = confluence.compare(sent, stored)
    if not check["same"]:
        problems.append("текст страницы разошелся с отправленным: " + check["reason"])
    return {
        **report,
        **_task_counts(after),
        "ok": not problems,
        "status": "done",
        "message": f"{counted('отмечено', 'снято')}: страница {page_id}, версия {saved_version}",
        "version-before": version,
        "version": saved_version,
        "base-version": saved_version,
        "problems": problems,
    }


def _task_counts(cards) -> dict:
    """Count total and checked tasks on the page."""
    done = sum(1 for card in cards if card.get("status") == confluence.TASK_DONE)
    return {"count": len(cards), "complete": done, "incomplete": len(cards) - done}


def _task_check(before, after, targets) -> list[str]:
    """Verify on the re-read page that every task has its expected status.

    Tasks are matched by markup position (updates preserve task order) and IDs are checked
    alongside.
    """
    if len(after) != len(before):
        return [f"флажков было {len(before)}, после записи на странице {len(after)}"]
    problems = []
    for index, (old, new) in enumerate(zip(before, after)):
        expected = targets.get(index, old.get("status"))
        name = old.get("id") or str(index + 1)
        if new.get("id") != old.get("id"):
            problems.append(f"флажок {name}: после записи у него ид {new.get('id')}")
        elif new.get("status") != expected:
            problems.append(
                f"флажок {name}: ожидался статус {expected}, на странице {new.get('status')}"
            )
    return problems


def page_comments(
    page_id: str,
    *,
    out: str = "",
    **options,
) -> dict:
    """Fetch Confluence page comments (inline and footer) and write the full report to `out`."""
    report = _page_comments(page_id, **options)
    if out:
        report["out"] = save_json(out, report)
    return report


def _page_comments(
    page_id: str,
    *,
    status: str = "open",
    location: str = "inline",
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Read page comments along with replies, statuses, and summary counts."""
    page_id = str(page_id or "").strip()
    if not page_id:
        raise ConfigError("не указан идентификатор страницы")
    status = str(status or "open").strip().lower()
    location = str(location or "inline").strip().lower()
    if status not in confluence.COMMENT_STATUSES:
        return {
            "ok": False,
            "page": page_id,
            "error": (
                f"неизвестный фильтр статуса \"{status}\": допустимы "
                + ", ".join(confluence.COMMENT_STATUSES)
            ),
        }
    if location not in confluence.COMMENT_LOCATIONS:
        return {
            "ok": False,
            "page": page_id,
            "error": (
                f"неизвестный фильтр расположения \"{location}\": допустимы "
                + ", ".join(confluence.COMMENT_LOCATIONS)
            ),
        }
    if client is None:
        client = confluence.api(
            need_profile(profile),
            base,
            user=user,
            password_env=password_env,
            fallback_host=fallback_host,
            verify_tls=verify_tls,
            timeout=timeout,
        )
    data, reply = confluence.page(client, page_id, expand="version,space")
    if not data:
        return {
            "ok": False,
            "page": page_id,
            **reply.brief(),
            "error": confluence.explain(reply, f"страница {page_id}"),
        }
    card = confluence.page_card(data)
    all_cards: list[dict] = []

    if location in ("inline", "all"):
        raw_inline, in_reply = confluence.inline_comments(client, page_id)
        if not in_reply.ok:
            return {
                "ok": False,
                "page": page_id,
                "title": card.get("title"),
                "url": card.get("url"),
                **in_reply.brief(),
                "error": confluence.explain(
                    in_reply, f"инлайн-комментарии страницы {page_id}"
                ),
            }
        for raw in raw_inline:
            cid = str(raw.get("id") or "")
            replies, rep_reply = confluence.inline_comment_replies(client, cid)
            if not rep_reply.ok:
                return {
                    "ok": False,
                    "page": page_id,
                    "title": card.get("title"),
                    "url": card.get("url"),
                    "comment": cid,
                    **rep_reply.brief(),
                    "error": confluence.explain(
                        rep_reply, f"ответы к комментарию {cid}"
                    ),
                }
            all_cards.append(confluence.inline_comment_card(raw, replies))

    if location in ("footer", "all"):
        raw_footer, ft_reply = confluence.all_footer_comments(client, page_id)
        if not ft_reply.ok:
            return {
                "ok": False,
                "page": page_id,
                "title": card.get("title"),
                "url": card.get("url"),
                **ft_reply.brief(),
                "error": confluence.explain(
                    ft_reply, f"подвальные комментарии страницы {page_id}"
                ),
            }
        for raw in raw_footer:
            all_cards.append(confluence.footer_comment_card(raw))

    if status == "all":
        filtered = list(all_cards)
    else:
        filtered = [item for item in all_cards if item.get("status") == status]
    counts = confluence.comment_counts(all_cards, shown=len(filtered))
    return {
        "ok": True,
        "page": page_id,
        "title": card.get("title"),
        "space": card.get("space"),
        "version": card.get("version"),
        "url": card.get("url"),
        "status": status,
        "location": location,
        "counts": counts,
        "count": len(filtered),
        "total": counts["total"],
        "open": counts["open"],
        "resolved": counts["resolved"],
        "inline": counts["inline"],
        "footer": counts["footer"],
        "replies": counts["replies"],
        "comments": filtered,
    }


def comment_resolve(
    page_id: str = "",
    *,
    out: str = "",
    **options,
) -> dict:
    """Resolve or reopen Confluence inline comments and write the report to `out`."""
    report = _comment_resolve(page_id, **options)
    if out:
        report["out"] = save_json(out, report)
    return report


def _comment_brief(card: dict) -> dict:
    """Compact inline comment summary for status-change plans and reports."""
    item = {
        "id": card.get("id"),
        "status": card.get("status"),
        "author": card.get("author") or "",
        "selection": card.get("selection") or "",
        "body": card.get("body") or "",
    }
    if card.get("marker_ref"):
        item["marker_ref"] = card["marker_ref"]
    return item


def _comment_resolve(
    page_id: str = "",
    *,
    ids=(),
    all_open: bool = False,
    reopen: bool = False,
    apply: bool = False,
    profile=None,
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Resolve or reopen inline comments via `/rest/inlinecomments/1.0`.

    Dry-run by default; updates only with `--apply`. When a page is specified, verifies
    comment existence and current statuses beforehand and re-reads the list afterward.
    """
    page_id = str(page_id or "").strip()
    chosen_ids = _task_ids(ids)
    action = "reopen" if reopen else "resolve"
    target_resolved = not reopen
    target_status = "open" if reopen else "resolved"

    if not chosen_ids and not all_open:
        return {
            "ok": False,
            "page": page_id or None,
            "error": "укажите --id или --all-open",
        }
    if chosen_ids and all_open:
        return {
            "ok": False,
            "page": page_id or None,
            "error": "выберите что-то одно: --id или --all-open",
        }
    if all_open and reopen:
        return {
            "ok": False,
            "page": page_id or None,
            "error": "ключ --all-open несовместим с --reopen: для переоткрытия укажите конкретные --id",
        }
    if all_open and not page_id:
        return {
            "ok": False,
            "error": "ключ --all-open требует идентификатор страницы (page / --page)",
        }

    if client is None:
        client = confluence.api(
            need_profile(profile),
            base,
            user=user,
            password_env=password_env,
            fallback_host=fallback_host,
            verify_tls=verify_tls,
            timeout=timeout,
        )

    report: dict = {
        "ok": True,
        "mode": "apply" if apply else "dry-run",
        "action": action,
        "target-status": target_status,
    }
    if page_id:
        report["page"] = page_id

    changes: list[dict] = []
    unchanged: list[dict] = []

    if page_id:
        data, page_reply = confluence.page(client, page_id, expand="version,space")
        if not data:
            return {
                **report,
                "ok": False,
                **page_reply.brief(),
                "error": confluence.explain(page_reply, f"страница {page_id}"),
            }
        page_card = confluence.page_card(data)
        report.update({
            "title": page_card.get("title"),
            "space": page_card.get("space"),
            "version": page_card.get("version"),
            "url": page_card.get("url"),
        })
        raw_inline, in_reply = confluence.inline_comments(client, page_id)
        if not in_reply.ok:
            return {
                **report,
                "ok": False,
                **in_reply.brief(),
                "error": confluence.explain(
                    in_reply, f"инлайн-комментарии страницы {page_id}"
                ),
            }
        cards = [confluence.inline_comment_card(raw) for raw in raw_inline]
        by_id = {card["id"]: card for card in cards}
        report["counts"] = confluence.comment_counts(cards)

        if all_open:
            selected = [card for card in cards if card["status"] == "open"]
        else:
            unknown = [cid for cid in chosen_ids if cid not in by_id]
            if unknown:
                return {
                    **report,
                    "ok": False,
                    "unknown-ids": unknown,
                    "error": (
                        f"на странице {page_id} нет инлайн-комментариев с ид "
                        + ", ".join(unknown)
                    ),
                }
            selected = [by_id[cid] for cid in chosen_ids]

        for card in selected:
            brief_item = _comment_brief(card)
            if card["status"] == target_status:
                brief_item["why"] = (
                    "уже открыт" if target_status == "open" else "уже решен"
                )
                unchanged.append(brief_item)
            else:
                brief_item["from"] = brief_item.pop("status")
                brief_item["to"] = target_status
                changes.append(brief_item)
    else:
        for cid in chosen_ids:
            changes.append({"id": cid, "to": target_status})
        report["note"] = (
            "без page / --page предварительная проверка и перечитывание статуса не выполняются"
        )

    report["changes"] = changes
    report["unchanged"] = unchanged

    if not changes:
        reason = (
            "на странице нет открытых инлайн-комментариев"
            if all_open
            else "менять нечего: выбранные инлайн-комментарии уже в нужном состоянии"
        )
        return {**report, "status": "nothing", "message": reason}

    verb = "переоткрыть" if reopen else "решить"
    done_verb = "переоткрыто" if reopen else "решено"
    if not apply:
        return {
            **report,
            "status": "planned",
            "needs": "--apply",
            "message": f"сухой прогон: {verb} инлайн-комментариев – {len(changes)}",
        }

    changed: list[dict] = []
    failed: list[dict] = []
    for item in changes:
        cid = item["id"]
        _, put_reply = confluence.resolve_inline_comment(
            client, cid, resolved=target_resolved, dangling=False
        )
        if put_reply.ok:
            changed.append(dict(item))
        else:
            failed.append({
                **item,
                **put_reply.brief(),
                "error": confluence.explain(put_reply, f"комментарий {cid}"),
            })

    report["changed"] = changed
    report["failed"] = failed
    problems: list[str] = []

    if page_id and changed:
        raw_after, after_reply = confluence.inline_comments(client, page_id)
        if not after_reply.ok:
            problems.append(
                "не удалось перечитать инлайн-комментарии после записи: "
                + confluence.explain(after_reply, f"страница {page_id}")
            )
            report["verified"] = False
        else:
            after_cards = [confluence.inline_comment_card(raw) for raw in raw_after]
            after_by_id = {card["id"]: card for card in after_cards}
            report["counts-after"] = confluence.comment_counts(after_cards)
            for item in changed:
                cid = item["id"]
                actual = after_by_id.get(cid)
                if not actual:
                    problems.append(f"комментарий {cid} не найден при перечитывании страницы")
                elif actual["status"] != target_status:
                    problems.append(
                        f"комментарий {cid}: ожидался статус {target_status}, "
                        f"на сервере {actual['status']}"
                    )
                else:
                    if actual.get("resolved_by"):
                        item["resolved_by"] = actual["resolved_by"]
            report["verified"] = not problems
    elif not page_id:
        report["verified"] = None

    report["problems"] = problems
    if failed or problems:
        report["ok"] = False
        report["status"] = "failed"
        parts = []
        if failed:
            parts.append(f"ошибок записи: {len(failed)}")
        if problems:
            parts.extend(problems)
        report["error"] = "; ".join(parts)
        return report

    report["status"] = "done"
    tail = " и подтверждено перечитыванием" if report.get("verified") else ""
    report["message"] = f"{done_verb} инлайн-комментариев: {len(changed)}{tail}"
    return report


def page_publish(
    file: str = "",
    *,
    out: str = "",
    **options,
) -> dict:
    """Publish a page; this wrapper always writes the report to `out`.

    Writes the report on any outcome (like `issue_update`) so failure diagnostics (version
    mismatch, ownership, typography errors) are preserved cleanly without progress logs.
    """
    report = _page_publish(file, **options)
    if out:
        report["out"] = save_json(out, report)
    return report


def _page_publish(
    file: str = "",
    *,
    body_file: str = "",
    from_md: str = "",
    section: str = "",
    budgets=(),
    no_check: bool = False,
    profile=None,
    issue: str = "",
    title: str = "",
    parent: str = "",
    space: str = "",
    page_id: str = "",
    apply: bool = False,
    force: bool = False,
    base_version: str = "",
    message: str = "",
    version_message: str = "",
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Publish a prepared storage file by creating or updating a Confluence page.

    Creating requires `--apply`; updating an existing page requires `--apply --force`.
    `base_version` (from `confluence-get`'s `base-version`) prevents silently overwriting
    newer server edits.

    Verification re-reads and compares rendered page text rather than storage length,
    because Confluence injects `ac:macro-id` attributes (logged as a note). The report
    exposes `page` (`id`, `url`, `null` before creation) matching `doc-new`, alongside
    legacy `result`.
    """
    from . import pdoc

    file = _resolve_str_alias(
        file, body_file, primary_name="file", alias_name="body_file", label="пути к файлу"
    )
    message = _resolve_str_alias(
        message,
        version_message,
        primary_name="message",
        alias_name="version_message",
        label="комментария версии",
    )
    has_file = bool((file or "").strip())
    has_md = bool((from_md or "").strip())
    section = (section or "").strip()
    if has_file and has_md:
        raise ConfigError("укажите либо storage-файл (file), либо --from-md, но не оба сразу")
    if not has_file and not has_md:
        raise ConfigError("не указан файл со storage-разметкой страницы")
    # Resolve space: explicit argument -> issue project section (if set) -> profile default.
    space = (space or "").strip() or (profile.settings(issue).confluence_space if profile else "")
    b_map, eb_map = pdoc.parse_budgets(budgets, profile=profile)
    if has_md:
        md_target = Path(from_md.strip())
        storage = pdoc.compile_local_for_check(
            file="" if md_target.is_dir() else from_md.strip(),
            directory=from_md.strip() if md_target.is_dir() else "",
            section=section,
            profile=profile,
        )
        doc_chk = pdoc.check_storage(
            storage, budgets=b_map, expand_budgets=eb_map, strict_typography=True, section_hint=section,
        )
        checks = doc_chk["typography"]
    else:
        storage = read_text(file)
        checks = confluence.typography(storage)
        doc_chk = (
            pdoc.check_storage(
                storage, budgets=b_map, expand_budgets=eb_map, strict_typography=False, section_hint=section,
            )
            if storage.strip()
            else None
        )
    wanted, wrong_version = _base_version(base_version)
    version_message = (message or "").strip()
    report = {
        "ok": True,
        "mode": "apply" if apply else "dry-run",
        "file": file or from_md,
        **({"from-md": from_md} if has_md else {}),
        **({"section": section} if section else {}),
        "length": len(storage),
        "headings": confluence.headings(storage),
        "typography": checks,
        **({"doc-check": doc_chk} if doc_chk is not None else {}),
        "space": space,
        "parent": parent,
        # Initial page summary with ID only; replaced by the fetched page card below.
        "page": {"id": str(page_id)} if page_id else None,
        "title": title,
        "base-version": wanted,
        **({"version-message": version_message} if (version_message and page_id) else {}),
        **(
            {"version-message-ignored": i18n.t("publish.version-message-ignored")}
            if (version_message and not page_id)
            else {}
        ),
    }
    if not storage.strip():
        return {**report, "ok": False, "error": f"файл {file or from_md} пуст – публиковать нечего"}
    if not checks["ok"]:
        return {
            **report,
            "ok": False,
            "error": "типографика владельца нарушена: " + "; ".join(checks["problems"]),
        }
    if has_md and doc_chk and not doc_chk["xml-valid"]:
        return {
            **report,
            "ok": False,
            "error": f"разметка не разбирается как XML: {doc_chk['markup']}",
        }
    if not no_check and doc_chk and not doc_chk["budget-ok"]:
        return {
            **report,
            "ok": False,
            "error": "превышен бюджет слов: " + "; ".join(doc_chk["budget-problems"]),
            "hint": i18n.t("publish.budget-hint"),
        }
    if section and not page_id:
        return {
            **report,
            "ok": False,
            "error": "точечное обновление раздела (--section) требует идентификатор страницы (--page)",
        }
    # Title is required only when creating; existing pages keep their current title fetched
    # below.
    if not title and not page_id:
        return {**report, "ok": False, "error": "не задан заголовок страницы (--title)"}
    if not page_id and not parent:
        return {
            **report,
            "ok": False,
            "error": "не задан родитель (--parent): страница без родителя уедет в корень пространства",
        }
    if not page_id and not space:
        return {
            **report,
            "ok": False,
            "error": "не задано пространство (--space), и в профиле контура его нет",
        }
    # Validate guard value before any network call so invalid guards fail early.
    if wrong_version:
        return {**report, "ok": False, "error": wrong_version}
    if wanted is not None and not page_id:
        return {
            **report,
            "ok": False,
            "error": (
                "--base-version сверяется только при обновлении (--page): у создаваемой "
                "страницы версии ещё нет"
            ),
        }

    if client is None:
        client = confluence.api(
            need_profile(profile),
            base,
            user=user,
            password_env=password_env,
            fallback_host=fallback_host,
            verify_tls=verify_tls,
            timeout=timeout,
        )

    moving, move_to = False, ""
    if page_id:
        expand_fields = "body.storage,version,space,ancestors" if (has_md or section) else "version,space,ancestors"
        current, reply = confluence.page(client, page_id, expand=expand_fields)
        if not current:
            return {**report, "ok": False, "error": confluence.explain(reply, f"страница {page_id}")}
        report["current"] = confluence.page_card(current)
        report["page"] = dict(report["current"])
        version = (current.get("version") or {}).get("number") or 0
        title = title or report["current"]["title"] or ""
        report["title"] = title
        # Allow updating own pages without `--force`; reserve `--force` to protect pages
        # authored by others.
        own, own_reason = _own_page(issue, report["current"], getattr(client, "login", ""))
        report["own-page"] = own
        # Record which ownership rule matched so author checks are distinguishable from title
        # fallbacks.
        report["own-page-reason"] = own_reason or None
        # Extract leading issue key from the title to suggest `--issue` if the page was renamed
        # for another task.
        report["title-issue-key"] = confluence.title_issue_key(title) or None
        # Reparent the page when `--parent` differs on update.
        current_parent = str(report["current"].get("parent") or "")
        move_to = str(parent or "").strip()
        moving = bool(move_to) and move_to != current_parent
        report["parent-move"] = (
            {"from": current_parent or None, "to": move_to} if moving else None
        )
        # Base version guard; checked during dry runs as well so conflicts surface before
        # `--apply`.
        if wanted is not None and wanted != version:
            return {
                **report,
                "ok": False,
                "base-version-mismatch": {"expected": wanted, "actual": version},
                "error": (
                    f"страница {page_id} на сервере версии {version}, а файл готовился от "
                    f"версии {wanted}: её правили после выгрузки, и публикация затёрла бы "
                    f"эти правки. Выгрузите текущую версию (confluence-get {page_id} --out "
                    f"<файл>), слейте свои правки и публикуйте с --base-version {version}"
                ),
            }
        if wanted is None:
            report["base-version-note"] = (
                f"версия не сверялась: на сервере {version}. Если файл выгружен раньше, "
                "правки, сделанные в редакторе Confluence с тех пор, будут затёрты – "
                "публикуйте с --base-version <версия выгрузки>"
            )

        checked_scope = storage
        if has_md or section:
            live_storage = confluence.storage_of(current)
            if has_md:
                manifest = pdoc.load_adjacent_manifest(from_md.strip())
                j_srv, j_srv_id = pdoc.extract_jira_link_info(live_storage, profile)
                merged_mf = {
                    **manifest,
                    "jira-server": manifest.get("jira-server") or j_srv,
                    "jira-server-id": manifest.get("jira-server-id") or j_srv_id,
                }
                ctx = pdoc.make_render_context(profile=profile, client=client, manifest=merged_mf)
                applied = pdoc.apply_md_onto_storage(live_storage, from_md.strip(), section=section, ctx=ctx)
                storage = applied["storage"]
                if section:
                    checked_scope = applied["new-section-xml"]
            else:
                span = pdoc.find_section(live_storage, section)
                old_sec = live_storage[span.start : span.end]
                new_sec = pdoc.preserve_inline_comments(old_sec, pdoc.preserve_task_ids(old_sec, storage))
                storage = live_storage[: span.start] + new_sec + live_storage[span.end :]
                checked_scope = new_sec
                applied = {
                    "section": span.title,
                    "section-diff": pdoc.section_diff(old_sec, new_sec, section_level=span.level),
                }
            report["length"] = len(storage)
            report["headings"] = confluence.headings(storage)
            if section:
                report["section"] = applied["section"]
                report["section-diff"] = applied["section-diff"]
            elif applied.get("updated-sections"):
                report["updated-sections"] = applied["updated-sections"]
            xml_err = confluence.markup_problem(storage)
            if xml_err:
                return {**report, "ok": False, "error": f"разметка страницы после сборки невалидна: {xml_err}"}

        refs = pdoc.referenced_attachments(checked_scope)
        if refs and not no_check:
            missing_att, att_err = pdoc.verify_page_attachments(client, page_id, refs)
            if att_err:
                return {**report, "ok": False, "error": att_err}
            if missing_att:
                report["missing-attachments"] = missing_att
                return {
                    **report,
                    "ok": False,
                    "error": (
                        "на странице отсутствуют упомянутые вложения: "
                        + ", ".join(missing_att)
                        + f" – сначала загрузите их командой confluence-attach {page_id} --file ... --apply"
                    ),
                }

        if not apply:
            target_desc = (
                f'обновить раздел "{report["section"]}" страницы {page_id} "{report["current"]["title"]}"'
                if section
                else f'обновить страницу {page_id} "{report["current"]["title"]}"'
            )
            return {
                **report,
                "status": "planned",
                "message": (
                    f"{target_desc} версии {version} на версию {version + 1}"
                    + (f" и перенести её под родителя {move_to}" if moving else "")
                    + (f' с комментарием версии "{version_message}"' if version_message else "")
                ),
                "needs": "--apply" if own else "--apply --force",
            }
        if not (force or own):
            return {**report, "ok": False, "error": _foreign_page_refusal(issue, title)}
        updated, reply = confluence.update(
            client,
            page_id=page_id,
            title=title,
            storage=storage,
            version=version,
            parent=move_to if moving else "",
            message=version_message,
        )
        if not updated:
            return {**report, "ok": False, "error": confluence.explain(reply, f"страница {page_id}")}
        result_id = page_id
    else:
        if has_md:
            manifest = pdoc.load_adjacent_manifest(from_md.strip())
            ctx = pdoc.make_render_context(profile=profile, client=client, manifest=manifest)
            storage = pdoc.apply_md_onto_storage("", from_md.strip(), ctx=ctx)["storage"]
            report["length"] = len(storage)
            report["headings"] = confluence.headings(storage)
            refs = pdoc.referenced_attachments(storage)
            if refs:
                report["attachments-pending"] = refs
        parent_page, reply = confluence.page(client, parent, expand="version,space")
        if not parent_page:
            return {**report, "ok": False, "error": confluence.explain(reply, f"родитель {parent}")}
        report["parent-title"] = parent_page.get("title")
        same, _ = confluence.by_title(client, space, title)
        if same:
            return {
                **report,
                "ok": False,
                "existing": [confluence.page_card(x) for x in same],
                "error": (
                    f"в пространстве {space} уже есть страница \"{title}\" – Confluence не "
                    "разрешает дубли названий. Укажите --page <id> для обновления или "
                    "измените заголовок"
                ),
            }
        if not apply:
            return {
                **report,
                "status": "planned",
                "message": f"создать страницу \"{title}\" под родителем {parent} ({report['parent-title']})",
                "needs": "--apply",
            }
        created, reply = confluence.create(
            client, space=space, title=title, parent=parent, storage=storage
        )
        if not created:
            return {**report, "ok": False, "error": confluence.explain(reply, "страница")}
        result_id = created.get("id")

    # Verify by re-reading page text rather than HTTP status or storage length (Confluence adds
    # `ac:macro-id` attributes).
    saved, reply = confluence.page(client, result_id)
    stored = confluence.storage_of(saved)
    report["result"] = confluence.page_card(saved)
    # Keep `page` aligned with `doc-new`; retain at least the page ID if re-reading after
    # creation fails.
    report["page"] = dict(report["result"]) or ({"id": str(result_id)} if result_id else None)
    report["stored-length"] = len(stored)
    if not saved:
        return {**report, "ok": False, "error": confluence.explain(reply, f"страница {result_id}")}
    check = confluence.compare(storage, stored)
    report["compare"] = check
    if check["notes"]:
        report["note"] = "; ".join(check["notes"])
    # Warn when server rewrites markup while preserving text, as local text-patch anchors may
    # drift.
    report["normalized-by-server"] = bool(check.get("normalized"))
    if report["normalized-by-server"]:
        report["warning"] = confluence.normalization_warning(result_id)
    if not check["same"]:
        report["ok"] = False
        report["error"] = (
            "опубликованная страница отличается от отправленного файла по существу: "
            + check["reason"]
        )
    # Verify the move via the same re-read used for content, rather than trusting the requested
    # parent in the report.
    if moving:
        landed = str((report["result"] or {}).get("parent") or "")
        if landed != move_to:
            report["ok"] = False
            report["error"] = (
                f"страница {result_id} осталась под родителем {landed or 'неизвестно'}, "
                f"хотя запрошен перенос под {move_to}: содержимое обновлено, перенос НЕ "
                "выполнен"
            )
    return report


__all__ = [
    "Closing",
    "MR_STEPS",
    "STEPS",
    "WAIT_KINDS",
    "close",
    "comment_resolve",
    "force_needed",
    "merge_needed",
    "mr_create",
    "need_profile",
    "next_hint",
    "page_attach",
    "page_children",
    "page_comments",
    "page_export",
    "page_publish",
    "page_tasks",
    "rerun_command",
    "single_step",
    "steps_to_run",
    "template_export",
    "wait",
]

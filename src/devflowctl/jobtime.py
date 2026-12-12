"""Job timing breakdown from trace logs: sections and per-command script durations.

GitLab runners emit `section_start:<unix>:<name>` / `section_end:<unix>:<name>` markers (second
precision) for job stages such as `prepare_executor`, `get_sources`, `restore_cache`,
`step_script`, and `archive_cache`. With `gitlab-runner` 19.x line timestamps, individual
`script` commands are timed inside script sections (`step_script`, `after_script`, and nested
sections) until the next command or section end; older 18.x traces without line timestamps
report section timing only.

Aggregated runs report median, min, and max to absorb per-runner variance. Operates purely on
trace text with no network calls.
"""

from __future__ import annotations

import re
import statistics
from datetime import datetime, timezone

from . import gitlab

#: Section marker; names may be followed by bracketed options like `[collapsed=true]`.
SECTION = re.compile(r"section_(start|end):(\d+):([^\[\r\n\x1b]*)(?:\[[^\]\r\n]*\])?")
RUNNER_VERSION = re.compile(r"Running with gitlab-runner (\S+)")
RUNNER_NAME = re.compile(r"\A\s*on (\S+)")
#: Sections where `script` commands run (runners prior to v11 named `step_script` as
#: `build_script`).
SCRIPT_SECTIONS = ("step_script", "build_script", "after_script")
#: Max command characters to display: commands serve as summary keys and report lines, not full
#: logs.
COMMAND_SHOWN = 160
#: Max commands to include in the batch summary and single-job report line.
COMMANDS_SHOWN = 15
COMMANDS_IN_MESSAGE = 3
SECTIONS_IN_MESSAGE = 4
#: Value following a secret name: traces echo commands verbatim from `.gitlab-ci.yml`, so
#: literal passwords would otherwise leak into reports.
SECRET = re.compile(r"(?i)(password|passwd|secret|token)(\s*[=:]\s*)(\S+)")


def _logical_lines(text: str) -> list:
    """Raw trace lines as emitted by the job: `[[timestamp|None, text], ...]`.

    Continuation-line joining is delegated to `gitlab.logical_lines` (shared with log
    tailing) so parsing stays consistent; this helper only parses timestamps.
    """
    return [
        [gitlab.parse_time(stamp) if stamp else None, body]
        for stamp, body in gitlab.logical_lines(text)
    ]


def _mask(command: str) -> str:
    """Format a command for reporting: single line, redacted secret values, truncated to the
    display limit.
    """
    text = SECRET.sub(lambda match: match.group(1) + match.group(2) + "***", command)
    text = " ".join(text.split())
    return text if len(text) <= COMMAND_SHOWN else text[: COMMAND_SHOWN - 3].rstrip() + "..."


def _moment(stamp, unix):
    """Exact event timestamp: line timestamp if present, otherwise seconds from the section marker.
    """
    if stamp is not None:
        return stamp
    if unix is None:
        return None
    return datetime.fromtimestamp(int(unix), tz=timezone.utc)


def _seconds(start, end):
    if start is None or end is None:
        return None
    return round(max(0.0, (end - start).total_seconds()), 1)


def trace_timing(text: str) -> dict:
    """Extract runner metadata, section timings, and `script` command timings from a job trace.

    Returns `{"runner": {"name", "version"}, "stamped", "sections", "commands",
    "commands-found"}`. `sections` are ordered by start time with name, duration in seconds
    (from section markers), and nesting depth; unclosed sections (canceled/truncated jobs)
    have `"open": True` and duration `None`. `commands` is populated only for traces with
    line timestamps; `commands-found` is the total count of `script` commands found.
    """
    lines = _logical_lines(text)
    stamped = any(stamp is not None for stamp, _ in lines)
    runner = {}
    sections, stack, found = [], [], []
    last_stamp = None

    def in_script() -> bool:
        return any(sections[index]["name"] in SCRIPT_SECTIONS for index in stack)

    for stamp, body in lines:
        if stamp is not None:
            last_stamp = stamp
        plain = gitlab.ANSI_SEQUENCE.sub("", body)
        if "version" not in runner:
            match = RUNNER_VERSION.search(plain)
            if match:
                runner["version"] = match.group(1)
        # Runner name appears as an "on <name> <token>" line right after the version, before the
        # first section.
        if "name" not in runner and "version" in runner and not sections:
            match = RUNNER_NAME.match(plain)
            if match:
                runner["name"] = match.group(1).rstrip(",")
        position = 0
        # Slice before marker, marker, slice before next - in order: a command on the same line
        # as a section marker belongs to the section open on that line.
        pieces = []
        for match in SECTION.finditer(plain):
            pieces.append(("text", plain[position:match.start()]))
            pieces.append(("mark", match))
            position = match.end()
        pieces.append(("text", plain[position:]))
        for kind, piece in pieces:
            if kind == "mark":
                verb, unix, name = piece.group(1), int(piece.group(2)), piece.group(3).strip()
                if verb == "start":
                    sections.append({
                        "name": name, "depth": len(stack), "start": unix, "end": None,
                        "started-at": _moment(stamp, unix), "ended-at": None,
                    })
                    stack.append(len(sections) - 1)
                    continue
                for place in range(len(stack) - 1, -1, -1):
                    index = stack[place]
                    if sections[index]["name"] == name:
                        # Nested sections that were left unclosed are closed along with it.
                        for inner in stack[place:]:
                            if sections[inner]["end"] is None:
                                sections[inner]["end"] = unix
                                sections[inner]["ended-at"] = _moment(stamp, unix)
                        del stack[place:]
                        break
                continue
            for segment in piece.split("\r"):
                segment = segment.strip()
                if segment.startswith("$ ") and in_script():
                    found.append({
                        "section": sections[stack[-1]]["name"],
                        "owner": stack[-1],
                        "command": _mask(segment[2:]),
                        "at": stamp,
                    })

    commands = []
    if stamped:
        for number, item in enumerate(found):
            ends = []
            owner = sections[item["owner"]]
            ends.append(owner["ended-at"] if owner["end"] is not None else last_stamp)
            if number + 1 < len(found) and found[number + 1]["at"] is not None:
                ends.append(found[number + 1]["at"])
            ends = [moment for moment in ends if moment is not None]
            end = min(ends) if ends else None
            commands.append({
                "section": item["section"],
                "command": item["command"],
                "seconds": _seconds(item["at"], end),
            })
    shown = []
    for section in sections:
        card = {
            "name": section["name"],
            "seconds": (section["end"] - section["start"]) if section["end"] is not None else None,
            "depth": section["depth"],
        }
        if section["end"] is None:
            card["open"] = True
        shown.append(card)
    return {
        "runner": runner,
        "stamped": stamped,
        "sections": shown,
        "commands": commands,
        "commands-found": len(found),
    }


def section_totals(timing: dict) -> dict:
    """Sections of a single job as a dict "name -> seconds"; duplicate names are summed."""
    totals = {}
    for section in timing.get("sections") or []:
        if section.get("seconds") is None:
            continue
        totals[section["name"]] = totals.get(section["name"], 0) + section["seconds"]
    return totals


def spread(values) -> dict:
    """Median, min, and max - the metrics used to summarize a sample of jobs."""
    numbers = [value for value in values if value is not None]
    if not numbers:
        return {}
    return {
        "median": _rounded(statistics.median(numbers)),
        "min": _rounded(min(numbers)),
        "max": _rounded(max(numbers)),
    }


def _rounded(value):
    value = round(float(value), 1)
    return int(value) if value.is_integer() else value


def runner_words(timing: dict) -> str:
    """Human-readable runner description: name and gitlab-runner version, whichever are known."""
    runner = (timing or {}).get("runner") or {}
    name = runner.get("name") or "без имени"
    version = runner.get("version")
    return f"{name} (gitlab-runner {version})" if version else name


def unstamped_note(timing: dict) -> str:
    """Human-readable reason why commands could not be parsed; empty when parsed."""
    if (timing or {}).get("stamped"):
        return ""
    return (
        f"по командам не разложить: у раннера {runner_words(timing)} строки лога без меток "
        "времени (они есть только у gitlab-runner 19.x) – время видно только по секциям"
    )


def job_words(card: dict, timing: dict) -> str:
    """One-line job summary: duration, runner, and the slowest sections and commands."""
    duration = card.get("duration")
    head = f"джоба {card.get('id')} \"{card.get('name')}\""
    if duration is not None:
        head += f" – {_rounded(duration)} с"
    head += f", раннер {runner_words(timing)}"
    totals = section_totals(timing)
    top = sorted(totals.items(), key=lambda pair: -pair[1])[:SECTIONS_IN_MESSAGE]
    parts = [head]
    if top:
        parts.append("секции: " + ", ".join(f"{name} {seconds} с" for name, seconds in top))
    commands = sorted(
        (item for item in timing.get("commands") or [] if item.get("seconds") is not None),
        key=lambda item: -item["seconds"],
    )[:COMMANDS_IN_MESSAGE]
    if commands:
        parts.append(
            "дольше всех команды: "
            + ", ".join(f"\"{_short(item['command'])}\" {_rounded(item['seconds'])} с" for item in commands)
        )
    note = unstamped_note(timing)
    if note:
        parts.append(note)
    return "; ".join(parts)


def _short(command: str, limit: int = 60) -> str:
    return command if len(command) <= limit else command[: limit - 3].rstrip() + "..."


def summary(rows: list) -> dict:
    """Summarize a sample of jobs by duration, sections, and commands (median and range).

    rows is [{"duration": job_seconds, "timing": trace_timing(...)}]. Sections are ordered
    by first appearance (matching job execution order), and commands by descending median to
    highlight where time was spent. Commands are aggregated only across jobs with line
    timestamps, and the summary reports that count.
    """
    order, by_section = [], {}
    command_order, by_command = [], {}
    runners = {}
    stamped = 0
    for row in rows:
        timing = row.get("timing") or {}
        previous = None
        for name, seconds in section_totals(timing).items():
            if name not in by_section:
                # A section absent from earlier jobs (e.g., cache) is inserted right after its
                # predecessor in the current job rather than appended at the end, keeping
                # execution order intact (e.g., avoiding restore_cache after
                # cleanup_file_variables).
                place = order.index(previous) + 1 if previous in order else 0
                order.insert(place, name)
                by_section[name] = []
            by_section[name].append(seconds)
            previous = name
        if timing.get("stamped"):
            stamped += 1
            seen = {}
            for item in timing.get("commands") or []:
                if item.get("seconds") is None:
                    continue
                key = item["command"]
                seen[key] = seen.get(key, 0) + item["seconds"]
            for key, seconds in seen.items():
                if key not in by_command:
                    command_order.append(key)
                    by_command[key] = []
                by_command[key].append(seconds)
        name = runner_words(timing)
        runners[name] = runners.get(name, 0) + 1
    commands = [
        {"command": key, "count": len(by_command[key]), **spread(by_command[key])}
        for key in command_order
    ]
    commands.sort(key=lambda item: -item.get("median", 0))
    return {
        "jobs": len(rows),
        "duration": spread(row.get("duration") for row in rows),
        "sections": [{"name": name, "count": len(by_section[name]), **spread(by_section[name])} for name in order],
        "commands": commands[:COMMANDS_SHOWN],
        "commands-total": len(commands),
        "stamped-jobs": stamped,
        "unstamped-jobs": len(rows) - stamped,
        "runners": [{"runner": name, "jobs": count} for name, count in runners.items()],
    }


def summary_words(name: str, digest: dict) -> str:
    """One-line sample summary: median job duration and the slowest sections and commands."""
    duration = digest.get("duration") or {}
    parts = [f"\"{name}\", джоб в выборке: {digest.get('jobs')}"]
    if duration:
        parts[0] += (
            f", медиана {duration['median']} с (от {duration['min']} до {duration['max']})"
        )
    top = sorted(digest.get("sections") or [], key=lambda item: -item.get("median", 0))
    top = [item for item in top if item.get("median")][:SECTIONS_IN_MESSAGE]
    if top:
        parts.append(
            "секции по медиане: "
            + ", ".join(
                f"{item['name']} {item['median']} с ({item['min']}–{item['max']})" for item in top
            )
        )
    commands = (digest.get("commands") or [])[:COMMANDS_IN_MESSAGE]
    if commands:
        parts.append(
            "команды по медиане: "
            + ", ".join(f"\"{_short(item['command'])}\" {item['median']} с" for item in commands)
        )
    if digest.get("unstamped-jobs"):
        parts.append(
            f"по командам разложено джоб: {digest.get('stamped-jobs')} из {digest.get('jobs')}, "
            "у остальных раннер без меток времени в строках лога"
        )
    return "; ".join(parts)


__all__ = [
    "SCRIPT_SECTIONS",
    "job_words",
    "runner_words",
    "section_totals",
    "spread",
    "summary",
    "summary_words",
    "trace_timing",
    "unstamped_note",
]

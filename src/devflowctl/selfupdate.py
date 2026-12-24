"""Safe update of an installed devflowctl by unpacking the wheel.

Regular `pipx upgrade` / `pip install --upgrade` break the installation on Windows when
`devflowctl.exe` is held by a running MCP server (`devflowctl mcp`): pip removes the old
package, fails to replace locked files, and leaves a broken environment behind.

This module updates only the `devflowctl` wheel in `site-packages` so sibling packages and
injected plugins in the same `pipx` virtual environment stay untouched:

1. **Holders are named before anything is touched.** The package directory is renamed first -
   a rename fails fast while a file inside is open, and nothing has been removed at that
   point. Live processes are listed by pid and command line so the user knows what to close.
   A process counts as ours only by its executable name or an interpreter running our code.
2. **Only servers are stopped by default.** `--stop-holders` ends MCP servers
   (`devflowctl mcp`) and leaves running commands of other sessions alone; `--stop-holders=all`
   stops running commands as well.
3. **A failure rolls back.** The previous installation is kept aside until a fresh child
   interpreter imports the new package and reports the target version. Any extraction or
   verification failure puts the previous installation back.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from io import BytesIO
from pathlib import Path

from . import __version__, i18n
from .errors import DevflowError

#: PyPI endpoints: simple index (PEP 691), per-version JSON page, and latest JSON summary.
#: Listings are cached per CDN node and may lag behind a fresh release for minutes, whereas a
#: newly published version page answers directly from origin.
PYPI_SIMPLE = "https://pypi.org/simple/devflowctl/"
PYPI_VERSION = "https://pypi.org/pypi/devflowctl/{version}/json"
PYPI_LATEST = "https://pypi.org/pypi/devflowctl/json"
#: Header requesting PEP 691 JSON from the simple index instead of HTML.
SIMPLE_ACCEPT = "application/vnd.pypi.simple.v1+json"
#: Pure-Python wheel suffix shipped by devflowctl.
_WHEEL_SUFFIX = "-py3-none-any.whl"
#: Maximum rounds of next-version page probes past the cached listings.
_PAGE_ROUNDS = 3
#: Network and HTTP stream errors treated as PyPI connectivity failures.
_NETWORK_FAILURES = (OSError, http.client.HTTPException)

#: Only files owned by the devflowctl wheel in site-packages (sibling plugins remain intact).
_OWNED_PATTERNS = ("devflowctl", "devflowctl-*.dist-info")
#: Temporary backup suffix while verifying the unpacked version.
_BACKUP_SUFFIX = ".devflowctl-selfupdate-backup"
#: Our own executables recognized directly by process name.
_HOLDER_EXECUTABLES = frozenset({"devflowctl"})
#: Package name for `-m <module>` inspection.
_PACKAGE = "devflowctl"
#: Python interpreter binary names.
_INTERPRETER = re.compile(r"(?:python|pythonw|pypy|pyw|py)(?:\d+(?:\.\d+)*[a-z]?)?")
#: Subcommands and modules classified as long-lived servers.
_SERVER_COMMANDS = frozenset({"mcp"})
_SERVER_MODULES = frozenset({"devflowctl.mcp_server"})
#: Entrypoint modules whose subcommand identifies server vs command.
_CLI_MODULES = frozenset({"devflowctl", "devflowctl.cli", "devflowctl.__main__"})
#: Maximum length of a command line quoted in holder messages.
_LINE_LIMIT = 200

#: Modes accepted by `--stop-holders`: servers only, or all holders including commands.
STOP_SERVERS, STOP_ALL = "servers", "all"
STOP_MODES = (STOP_SERVERS, STOP_ALL)
#: Holder classifications.
SERVER, COMMAND = "server", "command"


def _site_packages() -> Path:
    """Return the site-packages directory holding the installed devflowctl package."""
    return Path(__file__).resolve().parent.parent


def _fetch_json(url: str) -> dict:
    """Fetch one JSON document from PyPI, converting HTTP and transport errors to DevflowError."""
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise DevflowError(i18n.t("selfupdate.version-not-found")) from error
        raise DevflowError(i18n.t("selfupdate.pypi-http-error", status=error.code)) from error
    except _NETWORK_FAILURES + (ValueError,) as error:
        raise DevflowError(i18n.t("selfupdate.pypi-unreachable", error=error)) from error
    return data if isinstance(data, dict) else {}


def _simple_files() -> list[dict]:
    """List non-yanked distribution files from the PEP 691 simple index, or [] on error."""
    request = urllib.request.Request(PYPI_SIMPLE, headers={"Accept": SIMPLE_ACCEPT})
    try:
        with urllib.request.urlopen(request, timeout=30) as resp:
            data = json.load(resp)
    except _NETWORK_FAILURES + (ValueError,):
        return []
    files = []
    for item in data.get("files") or []:
        name, url = str(item.get("filename") or ""), str(item.get("url") or "")
        if not name or not url or item.get("yanked"):
            continue
        version = _version_of(name)
        if version:
            files.append({"filename": name, "url": url, "version": version})
    return files


def _version_of(filename: str) -> str:
    """Extract the version segment from a distribution filename, or "" if unrecognized."""
    for suffix in (".whl", ".tar.gz", ".zip"):
        if filename.lower().endswith(suffix):
            parts = filename[: -len(suffix)].split("-")
            return parts[1] if len(parts) > 1 else ""
    return ""


def _release_key(version: str) -> tuple[tuple[int, ...], int] | None:
    """Numeric sort key for a stable release (`0.11.0` -> `((0, 11, 0), 0)`), or None."""
    head, _, post = version.partition(".post")
    if post and not post.isdigit():
        return None
    parts = head.split(".")
    if not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts), int(post or 0)


def _newest(*versions: str) -> str:
    """Return the newest stable release among `versions`, or "" if none rank."""
    ranked = [
        (key, version)
        for version in versions
        if version and (key := _release_key(version)) is not None
    ]
    return max(ranked)[1] if ranked else ""


def _latest_release(files: list[dict]) -> str:
    """Return the newest stable wheel version listed in `files`, or ""."""
    return _newest(
        *{item["version"] for item in files if item["filename"].lower().endswith(".whl")}
    )


def _wheels(entries: list, version: str) -> list[dict]:
    """Filter non-yanked pure-Python wheels matching `version`."""
    return [
        item
        for item in entries or []
        if isinstance(item, dict)
        and str(item.get("filename") or "").endswith(_WHEEL_SUFFIX)
        and _version_of(str(item.get("filename"))) == version
        and item.get("url")
        and not item.get("yanked")
    ]


def _next_versions(version: str) -> list[str]:
    """Return candidate next patch, minor, and major version numbers after `version`."""
    key = _release_key(version)
    if key is None:
        return []
    parts = list(key[0])
    bumped = []
    for index in range(len(parts) - 1, -1, -1):
        step = parts[:index] + [parts[index] + 1] + [0] * (len(parts) - index - 1)
        bumped.append(".".join(str(part) for part in step))
    return bumped


def _page_wheels(version: str) -> list[dict]:
    """Return wheels listed on one version's PyPI page, or [] on 404/network/yanked."""
    try:
        with urllib.request.urlopen(PYPI_VERSION.format(version=version), timeout=30) as resp:
            data = json.load(resp)
    except _NETWORK_FAILURES + (ValueError,):
        return []
    info = data.get("info") if isinstance(data, dict) else None
    if not isinstance(info, dict) or info.get("yanked") or info.get("version") != version:
        return []
    return _wheels(data.get("urls"), version)


def _newer_on_pages(version: str) -> tuple[str, list[dict]]:
    """Probe next patch/minor/major pages to detect releases ahead of cached PyPI listings."""
    found, wheels, current = "", [], version
    for _round in range(_PAGE_ROUNDS):
        step, step_wheels = "", []
        for candidate in _next_versions(current):
            listed = _page_wheels(candidate)
            if listed and _newest(step, candidate) == candidate:
                step, step_wheels = candidate, listed
        if not step:
            break
        found, wheels, current = step, step_wheels, step
    return found, wheels


def _wheel_url(version: str | None, log=None) -> tuple[str, str]:
    """Resolve `(wheel_url, exact_version)` for the latest release or an explicit version."""
    files = _simple_files()
    if version is None:
        target, wheels = _latest_wheel(files, log or (lambda _message: None))
        return wheels[0]["url"], target
    entries = _wheels(files, version)
    if entries:
        return entries[0]["url"], version
    data = _fetch_json(PYPI_VERSION.format(version=version))
    info = data.get("info") if isinstance(data.get("info"), dict) else {}
    resolved = str(info.get("version") or version)
    entries = _wheels(data.get("urls"), resolved)
    if not entries:
        raise DevflowError(i18n.t("selfupdate.no-wheel", version=resolved))
    return entries[0]["url"], resolved


def _latest_wheel(files: list[dict], log) -> tuple[str, list[dict]]:
    """Find the newest release across the simple index, JSON summary, and next-version pages."""
    listed = _latest_release(files)
    try:
        summary = _fetch_json(PYPI_LATEST)
    except DevflowError:
        if not files:
            raise
        summary = {}
    info = summary.get("info") if isinstance(summary.get("info"), dict) else {}
    summarized = _newest(str(info.get("version") or ""))
    best = _newest(listed, summarized)
    paged, paged_wheels = _newer_on_pages(best) if best else ("", [])
    target = paged or best
    if paged or (listed and summarized and listed != summarized):
        said = [
            i18n.t(key, version=version)
            for key, version in (
                ("selfupdate.source-simple", listed),
                ("selfupdate.source-summary", summarized),
                ("selfupdate.source-page", paged),
            )
            if version
        ]
        log(i18n.t("selfupdate.sources-differ", sources="; ".join(said), version=target))
    wheels = paged_wheels if paged else _wheels(files, target)
    if not wheels and target and summarized == target:
        wheels = _wheels(summary.get("urls"), target)
    if not target or not wheels:
        raise DevflowError(i18n.t("selfupdate.no-wheel", version=target or "?"))
    return target, wheels


# -- holders -------------------------------------------------------------------------------


def is_holder(name: str, command_line: str) -> bool:
    """Return True if the process is a devflowctl server or command that may hold files."""
    return bool(holder_kind(name, command_line))


def holder_kind(name: str, command_line: str) -> str:
    """Classify a process as SERVER, COMMAND, or "" if it is not ours."""
    found = _runs(name, command_line)
    if found is None:
        return ""
    what, args = found
    if what.startswith("-m "):
        module = what[3:]
        if module in _SERVER_MODULES:
            return SERVER
        if module not in _CLI_MODULES:
            return COMMAND
    return SERVER if _subcommand(args) in _SERVER_COMMANDS else COMMAND


def _runs(name: str, command_line: str) -> tuple[str, list[str]] | None:
    """Identify what devflowctl entrypoint a process executes and return `(entrypoint, args)`."""
    words = _words(command_line)
    own = _base(name)
    if own in _HOLDER_EXECUTABLES:
        start = next((index + 1 for index, word in enumerate(words) if _base(word) == own), 1)
        return own, words[start:]
    if not _INTERPRETER.fullmatch(own):
        return None
    index = next(
        (position + 1 for position, word in enumerate(words) if _INTERPRETER.fullmatch(_base(word))),
        1,
    )
    while index < len(words):
        word = words[index]
        if word == "-" or not word.startswith("-"):
            break
        if word.startswith("--"):
            index += 2 if word == "--check-hash-based-pycs" else 1
            continue
        letters = word[1:]
        for position, letter in enumerate(letters):
            rest = letters[position + 1 :]
            if letter == "c":
                return None
            if letter == "m":
                module = (rest or (words[index + 1] if index + 1 < len(words) else "")).lower()
                if module != _PACKAGE and not module.startswith(_PACKAGE + "."):
                    return None
                return f"-m {module}", words[index + (1 if rest else 2) :]
            if letter in "XW":
                index += 0 if rest else 1
                break
        index += 1
    if index >= len(words) or words[index] == "-":
        return None
    script = _base(words[index])
    return (script, words[index + 1 :]) if script in _HOLDER_EXECUTABLES else None


def _subcommand(args: list[str]) -> str:
    """Extract the devflowctl subcommand after skipping global CLI flags."""
    from .cli import _GLOBAL_VALUE_FLAGS

    index = 0
    while index < len(args):
        word = args[index]
        if word == "--":
            return ""
        if word in _GLOBAL_VALUE_FLAGS:
            index += 2
        elif word.startswith("-"):
            index += 1
        else:
            return word.lower()
    return ""


def _words(command_line: str) -> list[str]:
    """Split a command line into words while removing surrounding double quotes."""
    words: list[str] = []
    word: list[str] = []
    quoted = started = False
    for char in command_line or "":
        if char == '"':
            quoted, started = not quoted, True
        elif char.isspace() and not quoted:
            if started:
                words.append("".join(word))
            word, started = [], False
        else:
            word.append(char)
            started = True
    if started:
        words.append("".join(word))
    return words


def _base(path: str) -> str:
    """Return the lowercased basename without `.exe`, handling both path separators."""
    name = re.split(r"[\\/]", (path or "").strip())[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _process_listing() -> list[tuple[int, int, str, str]]:
    """Return `(pid, ppid, name, command_line)` rows from OS tools, or [] when unavailable."""
    if sys.platform == "win32":
        command = [
            "powershell",
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_Process | "
            "Select-Object ProcessId,ParentProcessId,Name,CommandLine | ConvertTo-Json -Compress",
        ]
    else:
        command = ["ps", "-eo", "pid=,ppid=,comm=,args="]
    try:
        out = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=30,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    if sys.platform != "win32":
        rows = []
        for line in out.splitlines():
            parts = line.strip().split(None, 3)
            if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit():
                rows.append((int(parts[0]), int(parts[1]), parts[2], parts[3]))
        return rows
    try:
        data = json.loads(out or "[]")
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    return [
        (
            int(item.get("ProcessId") or 0),
            int(item.get("ParentProcessId") or 0),
            str(item.get("Name") or ""),
            str(item.get("CommandLine") or ""),
        )
        for item in data
    ]


def _family_pids(rows: list[tuple[int, int, str, str]]) -> set[int]:
    """Return pids in our own process tree (self, ancestors, descendants) to never stop self."""
    own = os.getpid()
    parent_of = {pid: ppid for pid, ppid, _name, _line in rows}
    children_of: dict[int, list[int]] = {}
    for pid, ppid, _name, _line in rows:
        children_of.setdefault(ppid, []).append(pid)
    family = {own}
    cursor = own
    for _hop in range(64):
        cursor = parent_of.get(cursor, 0)
        if cursor <= 0 or cursor in family:
            break
        family.add(cursor)
    queue = [own]
    while queue:
        for child in children_of.get(queue.pop(), ()):
            if child not in family:
                family.add(child)
                queue.append(child)
    return family


def holders() -> list[dict]:
    """Return live devflowctl processes outside our own process tree that may lock files."""
    rows = _process_listing()
    family = _family_pids(rows)
    found = []
    for pid, ppid, name, line in rows:
        kind = "" if pid in family else holder_kind(name, line)
        if kind:
            found.append(
                {
                    "pid": pid,
                    "ppid": ppid,
                    "name": name,
                    "kind": kind,
                    "command_line": " ".join(line.split()),
                }
            )
    return found


def _launches(processes: list[dict]) -> list[dict]:
    """Return one head process per launch chain (processes whose parent is not in the list)."""
    pids = {item["pid"] for item in processes}
    return [item for item in processes if item.get("ppid") not in pids]


def _described(process: dict) -> str:
    """Format a holder process with its pid and command line for user messages."""
    line = process.get("command_line") or process.get("name") or i18n.t("selfupdate.process")
    if len(line) > _LINE_LIMIT:
        line = line[: _LINE_LIMIT - 3].rstrip() + "..."
    return f"pid {process['pid']} – {line}"


def _listed(processes: list[dict]) -> str:
    return "; ".join(_described(item) for item in processes)


def _end(pid: int) -> str:
    """Terminate one process; return "" if stopped or already gone, else an error message."""
    try:
        if sys.platform == "win32":
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/F"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=30,
            )
            if result.returncode not in (0, 128):
                return f"taskkill {result.returncode}"
        else:
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return ""
    except (OSError, subprocess.SubprocessError) as error:
        return str(error)
    return ""


def stop_holders(processes: list[dict], log) -> list[dict]:
    """Terminate the given processes and return those that failed to stop."""
    heads = {item["pid"] for item in _launches(processes)}
    alive = []
    for process in processes:
        error = _end(int(process["pid"]))
        if error:
            alive.append({**process, "error": error})
            log(i18n.t("selfupdate.stop-failed", process=_described(process), error=error))
        elif process["pid"] in heads:
            stopped = (
                "selfupdate.command-stopped"
                if process.get("kind") == COMMAND
                else "selfupdate.server-stopped"
            )
            log(i18n.t(stopped, process=_described(process)))
    return alive


def _stop_for_update(stop: str, log) -> None:
    """Stop holders selected by `stop` and log any spared running commands."""
    busy = holders()
    ending = [item for item in busy if stop == STOP_ALL or item.get("kind") == SERVER]
    if ending:
        stop_holders(ending, log)
    for item in _launches([item for item in busy if item not in ending]):
        log(i18n.t("selfupdate.command-spared", process=_described(item)))


def _holders_message(processes: list[dict], stop: str = "") -> str:
    """Format a user-facing summary of servers and commands holding the installation."""
    servers = _launches([item for item in processes if item.get("kind") != COMMAND])
    commands = _launches([item for item in processes if item.get("kind") == COMMAND])
    if not servers and not commands:
        return f"{i18n.t('selfupdate.holders-unknown')}. {i18n.t('selfupdate.advice-servers')}"
    parts = []
    if servers:
        parts.append(i18n.t("selfupdate.holders", list=_listed(servers)))
        parts.append(i18n.t("selfupdate.advice-close" if stop else "selfupdate.advice-servers"))
    if commands:
        parts.append(i18n.t("selfupdate.holders-commands", list=_listed(commands)))
        parts.append(
            i18n.t("selfupdate.advice-close" if stop == STOP_ALL else "selfupdate.advice-commands")
        )
    return ". ".join(parts)


# -- moving aside, restoring, verifying ------------------------------------------------------


def _move_aside(site: Path) -> list[tuple[Path, Path]]:
    """Move only the current devflowctl package and dist-info aside; raises if locked."""
    moved: list[tuple[Path, Path]] = []
    try:
        for pattern in _OWNED_PATTERNS:
            for path in sorted(site.glob(pattern)):
                if path.name.endswith(_BACKUP_SUFFIX):
                    continue
                backup = path.with_name(path.name + _BACKUP_SUFFIX)
                shutil.rmtree(backup, ignore_errors=True)
                path.rename(backup)
                moved.append((path, backup))
    except OSError:
        _restore(moved)
        raise
    return moved


def _restore(moved: list[tuple[Path, Path]]) -> None:
    """Restore the previous installation after a failed extraction or verification."""
    for path, backup in moved:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True) if path.is_dir() else path.unlink(missing_ok=True)
        try:
            backup.rename(path)
        except OSError:
            pass


def _drop_backups(moved: list[tuple[Path, Path]]) -> None:
    for _path, backup in moved:
        shutil.rmtree(backup, ignore_errors=True)


def verify_install(site: Path) -> str:
    """Return the version reported by a fresh child interpreter, or "" on import failure."""
    code = "import devflowctl, sys; sys.stdout.write(devflowctl.__version__)"
    env = {**os.environ, "PYTHONPATH": str(site)}
    try:
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(site),
            env=env,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def check_update(version: str | None = None, log=print) -> dict:
    """Check PyPI for an available update and inspect holders without changing anything."""
    url, target = _wheel_url(version, log=log)
    current = __version__
    if version is None and target == current:
        update_available = False
        log(i18n.t("selfupdate.already-current", version=current))
    elif version is None and _newest(target, current) == current:
        update_available = False
        log(i18n.t("selfupdate.newer-installed", installed=current, latest=target))
    elif version is not None and target == current:
        update_available = False
        log(i18n.t("selfupdate.already-current", version=current))
    else:
        update_available = True
        log(i18n.t("selfupdate.available", current=current, target=target))
    return {
        "ok": True,
        "mode": "check",
        "updated": False,
        "update-available": update_available,
        "from": current,
        "to": target,
        "current": current,
        "target": target,
        "wheel-url": url,
        "site-packages": str(_site_packages()),
        "holders": holders(),
    }


def self_update(version: str | None = None, log=print, *, stop: str = "") -> tuple[str, str]:
    """Update devflowctl in site-packages by unpacking its PyPI wheel. Return `(before, after)`."""
    url, target = _wheel_url(version, log=log)
    if version is None and target == __version__:
        log(i18n.t("selfupdate.already-current", version=__version__))
        return __version__, __version__
    if version is None and _newest(target, __version__) == __version__:
        log(i18n.t("selfupdate.newer-installed", installed=__version__, latest=target))
        return __version__, __version__

    site = _site_packages()
    log(i18n.t("selfupdate.downloading", version=target))
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:
            blob = resp.read()
    except _NETWORK_FAILURES as error:
        raise DevflowError(i18n.t("selfupdate.download-failed", error=error)) from error

    if stop:
        _stop_for_update(stop, log)

    try:
        moved = _move_aside(site)
    except OSError as error:
        raise DevflowError(
            i18n.t("selfupdate.busy", error=error, holders=_holders_message(holders(), stop))
        ) from error

    log(i18n.t("selfupdate.unpacking", path=site))
    try:
        with zipfile.ZipFile(BytesIO(blob)) as archive:
            archive.extractall(site)
    except (OSError, zipfile.BadZipFile) as error:
        _restore(moved)
        raise DevflowError(i18n.t("selfupdate.unpack-failed", error=error)) from error

    installed = verify_install(site)
    if installed != target:
        _restore(moved)
        reason = (
            i18n.t("selfupdate.reason-version", version=installed)
            if installed
            else i18n.t("selfupdate.reason-no-import")
        )
        raise DevflowError(i18n.t("selfupdate.unverified", reason=reason, version=__version__))
    _drop_backups(moved)

    _update_pipx_metadata(site, target, log)
    log(i18n.t("selfupdate.done", before=__version__, after=target))
    return __version__, target


def _update_pipx_metadata(site: Path, version: str, log) -> None:
    """Update package_version in pipx_metadata.json without touching injected plugins."""
    for venv_root in (site.parent.parent, site.parent.parent.parent):
        meta = venv_root / "pipx_metadata.json"
        if not meta.is_file():
            continue
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
            main = data.get("main_package") or {}
            if main.get("package") == _PACKAGE:
                main["package_version"] = version
                meta.write_text(json.dumps(data, indent=4), encoding="utf-8", newline="\n")
                log(i18n.t("selfupdate.metadata-updated"))
        except (OSError, ValueError):
            pass
        return


__all__ = [
    "COMMAND",
    "PYPI_LATEST",
    "PYPI_SIMPLE",
    "PYPI_VERSION",
    "SERVER",
    "SIMPLE_ACCEPT",
    "STOP_ALL",
    "STOP_MODES",
    "STOP_SERVERS",
    "check_update",
    "holder_kind",
    "holders",
    "is_holder",
    "self_update",
    "stop_holders",
    "verify_install",
]

"""Standalone CLI built from the same declarations as the MCP tools, using only the standard
library and internal modules (no `elemctl` dependency); results go to stdout, progress goes to
stderr, and any report with `"ok": false` exits with code 1.

Multi-step procedures (`task-close`, `mr-create`, `target-push`, `wait`) default to a compact
line-per-step summary and single-step commands default to JSON, with `--json` (matching
`elemctl`) and `--brief` overriding the format and `--quiet` suppressing progress. `--report
<file>` writes UTF-8 JSON on any outcome (including failures) and records `report-file` in the
report, while legacy `--out` remains an alias for `--report` on commands where it meant a report
rather than content (like `doc-new` or `confluence-get`).

Global options are registered on both the root parser and each subcommand with
`default=SUPPRESS` so flags work in either position without overwriting root values, and soft
signals (Ctrl+C, SIGTERM, Ctrl+Break on Windows) raise `errors.Interrupted` to exit with code 1
and report the cause (plus a resume command printed upfront by procedures in case of `taskkill
/F`).
"""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import json
import re
import shutil
import signal
import sys
from pathlib import Path

from . import __version__, brief, commands, i18n
from .errors import ConfigError, DevflowError, Interrupted, interruption_words
from .httpjson import save_json

#: Signals that terminate a run gracefully so the process can report the cause and resume
#: command.
#:
#: SIGINT (Ctrl+C) already raises KeyboardInterrupt, and SIGHUP is left untouched so `nohup`
#: runs keep ignoring it. `taskkill /F` and TerminateProcess cannot be caught, so procedures
#: print their resume command before long waits.
SOFT_SIGNALS = ("SIGTERM", "SIGBREAK")


def _interrupt(number, frame):  # noqa: ARG001 - signature is dictated by the signal module
    """Convert termination signals into exceptions so procedures emit a report instead of dying
    silently.
    """
    raise Interrupted(signal.Signals(number).name)


def catch_signals() -> dict:
    """Install handlers for SOFT_SIGNALS and return the previous ones as `{signum: handler}`.

    Only signals with the default handler are hooked (`SIG_IGN` and custom handlers are
    preserved); outside the main thread, `signal.signal` fails and nothing is installed.
    """
    previous = {}
    for name in SOFT_SIGNALS:
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            if signal.getsignal(number) is not signal.SIG_DFL:
                continue
            previous[number] = signal.signal(number, _interrupt)
        except (ValueError, OSError):
            continue
    return previous


def release_signals(previous: dict) -> None:
    """Restore the signal handlers that were active before `catch_signals`."""
    for number, handler in previous.items():
        try:
            signal.signal(number, handler)
        except (ValueError, OSError):
            continue


REPORT_HELP = (
    "записать в файл UTF-8 весь отчёт машинным JSON при любом исходе – и при "
    "ok: false, и при отказе; в stdout при этом идёт то, что задаёт форма вывода; "
    "путь записи попадает в отчёт ключом report-file"
)
REPORT_ALIAS_HELP = "то же, что --report (оставлено для совместимости)"
BRIEF_HELP = (
    "печатать компактную сводку: строка на шаг – имя, статус, номер MR или "
    "конвейера, подробность только у непройденного шага (у {brief} так по умолчанию)"
)
#: Machine-readable output is always selected with `--json`; `--quiet` only silences progress
#: and does not change a command's default format. The list of summary-by-default commands is
#: injected from declarations (`_json_help`) so help text stays in sync.
JSON_HELP = (
    "машинный вывод у ЛЮБОЙ команды: в stdout – только JSON отчёта целиком, одним "
    "документом. Без ключа форму выбирает команда: сводку печатают {brief}, JSON – "
    "остальные, и --quiet её не меняет. Прогресс идёт в stderr ВСЕГДА, и этот ключ его не "
    "трогает: убрать прогресс – --quiet"
)
QUIET_HELP = (
    "не печатать прогресс: в выводе остаётся только результат в форме команды (сводка или "
    "JSON); машинный вывод у любой команды – --json"
)


def _brief_names() -> list:
    """Commands that print a summary by default, derived from declarations."""
    return [spec.name for spec in commands.specs() if spec.brief]


def _brief_listed() -> str:
    names = _brief_names()
    listed = ", ".join(names[:-1]) + " и " + names[-1] if len(names) > 1 else "".join(names)
    return listed or "многошаговых процедур"


def _json_help() -> str:
    return JSON_HELP.format(brief=_brief_listed())


def _brief_help() -> str:
    return BRIEF_HELP.format(brief=_brief_listed())


def _reported(payload, path: str) -> bool:
    """Write the report JSON to the report file; return True on success or if no file was
    requested.

    `report-file` is populated before writing so the file and stdout match byte-for-byte; on
    write failure, `report-error` is recorded in the report and False is returned so the
    caller sees the failure.
    """
    if not path or not isinstance(payload, dict):
        return True
    payload["report-file"] = str(Path(path).resolve())
    try:
        save_json(path, payload)
    except OSError as error:
        payload["report-file"] = None
        payload["report-error"] = f"отчёт не записан в {path}: {error}"
        return False
    return True


# Flush every print so block-buffered files and pipes retain completed steps if the process is
# killed.
def _emit(data, report: str = "", *, form: str = "json", name: str = "") -> int:
    written = _reported(data, report)
    print(_printed(data, form, name), flush=True)
    if isinstance(data, dict) and data.get("ok") is False:
        return 1
    return 0 if written else 1


def _printed(data, form: str, name: str) -> str:
    """Select what is written to stdout: human-readable summary or full JSON report."""
    if form == "brief":
        return brief.text(data, name)
    return json.dumps(data, ensure_ascii=False, indent=2)


class Progress:
    """Write progress lines to stderr, updating wait lines in place on interactive terminals.

    When `isatty()` is true, repeated wait ticks overwrite the current line with `\\r` while
    state changes commit the previous line to scrollback; in non-TTY streams (files, pipes,
    background runs), each line is printed separately and flushed.
    """

    def __init__(self, stream=None):
        self.stream = stream if stream is not None else sys.stderr
        isatty = getattr(self.stream, "isatty", None)
        try:
            self.interactive = bool(isatty and isatty())
        except (OSError, ValueError):  # pragma: no cover - closed stream
            self.interactive = False
        # Length of the in-place line currently shown on screen; 0 if none.
        self.shown = 0

    def line(self, message):
        """Regular progress line: commit any active in-place line to scrollback first."""
        self.close()
        print(message, file=self.stream, flush=True)

    def live(self, message, changed: bool = False):
        """In-place wait line; when `changed` is true, keep the previous line in scrollback."""
        if changed:
            self.close()
        # Do not overwrite lines wider than the terminal width, as `\r` only returns to the
        # start of the wrapped row and leaves trailing text.
        width = shutil.get_terminal_size((120, 24)).columns
        text = str(message)
        if len(text) >= width:
            text = text[: max(1, width - 4)] + "..."
        self.stream.write("\r" + text + " " * max(0, self.shown - len(text)))
        self.stream.flush()
        self.shown = len(text)

    def close(self):
        """Terminate any active in-place line with a newline before further output."""
        if self.shown:
            self.stream.write("\n")
            self.stream.flush()
            self.shown = 0


def _fail(payload, report: str = "", *, form: str = "json", name: str = "") -> int:
    _reported(payload, report)
    print(_printed(payload, form, name), file=sys.stderr, flush=True)
    return 1


def reconfigure_streams():
    """Force UTF-8 output to avoid encoding failures on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError):  # pragma: no cover - stream does not support reconfiguration
                pass


#: Help suffix for repeatable options so users know multiple occurrences are allowed.
MULTIPLE_HELP = "(ключ можно повторить)"


def _argument_kwargs(option) -> dict:
    """Convert a parameter declaration into keyword arguments for `add_argument`."""
    help_text = i18n.t(option.help_key) if getattr(option, "help_key", "") else (option.cli_help or option.help)
    kwargs = {"help": help_text}
    if option.type is bool:
        kwargs["action"] = "store_true"
        return kwargs
    kwargs["type"] = option.type
    kwargs["default"] = option.default
    if option.choices:
        kwargs["choices"] = list(option.choices)
    if getattr(option, "nargs", ""):
        kwargs["nargs"] = option.nargs
    if getattr(option, "const", None) is not None:
        kwargs["const"] = option.const
    if option.multiple:
        # Append each occurrence; omit the default from argparse so CLI values replace rather
        # than append to it (`_run` applies the declaration default).
        kwargs["action"] = "append"
        kwargs["default"] = None
        kwargs["help"] = " ".join(part for part in (kwargs["help"], MULTIPLE_HELP) if part)
    if option.is_option:
        if option.required:
            kwargs["required"] = True
    elif not option.required and "nargs" not in kwargs:
        kwargs["nargs"] = "?"
    return kwargs


def _positional_type(converter):
    """Preserve `argparse.SUPPRESS` on Python 3.10, which passes the sentinel string to `type`
    for optional (`nargs="?"`) positional arguments.
    """
    if converter is str:
        return converter

    def _convert(value):
        if value is argparse.SUPPRESS or value == argparse.SUPPRESS:
            return argparse.SUPPRESS
        return converter(value)

    _convert.__name__ = getattr(converter, "__name__", "value")
    return _convert


def _add_aliased_positional(parser, option, extra_aliases=()):
    """Register a mutually exclusive positional argument and named option pair.

    Both forms share the same destination, so passing both (or neither when required) fails
    parsing. For `multiple` parameters, the positional form takes a comma-separated list
    while the flag may be repeated (e.g., `mr-ready --mr 485 --mr 486`).
    """
    group = parser.add_mutually_exclusive_group(required=option.required)
    kwargs = _argument_kwargs(dataclasses.replace(option, multiple=False))
    kwargs.pop("required", None)
    # Suppress the optional positional default so an omitted positional argument does not
    # overwrite a flag value.
    kwargs.update(nargs="?", default=argparse.SUPPRESS, type=_positional_type(option.type))
    group.add_argument(option.name, **kwargs)
    alias = {"help": f"то же, что позиционный аргумент {option.name}"}
    if option.multiple:
        alias.update(action="append", help=f"{alias['help']} {MULTIPLE_HELP}")
    flag_names = [option.cli_short, option.cli_alias] if getattr(option, "cli_short", "") else [option.cli_alias]
    group.add_argument(
        *flag_names,
        dest=option.dest,
        type=option.type,
        choices=list(option.choices) or None,
        **alias,
    )
    for extra in extra_aliases:
        extra_kwargs = {
            "dest": option.dest,
            "type": extra.type,
            "default": argparse.SUPPRESS,
            "choices": list(extra.choices) or None,
            "help": extra.cli_help or extra.help,
        }
        if option.multiple or extra.multiple:
            extra_kwargs["action"] = "append"
        group.add_argument(extra.name, **extra_kwargs)


class _ReportFlagAction(argparse.Action):
    """Global --report: stores an explicit report path separately from the --out alias."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, "_explicit_report", values)


class _OutReportAction(argparse.Action):
    """Alias --out -> --report: also preserves the original --out for download modes."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, "_out_arg", values)


def _add_report_alias(parser, option):
    """Register a command's legacy report flag as an alias for the global `--report` option.

    Sharing the `report` destination lets the last specified flag win while the CLI handles
    writing the file and setting `report-file` on any outcome; kept for backwards
    compatibility.
    """
    parser.add_argument(
        option.name,
        dest="report",
        action=_OutReportAction,
        default=argparse.SUPPRESS,
        help=REPORT_ALIAS_HELP,
    )


IGNORED_KEYS_TITLE = "общие ключи, которые эта команда не использует"
# Omit hyphens intentionally so argparse does not wrap and split option names in the group
# description.
IGNORED_KEYS_HELP = (
    "принимаются ради хвоста ключей, общего у всех команд, и пропускаются: значение "
    "обработчику не передаётся, пометка идёт в прогресс и в отчёт"
)


def _ignored_dest(option) -> str:
    """Use a dedicated destination name for ignored flags so they never collide with declared
    parameters.
    """
    return "ignored_" + option.dest


def _add_ignored(parser, spec):
    """Accept and ignore common credential/context flags from `COMMON_KEYS` that a subcommand did
    not declare.

    Instead of failing parsing, ignored flags are listed in a separate help group, excluded
    from handler arguments, logged to progress, and recorded in the report under
    `ignored-keys`.
    """
    declared = {option.name for option in spec.arguments}
    extra = [option for option in commands.COMMON_KEYS if option.name not in declared]
    if not extra:
        return
    group = parser.add_argument_group(IGNORED_KEYS_TITLE, IGNORED_KEYS_HELP)
    for option in extra:
        # Suppress per-flag help since the group description explains them all, while keeping
        # the flags visible in help output.
        kwargs = {"dest": _ignored_dest(option), "default": argparse.SUPPRESS}
        if option.type is bool:
            kwargs["action"] = "store_true"
        else:
            kwargs["metavar"] = option.dest.upper()
        group.add_argument(option.name, **kwargs)


def ignored_keys(args, spec) -> list:
    """Names of common flags passed on the CLI that this command ignores."""
    declared = {option.name for option in spec.arguments}
    return [
        option.name
        for option in commands.COMMON_KEYS
        if option.name not in declared and hasattr(args, _ignored_dest(option))
    ]


def _ignored_note(names: list, command: str) -> str:
    """Emit a progress line listing ignored flag names without their values."""
    if len(names) == 1:
        return f"ключ {names[0]} команде {command} не нужен – принят и пропущен"
    return f"ключи {', '.join(names)} команде {command} не нужны – приняты и пропущены"


def _add_global(parser, *, suppress: bool = False):
    """Options accepted both before and after the subcommand."""
    parser.add_argument(
        "--timeout",
        type=float,
        default=argparse.SUPPRESS if suppress else None,
        help="таймаут обращения к системам, секунды (по умолчанию из профиля)",
    )
    # Suppress stderr progress so callers that merge stdout and stderr still receive clean,
    # parseable JSON.
    parser.add_argument(
        "--quiet",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help=QUIET_HELP,
    )
    # Write the report to a file as a reliable fallback: stream parsing can fail after a
    # side-effecting operation succeeds, whereas the file is written regardless of outcome or
    # how streams are consumed.
    parser.add_argument(
        "--report",
        action=_ReportFlagAction,
        default=argparse.SUPPRESS if suppress else None,
        help=REPORT_HELP,
    )
    # Output format. Both flags write to the same destination so the last flag specified wins
    # (e.g., "--brief --json"). The default belongs to the command: multi-step procedures print
    # a brief summary, while single-step commands output the full report for downstream parsing.
    parser.add_argument(
        "--lang",
        choices=list(i18n.LANGS),
        default=argparse.SUPPRESS if suppress else None,
        help=i18n.t("cli.lang-help"),
    )
    parser.add_argument(
        "--brief",
        dest="output_format",
        action="store_const",
        const="brief",
        default=argparse.SUPPRESS if suppress else None,
        help=_brief_help(),
    )
    parser.add_argument(
        "--json",
        dest="output_format",
        action="store_const",
        const="json",
        default=argparse.SUPPRESS,
        help=_json_help(),
    )


_ROOT_FLAG_NAMES = ("--timeout", "--quiet", "--report", "--lang", "--brief", "--json")
_GLOBAL_VALUE_FLAGS = frozenset({"--timeout", "--report", "--lang"})
_ROOT_BOOL_FLAGS = frozenset({"--quiet", "--brief", "--json", "--version", "-h", "--help"})


def _preceding_unknown_flag(bad_token: str, raw_argv: list[str]) -> str | None:
    """If bad_token immediately follows an unknown option flag before any subcommand, return it."""
    known_root = _GLOBAL_VALUE_FLAGS | _ROOT_BOOL_FLAGS
    for idx, tok in enumerate(raw_argv[:-1]):
        if raw_argv[idx + 1] == bad_token and tok.startswith("-") and "=" not in tok:
            if tok not in known_root:
                return tok
            return None
    return None


def _find_subcommand_tokens(raw_argv: list[str]) -> list[str]:
    """Return up to three leading positional tokens after skipping root options."""
    i = 0
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok in _GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    tokens: list[str] = []
    while i < len(raw_argv) and len(tokens) < 3:
        tok = raw_argv[i]
        if tok.startswith("-"):
            break
        tokens.append(tok)
        i += 1
    return tokens


def _suggest_commands(bad_cmd: str, raw_argv: list[str], cmd_names: list[str]) -> list[str]:
    """Suggest valid subcommand(s) for space-separated words, bare group prefixes, underscores,
    or typos.
    """
    if not cmd_names:
        return []
    cmd_set = set(cmd_names)
    tokens = _find_subcommand_tokens(raw_argv)
    has_bad_head = bool(tokens) and tokens[0].lower() == bad_cmd.lower()
    if has_bad_head:
        if len(tokens) >= 3:
            joined3 = "-".join(tokens[:3]).lower()
            if joined3 in cmd_set:
                return [joined3]
        if len(tokens) >= 2:
            joined2 = "-".join(tokens[:2]).lower()
            if joined2 in cmd_set:
                return [joined2]
            prefix2 = f"{joined2}-"
            matches2 = [name for name in cmd_names if name.startswith(prefix2)]
            if matches2:
                return matches2
    normalized = bad_cmd.strip().lower().replace("_", "-")
    if normalized in cmd_set:
        return [normalized]
    if normalized:
        prefix = f"{normalized}-"
        group_matches = [name for name in cmd_names if name.startswith(prefix)]
        if group_matches:
            if has_bad_head and len(tokens) >= 2:
                for width in (3, 2):
                    if len(tokens) >= width:
                        joined = "-".join(tokens[:width]).lower()
                        close = difflib.get_close_matches(joined, group_matches, n=1, cutoff=0.75)
                        if close:
                            return close
            return group_matches
    matches = difflib.get_close_matches(normalized, cmd_names, n=1, cutoff=0.6)
    return matches[:1]


def _format_argparse_hint(parser: "_SuggestingParser", message: str) -> str:
    """Return a localized did-you-mean line for argparse command or flag errors."""
    state = parser._hint_state
    raw_argv = list(state.get("raw_argv") or ())
    choice_match = re.search(r"invalid choice:\s*'([^']+)'", message)
    if choice_match:
        bad_cmd = choice_match.group(1)
        unknown_flag = _preceding_unknown_flag(bad_cmd, raw_argv)
        if unknown_flag and unknown_flag not in ("--help", "-h", "--version", "-V"):
            flag_hint = commands.suggest_parameter(unknown_flag, _ROOT_FLAG_NAMES)
            if flag_hint:
                return i18n.t("cli.did-you-mean-flag", suggestion=flag_hint)
            return ""
        suggestions = _suggest_commands(bad_cmd, raw_argv, list(state["subparsers"]))
        if len(suggestions) == 1:
            return i18n.t("cli.did-you-mean-command", suggestion=suggestions[0])
        if len(suggestions) > 1:
            prefix = bad_cmd.strip().lower().replace("_", "-")
            return i18n.t(
                "cli.did-you-mean-command-group",
                prefix=prefix,
                suggestions=", ".join(suggestions),
            )
        return ""
    if "unrecognized arguments:" in message:
        tail = message.split("unrecognized arguments:", 1)[1].strip()
        bad_flags = [tok.split("=", 1)[0] for tok in tail.split() if tok.startswith("-")]
        spec = getattr(state.get("namespace"), "spec", None)
        if spec is not None and spec.name in state["option_names"]:
            allowed_flags = state["option_names"][spec.name]
        else:
            allowed_flags = _ROOT_FLAG_NAMES
        for bad_flag in bad_flags:
            if bad_flag in ("--help", "-h", "--version", "-V"):
                continue
            suggestion = commands.suggest_parameter(bad_flag, allowed_flags)
            if suggestion:
                return i18n.t("cli.did-you-mean-flag", suggestion=suggestion)
    return ""


class _SuggestingParser(argparse.ArgumentParser):
    """ArgumentParser that appends localized command and flag suggestions on errors."""

    def __init__(self, *args, _hint_state=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._hint_state = _hint_state if _hint_state is not None else {
            "root": None,
            "raw_argv": None,
            "namespace": None,
            "subparsers": {},
            "option_names": {},
        }

    def parse_known_args(self, args=None, namespace=None):
        state = self._hint_state
        if state.get("root") is self:
            state["raw_argv"] = list(sys.argv[1:] if args is None else args)
            ns = argparse.Namespace() if namespace is None else namespace
            state["namespace"] = ns
            return super().parse_known_args(args, ns)
        return super().parse_known_args(args, namespace)

    def error(self, message: str):
        hint = _format_argparse_hint(self, message)
        if hint:
            message = f"{message}\n{hint}"
        super().error(message)


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser with all core and plugin commands."""
    parser = _SuggestingParser(
        prog="devflowctl",
        description=i18n.t("cli.description"),
    )
    parser._hint_state["root"] = parser
    parser.add_argument("--version", action="version", version=f"devflowctl {__version__}")
    _add_global(parser)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND" if i18n.get_lang() == "en" else "КОМАНДА")
    for spec in commands.specs(include_plugins=True):
        desc = i18n.command_help(spec.name, spec.help)
        child = sub.add_parser(spec.name, help=desc, description=desc, _hint_state=parser._hint_state)
        parser._hint_state["subparsers"][spec.name] = child
        cmd_flags = []
        for option in spec.arguments:
            if option.is_option:
                cmd_flags.append(option.name)
            elif option.cli_alias:
                cmd_flags.append(option.cli_alias)
        cmd_flags.extend(_ROOT_FLAG_NAMES)
        parser._hint_state["option_names"][spec.name] = tuple(dict.fromkeys(cmd_flags))
        aliases_for: dict[str, list] = {}
        for option in spec.arguments:
            if option.alias_of:
                aliases_for.setdefault(option.alias_of, []).append(option)
        for option in spec.arguments:
            if option.alias_of:
                continue
            extras = aliases_for.get(option.dest, ())
            if option.cli_alias:
                _add_aliased_positional(child, option, extras)
            elif option.report_alias:
                _add_report_alias(child, option)
            elif extras:
                group = child.add_mutually_exclusive_group(required=option.required)
                kwargs = _argument_kwargs(option)
                kwargs.pop("required", None)
                opt_names = [option.cli_short, option.name] if getattr(option, "cli_short", "") else [option.name]
                group.add_argument(*opt_names, **kwargs)
                for extra in extras:
                    extra_kwargs = {
                        "dest": option.dest,
                        "type": extra.type,
                        "default": argparse.SUPPRESS,
                        "choices": list(extra.choices) or None,
                        "help": extra.cli_help or extra.help,
                    }
                    if option.multiple or extra.multiple:
                        extra_kwargs["action"] = "append"
                    group.add_argument(extra.name, **extra_kwargs)
            else:
                opt_names = [option.cli_short, option.name] if getattr(option, "cli_short", "") else [option.name]
                child.add_argument(*opt_names, **_argument_kwargs(option))
        _add_ignored(child, spec)
        _add_global(child, suppress=True)
        child.set_defaults(spec=spec)
    return parser


def main(argv=None) -> int:
    """CLI entry point; returns process exit code."""
    reconfigure_streams()
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    chosen_lang = i18n.lang_from_argv(raw_argv)
    if chosen_lang is not None:
        i18n.set_lang(chosen_lang)
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if getattr(args, "lang", None):
        i18n.set_lang(args.lang)
    spec = getattr(args, "spec", None)
    if spec is None:
        parser.print_help(sys.stderr)
        return 1
    quiet = bool(getattr(args, "quiet", False)) or spec.name == "mcp"
    report = str(getattr(args, "report", None) or "")
    form = getattr(args, "output_format", None) or ("brief" if spec.brief else "json")
    progress = None if quiet else Progress(sys.stderr)
    runtime = commands.Runtime(
        surface="cli",
        log=progress.line if progress else None,
        # Use in-place status updates only in an interactive TTY; in files and pipes, emit one
        # line per state change and every five minutes.
        live=progress.live if progress and progress.interactive else None,
        timeout=getattr(args, "timeout", None),
        # Pass the report path to the handler so progress is written incrementally during
        # execution, preserving partial results if the run is interrupted.
        report=report,
    )
    caught = catch_signals()
    try:
        return _run(args, spec, runtime, report=report, form=form, progress=progress)
    finally:
        release_signals(caught)
        # Ensure an interrupted run (Ctrl+C) terminates the in-place status line with a newline.
        if progress:
            progress.close()


def _resolve_report_alias_conflict(args, report: str) -> str:
    """Reject conflicting --report and --out paths on report-alias commands before running."""
    if not hasattr(args, "_out_arg") or not hasattr(args, "_explicit_report"):
        return report
    rep = str(getattr(args, "_explicit_report", None) or "").strip()
    out_arg = str(getattr(args, "_out_arg", None) or "").strip()
    if rep and out_arg and rep != out_arg:
        try:
            same = Path(rep).resolve() == Path(out_arg).resolve()
        except OSError:
            same = False
        if not same:
            raise ConfigError(
                f"указаны два разных пути отчёта: report={rep} и out={out_arg}; оставьте один"
            )
    return rep or out_arg


def _run(args, spec, runtime, *, report: str, form: str, progress=None) -> int:
    """Invoke the handler and print the result in the selected output format.

    Terminate any in-place status line with a newline before printing the result so stdout
    does not append to the same terminal line.
    """
    # An alias of --report shares --report's dest and is absent under its own name in the
    # namespace, so the handler receives its own default and skips file writing. Unspecified
    # repeatable options appear as None and fall back to their declared defaults.
    values = {}
    for option in spec.arguments:
        # CLI aliases share their primary option's dest in argparse, so never read a separate
        # attribute under the alias name (protects against any global/local dest overlap).
        if option.alias_of:
            values[option.dest] = option.value_default
            continue
        value = getattr(args, option.dest, option.value_default)
        values[option.dest] = option.value_default if option.multiple and value is None else value
    # For confluence-attach, --out acts as an alias for --report in regular modes, and specifies
    # the attachment output path in download mode (--download / --download-all).
    raw_download = values.get("download")
    has_download = any(
        str(item).strip()
        for item in (
            raw_download
            if isinstance(raw_download, (list, tuple))
            else ([raw_download] if raw_download else [])
        )
    )
    if spec.name == "confluence-attach" and (has_download or values.get("download_all")):
        out_arg = getattr(args, "_out_arg", None)
        if out_arg is not None:
            values["out"] = out_arg
            report = str(getattr(args, "_explicit_report", None) or "")
            runtime.report = report
    else:
        try:
            report = _resolve_report_alias_conflict(args, report)
            runtime.report = report
        except ConfigError as error:
            if progress:
                progress.close()
            ignored = ignored_keys(args, spec)
            return _fail(_noted({"ok": False, "error": str(error)}, ignored), "", form=form, name=spec.name)
    # Unsupported shared flags are accepted by the parser and noted in both progress output and
    # the report rather than silently dropped. Since --quiet suppresses progress output,
    # recording them in the report ensures background runs still surface ignored flags.
    ignored = ignored_keys(args, spec)
    if ignored:
        runtime.say(_ignored_note(ignored, spec.name))
    try:
        result = commands.invoke(spec, runtime, values)
    except (DevflowError, OSError) as error:
        if progress:
            progress.close()
        payload = {"ok": False, "error": str(error)}
        # Profile warnings also help diagnose failures caused by a stale running process older
        # than the package on disk.
        if runtime.profile_warnings:
            payload["profile-warnings"] = list(runtime.profile_warnings)
        return _fail(_noted(payload, ignored), report, form=form, name=spec.name)
    except KeyboardInterrupt as stop:
        # Multi-step procedures catch cancellation internally and return a resumable report;
        # single-step cancellations propagate here and exit with a reason message instead of a
        # traceback.
        if progress:
            progress.close()
        words = interruption_words(stop)
        payload = {"ok": False, "error": f"команда снята ({words})", "interrupted": words}
        return _fail(_noted(payload, ignored), report, form=form, name=spec.name)
    if progress:
        progress.close()
    # Print raw profile samples directly for easy copying into a file, avoiding escaped newlines
    # in JSON. When --json is explicitly passed, honor it and wrap the sample in the "example"
    # field.
    if result is None:
        return 0
    explicit_json = getattr(args, "output_format", None) == "json"
    if isinstance(result, dict) and result.get("example") and not explicit_json:
        print(result["example"], flush=True)
        return 0
    return _emit(_noted(result, ignored), report, form=form, name=spec.name)


def _noted(payload, ignored: list):
    """Record ignored shared flags in the "ignored-keys" report field when present."""
    if ignored and isinstance(payload, dict):
        payload["ignored-keys"] = list(ignored)
    return payload


if __name__ == "__main__":  # pragma: no cover - Manual module entrypoint
    sys.exit(main())

"""Multi-step Jira workflow transitions with transition screen fields, subtask handling, and
verification.

Advancement follows profile-defined status paths (`[projects.<KEY>.workflow."<workflow>"]`,
`profile.Workflow`), matching transitions by target status and falling back to a single
transition to `done-status` (with `--transition` and `--resolution`) when no workflow is
configured. Ambiguous transitions or non-unique allowed field names (`Walk.choose`) abort with
choices unless disambiguated by `--transition` or profile `values`; transition fields (including
resolution, which Jira only accepts on transition) resolve from CLI flags, existing issue
fields, or `values` (`{issue}`, `{login}`, `{stage}`, `{mr}`), halting with prompts on missing
values and checking `required` for dry-run lookahead. Open subtasks are matched by title prefix
via `close-subtasks` or `wait-subtasks` (`SubtaskWait`, waiting without modifying them) while
other open subtasks halt. Each transition returns 204 and is verified by re-reading the issue,
emitting a warning rather than failing if a workflow post-function clears the resolution.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .errors import ConfigError, Refusal, ServerError
from . import jira
from .httpjson import save_json
from .profile import PLACEHOLDER

#: Issue fields read during transition: status for verification, resolution for confirmation,
#: and issuetype for workflow selection.
READ_FIELDS = ("summary", "status", "issuetype", "resolution")
#: Maximum allowed values shown in a prompt (versions can number in the thousands, newest last).
ALLOWED_SHOWN = 8
#: Maximum transitions per run to guard against cyclic workflows.
MAX_HOPS = 30
#: Wait-only subtasks (`wait-subtasks`): never modified by the command; removed by a user.
HANDS_OFF = "команда их не закрывает и не удаляет"
#: Outcome of a waited subtask: deleted or closed by a user.
GONE_DELETED = "удалена"
GONE_CLOSED = "закрыта"


def given_fields(pairs: str = "", resolution: str = "") -> list:
    """Extract field overrides from CLI flags as [(field name or ID, [values], source)].

    `--resolution` is appended last so it overrides any resolution given in `--fields`.
    """
    order, values = [], {}
    for spec, value in jira.field_pairs(pairs):
        if spec not in values:
            order.append(spec)
            values[spec] = []
        values[spec].append(value)
    given = [(spec, values[spec], "ключ --fields") for spec in order]
    if (resolution or "").strip():
        given.append(("resolution", [resolution.strip()], "ключ --resolution"))
    return given


def pick_transition(items, targets, spec: str = "", *, strict: bool = True) -> tuple:
    """Select a transition to one of targets: (transition, how_chosen, error).

    spec is the --transition option (name or ID). It selects among transitions to the target
    status; a transition to another status is an error rather than silent fallback. Without
    spec, a single transition is auto-selected and multiple ones fail with a list. With
    strict=False, spec applies only when disambiguating multiple transitions;
    single-transition steps ignore it. Returns (None, "", "") if no transition leads to
    targets so the caller can format a contextual error.
    """
    matches = jira.transitions_to(items, targets)
    names = " / ".join(targets)
    wanted = str(spec or "").strip()
    if wanted and (strict or len(matches) != 1):
        named = jira.transitions_named(matches, wanted)
        if len(named) == 1:
            return named[0], "задан ключом --transition", ""
        if len(named) > 1:
            return None, "", (
                f"переходов \"{wanted}\" в статус {names} несколько "
                f"({jira.transition_words(named)}) – назовите номер"
            )
        if strict or matches:
            elsewhere = jira.transitions_named(items, wanted)
            if elsewhere:
                return None, "", (
                    f"переход \"{wanted}\" ведёт не в статус {names}: "
                    f"{jira.transition_words(elsewhere)}"
                )
            return None, "", (
                f"перехода \"{wanted}\" у задачи нет (доступны: "
                + (jira.transition_words(items) or "ни одного") + ")"
            )
    if len(matches) == 1:
        return matches[0], "найден по целевому статусу", ""
    if len(matches) > 1:
        return None, "", (
            f"в статус {names} ведёт несколько переходов ({jira.transition_words(matches)}) – "
            "выберите ключом --transition <имя или номер>"
        )
    return None, "", ""


def missing_card(key: str, meta: dict, target: str, reason: str = "") -> dict:
    """Missing transition field: ID, name, target status, and allowed values."""
    meta = meta or {}
    allowed = [jira.allowed_label(item) for item in meta.get("allowedValues") or [] if isinstance(item, dict)]
    card = {
        "id": key,
        "name": meta.get("name") or key,
        "status": target,
        "allowed": allowed[-ALLOWED_SHOWN:],
        "allowed-total": len(allowed),
    }
    if reason:
        card["reason"] = reason
    return card


def missing_words(missing) -> str:
    """Format missing fields as text: name, ID, and allowed values."""
    parts = []
    for item in missing:
        text = f"\"{item['name']}\" ({item['id']})"
        if item.get("allowed"):
            shown = ", ".join(item["allowed"])
            total = item.get("allowed-total") or len(item["allowed"])
            text += (
                f" – допустимые (последние {len(item['allowed'])} из {total}): {shown}"
                if total > len(item["allowed"]) else f" – допустимые: {shown}"
            )
        if item.get("reason"):
            text += f" – {item['reason']}"
        parts.append(text)
    return "; ".join(parts)


def missing_pairs(missing, given: str = "") -> str:
    """Build --fields option string for retry: prior values plus missing field placeholders.

    Placeholders use angle brackets for user input. Resolution uses --resolution, and fields
    absent from the transition screen cannot be passed via --fields.
    """
    pairs = [piece for piece in str(given or "").split("&") if piece.strip()]
    for item in missing:
        if item["id"] == "resolution" or not item.get("on-screen", True):
            continue
        pair = f"{item['name']}=<значение>"
        if pair not in pairs:
            pairs.append(pair)
    return "&".join(pairs)


def needs_resolution(missing) -> bool:
    """Whether resolution is among the missing fields (passed via --resolution)."""
    return any(item["id"] == "resolution" for item in missing)


def failed_transition_missing(
    reply, screen: dict, target: str, existing=(), *, client=None, issue: str = ""
) -> list:
    """Augment missing transition fields with fields reported in a Jira HTTP 400 response.

    Workflow validators often require fields that transitions.fields marks as required:
    false (for example customfield_10900 / customfield_11300). On HTTP 400, Jira returns
    these field keys in the errors payload; this maps them against the transition screen to
    return the field name, allowed values, and a ready-to-use --fields hint. When a field is
    absent from the transition screen and `client` is provided, falls back to editmeta and
    `/field` to resolve the human-readable field name, allowed values, and edit hint.
    """
    missing = list(existing or ())
    seen = {str(item.get("id") or "") for item in missing}
    data = getattr(reply, "data", None)
    errors = data.get("errors") if isinstance(data, dict) else None
    if not isinstance(errors, dict):
        return missing
    screen = screen or {}
    edit_screen: dict | None = None

    def _edit_screen() -> dict:
        nonlocal edit_screen
        if edit_screen is None:
            if client is not None and issue:
                try:
                    loaded, meta_reply = jira.editmeta(client, issue)
                    edit_screen = loaded if (meta_reply.ok and isinstance(loaded, dict)) else {}
                except Exception:  # noqa: BLE001 - auxiliary lookup must not break transition refusal
                    edit_screen = {}
            else:
                edit_screen = {}
        return edit_screen

    for err_key in errors:
        raw_key = str(err_key or "").strip()
        if not raw_key:
            continue
        key = jira.screen_lookup(screen, raw_key) or raw_key
        if key in seen:
            continue
        meta = screen.get(key) or {}
        if meta:
            card = missing_card(key, meta, target)
        else:
            edit_meta = {}
            edit_fields = _edit_screen()
            if edit_fields:
                edit_key = jira.screen_lookup(edit_fields, raw_key) or raw_key
                edit_meta = edit_fields.get(edit_key) or {}
                if edit_meta:
                    key = edit_key
            if edit_meta:
                field_name = edit_meta.get("name") or key
                can_set = "set" in (edit_meta.get("operations") or [])
                reason = (
                    f"поля нет на экране перехода – задайте его правкой задачи без перехода "
                    f"(--fields \"{field_name}=<значение>\" --apply) либо в интерфейсе Jira"
                    if can_set
                    else "поля нет на экране перехода: заполните его в задаче (интерфейс Jira)"
                )
                card = missing_card(key, edit_meta, target, reason)
            else:
                resolved_name = key
                if client is not None:
                    try:
                        known = jira.resolve_field(client, raw_key)
                        if known:
                            key = str(known.get("id") or key)
                            resolved_name = str(known.get("name") or key)
                    except Exception:  # noqa: BLE001 - auxiliary lookup must not break transition refusal
                        pass
                card = missing_card(
                    key, {"name": resolved_name}, target,
                    "поля нет на экране перехода: заполните его в задаче (интерфейс Jira)",
                )
            card["on-screen"] = False
            if key in seen:
                continue
        missing.append(card)
        seen.add(key)
    return missing


def rerun_keys(missing, given: str = "") -> str:
    """Build retry CLI flags for missing fields: --resolution and --fields.

    Includes the entire `given` --fields string so prior values are preserved. Quotes the
    value so the shell does not interpret angle brackets as redirection.
    """
    keys = []
    pairs = missing_pairs(missing, given)
    if pairs:
        keys.append(f"--fields \"{pairs}\"")
    if needs_resolution(missing):
        keys.append("--resolution \"<номер>\"")
    return " ".join(keys)


def subtask_open(item, closed_statuses) -> bool:
    """Check whether a subtask from `subtasks` is open: status is not closing and category is not
    "done".
    """
    status = ((item or {}).get("fields") or {}).get("status") or {}
    name = str(status.get("name") or "").strip().casefold()
    if name and name in {str(one).strip().casefold() for one in closed_statuses}:
        return False
    return (status.get("statusCategory") or {}).get("key") != "done"


def subtask_card(item) -> dict:
    """Short subtask summary: key, summary, and status."""
    fields = (item or {}).get("fields") or {}
    return {
        "key": (item or {}).get("key"),
        "summary": fields.get("summary"),
        "status": (fields.get("status") or {}).get("name"),
    }


def subtask_words(cards) -> str:
    """Format subtasks as text: WEB-344 "Audit:Subject" (New), ..."""
    return ", ".join(f"{card['key']} \"{card['summary']}\" ({card['status']})" for card in cards)


def starts_with(item, starts) -> bool:
    """Check if a subtask summary starts with any profile prefix (close-subtasks, wait-subtasks).
    """
    summary = str(((item or {}).get("fields") or {}).get("summary") or "")
    wanted = tuple(str(one).strip() for one in starts or ())
    return bool(wanted) and summary.startswith(wanted)


def namesake_words(pick: dict) -> str:
    """Format homonym choice as text: name "Done" matches 1 and 10602 - picked 1 from workflow
    values.
    """
    numbers = [str(one) for one in pick.get("namesakes") or []]
    listed = ", ".join(numbers[:-1]) + f" и {numbers[-1]}" if len(numbers) > 1 else "".join(numbers)
    return (
        f"имя \"{pick.get('name')}\" носят {listed} – взят {pick.get('chosen')} "
        f"из {pick.get('source')}"
    )


def fields_words(shown: dict, picked=None) -> str:
    """Format transition fields for message output: "; Resolution: 1 Done" with homonym choice in
    parentheses.
    """
    parts = []
    for name, value in (shown or {}).items():
        notes = "; ".join(namesake_words(pick) for pick in (picked or {}).get(name) or [])
        parts.append(f"; {name}: {value}" + (f" ({notes})" if notes else ""))
    return "".join(parts)


def sum_failures(first, second) -> dict:
    """Merge polling failure stats from two waits into one report: sum counts, take max streak."""
    first, second = first or {}, second or {}
    total = {
        "total": first.get("total", 0) + second.get("total", 0),
        "max-consecutive": max(first.get("max-consecutive", 0), second.get("max-consecutive", 0)),
    }
    server = first.get("server-errors", 0) + second.get("server-errors", 0)
    if server:
        total["server-errors"] = server
    return total


class SubtaskWait:
    """Wait for workflow subtasks removed or closed manually (profile wait-subtasks).

    The command neither closes nor deletes them: it lists them and waits until none remain
    open (deleted subtasks disappear from `subtasks`, closed ones stay but no longer block).
    Provides the poll step and progress text; the caller runs the loop with timeout and
    error tracking (Walk delegates to `waiter`; task-close uses `taskclose.Closing._poll`).
    """

    def __init__(self, walk, items):
        self.walk = walk
        self.cards = [subtask_card(item) for item in items]
        # Subtask key -> resolution outcome: GONE_DELETED or GONE_CLOSED.
        self.gone = {}

    def refresh(self) -> None:
        """Poll step: re-fetch the issue.

        Maps Jira errors for the poll loop: 5xx raises ServerError (step skipped and
        counted separately), while 401/403/404 raises Refusal to abort immediately.
        Network failures propagate as TransportError.
        """
        data, reply = self.walk.read()
        if not data:
            if reply is None:
                raise Refusal("задача не прочитана")
            text = jira.explain(reply, self.walk.key)
            if reply.status >= 500:
                raise ServerError(text)
            raise Refusal(text)
        self.update()

    def update(self) -> None:
        """Subtask outcomes as of the latest issue read."""
        present = {str(item.get("key")): item for item in self.walk.stored("subtasks") or []}
        for card in self.cards:
            key = str(card["key"])
            if key in self.gone:
                continue
            item = present.get(key)
            if item is None:
                self.gone[key] = GONE_DELETED
            elif not subtask_open(item, self.walk.subtask_targets):
                self.gone[key] = GONE_CLOSED
            else:
                card["status"] = subtask_card(item)["status"]

    def waiting(self) -> bool:
        """Whether any waited subtask is still open."""
        return bool(self.remaining())

    def remaining(self) -> list:
        """Subtasks still blocking the issue."""
        return [card for card in self.cards if str(card["key"]) not in self.gone]

    def gone_words(self) -> str:
        """Format completed wait outcomes: "WEB-344 deleted, WEB-345 closed"."""
        return ", ".join(f"{key} {how}" for key, how in self.gone.items())

    def line(self, spent: str, poll: int) -> str:
        """Progress line: whose subtasks, which ones are waited on, and elapsed time.

        spent is the caller-formatted elapsed time string (e.g. "2 min of 45 min
        elapsed").
        """
        gone = self.gone_words()
        return (
            f"{self.walk.key}: ждем, пока удалят подзадачи процесса "
            f"{subtask_words(self.remaining())} – {HANDS_OFF}"
            + (f"; уже нет: {gone}" if gone else "")
            + f", {spent}, опрос через {poll} с"
        )

    def final(self, spent: str) -> str:
        """Summary line for a completed subtask wait."""
        return f"{self.walk.key}: подзадач процесса больше нет – {self.gone_words()}, {spent}"

    def report(self) -> list:
        """Format subtasks for the report: key, summary, last status, and wait outcome (gone)."""
        return [{**card, "gone": self.gone.get(str(card["key"]))} for card in self.cards]


def render(template: str, context) -> tuple:
    """Resolve profile value with template substitutions: (value, missing_reason).

    context is a callback mapping placeholder name -> (value, empty_reason).
    """
    lacking = []

    def substitute(match):
        value, why = context(match.group(1))
        if not str(value or "").strip():
            lacking.append(f"{{{match.group(1)}}}" + (f": {why}" if why else ""))
            return ""
        return str(value).strip()

    text = PLACEHOLDER.sub(substitute, str(template or ""))
    return text.strip(), "; ".join(lacking)


def status_words(statuses) -> str:
    """Format status chain: "Analysis -> Planned -> In Progress"."""
    return " → ".join(str(name) for name in statuses)


class Walk:
    """Walk an issue through transitions: dry-run plan without --apply, step-by-step with it.

    targets are terminal statuses for the command. flow is a profile.Workflow or None for a
    single transition into targets. blocked_by describes what an irreversible step lacks
    (--force plus --apply; empty when ready). given holds CLI fields (given_fields), fields
    is the raw --fields string for retries, context resolves profile values, and
    subtask_targets are closing subtask statuses (project done-status).

    waiter awaits wait-subtasks via SubtaskWait and returns wait stats (see await_subtasks;
    None stops the step on blocking subtasks). preferred is the workflow whose values
    disambiguate homonym options (choose; defaults to flow, passed by issue-update).
    """

    def __init__(self, client, key: str, *, targets, flow=None, given=(), fields: str = "",
                 transition: str = "", apply: bool = False, blocked_by: str = "", context=None,
                 subtask_targets=(), log=None, waiter=None, preferred=None, skip_off_path=False,
                 transitions_out: str = ""):
        self.client = client
        self.key = key
        self.targets = tuple(targets)
        self.flow = flow
        self.skip_off_path = skip_off_path
        self.preferred = preferred if preferred is not None else flow
        self.given = list(given)
        self.fields = str(fields or "").strip()
        self.subtask_targets = tuple(subtask_targets) or ("Закрыт",)
        # Workflow subtasks closed by this command, included in the report and summary.
        self.closed_subtasks = []
        # Waits for manually handled workflow subtasks, recorded per wave.
        self.waits = []
        self.waiter = waiter
        self.transition = str(transition or "").strip()
        self.apply = bool(apply)
        self.blocked_by = blocked_by or ""
        self.context = context or (lambda name: ("", "подстановку прогон не знает"))
        self.log = log or (lambda message: None)
        self.data = None
        self.read_fields = list(READ_FIELDS)
        if flow:
            # Workflow subtasks blocking the issue; checked before each transition.
            self.read_fields.append("subtasks")
        # CLI fields already sent with a transition; never resent, and any remaining ones are
        # reported at the end of the walk.
        self.used = set()
        self.hops = []
        self.transitions_out = transitions_out
        self.snapshots = []

    # -- read -----------------------------------------------------------------

    def read(self, extra=()) -> tuple:
        """Re-fetch the issue with transition fields plus any extra requested fields."""
        for key in extra:
            if key not in self.read_fields:
                self.read_fields.append(key)
        data, reply = jira.issue(self.client, self.key, fields=",".join(self.read_fields))
        if data:
            self.data = data
        return data, reply

    def stored(self, key: str):
        """Current field value on the issue from the latest read."""
        return ((self.data or {}).get("fields") or {}).get(key)

    def field(self, spec: str, screen: dict) -> tuple:
        """Resolve a profile field by name or ID: (field_id, field_name).

        Checks the transition screen first; fields absent from the screen are looked up
        in the server field catalog (fetched once per run).
        """
        key = jira.screen_lookup(screen, spec)
        if key:
            return key, (screen.get(key) or {}).get("name") or key
        found = jira.resolve_field(self.client, spec)
        return str(found.get("id")), found.get("name") or str(found.get("id"))

    def default_for(self, key: str, name: str, flow=None) -> str | None:
        """Look up a field value in profile `values` by ID or name; None if absent.

        flow selects which workflow to query (defaults to the walk's workflow).
        """
        source = flow if flow is not None else self.flow
        values = (source.values if source else {}) or {}
        for spec, template in values.items():
            text = str(spec).strip()
            if text == key or text.casefold() == str(name or "").strip().casefold():
                return template
        return None

    def choose(self, meta: dict, key: str, values) -> tuple:
        """Resolve a CLI field value against the screen: (payload, display_name, error,
        homonym_pick).

        Validates against allowed values via jira.field_choice. When multiple options
        share a name (e.g. "Done" having IDs 1 and 10602), `preferred` workflow values
        disambiguate by ID (only options present on the screen can match). If the
        profile lacks a matching ID, returns an error listing the candidate IDs.
        """
        meta = meta or {}
        name = meta.get("name") or key
        given = jira.expand_array_values(
            meta,
            values,
            match_fn=lambda one: bool(jira.allowed_match(meta, one)),
        )
        chosen, picks, hint = [], [], ""
        for one in given:
            found = jira.allowed_match(meta, one)
            if len(found) < 2:
                chosen.append(one)
                continue
            number, why = self.namesake(key, name, found)
            if not number:
                chosen.append(one)
                hint = hint or why
                continue
            chosen.append(number)
            picks.append({
                # Use the screen's canonical field name rather than the raw CLI input.
                "name": str(found[0].get("value") or found[0].get("name") or one),
                "namesakes": [str(item.get("id")) for item in found],
                "chosen": number,
                "source": f"values процесса \"{self.preferred.name}\"",
            })
        sent, text, refusal = jira.field_choice(meta, chosen)
        if refusal and hint:
            refusal = f"{refusal}; {hint}"
        return sent, text, refusal, picks

    def namesake(self, key: str, name: str, found) -> tuple:
        """Pick an ID among homonyms using profile values: (option_id, failure_reason).

        An empty ID with no reason means the issue has no configured workflow.
        """
        if not self.preferred:
            return "", ""
        where = f"values процесса \"{self.preferred.name}\" профиля"
        template = self.default_for(key, name, self.preferred)
        if template is None:
            return "", (
                f"значения поля \"{name}\" в {where} нет – по нему команда выбрала бы сама"
            )
        value, lacking = render(template, self.context)
        if lacking:
            return "", f"значение \"{template}\" из {where} не собрать: {lacking}"
        if len([item for item in found if str(item.get("id")) == value]) != 1:
            return "", f"значение \"{value}\" из {where} не из их числа"
        return value, ""

    # -- path -----------------------------------------------------------------

    def finished(self, status: str) -> bool:
        """Whether the issue is done for this command: status is in targets or past them.

        Handles --done-status pointing to an intermediate workflow step when the issue
        has already progressed beyond it.
        """
        wanted = str(status or "").strip().casefold()
        if any(wanted == str(name).strip().casefold() for name in self.targets):
            return True
        if not self.flow:
            return False
        index = self.flow.position(status)
        ends = [self.flow.position(name) for name in self.targets]
        ends = [end for end in ends if end >= 0]
        return index >= 0 and bool(ends) and index > min(ends)

    def next_targets(self, status: str):
        """Next target statuses from the current one: (next,) on a workflow, targets without one,
        or None if off-path.
        """
        if not self.flow:
            return self.targets
        index = self.flow.position(status)
        if index < 0 or index + 1 >= len(self.flow.path):
            return None
        return (self.flow.path[index + 1],)

    def planned(self, status: str) -> list:
        """Statuses the issue will traverse from current to target."""
        if not self.flow:
            return [status, " / ".join(self.targets)]
        index = self.flow.position(status)
        if index < 0:
            return []
        ends = [self.flow.position(name) for name in self.targets if self.flow.position(name) >= 0]
        end = min((end for end in ends if end > index), default=len(self.flow.path) - 1)
        return list(self.flow.path[index:end + 1])

    # -- transition fields ----------------------------------------------------

    def prepare(self, chosen) -> dict:
        """Compute fields to send with a transition and any missing requirements.

        CLI fields present on the screen are sent once per walk; fields absent from a
        single transition's screen fail instead of being silently dropped, while on a
        multi-step path they wait for later screens. Required profile fields empty on
        the issue are auto-filled from profile values or flagged as missing. Homonym
        options resolved via `choose` are recorded in `picked`.
        """
        screen = chosen.get("fields") or {}
        target = (chosen.get("to") or {}).get("name") or ""
        send, shown, labels, picked = {}, {}, {}, {}
        for spec, values, source in self.given:
            key = jira.screen_lookup(screen, spec)
            if not key:
                if self.flow:
                    continue
                return {"refusal": (
                    f"у перехода {chosen.get('id')} \"{chosen.get('name')}\" на экране нет поля "
                    f"\"{spec}\" ({source}): "
                    + (
                        "поля экрана – " + ", ".join(jira.screen_names(screen))
                        if screen else "экрана у перехода нет вовсе"
                    )
                )}
            if spec in self.used:
                continue
            sent, text, refusal, picks = self.choose(screen[key], key, values)
            if refusal:
                return {"refusal": refusal}
            self.used.add(spec)
            send[key] = sent
            shown[screen[key].get("name") or key] = text
            labels[key] = text
            if picks:
                picked[screen[key].get("name") or key] = picks
        need = [key for key, meta in screen.items() if (meta or {}).get("required")]
        names = {}
        for spec in (self.flow.required_for(target) if self.flow else ()):
            try:
                key, name = self.field(spec, screen)
            except ConfigError as error:
                return {"refusal": f"поле профиля \"{spec}\" для статуса \"{target}\": {error}"}
            names[key] = name
            if key not in need:
                need.append(key)
        # Skip checking the issue for a field already supplied via CLI for this transition.
        unread = [key for key in need if key not in send and key not in self.read_fields]
        if unread:
            self.read(unread)
        missing = []
        for key in need:
            if key in send or not jira.is_empty(self.stored(key)):
                continue
            meta = screen.get(key) or {}
            name = meta.get("name") or names.get(key) or key
            if not meta:
                # Cannot be sent with the transition: the validator expects it on the issue
                # itself.
                card = missing_card(
                    key, {"name": name}, target,
                    "поля нет на экране перехода: заполните его в задаче (интерфейс Jira)",
                )
                card["on-screen"] = False
                missing.append(card)
                continue
            template = self.default_for(key, name)
            if template is None:
                missing.append(missing_card(key, {**meta, "name": name}, target))
                continue
            value, lacking = render(template, self.context)
            if lacking:
                missing.append(missing_card(
                    key, {**meta, "name": name}, target,
                    f"значение профиля \"{template}\" не собрать: {lacking}",
                ))
                continue
            sent, text, refusal = jira.field_choice(meta, [value])
            if refusal:
                return {"refusal": f"значение профиля для поля \"{name}\": {refusal}"}
            send[key] = sent
            shown[name] = text
            labels[key] = text
        return {
            "send": send, "shown": shown, "labels": labels, "missing": missing, "picked": picked,
        }

    # -- run ------------------------------------------------------------------

    def run(self) -> dict:
        data, reply = self.read()
        if not data:
            return {
                "status": "blocked",
                "message": jira.explain(reply, self.key) if reply else "задача не прочитана",
            }
        start = jira.status_name(data)
        result = {"issue": jira.issue_card(data), "done-status": list(self.targets)}
        if self.flow:
            result["workflow"] = self.flow.name
            result["path"] = self.planned(start)
        if self.finished(start):
            beyond = not any(
                start.strip().casefold() == str(name).strip().casefold() for name in self.targets
            )
            return {
                **result,
                "status": "skip",
                "message": (
                    f"задача уже дальше по пути: статус \"{start}\" после "
                    + " / ".join(self.targets)
                    if beyond else f"задача уже в статусе \"{start}\""
                ),
            }
        if self.skip_off_path and self.flow and start and self.flow.position(start) < 0:
            note = "Дальше задача ведется вручную"
            return {
                **result, "status": "skip", "message": self.off_path(start, note=note), "warning": note,
            }
        for _ in range(MAX_HOPS):
            result["issue"] = jira.issue_card(self.data)
            status = jira.status_name(self.data)
            if self.finished(status):
                return self.done(result)
            targets = self.next_targets(status)
            if targets is None:
                return {**result, "status": "blocked", "message": self.off_path(status)}
            outcome = self.hop(result, status, targets)
            if outcome is not None:
                if self.data:
                    outcome["issue"] = jira.issue_card(self.data)
                return outcome
        return {
            **result,
            "status": "failed",
            "message": f"за {MAX_HOPS} переходов задача не дошла до статуса "
            + " / ".join(self.targets) + ": " + self.walked(),
        }

    def save_transition_response(self, result: dict, issue: dict, reply, chosen) -> dict | None:
        """Capture the full Jira response before transitioning, or return the stop reason."""
        if not self.transitions_out or not reply.ok or reply.data is None:
            return None
        key = issue["key"]
        fields = issue.get("fields") or {}
        issue_type = fields.get("issuetype") or {}
        status = fields.get("status") or {}
        number = (chosen or {}).get("id")
        label = re.sub(r"[^a-zA-Z0-9_-]", "_", f"{key}-{number or 'available'}")
        path = Path(self.transitions_out) / f"{label}-{uuid4().hex}.json"
        snapshot = {
            "captured-at": datetime.now(timezone.utc).isoformat(),
            "issue": key,
            "issue-type": {"id": issue_type.get("id"), "name": issue_type.get("name")},
            "source-status": {"id": status.get("id"), "name": status.get("name")},
            "transition-id": number,
            "response": reply.data,
        }
        try:
            temporary = Path(save_json(str(path.with_suffix(".tmp")), snapshot))
            saved = str(temporary.replace(path.resolve()))
        except OSError as exc:
            return {
                **result,
                "status": "blocked",
                "message": self.walked(f"не удалось сохранить transitions.fields для {key} в {path}: {exc}"),
            }
        self.snapshots.append(saved)
        self.log(f"{key}: transitions.fields сохранены в {saved}")
        return None

    def hop(self, result: dict, status: str, targets) -> dict | None:
        """Execute one workflow step; returns None to continue or a step result to stop."""
        items, treply = jira.transitions(self.client, self.key, fields=True)
        result["transitions-available"] = [jira.transition_card(item) for item in items]
        chosen, how, refusal = pick_transition(
            items, targets, self.transition, strict=self.flow is None
        )
        stop = self.save_transition_response(result, self.data, treply, chosen)
        if stop is not None:
            return stop
        if refusal:
            return {**result, "status": "blocked", "message": self.walked(refusal)}
        if not chosen:
            return {
                **result,
                "status": "blocked",
                "message": self.walked(
                    "у задачи нет перехода в статус " + " / ".join(targets) + " "
                    + (
                        f"(доступны: {jira.transition_words(items)})"
                        if items else f"(список переходов не прочитан: HTTP {treply.status})"
                    )
                    + ("" if self.flow else self.no_path_hint())
                ),
            }
        transition = chosen.get("id")
        target = (chosen.get("to") or {}).get("name") or targets[0]
        result["transition"] = jira.transition_card(chosen)
        result["transition-chosen"] = how
        # CLI fields sent before this step; if skipped (status changed while waiting on
        # subtasks), they carry over to the next transition.
        used = set(self.used)
        prepared = self.prepare(chosen)
        if prepared.get("refusal"):
            return {**result, "status": "blocked", "message": self.walked(prepared["refusal"])}
        if prepared["shown"]:
            result["fields"] = prepared["shown"]
        if prepared["missing"]:
            return self.question(
                result, prepared["missing"],
                f"переходу {transition} \"{chosen.get('name')}\" в \"{target}\" не хватает "
                f"полей: {missing_words(prepared['missing'])}. Экран перехода или профиль "
                "отмечают их обязательными, а в задаче они пусты: значения выбирает "
                "человек, команда их не угадывает",
            )
        words = fields_words(prepared["shown"], prepared["picked"])
        if not self.apply or self.blocked_by:
            self.note_picked(result, prepared["picked"])
            return self.plan(result, status, chosen, target, words)

        stop = self.subtasks(result)
        if self.data:
            result["issue"] = jira.issue_card(self.data)
        if stop is not None:
            return stop
        now = jira.status_name(self.data)
        if now.strip().casefold() != str(status).strip().casefold():
            # Issue was transitioned in Jira UI while waiting on subtasks; resume from new
            # status.
            self.used = used
            for stale in ("transition", "transition-chosen", "fields"):
                result.pop(stale, None)
            self.log(f"статус {self.key} сменился за время ожидания: \"{status}\" -> \"{now}\"")
            return None
        self.log(f"перевод {self.key} переходом {transition} в \"{target}\"")
        moved = jira.do_transition(self.client, self.key, transition, fields=prepared["send"] or None)
        if not moved.ok:
            extra_missing = failed_transition_missing(
                moved, chosen.get("fields") or {}, target, client=self.client, issue=self.key,
            )
            open_subs = [
                subtask_card(item)
                for item in (self.stored("subtasks") or [])
                if subtask_open(item, self.subtask_targets)
            ]
            fail = {**result, "status": "failed"}
            note = jira.explain(moved, self.key)
            if extra_missing:
                fail["missing-fields"] = extra_missing
                fail["rerun-fields"] = missing_pairs(extra_missing, self.fields)
                fail["rerun-resolution"] = needs_resolution(extra_missing)
                keys_hint = rerun_keys(extra_missing, self.fields)
                note += "; обязательные поля перехода: " + missing_words(extra_missing)
                if keys_hint:
                    note += f" – повторить со значениями: {keys_hint}"
            if open_subs:
                fail["subtasks-open"] = open_subs
                note += "; открытые подзадачи: " + subtask_words(open_subs)
            fail["message"] = self.walked(note)
            return fail
        # Record irreversible step immediately before post-checks (same as merge).
        self.log(f"переход {transition} выполнен, статус перечитывается")
        # Verify transition: Jira returns an empty body, so re-fetch to read the new status.
        after, _ = self.read()
        card_after = jira.issue_card(after)
        result["issue"] = card_after
        hop = {
            "from": status,
            "to": card_after.get("status"),
            "transition": jira.transition_card(chosen),
        }
        if prepared["shown"]:
            hop["fields"] = prepared["shown"]
        if prepared["picked"]:
            hop["picked"] = prepared["picked"]
            self.note_picked(result, prepared["picked"])
        self.hops.append(hop)
        result["hops"] = self.hops
        if str(card_after.get("status") or "").strip().casefold() != str(target).strip().casefold():
            return {
                **result,
                "status": "failed",
                "message": self.walked(
                    f"переход {transition} выполнен, но статус задачи – "
                    f"\"{card_after.get('status')}\", а ожидался \"{target}\""
                ),
            }
        self.resolution_check(result, prepared, transition, after)
        return None

    @staticmethod
    def note_picked(result: dict, picked: dict) -> None:
        """Record homonym resolutions in the report's `picked` field (field name and chosen ID).

        Only transitions actually executed or planned are recorded; skipped transitions
        leave no entry.
        """
        if picked:
            result["picked"] = {**(result.get("picked") or {}), **picked}

    def question(self, result: dict, missing, text: str) -> dict:
        """Stop and prompt: which fields are required and a rerun command with placeholders.

        The rerun preserves existing flags and builds a full --fields value: previously
        supplied fields plus angle-bracket placeholders for missing ones (rerun-fields),
        and --resolution for resolution. Callers that know their own rerun command
        substitute these flags themselves.
        """
        return {
            **result,
            "status": "blocked",
            "missing-fields": list(missing),
            "rerun-fields": missing_pairs(missing, self.fields),
            "rerun-resolution": needs_resolution(missing),
            "needs": ("--apply --force " + rerun_keys(missing, self.fields)).strip(),
            "message": self.walked(text),
        }

    def plan(self, result: dict, status: str, chosen, target: str, words: str) -> dict:
        """Dry run (or run without --force): first transition, path forecast, and subtasks.

        words - human-readable field names for the first transition (fields_words).
        """
        if self.flow:
            stop = self.subtasks(result)
            if stop is not None:
                return stop
            lacking, notes = self.forecast(status, target)
            if notes:
                result["forecast-notes"] = notes
            if lacking:
                return self.question(
                    result, lacking,
                    self.plan_words(status, chosen, target) + words
                    + f". Дальше по пути не хватит полей: {missing_words(lacking)}. Профиль "
                    "отмечает их обязательными, а в задаче они пусты: значения выбирает "
                    "человек – назовите их сразу, и прогон с --apply --force пройдёт весь путь",
                )
        planned_closing = result.get("subtasks-to-close") or []
        closing_words = (
            "; закрыть подзадачи процесса: " + ", ".join(item["key"] for item in planned_closing)
            if planned_closing else ""
        )
        planned_waiting = result.get("subtasks-to-wait") or []
        waiting_words = (
            "; дождаться, пока удалят подзадачи процесса: "
            + ", ".join(item["key"] for item in planned_waiting) + f" ({HANDS_OFF})"
            if planned_waiting else ""
        )
        return {
            **result,
            # Under --apply, a failure due to a missing flag stops as blocked rather than
            # returning a plan: no work was done, and the exit code must reflect that.
            "status": "blocked" if self.blocked_by else "planned",
            # Only flags block this step, so the hint substitutes them directly into the
            # runnable command.
            "needs": "--apply --force",
            "message": self.plan_words(status, chosen, target) + words + closing_words
            + waiting_words + (f". {self.blocked_by}" if self.blocked_by else ""),
        }

    def forecast(self, status: str, first: str) -> tuple:
        """Predict what will be missing further along the path: ([missing fields], [notes]).

        Jira does not expose a downstream transition screen until the issue enters its
        source status, so this forecasts from the profile's required entries: a field is
        satisfied if it is already populated, provided via a flag, or built from values;
        otherwise prompt. The first transition is checked against its live screen
        separately.
        """
        route = self.planned(status)
        later = route[route.index(first) + 1:] if first in route else []
        wanted, notes, seen = [], [], set()
        for name in later:
            for spec in self.flow.required_for(name):
                try:
                    key, title = self.field(spec, {})
                except ConfigError as error:
                    notes.append(f"поле профиля \"{spec}\" для статуса \"{name}\" не проверено: {error}")
                    continue
                if key not in seen:
                    seen.add(key)
                    wanted.append((name, key, title))
        unread = [key for _name, key, _title in wanted if key not in self.read_fields]
        if unread:
            self.read(unread)
        lacking = []
        for name, key, title in wanted:
            if not jira.is_empty(self.stored(key)):
                continue
            named = {key.casefold(), str(title).casefold()}
            if any(str(given).strip().casefold() in named for given, _v, _s in self.given):
                continue
            template = self.default_for(key, title)
            if template is None:
                lacking.append(
                    missing_card(key, {"name": title}, name, f"понадобится на пути в \"{name}\"")
                )
                continue
            _value, missing = render(template, self.context)
            if missing:
                lacking.append(missing_card(
                    key, {"name": title}, name,
                    f"значение профиля \"{template}\" не собрать: {missing}",
                ))
        return lacking, notes

    def subtasks(self, result: dict, *, final: bool = False) -> dict | None:
        """Handle open subtasks: close or wait for workflow ones, prompt on others.

        Workflow subtasks are created on status entry and block advancement while open.
        Profile prefixes decide handling: close-subtasks closes them (close_subtask),
        while wait-subtasks leaves them alone and waits for a human to delete them
        (await_subtasks). Without --apply, both are only listed in the plan. Any other
        open subtask stops execution for its assignee to handle. After the final
        transition (final), subtasks no longer block: unrelated ones become a warning,
        expected ones are reported via subtasks-left without waiting. Returns None when
        clear to proceed.
        """
        if not self.flow:
            return None
        items = self.stored("subtasks") or []
        opened = [item for item in items if subtask_open(item, self.subtask_targets)]
        mine = [item for item in opened if starts_with(item, self.flow.close_subtasks)]
        awaited = [item for item in opened if starts_with(item, self.flow.wait_subtasks)]
        foreign = [item for item in opened if item not in mine and item not in awaited]
        if foreign:
            cards = [subtask_card(item) for item in foreign]
            result["subtasks-open"] = cards
            words = subtask_words(cards)
            if final:
                result["warning"] = self.join_warning(
                    result.get("warning"), f"у задачи открыты подзадачи: {words}"
                )
            else:
                return {
                    **result,
                    "status": "blocked",
                    "message": self.walked(
                        f"у задачи открыты подзадачи: {words}. Процесс не пустит задачу дальше, "
                        "пока они открыты, а закрывать их – решение не команды: их ведут "
                        "исполнители. Подзадачи, которые процесс заводит сам, профиль называет "
                        "началами тем в секции процесса: close-subtasks – команда закрывает их "
                        "сама, wait-subtasks – ждет, пока их удалит человек"
                    ),
                }
        if final and awaited:
            # No further transitions remain: subtasks block nothing, so no need to wait.
            result["subtasks-left"] = [subtask_card(item) for item in awaited]
            awaited = []
        if not mine and not awaited:
            return None
        if not self.apply or self.blocked_by:
            if mine:
                result["subtasks-to-close"] = [subtask_card(item) for item in mine]
            if awaited:
                result["subtasks-to-wait"] = [subtask_card(item) for item in awaited]
            return None
        for item in mine:
            stop = self.close_subtask(result, item)
            if stop is not None:
                return stop
        if awaited:
            # Waiting re-reads the issue itself, so the latest snapshot is taken after subtasks
            # clear.
            return self.await_subtasks(result, awaited)
        # Re-read the parent issue so its subtasks field reflects the closed subtasks.
        self.read()
        return None

    def await_subtasks(self, result: dict, items) -> dict | None:
        """Wait until workflow subtasks are gone, i.e., deleted by a human (wait-subtasks).

        Does not close or delete them; reports them and polls via the caller's waiter
        loop until its limit (subtasks closed by a human also stop blocking). The waiter
        returns metrics: wait-outcome, waited, ticks, slept, limit (seconds),
        poll-failures, exhausted, network (network failure), and again (how to resume
        waiting). On timeout or Jira error, stops without transitioning (timeout or
        blocked) and lists what remains. Each wait appends an entry to subtasks-waits;
        returns None when clear.
        """
        watch = SubtaskWait(self, items)
        if self.waiter is None:
            return {
                **result,
                "status": "blocked",
                "subtasks-open": watch.cards,
                "message": self.walked(
                    f"у задачи открыты подзадачи процесса: {subtask_words(watch.cards)}. Их "
                    f"удаляет человек, а {HANDS_OFF}: удалите их в Jira и повторите шаг"
                ),
            }
        try:
            measure = self.waiter(watch)
        except Refusal as error:
            self.record_wait(result, watch, {})
            return {
                **result,
                "status": "blocked",
                "message": self.walked(
                    f"подзадачи процесса не дождались: задача не перечитана – {error}"
                ),
            }
        self.record_wait(result, watch, measure)
        if not watch.waiting():
            return None
        left = subtask_words(watch.remaining())
        if measure.get("exhausted"):
            why = f"сеть недоступна, {measure.get('network')}"
        else:
            slept = int(measure.get("slept") or 0)
            why = f"за {measure.get('limit', 0)} с" + (
                f" (сон машины {slept} с не считается)" if slept else ""
            )
        again = measure.get("again") or ""
        return {
            **result,
            "status": "timeout",
            "message": self.walked(
                f"подзадачи процесса не исчезли ({why}): {left}. Их удаляет человек, а "
                f"{HANDS_OFF} – удалите их в Jira" + (f"; {again}" if again else "")
            ),
        }

    def record_wait(self, result: dict, watch, measure: dict) -> None:
        """Record subtask wait details in the report: subtasks, outcome, and elapsed time."""
        kept = ("wait-outcome", "waited", "ticks", "slept", "limit")
        wave = {"subtasks": watch.report(), **{key: measure[key] for key in kept if key in measure}}
        self.waits.append(wave)
        result["subtasks-waits"] = self.waits
        if measure.get("poll-failures"):
            result["poll-failures"] = sum_failures(result.get("poll-failures"), measure["poll-failures"])

    def awaited_keys(self, how: str) -> list:
        """Group waited subtask keys by how they cleared (GONE_*)."""
        return [
            card["key"] for wave in self.waits for card in wave["subtasks"] if card.get("gone") == how
        ]

    def close_subtask(self, result: dict, item) -> dict | None:
        """Close a workflow subtask by transitioning it to its closing status and verify by
        re-reading.
        """
        card = subtask_card(item)
        key = card["key"]
        items, reply = jira.transitions(self.client, key, fields=True)
        chosen, _how, refusal = pick_transition(items, self.subtask_targets)
        stop = self.save_transition_response(result, item, reply, chosen)
        if stop is not None:
            return stop
        if refusal or not chosen:
            return {
                **result,
                "status": "blocked",
                "message": self.walked(
                    f"подзадачу {key} \"{card['summary']}\" не закрыть: "
                    + (refusal or (
                        "нет перехода в статус " + " / ".join(self.subtask_targets) + " "
                        + (
                            f"(доступны: {jira.transition_words(items)})"
                            if items else f"(список переходов не прочитан: HTTP {reply.status})"
                        )
                    ))
                ),
            }
        screen = chosen.get("fields") or {}
        needed = [
            (meta or {}).get("name") or name for name, meta in screen.items()
            if (meta or {}).get("required")
        ]
        if needed:
            return {
                **result,
                "status": "blocked",
                "message": self.walked(
                    f"подзадачу {key} не закрыть без полей экрана перехода {chosen.get('id')}: "
                    + ", ".join(needed) + " – их заполняет человек"
                ),
            }
        self.log(f"закрытие подзадачи {key} переходом {chosen.get('id')}")
        moved = jira.do_transition(self.client, key, chosen.get("id"))
        if not moved.ok:
            return {
                **result,
                "status": "failed",
                "message": self.walked(f"подзадача {key} не закрыта: {jira.explain(moved, key)}"),
            }
        after, _ = jira.issue(self.client, key, fields="summary,status")
        status = jira.status_name(after)
        if not jira.is_done(after, self.subtask_targets):
            return {
                **result,
                "status": "failed",
                "message": self.walked(
                    f"переход {chosen.get('id')} подзадачи {key} выполнен, но её статус – "
                    f"\"{status}\", а ожидался " + " / ".join(self.subtask_targets)
                ),
            }
        self.closed_subtasks.append({**card, "status": status, "transition": chosen.get("id")})
        result["subtasks-closed"] = self.closed_subtasks
        return None

    def done(self, result: dict) -> dict:
        """Result of a completed path: final status, transition chain, and warnings."""
        if self.apply and not self.blocked_by:
            # The workflow also creates subtasks upon entering the final status on the path.
            stop = self.subtasks(result, final=True)
            if self.data:
                result["issue"] = jira.issue_card(self.data)
            if stop is not None:
                return stop
        if self.data:
            result["issue"] = jira.issue_card(self.data)
        status = jira.status_name(self.data)
        message = f"задача переведена в \"{status}\""
        if len(self.hops) > 1:
            message += (
                ": " + status_words([self.hops[0]["from"]] + [hop["to"] for hop in self.hops])
                + " (переходы " + ", ".join(str(hop["transition"]["id"]) for hop in self.hops) + ")"
            )
        fields = "".join(
            fields_words(hop.get("fields"), hop.get("picked")) for hop in self.hops
        )
        if fields:
            message += fields
        if self.closed_subtasks:
            message += "; закрыты подзадачи процесса: " + ", ".join(
                item["key"] for item in self.closed_subtasks
            )
        deleted, closed = self.awaited_keys(GONE_DELETED), self.awaited_keys(GONE_CLOSED)
        if deleted:
            message += "; дождались удаления подзадач процесса: " + ", ".join(deleted)
        if closed:
            message += "; подзадачи процесса закрыл человек: " + ", ".join(closed)
        if result.get("subtasks-left"):
            message += (
                "; открыты подзадачи процесса, их удаляет человек: "
                + ", ".join(card["key"] for card in result["subtasks-left"])
            )
        unused = [spec for spec, _values, _source in self.given if spec not in self.used]
        if unused and self.flow:
            result["fields-unused"] = unused
            result["warning"] = self.join_warning(
                result.get("warning"),
                "поля из ключей не понадобились – их нет на экранах пройденных переходов: "
                + ", ".join(unused),
            )
        if result.get("warning"):
            message += f". ВНИМАНИЕ: {result['warning']}"
        return {**result, "status": "ok", "message": message}

    # -- words ------------------------------------------------------------------

    def walked(self, text: str = "") -> str:
        """Build a message including progress so far, so a mid-path stop does not hide completed
        transitions.
        """
        if not self.hops:
            return text
        done = status_words([self.hops[0]["from"]] + [hop["to"] for hop in self.hops])
        return f"задача проведена {done}" + (f"; дальше: {text}" if text else "")

    def plan_words(self, status: str, chosen, target: str) -> str:
        """Dry-run plan: full transition path and the first transition."""
        first = f"переходом {chosen.get('id')} \"{chosen.get('name')}\""
        if not self.flow:
            return f"перевести задачу из \"{status}\" в \"{target}\" {first}"
        route = self.planned(status)
        return (
            f"провести задачу по процессу \"{self.flow.name}\": {status_words(route)}; "
            f"первый переход – {chosen.get('id')} \"{chosen.get('name')}\" в \"{target}\""
        )

    def off_path(self, status: str, *, note: str = "") -> str:
        """Issue status is not on the workflow path."""
        lead = (
            f"статус задачи \"{status}\" не на пути процесса \"{self.flow.name}\" "
            f"({status_words(self.flow.path)})"
        )
        if note:
            return f"{lead}. {note}"
        return self.walked(
            f"{lead}: куда вести её отсюда, команда не знает – "
            "переведите её в статус пути в интерфейсе Jira или командой issue-update "
            "--status либо допишите путь в профиль"
        )

    @staticmethod
    def no_path_hint() -> str:
        """Hint when no closing transition exists and no workflow path is configured in the
        profile.
        """
        return (
            ". Путь задачи до закрытия описывается в профиле секцией "
            "[projects.<КЛЮЧ>.workflow.\"<процесс>\"] (types, path) – тогда шаг проведёт её "
            "по цепочке статусов; до тех пор – по статусу за вызов командой issue-update --status"
        )

    @staticmethod
    def join_warning(first, second: str) -> str:
        return f"{first}; {second}" if first else second

    def resolution_check(self, result: dict, prepared: dict, transition, after) -> None:
        """Check whether the submitted resolution persisted by comparing re-read vs. sent values.

        Legacy workflow transition 171 "Закрыть" clears the resolution via post-function
        ("Готово -> None" in issue history). This emits a warning rather than a failure:
        the target status is reached, and fixing the post-function is up to a Jira
        admin.
        """
        sent = (prepared.get("send") or {}).get("resolution")
        if not isinstance(sent, dict):
            return
        stored = jira.resolution_card(after)
        kept = bool(stored) and str(stored.get("id")) == str(sent.get("id"))
        named = (prepared.get("labels") or {}).get("resolution") or str(sent.get("id"))
        result["resolution"] = {
            "sent": named,
            "stored": f"{stored.get('id')} {stored.get('name')}" if stored else None,
            "kept": kept,
        }
        if not kept:
            result["warning"] = self.join_warning(
                result.get("warning"),
                f"решение {named} не сохранилось после перехода {transition}: в задаче "
                + (f"решение {stored.get('id')} {stored.get('name')}" if stored else "решения нет")
                + " – его сбрасывает сам процесс (постфункция перехода); это настройка процесса "
                "у администратора Jira, команда её не лечит",
            )


__all__ = [
    "ALLOWED_SHOWN",
    "GONE_CLOSED",
    "GONE_DELETED",
    "HANDS_OFF",
    "MAX_HOPS",
    "READ_FIELDS",
    "SubtaskWait",
    "Walk",
    "failed_transition_missing",
    "fields_words",
    "given_fields",
    "missing_card",
    "missing_pairs",
    "missing_words",
    "namesake_words",
    "needs_resolution",
    "pick_transition",
    "render",
    "rerun_keys",
    "starts_with",
    "status_words",
    "subtask_card",
    "subtask_open",
    "subtask_words",
    "sum_failures",
]

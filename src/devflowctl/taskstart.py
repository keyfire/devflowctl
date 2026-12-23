"""Start of the workflow (paired with `taskclose`): create a Jira issue and its project document,
running as dry-run by default, verifying every step by re-reading, requiring `--force` with
`--apply` for irreversible actions, and reading environment details from the profile. Issue
types are matched by `--type` against unfiltered `/issue/createmeta` (disambiguating duplicate
names via `--type-id` or the profile, and rejecting any `--type-id` that does not match
`--type`), while fields are resolved by profile role, arbitrary `"name=value&name=value"` pairs
in `--fields` (repeated keys form lists), and separate `PUT /issue/<key>/assignee` calls when
assignee is off-screen. Pre-flight checks combine schema `required` flags with profile
`required-fields` (fetching fields for the target type only, failing if `--stage` is off-screen,
and suggesting `--fields` on server 400s), while the parent page is resolved via `[stages]`
using the last non-closed stage (`disabled` for checkboxes, `released` or `archived` for
versions, or the last entry), reported in `stage-candidates` and `stage-source`. Template pages
require `--force` to publish unedited instead of the `--out` draft / `--file` publish flow, and
existing pages with the same title in the space are reused rather than duplicated.
"""

from __future__ import annotations

from datetime import date
import difflib
from pathlib import Path
import re

from .errors import ConfigError, TransportError

from . import confluence, i18n, jira, jiramarkup, pdoc, workflow
from .httpjson import read_text, save_bytes, save_json, save_text
from .taskclose import need_profile

# Field roles: map each role name to the profile key specifying the environment field.
ROLE_KEYS = {
    "stage": "stage_field",
    "document": "document_field",
    "estimate": "estimate_field",
}


def _role_field(client, profile, role: str, *, what: str) -> dict:
    """Resolve environment field by role (`{"id", "name"}`), failing clearly if the role is missing
    from the profile.
    """
    spec = getattr(profile.jira, ROLE_KEYS[role], "")
    if not spec:
        raise ConfigError(
            f"в профиле контура \"{profile.name or 'без имени'}\" не назван ключ "
            f"[jira] {ROLE_KEYS[role].replace('_', '-')} – {what}. Допишите его "
            "(принимается идентификатор поля или его имя)"
        )
    return jira.resolve_field(client, spec)


def _screen_note(field: dict, project_key: str, where: str) -> str:
    """Shared error message for any field missing from the screen."""
    return (
        f"поля \"{field['name']}\" ({field['id']}) нет на экране {where} проекта "
        f"{project_key}: заполнить его инструментом нельзя, поле добавляет на экран "
        "администратор Jira"
    )


# Maximum number of allowed values shown in issue-create dry-run and HTTP 400 hints.
ALLOWED_PREVIEW_LIMIT = 10


def _values_hint(meta: dict, *, limit: int = ALLOWED_PREVIEW_LIMIT) -> str:
    """Format allowed values hint for a field (`""` if unrestricted), showing only the tail since
    recent versions appear last in large lists.
    """
    allowed = jira.allowed_values(meta)
    if not allowed:
        return ""
    shown = allowed[-limit:]
    if len(allowed) > len(shown):
        return f"допустимые (последние {len(shown)} из {len(allowed)}): " + ", ".join(shown)
    return "допустимые: " + ", ".join(shown)


def _allowed_preview(screen: dict, field_ids, *, limit: int = ALLOWED_PREVIEW_LIMIT) -> dict:
    """Compact allowedValues preview (last `limit` entries or all) for reference fields."""
    preview: dict[str, dict] = {}
    for field_id in field_ids:
        if not field_id or field_id in preview or field_id in ("project", "issuetype"):
            continue
        meta = jira.screen_field(screen, field_id)
        allowed = jira.allowed_values(meta)
        if not allowed:
            continue
        shown = allowed[-limit:]
        entry: dict = {
            "name": meta.get("name") or field_id,
            "allowed": shown,
        }
        if len(allowed) > len(shown):
            entry["total"] = len(allowed)
        preview[field_id] = entry
    return preview


def _expand_allowed_input(meta: dict, value):
    """Expand a comma-separated value like `"A,B"` into a list if every part matches `allowedValues`."""
    allowed = jira.allowed_values(meta)
    if not allowed:
        return value
    allowed_set = set(allowed)
    was_list = isinstance(value, (list, tuple))
    items = list(value) if was_list else [value]
    expanded = jira.expand_array_values(
        meta,
        items,
        match_fn=lambda one: jira.allowed_item(meta, one) is not None or one in allowed_set,
    )
    if was_list or len(expanded) > 1:
        return expanded
    return expanded[0] if expanded else value


def _canonical_allowed_token(meta: dict, token):
    matched = jira.allowed_item(meta, token)
    if matched is None:
        return token
    canonical = jira.allowed_canonical(matched)
    return canonical or token


def _normalize_allowed_input(meta: dict, value):
    """Expand comma-separated array inputs and normalize IDs or case variants to canonical display
    names from `allowedValues` so reports and read-back checks compare human-readable labels.
    """
    if not jira.allowed_values(meta):
        return value
    expanded = _expand_allowed_input(meta, value)
    if isinstance(expanded, list):
        return [_canonical_allowed_token(meta, one) for one in expanded]
    return _canonical_allowed_token(meta, expanded)


def _prepared(meta: dict, value, field: dict) -> object:
    """Coerce a value to the field's schema shape and validate against allowed values (needed
    because checkbox fields silently accept arbitrary strings).
    """
    allowed = jira.allowed_values(meta)
    if not allowed:
        return jira.field_value(meta, value)
    allowed_set = set(allowed)
    is_valid = lambda one: jira.allowed_item(meta, one) is not None or str(one).strip() in allowed_set
    expanded = _expand_allowed_input(meta, value)
    raw_values = list(expanded) if isinstance(expanded, (list, tuple)) else [expanded]
    unknown = [str(one).strip() for one in raw_values if not is_valid(one)]
    if unknown:
        raise ConfigError(
            jira.invalid_allowed_error(
                meta, unknown, field_name=field["name"], with_ids=False, match_fn=is_valid
            )
        )
    schema = (meta or {}).get("schema") or {}
    kind = schema.get("type")
    target_kind = schema.get("items") if kind == "array" else kind
    if target_kind in jira.BY_NAME_KINDS:
        return jira.field_value(meta, expanded)
    normalized = (
        [_canonical_allowed_token(meta, one) for one in expanded]
        if isinstance(expanded, list)
        else _canonical_allowed_token(meta, expanded)
    )
    return jira.field_value(meta, normalized)


def _refusal_allowed(reply, screen: dict | None, *, limit: int = ALLOWED_PREVIEW_LIMIT) -> dict:
    """Extract allowedValues previews for reference fields mentioned in a Jira HTTP 400 error."""
    if reply.status != 400 or not screen:
        return {}
    data = reply.data if isinstance(reply.data, dict) else {}
    keys = list(data.get("errors") or {})
    if not keys:
        return {}
    resolved = [jira.screen_lookup(screen, key) or key for key in keys]
    return _allowed_preview(screen, resolved, limit=limit)


def _retry_hint(reply, screen: dict | None = None, *, limit: int = ALLOWED_PREVIEW_LIMIT) -> str:
    """Build a `--fields` hint (with allowedValues for reference fields) from server error keys,
    since workflow validators can reject fields marked `required: false` in `createmeta`.
    """
    data = reply.data if isinstance(reply.data, dict) else {}
    keys = list(data.get("errors") or {})
    if reply.status != 400 or not keys:
        return ""
    hint = (
        "; задайте названные поля ключом --fields \""
        + "&".join(f"{key}=значение" for key in keys[:3])
        + "\""
    )
    preview = _refusal_allowed(reply, screen, limit=limit)
    if preview:
        parts = []
        for field_id, info in preview.items():
            shown = info["allowed"]
            total = info.get("total")
            if total:
                values_text = f"допустимые (последние {len(shown)} из {total}): " + ", ".join(shown)
            else:
                values_text = "допустимые: " + ", ".join(shown)
            parts.append(f"\"{info['name']}\" ({field_id}) – {values_text}")
        hint += "; " + "; ".join(parts)
    return hint


def _field_on_server(client, spec: str) -> dict:
    """Return the server field metadata or `{}` to distinguish "not on screen" from "does not
    exist".
    """
    try:
        return jira.resolve_field(client, spec)
    except (ConfigError, TransportError):
        return {}


def _close_screen_fields(screen: dict, spec: str, *, limit: int = 3) -> list[str]:
    """Case-insensitive closest matches across screen field names and IDs."""
    wanted = (spec or "").strip().casefold()
    if not wanted or not screen:
        return []
    candidates: dict[str, list[str]] = {}
    for field_id, meta in screen.items():
        name = ((meta or {}).get("name") or "").strip()
        for probe in (field_id, name):
            folded = probe.casefold()
            if folded:
                candidates.setdefault(folded, []).append(field_id)
    matched: list[str] = []
    for hit in difflib.get_close_matches(wanted, list(candidates), n=limit * 2, cutoff=0.6):
        for field_id in candidates[hit]:
            if field_id not in matched:
                matched.append(field_id)
                if len(matched) >= limit:
                    break
        if len(matched) >= limit:
            break
    return [
        f"\"{(screen[field_id] or {}).get('name') or field_id}\" ({field_id})"
        for field_id in matched
    ]


def _edit_missing_field_error(client, screen: dict, spec: str, issue: str) -> str:
    """Build a clear error when a field is missing from the edit screen, showing server status,
    typo suggestions, and available screen fields.
    """
    known = _field_on_server(client, spec)
    if known:
        head = (
            f"на экране редактирования задачи {issue} нет поля \"{spec}\" "
            f"(на сервере это \"{known['name']}\" ({known['id']}), но на экран редактирования "
            "его добавляет администратор Jira)"
        )
    else:
        head = f"на экране редактирования задачи {issue} нет поля \"{spec}\""
    parts = [head]
    close = _close_screen_fields(screen, spec)
    if close:
        parts.append("возможно, имелось в виду: " + ", ".join(close))
    available = jira.screen_names(screen)
    if available:
        parts.append("доступные поля экрана: " + ", ".join(available))
    else:
        parts.append("у экрана редактирования нет доступных полей")
    return "; ".join(parts)


def _named_fields(client, screen: dict, pairs: str, project: str, *, editing=False) -> list:
    """Parse screen fields from a `"name=value&name=value"` string, resolving names by ID or UI
    label and accumulating repeated keys into lists. Values are formatted per the field
    schema and validated against server allowed values when provided.
    """
    order = []
    values = {}
    for spec, value in jira.field_pairs(pairs):
        key = jira.screen_lookup(screen, spec, unique=editing)
        if editing:
            if not key:
                raise ConfigError(_edit_missing_field_error(client, screen, spec, project))
            if key in {"status", "resolution", "assignee", "issuetype", "project"}:
                raise ConfigError(f"поле {key} нельзя менять через --fields при правке без перехода")
            if "set" not in (screen[key].get("operations") or []):
                raise ConfigError(f"Jira не разрешает устанавливать значение поля {key} через --fields")
        if not key:
            known = _field_on_server(client, spec)
            if known:
                # Field exists on the server but is omitted from the project create screen, so
                # renaming will not fix it.
                raise ConfigError(_screen_note(known, project, "создания"))
            raise ConfigError(
                f"на экране создания проекта {project} нет поля \"{spec}\"; есть: "
                + ", ".join(jira.screen_names(screen))
            )
        if key not in values:
            order.append(key)
            values[key] = []
        values[key].append(value)
    prepared = []
    for key in order:
        meta = jira.screen_field(screen, key)
        field = {"id": key, "name": meta.get("name") or key}
        given = values[key] if len(values[key]) > 1 else values[key][0]
        normalized = _normalize_allowed_input(meta, given)
        sent = _prepared(meta, given, field)
        if (
            isinstance(sent, dict)
            and (meta.get("schema") or {}).get("type") == "issuelink"
            and sent.get("key")
        ):
            normalized = sent["key"]
        prepared.append({**field, "value": normalized, "sent": sent})
    return prepared


# -- issue creation -------------------------------------------------------------


def _type_clash(same, given_id: str, other: dict, project: str) -> str:
    """Error when `--type` and `--type-id` refer to different types (`other` is the type for that
    ID or `{}`); enforced for both unique and duplicate type names.
    """
    name = str(same[0].get("name") or "")
    numbers = ", ".join(str(item.get("id")) for item in same)
    owners = "носит тип" if len(same) == 1 else "носят типы"
    whose = (
        f"номер {given_id} принадлежит типу \"{other.get('name')}\""
        if other
        else f"типа с номером {given_id} в проекте нет"
    )
    return (
        f"ключи --type и --type-id называют разные типы проекта {project}. Имя \"{name}\" "
        f"{owners} {numbers}, а {whose}. Оставьте один из ключей либо согласуйте их"
    )


def _profile_type_clash(same, profile_id: str, other: dict, project: str) -> str:
    """Error when both type keys in a single profile section refer to different types."""
    name = str(same[0].get("name") or "")
    numbers = ", ".join(str(item.get("id")) for item in same)
    whose = (
        f"номер {profile_id} принадлежит типу \"{other.get('name')}\""
        if other else f"типа с номером {profile_id} в проекте нет"
    )
    return (
        f"в секции [projects.{project}] ключи issue-type и issue-type-id называют разные "
        f"типы. Имя \"{name}\" носит номер {numbers}, а {whose}. Согласуйте значения"
    )


def _one_of_namesakes(same, name: str, *, given_id: str, profile_id: str, project: str) -> tuple:
    """Resolve a potentially duplicate type name to `(type_dict, id_source)`, or `({}, "")` if
    ambiguous, checking `--type-id` before the profile when multiple types share the name.
    """
    if len(same) == 1:
        return same[0], ""
    numbers = ", ".join(str(item.get("id")) for item in same)
    for hint, where in (
        (given_id, "задан ключом --type-id"),
        (profile_id, f"взят из профиля: [projects.{project}] issue-type-id"),
    ):
        picked = jira.type_by_id(same, hint) if hint else {}
        if picked:
            return picked, f"имя \"{name}\" носят типы {numbers}; номер {picked.get('id')} {where}"
    return {}, ""


def issue_create(
    summary: str,
    *,
    profile=None,
    project: str = "",
    type_name: str = "",
    type_id: str = "",
    parent: str = "",
    description_file: str = "",
    stage: str = "",
    estimate=None,
    field_pairs: str = "",
    assignee: str = "",
    apply: bool = False,
    out: str = "",
    base: str = "",
    user: str = "",
    password_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Create a Jira issue by type name and role-mapped fields, verifying via re-read. Always
    writes the `out` file on dry-run, failure, or apply so batch callers can read the report
    uniformly and check `mode`.
    """
    report = _issue_create(
        summary,
        profile=profile,
        project=project,
        type_name=type_name,
        type_id=type_id,
        parent=parent,
        description_file=description_file,
        stage=stage,
        estimate=estimate,
        field_pairs=field_pairs,
        assignee=assignee,
        apply=apply,
        base=base,
        user=user,
        password_env=password_env,
        verify_tls=verify_tls,
        timeout=timeout,
        client=client,
        log=log,
    )
    if out:
        report["out"] = save_json(out, report)
    return report


def _issue_create(
    summary: str,
    *,
    profile=None,
    project: str = "",
    type_name: str = "",
    type_id: str = "",
    parent: str = "",
    description_file: str = "",
    stage: str = "",
    estimate=None,
    field_pairs: str = "",
    assignee: str = "",
    apply: bool = False,
    base: str = "",
    user: str = "",
    password_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Build the issue creation report; writing the `out` file is handled by `issue_create`."""
    if not (summary or "").strip():
        raise ConfigError("не указана тема задачи (--summary)")
    if not (project or "").strip():
        raise ConfigError(
            "не указан проект Jira (--project), например WEB – ключ проекта, "
            "а не ключ задачи"
        )
    parent_arg = ("" if parent is None else str(parent)).strip()
    if parent_arg:
        parent_arg = jira.normalize_issue_key(
            parent_arg, label="ключ родительской задачи (--parent)"
        )
    profile = need_profile(profile)
    project = project.strip().upper()
    # `settings` expects an issue key to derive the project, so a bare project key works as-is.
    settings = profile.settings(project)
    if client is None:
        client = jira.api(
            profile, base, user=user, password_env=password_env,
            verify_tls=verify_tls, timeout=timeout,
        )

    report = {
        "ok": True,
        "mode": "apply" if apply else "dry-run",
        "profile": profile.name,
        "source": profile.source,
        "project": {"key": project},
        "summary": summary.strip(),
    }
    # Precedence: CLI args override profile, and type name overrides type ID; a profile type ID
    # is only used to disambiguate duplicate type names.
    wanted_name = (type_name or "").strip()
    wanted_id = (type_id or "").strip()
    profile_id = (settings.issue_type_id or "").strip()
    profile_defaults = not wanted_name and not wanted_id
    if profile_defaults:
        wanted_name = (settings.issue_type or "").strip()
        wanted_id = profile_id
    # Fetch the type list without fields first to avoid huge project-wide payloads and Jira's
    # name filter hiding duplicate type names, then query screen fields only for the resolved
    # type ID.
    if wanted_id and not wanted_name:
        meta, reply = jira.createmeta(client, project, type_ids=(wanted_id,))
    else:
        meta, reply = jira.createmeta(client, project, expand=False)
    if not meta:
        return {
            **report,
            "ok": False,
            "error": (
                jira.explain(reply, project)
                if not reply.ok
                else f"проект {project} на сервере есть, но заводить в нём задачи вам нельзя "
                "(экран создания пуст) – проверьте права"
            ),
        }
    report["project"] = jira.project_card(meta)
    types = jira.issue_types(meta)

    def whole_screen():
        """Fetch all project types because filtering by ID returns empty when an error needs the
        full list.
        """
        nonlocal types
        whole, _ = jira.createmeta(client, project, expand=False)
        types = jira.issue_types(whole) or types
        return types

    if wanted_id and not wanted_name:
        chosen = jira.type_by_id(types, wanted_id)
        if not chosen:
            return {
                **report,
                "ok": False,
                "types": [jira.type_card(item) for item in whole_screen()],
                "error": (
                    f"в проекте {project} нет типа задачи с номером {wanted_id}"
                    + (
                        f" (номер взят из профиля: [projects.{project}] issue-type-id)"
                        if not (type_id or "").strip()
                        else ""
                    )
                ),
            }
    elif not wanted_name:
        return {
            **report,
            "ok": False,
            "types": [jira.type_card(item) for item in types],
            "error": (
                "не указан тип задачи (--type): "
                + ", ".join(sorted({str(item.get("name")) for item in types}))
            ),
        }
    else:
        same = jira.types_named(types, wanted_name)
        if not same:
            return {
                **report,
                "ok": False,
                "types": [jira.type_card(item) for item in types],
                "error": (
                    f"в проекте {project} нет типа задачи \"{wanted_name}\"; есть: "
                    + ", ".join(sorted({str(item.get("name")) for item in types}))
                ),
            }
        if profile_defaults and profile_id and not jira.type_by_id(same, profile_id):
            other = jira.type_by_id(types, profile_id)
            return {
                **report, "ok": False,
                "types": [jira.type_card(item) for item in [*same, *([other] if other else [])]],
                "error": _profile_type_clash(same, profile_id, other, project),
            }
        # The ID from the CLI option must match the specified name. The profile ID is not
        # cross-checked this way: it belongs to its section's issue-type name, while `--type`
        # may name a different type.
        given_id = (type_id or "").strip()
        if given_id and not jira.type_by_id(same, given_id):
            other = jira.type_by_id(types, given_id)
            return {
                **report,
                "ok": False,
                "types": [jira.type_card(item) for item in [*same, *([other] if other else [])]],
                "error": _type_clash(same, given_id, other, project),
            }
        picked, how = _one_of_namesakes(
            same, wanted_name, given_id=given_id, profile_id=profile_id, project=project,
        )
        if not picked:
            return {
                **report,
                "ok": False,
                "types": [jira.type_card(item) for item in same],
                "error": (
                    f"в проекте {project} несколько типов с именем \"{wanted_name}\" "
                    "(номера: " + ", ".join(str(item.get("id")) for item in same)
                    + ") – выберите номером: --type-id либо issue-type-id в секции "
                    f"[projects.{project}] профиля"
                ),
            }
        if how:
            report["type-source"] = how
        picked_id = str(picked.get("id"))
        screen_meta, reply = jira.createmeta(client, project, type_ids=(picked_id,))
        chosen = jira.type_by_id(jira.issue_types(screen_meta), picked_id)
        if not chosen:
            return {
                **report,
                "ok": False,
                "type": jira.type_card(picked),
                "error": (
                    jira.explain(reply, project)
                    if not reply.ok
                    else f"экран создания типа {picked_id} в проекте {project} не прочитан: "
                    "сервер не отдал его по номеру"
                ),
            }
    report["type"] = jira.type_card(chosen)
    screen = chosen.get("fields") or {}
    is_subtask = bool(chosen.get("subtask"))
    parent_meta = jira.screen_field(screen, "parent")
    has_parent_field = bool(parent_meta)
    supports_parent = is_subtask or has_parent_field
    if parent_arg and not supports_parent:
        subtask_names = sorted(
            {str(item.get("name")) for item in types if item.get("subtask") and item.get("name")}
        )
        subtask_hint = (
            f"; типы подзадач в {project}: " + ", ".join(subtask_names)
            if subtask_names
            else ""
        )
        return {
            **report,
            "ok": False,
            "error": (
                f"тип задачи \"{report['type']['name']}\" ({report['type']['id']}) в проекте "
                f"{project} не является подзадачей и не имеет поля \"parent\" на экране создания – "
                f"ключ --parent ({parent_arg}) здесь неприменим{subtask_hint}"
            ),
        }

    fields = {
        "project": {"id": meta.get("id")},
        "issuetype": {"id": chosen.get("id")},
        "summary": summary.strip(),
    }
    filled = {"summary": summary.strip()}
    if description_file:
        raw_text = read_text(description_file)
        norm = jiramarkup.normalize_report(raw_text)
        text = norm["text"]
        fields["description"] = text
        filled["description"] = f"{len(text)} символов из {description_file}"
        report["description-file"] = description_file
        report["markup"] = jiramarkup.markup_summary(norm, include_preview=not apply)

    # Role-mapped fields: if a value is provided, the field must be present on the screen.
    checked = {}
    for role, value in (("stage", stage), ("estimate", estimate)):
        # Zero effort means "unset", not "zero days": planned effort in days cannot be set to 0.
        if value is None or (isinstance(value, str) and not value.strip()) or value == 0:
            continue
        what = (
            "поле этапа"
            if role == "stage"
            else "поле плановых трудозатрат"
        )
        field = _role_field(client, profile, role, what=what)
        field_meta = jira.screen_field(screen, field["id"])
        if not field_meta:
            return {
                **report,
                "ok": False,
                "fields": filled,
                "error": _screen_note(field, project, "создания")
                + f"; задачу можно завести без --{role}, а значение вписать в интерфейсе",
            }
        normalized = _normalize_allowed_input(field_meta, value)
        fields[field["id"]] = _prepared(field_meta, value, field)
        checked[role] = {"id": field["id"], "name": field["name"], "value": normalized}
        filled[field["name"]] = normalized

    # Screen fields specified directly on the CLI. Applied after role-mapped fields so explicit
    # user input overrides profile conventions.
    named = _named_fields(client, screen, field_pairs, project)
    for item in named:
        fields[item["id"]] = item["sent"]
        filled[item["name"]] = item["value"]
        # An explicitly specified field overrides a role-mapped field with the same ID;
        # otherwise read-back verification would check a value that was never sent.
        for role in [name for name, one in checked.items() if one["id"] == item["id"]]:
            checked.pop(role)
    if named:
        report["screen-fields"] = [
            {"id": item["id"], "name": item["name"], "value": item["value"]} for item in named
        ]

    named_parent = next((item for item in named if item["id"] == "parent"), None)
    named_parent_key = str(named_parent["value"]).strip().upper() if named_parent else ""
    if parent_arg and named_parent_key and parent_arg != named_parent_key:
        raise ConfigError(
            f"указаны разные родительские задачи: --parent {parent_arg} и "
            f"--fields {named_parent['name']}={named_parent_key}; оставьте один вариант"
        )
    effective_parent = parent_arg or named_parent_key
    if effective_parent:
        if not named_parent:
            fields["parent"] = (
                jira.field_value(parent_meta, effective_parent)
                if has_parent_field
                else {"key": effective_parent}
            )
            filled["parent"] = effective_parent
        report["parent"] = effective_parent
    elif is_subtask:
        return {
            **report,
            "ok": False,
            "fields": filled,
            "error": (
                f"тип задачи \"{report['type']['name']}\" ({report['type']['id']}) в проекте "
                f"{project} является подзадачей – укажите родительскую задачу ключом --parent "
                f"(например, --parent {project}-123)"
            ),
        }
    elif has_parent_field and parent_meta.get("required"):
        return {
            **report,
            "ok": False,
            "fields": filled,
            "error": (
                f"тип задачи \"{report['type']['name']}\" ({report['type']['id']}) в проекте "
                f"{project} требует родительскую задачу – укажите её ключом --parent "
                f"(например, --parent {project}-123)"
            ),
        }

    # Set `assignee` via the create screen field if present; otherwise use the dedicated
    # assignment endpoint after creation (some projects omit `assignee` from create screens,
    # causing a general PUT to return 400).
    assignee = (assignee or "").strip()
    assign_how = ""
    if assignee:
        assign_how = "screen-field" if jira.screen_field(screen, "assignee") else "assign-after-create"
        if assign_how == "screen-field":
            fields["assignee"] = {"name": assignee}
        filled["assignee"] = assignee
        report["assignee"] = {"login": assignee, "how": assign_how}

    # Validate required fields before submitting, otherwise Jira returns a cryptic 400 error.
    # Requirements come from two sources: the create screen and the profile (which records
    # workflow validator fields hidden from the screen, such as `versions`).
    required = [key for key, item in screen.items() if (item or {}).get("required")]
    sources = {key: "экран создания" for key in required}
    for spec in settings.required_for(chosen.get("name") or ""):
        key = jira.screen_lookup(screen, spec) or spec
        if key not in sources:
            required.append(key)
            sources[key] = f"профиль: [projects.{project}] required-fields"
    report["required"] = [
        {"id": key, "name": jira.screen_field(screen, key).get("name") or key, "source": sources[key]}
        for key in required
    ]
    if "reporter" in required and "reporter" not in fields:
        # Default `reporter` to the caller's account, as it is required in many projects and has
        # no other sensible default.
        login = getattr(client, "login", "")
        if login:
            fields["reporter"] = {"name": login}
            filled["reporter"] = login
    missing = [key for key in required if key not in fields]
    if missing:
        # Naming the field is not enough: list fields also require reporting allowed values so
        # the next run does not fail on an invalid choice.
        told = []
        for key in missing:
            meta_field = jira.screen_field(screen, key)
            hint = _values_hint(meta_field)
            told.append(
                f"\"{meta_field.get('name') or key}\" ({key})"
                + (f" – {hint}" if hint else "")
                + (
                    f" – требование записано в профиле ({sources[key].split(': ', 1)[-1]})"
                    if sources[key] != "экран создания"
                    else ""
                )
            )
        return {
            **report,
            "ok": False,
            "fields": filled,
            "required-missing": [
                {
                    "id": key,
                    "name": jira.screen_field(screen, key).get("name"),
                    "allowed": jira.allowed_values(jira.screen_field(screen, key))[-ALLOWED_PREVIEW_LIMIT:],
                    "source": sources[key],
                }
                for key in missing
            ],
            "error": (
                f"проект {project} требует заполнить поля, которых у команды нет: "
                + "; ".join(told)
                + " – задайте их ключом --fields \"имя=значение&имя=значение\" "
                "либо заведите задачу в интерфейсе Jira"
            ),
        }
    report["fields"] = filled
    if checked:
        report["role-fields"] = checked

    if not apply:
        planned = {
            **report,
            "status": "planned",
            "message": (
                f"завести в {project} "
                + ("подзадачу" if is_subtask else "задачу")
                + f" типа \"{report['type']['name']}\" "
                + f"({report['type']['id']})"
                + (f" под {effective_parent}" if effective_parent else "")
                + f" с темой \"{report['summary']}\""
            )
            + (
                f"; исполнитель {assignee} – "
                + (
                    "полем экрана создания"
                    if assign_how == "screen-field"
                    else "отдельной операцией назначения после создания (поля на экране создания нет)"
                )
                if assignee
                else ""
            ),
            "needs": "--apply",
        }
        allowed_preview = _allowed_preview(
            screen,
            [item["id"] for item in named]
            + [item["id"] for item in checked.values()]
            + list(required),
        )
        if allowed_preview:
            planned["allowed-values"] = allowed_preview
        return planned

    created, reply = jira.create_issue(client, fields)
    if not created:
        refusal = {
            **report,
            "ok": False,
            "error": jira.explain(reply, project) + _retry_hint(reply, screen=screen),
        }
        refusal_allowed = _refusal_allowed(reply, screen)
        if refusal_allowed:
            refusal["allowed-values"] = refusal_allowed
        return refusal
    key = created.get("key")
    # Also store the issue key under "key" for automated `--out` consumers, alongside the
    # "issue" field.
    report["issue"] = key
    report["key"] = key
    report["url"] = client.base.split("/rest/")[0] + f"/browse/{key}"
    if log:
        log(f"задача заведена: {key}")

    if assign_how == "assign-after-create":
        if log:
            log(f"назначение исполнителя {assignee}")
        assigned = jira.assign(client, key, assignee)
        if not assigned.ok:
            return {
                **report,
                "ok": False,
                "error": f"задача {key} заведена, но исполнитель не назначен: "
                + jira.explain(assigned, key),
            }

    # Verify by reading back the created issue: Jira silently drops fields missing from the
    # screen and returns only the key on create.
    written = list(checked.values()) + named
    wanted_fields = ",".join(
        dict.fromkeys(
            ["summary", "issuetype"]
            + (["parent"] if effective_parent else [])
            + (["description"] if description_file else [])
            + (["assignee"] if assignee else [])
            + [item["id"] for item in written]
        )
    )
    data, read_reply = jira.issue(
        client, key, fields=wanted_fields, expand="renderedFields" if description_file else ""
    )
    if not data:
        return {**report, "ok": False, "error": jira.explain(read_reply, key)}
    report["created"] = jira.issue_card(data)
    mismatch = []
    if (data.get("fields") or {}).get("summary") != fields["summary"]:
        mismatch.append("тема задачи записалась иначе")
    if effective_parent:
        stored_parent = jira.parent_key(data)
        if stored_parent != effective_parent:
            mismatch.append(
                f"родительская задача не совпала: в задаче {stored_parent or 'нет'}, "
                f"а задана {effective_parent}"
            )
    if description_file:
        stored_desc = ((data.get("fields") or {}).get("description") or "").replace("\r\n", "\n").replace("\r", "\n")
        if stored_desc != fields["description"]:
            mismatch.append("описание задачи записалось иначе")
        render_check = jiramarkup.check_rendered_field(
            (data.get("renderedFields") or {}).get("description"),
            source="renderedFields",
        )
        report["render-check"] = render_check
        if not render_check["ok"]:
            mismatch.append("ошибки рендера описания: " + "; ".join(render_check["problems"]))
    if assignee:
        stored_login = jira.assignee_login(data)
        report["assignee"]["stored"] = stored_login or None
        if not jira.same_login(stored_login, assignee):
            mismatch.append(
                f"исполнитель не назначен: в задаче {stored_login or 'никто'}, а задан {assignee}"
            )
    for item in written:
        if effective_parent and item["id"] == "parent":
            continue
        stored = jira.field_display(data, item["id"])
        values = stored if isinstance(stored, list) else [stored]
        values = [str(one).strip() for one in values if one is not None]
        given = item["value"] if isinstance(item["value"], list) else [item["value"]]
        lost = [str(one).strip() for one in given if str(one).strip() not in values]
        if lost:
            mismatch.append(
                f"поле \"{item['name']}\" не приняло значение "
                + ", ".join(lost) + f" ({stored})"
            )
    if mismatch:
        report["ok"] = False
        report["error"] = "задача заведена, но записалось не всё: " + "; ".join(mismatch)
    report["verified"] = not mismatch
    return report


# -- project document ----------------------------------------------------------


def _document_source(client, *, file: str, template: str, space_template: str = "") -> dict:
    """Source of the document markup: a prepared file, a space template, or a reference page."""
    if file:
        return {"kind": "file", "id": file, "storage": read_text(file)}
    if space_template:
        data, reply = confluence.template(client, space_template)
        if not data:
            raise ConfigError(confluence.template_explain(reply, space_template))
        return {
            "kind": "space-template",
            "id": str(space_template),
            "title": confluence.template_card(data).get("name"),
            "storage": confluence.storage_of(data),
        }
    data, reply = confluence.page(client, template)
    if not data:
        raise ConfigError(confluence.explain(reply, f"эталон {template}"))
    return {
        "kind": "template",
        "id": str(template),
        "title": data.get("title"),
        "storage": confluence.storage_of(data),
    }


def _from_space_template(storage: str, *, client, jira_client, profile, issue: str, author: str,
                         today: str, report: dict) -> str:
    """Build a draft from a Confluence space template with author, issue, and initial journal row.

    Replaces template placeholders with an account mention (`--author` or the current user),
    a Jira issue macro configured from `[confluence]` (`jira-server`, `jira-server-id`), and
    the first journal entry with the date and author, while stripping the template tip panel
    and leaving section prompts intact.
    """
    notes = []
    settings = profile.confluence
    if settings.jira_server or settings.jira_server_id:
        task = confluence.jira_macro(
            issue, server=settings.jira_server, server_id=settings.jira_server_id
        )
    else:
        root = jira.server_root(jira_client)
        task = f"<a href=\"{root}/browse/{issue}\">{issue}</a>"
        notes.append(
            "задача записана ссылкой, а не jira-макросом: в профиле не названы [confluence] "
            "jira-server и jira-server-id (их видно в разметке любой страницы с jira-макросом)"
        )
    who = (author or "").strip()
    found, reply = confluence.user(client, who)
    author_link = ""
    if found and found.get("userKey"):
        author_link = confluence.user_link(found["userKey"])
        report["author"] = {
            "login": found.get("username") or who or None,
            "name": found.get("displayName") or None,
            "userkey": found.get("userKey"),
            "source": "ключ --author" if who else "учётная запись прогона",
        }
    else:
        notes.append(
            "автор не подставлен: "
            + confluence.explain(reply, f"учётная запись {who}" if who else "учётная запись прогона")
        )
    filled = confluence.fill_space_template(
        storage, task=task, author=author_link, today=today or date.today().isoformat()
    )
    report["template-fill"] = filled["changes"]
    if notes or filled["notes"]:
        report["template-notes"] = notes + filled["notes"]
    return filled["storage"]


def _stage_of_issue(client, profile, data, report: dict) -> tuple:
    """Determine the issue stage and its source (issue field or project profile).

    Because the multi-value stage field retains historical entries (including obsolete
    stages missing from `[stages]`), the last open stage is selected via `jira.last_open`,
    and all candidates with their closed flags are recorded under `stage-candidates`.
    """
    spec = getattr(profile.jira, ROLE_KEYS["stage"], "")
    if not spec:
        return "", ""
    field = jira.resolve_field(client, spec)
    report["stage-field"] = field
    source = f"поле задачи \"{field['name']}\""
    raw = ((data or {}).get("fields") or {}).get(field["id"])
    if isinstance(raw, list):
        choice = jira.last_open(raw)
        report["stage-candidates"] = choice["candidates"]
        value = choice["value"]
        if choice["how"]:
            source = f"{source}: {choice['how']}"
    else:
        value = jira.field_display(data, field["id"])
    if value in (None, ""):
        return "", ""
    return str(value).strip(), source


def doc_new(
    issue: str,
    *,
    profile=None,
    template: str = "",
    space_template: str = "",
    author: str = "",
    today: str = "",
    parent: str = "",
    stage: str = "",
    file: str = "",  # noqa: A002 - argument name is user-facing
    from_md: str = "",
    budgets=(),
    no_check: bool = False,
    out: str = "",
    title: str = "",
    space: str = "",
    apply: bool = False,
    force: bool = False,
    link: bool = True,
    link_in_description: bool = False,
    jira_base: str = "",
    base: str = "",
    user: str = "",
    password_env: str = "",
    fallback_host: str = "",
    verify_tls=None,
    timeout=None,
    jira_client=None,
    client=None,
    log=None,
) -> dict:
    """Create a project document for an issue and write its link back to the issue.

    Drafts default to `space_template` (from the project's `document-space-template`),
    substituting `author` (defaulting to the current user), the Jira macro, and the first
    journal row dated `today` (defaulting to today). A reference `template` page
    (`document-template`) is used only when `--template` is explicitly passed or no space
    template is configured.
    """
    if not (issue or "").strip():
        raise ConfigError("не указан ключ задачи (--issue), например WEB-35")
    has_file = bool((file or "").strip())
    has_md = bool((from_md or "").strip())
    if has_file and has_md:
        raise ConfigError("укажите либо storage-файл (--file), либо Markdown (--from-md), но не оба сразу")
    page_template = (template or "").strip()
    space_template = (space_template or "").strip()
    if page_template and space_template:
        raise ConfigError(
            "основа документа одна: назовите либо страницу-эталон (--template), либо шаблон "
            "пространства (--space-template)"
        )
    profile = need_profile(profile)
    issue = issue.strip().upper()
    settings = profile.settings(issue)
    report = {
        "ok": True,
        "mode": "apply" if apply else "dry-run",
        "profile": profile.name,
        "source": profile.source,
        "issue": issue,
        **({"from-md": from_md.strip()} if has_md else {}),
    }
    if has_md:
        b_map, eb_map = pdoc.parse_budgets(budgets, profile=profile)
        md_target = Path(from_md.strip())
        local_storage = pdoc.compile_local_for_check(
            file="" if md_target.is_dir() else from_md.strip(),
            directory=from_md.strip() if md_target.is_dir() else "",
            profile=profile,
        )
        doc_chk = pdoc.check_storage(
            local_storage, budgets=b_map, expand_budgets=eb_map, strict_typography=True,
        )
        report["doc-check"] = doc_chk
        report["typography"] = doc_chk["typography"]
        if not doc_chk["typography"]["ok"]:
            return {
                **report,
                "ok": False,
                "error": "типографика владельца нарушена: " + "; ".join(doc_chk["typography"]["problems"]),
            }
        if not doc_chk["xml-valid"]:
            return {
                **report,
                "ok": False,
                "error": f"разметка документа не разбирается как XML (Confluence ответит HTTP 400): {doc_chk['markup']}",
            }
        if not no_check and not doc_chk["budget-ok"]:
            return {
                **report,
                "ok": False,
                "error": "превышен бюджет слов: " + "; ".join(doc_chk["budget-problems"]),
                "hint": i18n.t("publish.budget-hint"),
            }

    if jira_client is None:
        jira_client = jira.api(
            profile, jira_base, user=user, password_env=password_env,
            verify_tls=verify_tls, timeout=timeout,
        )

    # Request all fields because the profile may refer to the stage field by name, while Jira's
    # `fields` parameter accepts only field IDs.
    data, reply = jira.issue(jira_client, issue, fields="*all")
    if not data:
        return {**report, "ok": False, "error": jira.explain(reply, issue)}
    card = jira.issue_card(data)
    report["task"] = card
    title = (title or "").strip() or f"{issue} {card.get('summary') or ''}".strip()
    report["title"] = title
    space = (space or "").strip() or settings.confluence_space
    report["space"] = space
    if not space:
        return {
            **report,
            "ok": False,
            "error": "не задано пространство Confluence (--space), и в профиле контура его нет",
        }

    # Stage precedence: CLI argument -> issue field -> project profile section.
    stage = (stage or "").strip()
    stage_source = "аргумент --stage" if stage else ""
    if not stage:
        stage, stage_source = _stage_of_issue(jira_client, profile, data, report)
    if not stage and settings.stage:
        stage, stage_source = settings.stage, f"профиль: [projects.{settings.project_key}] stage"
    report["stage"] = stage or None
    report["stage-source"] = stage_source or None

    parent = (parent or "").strip() or profile.stage_parent(stage)
    report["parent"] = parent or None
    if not parent:
        return {
            **report,
            "ok": False,
            "error": (
                f"неизвестно, под какой страницей заводить документ: этап \"{stage}\" в "
                "таблице [stages] профиля не описан"
                if stage
                else "неизвестен этап задачи: укажите --stage или --parent либо впишите "
                f"stage в секцию [projects.{settings.project_key}] профиля"
            ),
        }

    if client is None:
        client = confluence.api(
            profile, base, user=user, password_env=password_env,
            fallback_host=fallback_host, verify_tls=verify_tls, timeout=timeout,
        )
    # Draft source priority: explicit CLI option, then project space template, then reference
    # page. A template is preferred over a reference page because reference pages carry old
    # content and completed stages.
    if not file and not page_template and not space_template:
        space_template = settings.document_space_template
        if not space_template:
            page_template = settings.document_template
    if not file and not page_template and not space_template and not has_md:
        return {
            **report,
            "ok": False,
            "error": (
                "нечего публиковать: укажите подготовленный файл (--file), Markdown (--from-md), "
                "шаблон пространства (--space-template) или эталон (--template), либо впишите "
                "document-space-template в секцию "
                f"[projects.{settings.project_key}] профиля"
            ),
        }
    if not file and not page_template and not space_template and has_md:
        origin = {"kind": "markdown", "id": from_md.strip()}
        storage = ""
    else:
        origin = _document_source(
            client, file=file, template=page_template, space_template=space_template
        )
        storage = origin.pop("storage")
    if origin["kind"] == "template":
        # When copying from another issue's document, strip its issue key and completed
        # milestones from the new draft.
        blanked = confluence.blank_template(storage, issue)
        storage = blanked["storage"]
        if blanked["changes"]:
            report["template-cleanup"] = blanked["changes"]
    elif origin["kind"] == "space-template":
        storage = _from_space_template(
            storage, client=client, jira_client=jira_client, profile=profile, issue=issue,
            author=author, today=today, report=report,
        )
    if has_md:
        manifest = pdoc.load_adjacent_manifest(from_md.strip())
        ctx = pdoc.make_render_context(profile=profile, client=client, manifest=manifest)
        applied = pdoc.apply_md_onto_storage(storage, from_md.strip(), ctx=ctx)
        storage = applied["storage"]
        if applied.get("updated-sections"):
            report["updated-sections"] = applied["updated-sections"]
    report["document"] = {**origin, "length": len(storage)}
    report["headings"] = confluence.headings(storage)
    checks = confluence.typography(storage)
    report["typography"] = checks
    # Validate XML locally before upload: Confluence rejects malformed storage markup with HTTP
    # 400 without pointing to the error, whereas local parsing reports line and column.
    markup = confluence.markup_problem(storage)
    if markup:
        report["markup"] = markup
    hints = confluence.placeholders(storage)
    if hints:
        report["placeholders"] = hints
    if out:
        report["out"] = save_text(out, storage)
    if not storage.strip():
        return {**report, "ok": False, "error": "разметка документа пуста – публиковать нечего"}
    if not checks["ok"]:
        return {
            **report,
            "ok": False,
            "error": "типографика владельца нарушена: " + "; ".join(checks["problems"]),
        }
    if markup:
        return {
            **report,
            "ok": False,
            "error": f"разметка документа не разбирается как XML (Confluence ответит HTTP 400): {markup}",
        }

    # Avoid duplicate pages on re-runs: check if a page with this title already exists.
    same, _ = confluence.by_title(client, space, title)
    page_id = str(same[0].get("id")) if same else ""
    if same:
        report["page"] = confluence.page_card(same[0])
        report["page-status"] = "done"
        report["page-message"] = f"страница \"{title}\" в пространстве {space} уже есть"
    elif not apply:
        report["page-status"] = "planned"
        report["page-message"] = f"создать страницу \"{title}\" под родителем {parent}"
    else:
        if origin["kind"] in ("template", "space-template") and not has_md and not force:
            unedited = (
                f"публикация эталона {origin['id']} без правки создаст страницу с чужим "
                "текстом под именем новой задачи"
                if origin["kind"] == "template"
                else f"публикация шаблона {origin['id']} без правки создаст страницу с "
                "подсказками шаблона вместо текста задачи"
            )
            return {
                **report,
                "ok": False,
                "page-status": "blocked",
                "error": (
                    f"{unedited}: снимите заготовку (--out), поправьте её и публикуйте файлом "
                    "(--file) либо подтвердите намерение (--force)"
                ),
            }
        parent_page, parent_reply = confluence.page(client, parent, expand="version,space")
        if not parent_page:
            return {**report, "ok": False, "error": confluence.explain(parent_reply, f"родитель {parent}")}
        report["parent-title"] = parent_page.get("title")
        created, create_reply = confluence.create(
            client, space=space, title=title, parent=parent, storage=storage
        )
        if not created:
            return {**report, "ok": False, "error": confluence.explain(create_reply, "страница")}
        page_id = str(created.get("id"))
        # Verify by reading back page content rather than checking only the status code or
        # storage length (Confluence injects `ac:macro-id` attributes into macros).
        saved, saved_reply = confluence.page(client, page_id)
        if not saved:
            return {**report, "ok": False, "error": confluence.explain(saved_reply, f"страница {page_id}")}
        stored = confluence.storage_of(saved)
        report["page"] = confluence.page_card(saved)
        report["page-status"] = "ok"
        report["page-message"] = f"страница {page_id} создана под {parent}"
        if log:
            log(f"документ создан: {report['page'].get('url') or page_id}")
        check = confluence.compare(storage, stored)
        report["compare"] = check
        if check["notes"]:
            report["page-note"] = "; ".join(check["notes"])
        report["normalized-by-server"] = bool(check.get("normalized"))
        if report["normalized-by-server"]:
            report["warning"] = confluence.normalization_warning(page_id)
        if not check["same"]:
            report["ok"] = False
            report["page-status"] = "mismatch"
            report["error"] = (
                "опубликованная страница отличается от отправленной разметки по существу: "
                + check["reason"]
            )
            return report

    report["link"] = _link_document(
        jira_client,
        profile,
        issue=issue,
        issue_data=data,
        page=report.get("page") or {},
        page_id=page_id,
        link=link,
        apply=apply,
        force=force,
        in_description=link_in_description,
    )
    # Decouple page publication from issue linking: creating and reading back the page succeeds
    # even if no link field is available. Link status "unavailable" indicates a project screen
    # configuration limitation rather than a run failure, with a note to add the link manually.
    if report["link"]["status"] == "unavailable":
        report["link-note"] = report["link"]["message"]
    elif report["link"]["status"] not in ("ok", "done", "skip", "planned"):
        report["ok"] = False
        report.setdefault("error", report["link"]["message"])
    return report


def _link_document(
    client,
    profile,
    *,
    issue: str,
    issue_data,
    page: dict,
    page_id: str,
    link: bool,
    apply: bool,
    force: bool,
    in_description: bool = False,
) -> dict:
    """Write the document link into the issue field, reporting explicit failure reasons.

    Separated because linking has distinct outcomes: missing field on screen, link already
    present, or a different link present (overwritten only with `--force`). When a project
    lacks a dedicated document link field, `--link-in-description` places the link on the
    first line of the issue description.
    """
    if not link:
        return {"status": "skip", "message": "вписывание ссылки отключено (--no-link)"}
    url = page.get("url") or ""
    if not url:
        return {
            "status": "planned" if not apply else "blocked",
            "message": "адрес страницы станет известен после её создания",
        }
    if not url.lower().startswith("http"):
        # Guard against relative URLs returned by the server, which cannot be opened or
        # validated inside an issue.
        return {
            "status": "blocked",
            "message": f"адрес страницы получился относительным ({url}) – в задачу такой не вписывают",
        }
    if in_description:
        return _link_into_description(
            client, issue=issue, issue_data=issue_data, url=url, apply=apply, force=force
        )
    spec = getattr(profile.jira, ROLE_KEYS["document"], "")
    if not spec:
        return {
            "status": "blocked",
            "message": (
                "в профиле контура не назван ключ [jira] document-field – поле, в которое "
                "вписывается ссылка на проектный документ"
            ),
        }
    field = jira.resolve_field(client, spec)
    project_key = issue.split("-")[0]
    fields, reply = jira.editmeta(client, issue)
    if not fields and not reply.ok:
        return {"status": "blocked", "message": jira.explain(reply, issue)}
    meta = jira.screen_field(fields, field["id"])
    if not meta:
        # Reflects environment configuration rather than a run failure: the field must be added
        # to the screen by a Jira admin. Keeping this status separate prevents document
        # publication from being reported as failed.
        return {
            "status": "unavailable",
            "field": field,
            "url": url,
            "message": _screen_note(field, project_key, "редактирования")
            + f"; впишите ссылку {url} в задачу вручную",
        }
    current = jira.field_display(issue_data, field["id"])
    if current and str(current).strip() == url:
        return {"status": "done", "field": field, "url": url, "message": "ссылка уже вписана"}
    if current and not force:
        return {
            "status": "blocked",
            "field": field,
            "message": (
                f"поле \"{field['name']}\" уже содержит ссылку {current} – перезапись "
                "требует --force"
            ),
        }
    if not apply:
        return {
            "status": "planned",
            "field": field,
            "url": url,
            "message": f"вписать {url} в поле \"{field['name']}\" задачи {issue}",
        }
    reply = jira.update_issue(client, issue, {field["id"]: jira.field_value(meta, url)})
    if not reply.ok:
        return {"status": "blocked", "field": field, "message": jira.explain(reply, issue)}
    # Jira returns an empty 204 on success, so verify by reading the issue back.
    saved, read_reply = jira.issue(client, issue, fields=field["id"])
    stored = jira.field_display(saved, field["id"]) if saved else None
    if not saved:
        return {"status": "blocked", "field": field, "message": jira.explain(read_reply, issue)}
    if str(stored or "").strip() != url:
        return {
            "status": "mismatch",
            "field": field,
            "message": f"в поле записалось \"{stored}\", а не {url}",
        }
    return {"status": "ok", "field": field, "url": url, "message": "ссылка вписана и перечитана"}


def _description_link(text: str) -> str:
    """Extract the URL from the first line of the description, returning an empty string if absent.

    Placing the link on the first line keeps it immediately visible without expanding the
    issue description.
    """
    first = (text or "").lstrip().splitlines()[0].strip() if (text or "").strip() else ""
    return first if first.lower().startswith("http") else ""


def _link_into_description(client, *, issue: str, issue_data, url: str, apply: bool, force: bool) -> dict:
    """Prepend the link as the first line of the issue description and verify by reading back.

    Existing description text is preserved after the link; a different existing link on the
    first line is replaced only when `--force` is set.
    """
    where = {"status": "", "target": "description", "url": url}
    current = jira.field_display(issue_data, "description")
    current = "" if current is None else str(current).replace("\r\n", "\n").replace("\r", "\n")
    standing = _description_link(current)
    if standing == url:
        return {**where, "status": "done", "message": "ссылка уже стоит первой строкой описания"}
    if standing and not force:
        return {
            **where,
            "status": "blocked",
            "message": (
                f"первой строкой описания задачи {issue} уже стоит ссылка {standing} – "
                "замена требует --force"
            ),
        }
    fields, reply = jira.editmeta(client, issue)
    if not fields and not reply.ok:
        return {**where, "status": "blocked", "message": jira.explain(reply, issue)}
    if fields and not jira.screen_field(fields, "description"):
        return {
            **where,
            "status": "unavailable",
            "message": (
                f"описания нет на экране редактирования задачи {issue} – вписать ссылку "
                f"{url} может только администратор Jira либо человек в интерфейсе"
            ),
        }
    tail = current[len(standing):].lstrip("\n") if standing else current.lstrip("\n")
    body = f"{url}\n\n{tail}".rstrip() if tail.strip() else url
    if not apply:
        return {
            **where,
            "status": "planned",
            "message": f"вписать {url} первой строкой описания задачи {issue}",
        }
    reply = jira.update_issue(client, issue, {"description": body})
    if not reply.ok:
        return {**where, "status": "blocked", "message": jira.explain(reply, issue)}
    # Jira returns an empty 204 on success, so verify by reading the issue back.
    saved, read_reply = jira.issue(client, issue, fields="description")
    if not saved:
        return {**where, "status": "blocked", "message": jira.explain(read_reply, issue)}
    stored = jira.field_display(saved, "description")
    stored = "" if stored is None else str(stored)
    if _description_link(stored) != url:
        return {
            **where,
            "status": "mismatch",
            "message": f"первой строкой описания записалось \"{_description_link(stored)}\", а не {url}",
        }
    return {**where, "status": "ok", "message": "ссылка вписана первой строкой описания и перечитана"}


def issue_update(
    issue: str,
    *,
    profile=None,
    summary: str = "",
    description_file: str = "",
    assignee: str = "",
    unassign: bool = False,
    status: str = "",
    transition: str = "",
    resolution: str = "",
    fields: str = "",
    apply: bool = False,
    out: str = "",
    base: str = "",
    user: str = "",
    password_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Update an existing issue's summary, description (read from a UTF-8 file to avoid Windows CLI
    quoting/encoding issues), assignee, and/or status, verifying updates by reading back
    after Jira's empty 204 response.

    Status changes resolve the target status name case-insensitively via
    `workflow.pick_transition` (like `task-close`, succeeding as a no-op regardless of
    `--apply` if already in that status), while `transition` selects a specific transition
    by name or ID when multiple paths lead to the target status (or determines the target
    status when `status` is omitted). `resolution` (by name or ID, applied on the transition
    screen and disambiguated via `workflow.Walk.choose` using profile `values`) and `fields`
    ("name=value&...") are validated against the transition screen (`workflow.Walk.prepare`)
    on transitions or `editmeta` on regular updates. The `out` file is always written on any
    outcome, matching `issue_create` with `mode` distinguishing dry-run vs apply.
    """
    report = _issue_update(
        issue,
        profile=profile,
        summary=summary,
        description_file=description_file,
        assignee=assignee,
        unassign=unassign,
        status=status,
        transition=transition,
        resolution=resolution,
        fields=fields,
        apply=apply,
        base=base,
        user=user,
        password_env=password_env,
        verify_tls=verify_tls,
        timeout=timeout,
        client=client,
    )
    if out:
        report["out"] = save_json(out, report)
    return report


def _issue_update(
    issue: str,
    *,
    profile=None,
    summary: str = "",
    description_file: str = "",
    assignee: str = "",
    unassign: bool = False,
    status: str = "",
    transition: str = "",
    resolution: str = "",
    fields: str = "",
    apply: bool = False,
    base: str = "",
    user: str = "",
    password_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Build the issue update report; writing the `out` file is handled by `issue_update`.

    Assign the `assignee` via `PUT /issue/<key>/assignee` rather than a general field PUT,
    because projects without `assignee` on edit screens return 400 ("not on the appropriate
    screen").
    """
    issue = (issue or "").strip().upper()
    if not issue:
        raise ConfigError("не указан ключ задачи (--issue), например WEB-42")
    summary = (summary or "").strip()
    description_file = (description_file or "").strip()
    assignee = (assignee or "").strip()
    unassign = bool(unassign)
    if assignee and unassign:
        raise ConfigError("укажите либо --assignee, либо --unassign, не оба сразу")
    status = (status or "").strip()
    transition_spec = str(transition or "").strip()
    resolution = (resolution or "").strip()
    field_pairs = str(fields or "").strip()
    if resolution and not (status or transition_spec):
        raise ConfigError(
            "решение ставится только переходом: вместе с --resolution назовите статус "
            "(--status) или переход (--transition) – правкой задачи решение не записать"
        )
    edit_fields = bool(field_pairs and not (status or transition_spec))
    # Parse the fields string before the first API request to fail fast on syntax errors.
    given = workflow.given_fields(field_pairs, resolution)
    if edit_fields and not given:
        raise ConfigError("укажите поля в --fields как имя=значение")
    if not (summary or description_file or assignee or unassign or status or transition_spec or edit_fields):
        raise ConfigError(
            "нечего менять: укажите --summary, --description-file, --assignee, --unassign, "
            "--status и/или --transition, --fields (описание задаётся файлом UTF-8, а не строкой)"
        )
    profile = need_profile(profile)
    if client is None:
        client = jira.api(
            profile, base, user=user, password_env=password_env,
            verify_tls=verify_tls, timeout=timeout,
        )

    report = {
        "ok": True,
        "mode": "apply" if apply else "dry-run",
        "profile": profile.name,
        "source": profile.source,
        "issue": issue,
    }
    card = (getattr(client, "issue_fields", "") or jira.FIELDS).split(",")
    card = [item.strip() for item in card if item.strip()]
    want_transition = bool(status or transition_spec)
    if (edit_fields or want_transition) and "status" not in card:
        card.append("status")
    if want_transition:
        for req_field in ("issuetype", "subtasks"):
            if req_field not in card:
                card.append(req_field)
    read_fields = ",".join(card) if (edit_fields or want_transition) else ""
    data, reply = jira.issue(client, issue, fields=read_fields)
    if not data:
        return {**report, "ok": False, "error": jira.explain(reply, issue)}
    report["current"] = jira.issue_card(data)
    before_status = (data.get("fields") or {}).get("status") or {}
    if edit_fields and not (before_status.get("id") or before_status.get("name")):
        return {**report, "ok": False, "error": "Не удалось прочитать исходный статус задачи"}

    fields = {}
    changes = {}
    if summary:
        fields["summary"] = summary
        changes["summary"] = summary
    if description_file:
        raw_text = read_text(description_file)
        norm = jiramarkup.normalize_report(raw_text)
        text = norm["text"]
        fields["description"] = text
        changes["description"] = f"{len(text)} символов из {description_file}"
        report["markup"] = jiramarkup.markup_summary(norm, include_preview=not apply)
    if assignee:
        changes["assignee"] = assignee
    elif unassign:
        changes["assignee"] = None
    report["changes"] = changes

    # The EDIT screen is configured separately from the create screen: a field available on
    # creation may not be editable later. Reject before sending, otherwise the server returns
    # 400 with a foreign UI field name.
    screen, meta_reply = jira.editmeta(client, issue)
    if not screen and not meta_reply.ok:
        return {**report, "ok": False, "error": jira.explain(meta_reply, issue)}
    closed = [name for name in fields if screen and not jira.screen_field(screen, name)]
    if closed:
        return {
            **report,
            "ok": False,
            "error": (
                f"у задачи {issue} эти поля недоступны для записи: " + ", ".join(closed)
                + " – экран редактирования настроен без них, правьте в интерфейсе Jira"
            ),
        }

    edited = {}
    if edit_fields:
        for item in _named_fields(client, screen, field_pairs, issue, editing=True):
            key = item["id"]
            if key in fields:
                raise ConfigError(f"поле {key} задано отдельным ключом и в --fields")
            edited[key] = item["sent"]
        fields.update(edited)
        changes.update(edited)

    # Status: look up the transition by target status NAME, matching task-close
    # (workflow.pick_transition). Transition IDs are not stored in the profile because they
    # belong to a workflow scheme, and issue types in the same project can use different
    # workflows. Use --transition (by name or ID) when multiple transitions lead to the target
    # status.
    transition = None
    already = False
    moving = {}
    transition_screen = {}
    missing = []
    open_subtasks = []
    if status or transition_spec:
        already = bool(status) and not transition_spec and jira.is_done(data, status)
        if already:
            report["status-change"] = {
                "from": report["current"]["status"],
                "to": report["current"]["status"],
                "already": True,
            }
        else:
            items, treply = jira.transitions(client, issue, fields=True)
            found, refusal = _chosen_transition(items, treply, issue, status, transition_spec)
            if refusal:
                return {**report, "ok": False, "error": refusal}
            transition = found.get("id")
            report["transition"] = jira.transition_card(found)
            status = status or report["transition"]["to"] or ""
            transition_screen = found.get("fields") or {}
            screen = transition_screen
            if resolution:
                meta = screen.get("resolution")
                if not meta:
                    return {
                        **report,
                        "ok": False,
                        "error": (
                            f"у перехода {transition} \"{found.get('name')}\" на экране нет решения "
                            "(resolution): с этим переходом его не передать"
                            + (
                                "; поля экрана – " + ", ".join(jira.screen_names(screen))
                                if screen else "; экрана у перехода нет вовсе"
                            )
                        ),
                    }
            # Prepare transition screen fields using the same mechanics as the jira task-close
            # step: reject fields absent from the screen, resolve allowed values to IDs, and
            # report empty required fields (from the screen and profile workflow.required)
            # upfront. Duplicate option names (e.g., "Готово" matching both 1 and 10602) are
            # disambiguated using the workflow values for this issue type.
            settings = profile.settings(issue)
            kind = (data.get("fields") or {}).get("issuetype") or {}
            flow = settings.workflow_for(str(kind.get("id") or ""), str(kind.get("name") or ""))
            walk = workflow.Walk(
                client, issue, targets=(status,), given=given, fields=field_pairs,
                transition=transition_spec, apply=apply,
                preferred=flow,
            )
            walk.data = data
            walk.read_fields = list(card)
            prepared = walk.prepare(found)
            if prepared.get("refusal"):
                return {**report, "ok": False, "error": prepared["refusal"]}
            moving = prepared["send"]
            # Disambiguate duplicate names by the screen field name, as named by Walk.prepare.
            picked = prepared.get("picked") or {}
            others = []
            for key, text in prepared["labels"].items():
                if key == "resolution":
                    continue
                name = (screen.get(key) or {}).get("name") or key
                item = {"id": key, "name": name, "sent": text}
                if picked.get(name):
                    item["picked"] = picked[name]
                others.append(item)
            if others:
                report["transition-fields"] = others
            if "resolution" in moving:
                report["resolution"] = {"sent": prepared["labels"].get("resolution")}
                chosen = picked.get((screen.get("resolution") or {}).get("name") or "resolution")
                if chosen:
                    report["resolution"]["picked"] = chosen
            # Report fields required by the transition screen or profile workflow.required
            # upfront, as the workflow may auto-populate them or the server may reject the
            # request with 400.
            missing = list(prepared["missing"])
            seen_missing = {item["id"] for item in missing}
            if flow:
                extra_need = []
                for spec in flow.required_for(status):
                    matched_key = jira.screen_lookup(screen, spec)
                    if matched_key and matched_key not in moving and matched_key not in seen_missing:
                        extra_need.append(matched_key)
                unread_extra = [key for key in extra_need if key not in walk.read_fields]
                if unread_extra:
                    walk.read(unread_extra)
                for key in extra_need:
                    if not jira.is_empty(walk.stored(key)):
                        continue
                    missing.append(workflow.missing_card(key, screen.get(key) or {}, status))
                    seen_missing.add(key)
            if missing:
                report["transition-required"] = [item["name"] for item in missing]
                report["missing-fields"] = missing
                report["rerun-keys"] = workflow.rerun_keys(missing, field_pairs)
            subtask_targets = settings.done_status
            open_subtasks = [
                workflow.subtask_card(sub)
                for sub in ((data.get("fields") or {}).get("subtasks") or [])
                if workflow.subtask_open(sub, subtask_targets)
            ]
            if open_subtasks:
                report["open-subtasks"] = open_subtasks

    if already and field_pairs:
        report["warning"] = (
            f"поля экрана перехода (--fields) не отправлены: задача уже в статусе "
            f"\"{report['current']['status']}\", перехода нет"
        )
    if already and not fields and not assignee and not unassign:
        # Nothing left to update - succeed regardless of --apply (like "already closed" in
        # task-close), since there is nothing to write.
        return {
            **report,
            "status": "skip",
            "message": f"задача {issue}: статус уже \"{report['current']['status']}\"",
        }

    if not apply:
        parts = []
        if changes:
            parts.append("изменить: " + ", ".join(sorted(changes)))
        if status:
            if already:
                parts.append(f"статус уже \"{report['current']['status']}\"")
            else:
                required_hint = ""
                if report.get("missing-fields"):
                    named_req = ", ".join(
                        f"{item['name']} ({item['id']})" for item in report["missing-fields"]
                    )
                    required_hint = (
                        f"; экран перехода отмечает обязательными: {named_req}"
                        " – без значения их ставит процесс либо отказывает сервер"
                        + (
                            f"; назвать значения – {report['rerun-keys']}"
                            if report.get("rerun-keys") else ""
                        )
                    )
                subtasks_hint = (
                    f"; открытые подзадачи ({len(open_subtasks)}): "
                    + workflow.subtask_words(open_subtasks)
                    if open_subtasks else ""
                )
                parts.append(
                    f"перевести статус \"{report['current']['status']}\" → \"{status}\" "
                    f"переходом {transition}"
                    + _transition_fields_words(report)
                    + required_hint
                    + subtasks_hint
                )
        return {
            **report,
            "status": "planned",
            "message": f"задача {issue}: " + "; ".join(parts),
            "needs": "--apply",
        }

    if fields:
        reply = jira.update_issue(client, issue, fields)
        if not reply.ok:
            return {**report, "ok": False, "error": jira.explain(reply, issue)}
    if assignee:
        reply = jira.assign(client, issue, assignee)
        if not reply.ok:
            return {
                **report,
                "ok": False,
                "error": "исполнитель не назначен: " + jira.explain(reply, issue)
                + (" (поля задачи уже записаны)" if fields else ""),
            }
    elif unassign:
        reply = jira.assign(client, issue, None)
        if not reply.ok:
            return {
                **report,
                "ok": False,
                "error": "исполнитель не снят: " + jira.explain(reply, issue)
                + (" (поля задачи уже записаны)" if fields else ""),
            }
    if transition:
        moved = jira.do_transition(client, issue, transition, fields=moving or None)
        if not moved.ok:
            failed_missing = workflow.failed_transition_missing(
                moved, transition_screen, status, missing, client=client, issue=issue,
            )
            if failed_missing:
                report["transition-required"] = [item["name"] for item in failed_missing]
                report["missing-fields"] = failed_missing
                report["rerun-keys"] = workflow.rerun_keys(failed_missing, field_pairs)
            error_parts = [
                "статус не изменён: " + jira.explain(moved, issue)
                + (" (прочие поля уже записаны)" if (fields or assignee) else "")
            ]
            if failed_missing:
                hint = "обязательные поля экрана перехода: " + workflow.missing_words(failed_missing)
                if report.get("rerun-keys"):
                    hint += f" – повторить со значениями: {report['rerun-keys']}"
                error_parts.append(hint)
            if open_subtasks:
                error_parts.append("открытые подзадачи: " + workflow.subtask_words(open_subtasks))
            return {
                **report,
                "ok": False,
                "error": "; ".join(error_parts),
            }
    # Re-read updated fields EXPLICITLY by name: Jira returns only requested fields, and the
    # profile's field list omits description, which would make verification compare sent text
    # against empty. Force status the same way as assignee, since the profile's issue-fields
    # might omit it after a transition.
    wanted = ",".join(
        dict.fromkeys(
            card + list(fields)
            + (["assignee"] if (assignee or unassign) else [])
            + (["status"] if status else [])
            # Transition screen fields (including resolution): also verified by re-reading.
            + list(moving)
        )
    )
    saved, read_reply = jira.issue(
        client, issue, fields=wanted, expand="renderedFields" if description_file else ""
    )
    if not saved:
        return {**report, "ok": False, "error": jira.explain(read_reply, issue)}
    report["saved"] = jira.issue_card(saved)
    stored = saved.get("fields") or {}
    mismatched = []
    if summary and (stored.get("summary") or "").strip() != summary:
        mismatched.append("summary")
    if assignee:
        # Use the SAME field shape as issue-create (login, assignment path, and value after
        # re-read) so report parsing matches assignee.how consistently across commands. Updates
        # always use a single path because assignee is absent from project screens and requires
        # a separate operation.
        stored_login = jira.assignee_login(saved)
        report["assignee"] = {
            "login": assignee,
            "how": "assign-endpoint",
            "stored": stored_login or None,
        }
        if not jira.same_login(stored_login or "", assignee):
            mismatched.append("assignee")
    elif unassign:
        stored_login = jira.assignee_login(saved)
        report["assignee"] = {
            "login": None,
            "how": "assign-endpoint",
            "stored": stored_login or None,
        }
        if stored_login:
            mismatched.append("assignee")
    # Line endings are a server representation detail, not data: sent text always uses \n
    # (universal newlines), while the server may store \r\n.
    stored_description = (stored.get("description") or "").replace("\r\n", "\n").replace("\r", "\n")
    if description_file and stored_description != fields["description"]:
        mismatched.append("description")
    render_check = None
    if description_file:
        render_check = jiramarkup.check_rendered_field(
            (saved.get("renderedFields") or {}).get("description"),
            source="renderedFields",
        )
        report["render-check"] = render_check
    mismatched.extend(
        key for key, sent in edited.items()
        if key not in stored or not _edit_value_matches(sent, stored[key])
    )
    if edit_fields:
        status_key = "id" if before_status.get("id") else "name"
        if (stored.get("status") or {}).get(status_key) != before_status[status_key]:
            mismatched.append("status")
    if transition:
        report["status-change"] = {
            "from": report["current"]["status"],
            "to": report["saved"]["status"],
            "already": False,
        }
        if not jira.is_done(saved, status):
            mismatched.append("status")
        if "resolution" in moving:
            _resolution_check(report, saved, moving["resolution"], transition)
        _transition_fields_check(report, stored, moving, transition)
    if mismatched:
        return {
            **report,
            "ok": False,
            "status": "mismatch",
            "error": "записанное не совпало с отправленным: " + ", ".join(mismatched),
        }
    if render_check is not None and not render_check["ok"]:
        return {
            **report,
            "ok": False,
            "status": "render-error",
            "verified": False,
            "error": "проверка рендера описания выявила ошибки: " + "; ".join(render_check["problems"]),
        }
    parts = []
    if fields or assignee or unassign:
        parts.append(f"задача {issue} обновлена")
    if status:
        change = report.get("status-change") or {}
        if change.get("already"):
            parts.append(f"статус уже \"{change['to']}\"")
        else:
            parts.append(f"статус \"{change['from']}\" → \"{change['to']}\"")
    if not parts:
        parts.append(f"задача {issue} обновлена")
    message = "; ".join(parts) + " (перечитано)"
    if report.get("warning"):
        message += f". ВНИМАНИЕ: {report['warning']}"
    return {**report, "status": "updated", "message": message}


def _edit_value_matches(sent, stored) -> bool:
    """Jira expands references into objects and may reorder list values."""
    if isinstance(sent, dict):
        return isinstance(stored, dict) and all(
            key in stored and str(value) == str(stored[key]) for key, value in sent.items()
        )
    if isinstance(sent, list):
        if not isinstance(stored, list) or len(sent) != len(stored):
            return False
        remaining = list(stored)
        for value in sent:
            index = next((i for i, item in enumerate(remaining) if _edit_value_matches(value, item)), None)
            if index is None:
                return False
            remaining.pop(index)
        return True
    if isinstance(sent, str) and isinstance(stored, str):
        return sent == stored.replace("\r\n", "\n").replace("\r", "\n")
    return sent == stored or (sent == "" and stored is None)


def _chosen_transition(items, reply, issue: str, status: str, spec: str) -> tuple:
    """Resolve the status transition, returning (transition, failure).

    Looks up by target status via workflow.pick_transition (same as jira task-close);
    without a target status, --transition selects from all available transitions.
    """
    if not status:
        named = jira.transitions_named(items, spec)
        if len(named) == 1:
            return named[0], ""
        if len(named) > 1:
            return None, (
                f"переходов \"{spec}\" у задачи {issue} несколько ({jira.transition_words(named)}) "
                "– назовите номер"
            )
        return None, (
            f"перехода \"{spec}\" у задачи {issue} нет "
            + (
                f"(доступны: {jira.transition_words(items)})"
                if items else f"(список переходов не прочитан: HTTP {reply.status})"
            )
        )
    found, _how, refusal = workflow.pick_transition(items, (status,), spec)
    if refusal:
        return None, refusal
    if found:
        return found, ""
    available = jira.transition_targets(items)
    return None, (
        f"у задачи {issue} нет перехода в статус \"{status}\" "
        + (
            f"(доступны: {', '.join(available)})"
            if available else f"(список переходов не прочитан: HTTP {reply.status})"
        )
    )


def _transition_fields_words(report: dict) -> str:
    """Format transition payload (resolution and screen fields) as plan descriptions.

    Values disambiguated via the profile include the candidate set and reason in
    parentheses.
    """

    def chosen(item) -> str:
        notes = "; ".join(workflow.namesake_words(pick) for pick in item.get("picked") or [])
        return f" ({notes})" if notes else ""

    words = ""
    resolution = report.get("resolution") or {}
    if resolution.get("sent"):
        words += f" с решением {resolution['sent']}{chosen(resolution)}"
    others = report.get("transition-fields") or []
    if others:
        words += ", поля перехода: " + "; ".join(
            f"{item['name']} = {item['sent']}{chosen(item)}" for item in others
        )
    return words


def _transition_fields_check(report: dict, stored: dict, moving: dict, transition) -> None:
    """Verify that transition screen fields persisted by comparing re-read values against empty.

    If the requested status succeeded but a post-function cleared a field, emit a warning
    with the field name rather than a mismatch error (fixing the post-function requires a
    Jira admin).
    """
    lost = []
    for item in report.get("transition-fields") or []:
        if item["id"] not in moving:
            continue
        item["kept"] = not jira.is_empty((stored or {}).get(item["id"]))
        if not item["kept"]:
            lost.append(item["name"])
    if lost:
        words = (
            f"после перехода {transition} пусты поля экрана: " + ", ".join(lost)
            + " – их сбрасывает сам процесс (постфункция перехода) либо поле не хранится в "
            "задаче; это настройка процесса у администратора Jira"
        )
        report["warning"] = f"{report['warning']}; {words}" if report.get("warning") else words


def _resolution_check(report: dict, saved, sent: dict, transition) -> None:
    """Verify that the resolution sent with the transition persisted by comparing re-read vs. sent.

    Some legacy workflow transitions clear resolution automatically ("Готово -> None" in
    history); treat this as a warning rather than a mismatch since the target status
    succeeded and only a Jira admin can fix the post-function.
    """
    stored = jira.resolution_card(saved)
    kept = bool(stored) and str(stored.get("id")) == str(sent.get("id"))
    report["resolution"] = {
        **(report.get("resolution") or {}),
        "stored": f"{stored.get('id')} {stored.get('name')}" if stored else None,
        "kept": kept,
    }
    if not kept:
        report["warning"] = (
            f"решение {report['resolution'].get('sent')} не сохранилось после перехода "
            f"{transition}: в задаче "
            + (f"решение {stored.get('id')} {stored.get('name')}" if stored else "решения нет")
            + " – его сбрасывает сам процесс (постфункция перехода); это настройка процесса "
            "у администратора Jira, команда её не лечит"
        )


# -- issue read -------------------------------------------------------------------

#: Number of description characters returned without --body (matches confluence-get storage
#: preview).
DESCRIPTION_PREVIEW = 1000

_UNSAFE_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]+')
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def _safe_attachment_filename(filename: str, att_id: str, used: set[str]) -> str:
    """Build a safe attachment filename free of path traversal, special characters, and collisions.
    """
    raw = str(filename or "").replace("\\", "/").split("/")[-1].strip()
    cleaned = _UNSAFE_FILENAME_RE.sub("_", raw).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        cleaned = f"attachment-{att_id}" if att_id else "attachment"
    if cleaned.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = "_" + cleaned
    stem = Path(cleaned).stem
    suffix = Path(cleaned).suffix
    candidate = cleaned
    if candidate.casefold() in used:
        if att_id:
            candidate = f"{stem}-{att_id}{suffix}"
        counter = 2
        while candidate.casefold() in used:
            candidate = f"{stem}-{att_id or 'dup'}-{counter}{suffix}"
            counter += 1
    used.add(candidate.casefold())
    return candidate


def _normalize_attachment_filters(value) -> list[str]:
    """Normalize an attachment filter (string, scalar, or collection) to a list of non-empty
    values.
    """
    if value is None or isinstance(value, bool) or value == "":
        return []
    if isinstance(value, bytes):
        items = [value.decode("utf-8", errors="replace")]
    elif isinstance(value, (str, dict)):
        items = [value]
    elif hasattr(value, "__iter__"):
        items = list(value)
    else:
        items = [value]
    return [str(item).strip() for item in items if item is not None and str(item).strip()]


def _download_issue_attachments(
    client,
    raw_attachments: list[dict],
    target_dir: str,
    filters: list[str],
) -> dict:
    """Download selected (or all) issue attachments to target_dir with path traversal protection.
    """
    dest = Path(target_dir).resolve()
    selected: list[dict] = []
    not_found: list[str] = []
    if filters:
        seen_ids: set[int] = set()
        for wanted in filters:
            wanted_cf = wanted.casefold()
            matched = [
                (idx, item)
                for idx, item in enumerate(raw_attachments)
                if str(item.get("id") or "").strip() == wanted
                or str(item.get("filename") or "").strip() == wanted
                or str(item.get("filename") or "").strip().casefold() == wanted_cf
            ]
            if not matched:
                not_found.append(wanted)
                continue
            for idx, item in matched:
                if idx not in seen_ids:
                    seen_ids.add(idx)
                    selected.append(item)
    else:
        selected = list(raw_attachments)

    downloaded: list[dict] = []
    failed: list[dict] = []
    used_names: set[str] = set()
    for item in selected:
        att_id = str(item.get("id") or "")
        orig_name = str(item.get("filename") or "")
        safe_name = _safe_attachment_filename(orig_name, att_id, used_names)
        out_path = (dest / safe_name).resolve()
        if out_path.parent != dest:
            failed.append({
                "id": att_id,
                "filename": orig_name,
                "error": f"небезопасный путь сохранения за пределами каталога: {safe_name}",
            })
            continue
        try:
            body, reply = jira.download_attachment(client, item)
        except (TransportError, ConfigError) as error:
            failed.append({"id": att_id, "filename": orig_name, "error": str(error)})
            continue
        if body is None:
            failed.append({
                "id": att_id,
                "filename": orig_name,
                "http-status": reply.status,
                "error": f"не удалось скачать вложение {orig_name or att_id}: HTTP {reply.status}",
            })
            continue
        try:
            written = save_bytes(str(out_path), body)
        except OSError as error:
            failed.append({
                "id": att_id,
                "filename": orig_name,
                "error": f"не удалось сохранить вложение {orig_name or att_id} в {out_path}: {error}",
            })
            continue
        entry = {
            "id": att_id,
            "filename": orig_name,
            "path": written,
            "size": len(body),
        }
        if safe_name != orig_name:
            entry["saved-as"] = safe_name
        downloaded.append(entry)
    return {
        "downloaded": downloaded,
        "failed": failed,
        "not_found": not_found,
    }


def issue_get(
    issue: str = "",
    *,
    key: str = "",
    profile=None,
    out: str = "",
    body: bool = False,
    comments: bool = False,
    custom_fields: bool = False,
    editmeta: bool = False,
    download_attachments: str = "",
    attachment=(),
    base: str = "",
    user: str = "",
    password_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Read an issue: description, status, people, links, attachments, custom fields, and web
    links.

    Read-only command. Returns the first DESCRIPTION_PREVIEW characters of the description
    in the response (or the full text when body is set) and writes raw UTF-8 to out,
    matching confluence-get storage behavior. Populated custom fields (customfield_*) and
    the attachment list are fetched with the issue via expand=names, while remote links and
    editmeta are fetched in separate non-fatal requests; download_attachments saves all or
    attachment-filtered files into the target directory using safe filenames.
    """
    issue_key = (issue or "").strip().upper()
    alias_key = (key or "").strip().upper()
    if issue_key and alias_key and issue_key != alias_key:
        raise ConfigError(
            f"указаны два разных ключа задачи: issue={issue_key} и key={alias_key}; оставьте один"
        )
    key = issue_key or alias_key
    if not key:
        raise ConfigError("не указан ключ задачи, например WEB-236")
    download_dir = str(download_attachments or "").strip()
    attachment_filters = _normalize_attachment_filters(attachment)
    if attachment_filters and not download_dir:
        raise ConfigError("ключ --attachment задаётся вместе с --download-attachments")
    if client is None:
        client = jira.api(
            need_profile(profile), base, user=user, password_env=password_env,
            verify_tls=verify_tls, timeout=timeout,
        )
    data, reply = jira.issue(client, key, fields=jira.ISSUE_GET_FIELDS, expand="names")
    if not data:
        # Keep HTTP status code in a separate field, since status holds the Jira issue status.
        return {
            "ok": False,
            "issue": key,
            "http-status": reply.status,
            "error": jira.explain(reply, key),
        }
    root = jira.server_root(client)
    report = {"ok": True, **jira.issue_details(data, root)}
    raw_attachments = jira.issue_attachments(data)
    if raw_attachments:
        report["attachments"] = [jira.attachment_card(item) for item in raw_attachments]
    custom = jira.custom_fields(data)
    if custom or custom_fields:
        report["custom-fields"] = custom
    found, answer = jira.remote_links(client, key)
    report["remote-links"] = [jira.remote_link_card(item) for item in found]
    if not answer.ok:
        report["remote-links-error"] = f"внешние ссылки не прочитаны: HTTP {answer.status}"
    if editmeta:
        screen, meta_reply = jira.editmeta(client, key)
        report["editmeta"] = jira.editmeta_fields(screen)
        if not meta_reply.ok:
            report["editmeta-error"] = f"экран редактирования не прочитан: HTTP {meta_reply.status}"
    if comments:
        raw_comments, comments_reply = jira.comments(client, key)
        report["comments"] = [jira.comment_details(item, root, key) for item in raw_comments]
        report["comments-total"] = len(report["comments"])
        if body:
            report["comments-full-body"] = True
        if not comments_reply.ok:
            report["comments-error"] = f"комментарии не прочитаны: HTTP {comments_reply.status}"
    description = (data.get("fields") or {}).get("description") or ""
    report["description-length"] = len(description)
    if out:
        report["out"] = save_text(out, description)
    if body or not out:
        report["description"] = description if body else description[:DESCRIPTION_PREVIEW]
        report["description-truncated"] = not body and len(description) > DESCRIPTION_PREVIEW
    if download_dir:
        dl = _download_issue_attachments(client, raw_attachments, download_dir, attachment_filters)
        report["downloaded-attachments"] = dl["downloaded"]
        problems = []
        if dl["not_found"]:
            report["attachments-not-found"] = dl["not_found"]
            problems.append("вложения не найдены: " + ", ".join(dl["not_found"]))
        if dl["failed"]:
            report["attachments-failed"] = dl["failed"]
            problems.append(
                "ошибки скачивания вложений: "
                + "; ".join(item.get("error") or item.get("filename") or "" for item in dl["failed"])
            )
        if problems:
            err_msg = "; ".join(problems)
            report["attachments-error"] = err_msg
            report["ok"] = False
            report["error"] = err_msg
    return report


# -- issue comment ----------------------------------------------------------------


def issue_comment(
    issue: str,
    *,
    profile=None,
    body: str = "",
    body_file: str = "",
    file: str = "",  # noqa: A002 - alias of body_file
    apply: bool = False,
    base: str = "",
    user: str = "",
    password_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
) -> dict:
    """Add a comment to a Jira issue via --body or a UTF-8 --body-file (mutually exclusive,
    non-empty; dry-run by default).

    Idempotent on re-runs: matches existing comments by text (with or without --apply) to
    avoid duplicates, and verifies posted comments by re-reading the created comment ID.
    """
    key = (issue or "").strip().upper()
    if not key:
        raise ConfigError("не указан ключ задачи (--issue), например WEB-256")
    has_body = body is not None and str(body) != ""
    raw_body = "" if body is None else str(body)
    first_file = "" if body_file is None else str(body_file).strip()
    alias_file = "" if file is None else str(file).strip()
    if first_file and alias_file and first_file != alias_file:
        raise ConfigError(
            f"указаны два разных файла комментария: body_file={first_file} и file={alias_file}; оставьте один"
        )
    body_file = first_file or alias_file
    if has_body and body_file:
        raise ConfigError(
            "передайте текст комментария либо ключом --body, либо файлом --body-file, "
            "но не оба сразу"
        )
    if not has_body and not body_file:
        raise ConfigError(
            "не указан текст комментария: передайте --body или файл UTF-8 --body-file"
        )
    if body_file:
        raw_text = read_text(body_file)
        body_source = f"файл {body_file}"
    else:
        raw_text = raw_body
        body_source = "параметр --body"
    norm = jiramarkup.normalize_report(raw_text)
    text = norm["text"]
    wanted = jira.comment_text(text)
    if not wanted:
        if body_file:
            raise ConfigError(f"файл комментария пуст: {body_file}")
        raise ConfigError("текст комментария пуст (--body)")
    profile = need_profile(profile)
    if client is None:
        client = jira.api(
            profile, base, user=user, password_env=password_env,
            verify_tls=verify_tls, timeout=timeout,
        )
    report = {
        "ok": True,
        "mode": "apply" if apply else "dry-run",
        "profile": profile.name,
        "source": profile.source,
        "issue": key,
        "body-source": body_source,
        **({"body-file": body_file} if body_file else {}),
        "length": len(text),
        "markup": jiramarkup.markup_summary(norm, include_preview=not apply),
    }
    data, reply = jira.issue(client, key)
    if not data:
        return {**report, "ok": False, "error": jira.explain(reply, key)}
    report["current"] = jira.issue_card(data)
    root = jira.server_root(client)

    existing, listing = jira.comments(client, key)
    if not listing.ok:
        return {
            **report,
            "ok": False,
            "error": "комментарии задачи не прочитаны, повтор не проверить: "
            + jira.explain(listing, key),
        }
    report["comments-before"] = len(existing)
    same = [item for item in existing if jira.comment_text(item.get("body")) == wanted]
    if same:
        card = jira.comment_card(same[-1], root, key)
        return {
            **report,
            "status": "skip",
            "already": True,
            "comment": card,
            "message": f"такой комментарий у {key} уже есть: {card['url']}",
        }
    if not apply:
        plan_where = f" из {body_file}" if body_file else ""
        return {
            **report,
            "status": "planned",
            "message": f"добавить комментарий к {key}{plan_where}, знаков: {len(text)}",
            "needs": "--apply",
        }

    created, reply = jira.add_comment(client, key, text)
    if not created:
        return {**report, "ok": False, "error": "комментарий не добавлен: " + jira.explain(reply, key)}
    number = str(created.get("id") or "")
    report["comment"] = jira.comment_card(created, root, key)
    if not number:
        return {
            **report,
            "ok": False,
            "status": "mismatch",
            "error": f"Jira приняла комментарий к {key}, но не назвала его номер: перечитать нечем",
        }
    stored, read_reply = jira.comment(client, key, number, expand="renderedBody")
    if not stored:
        return {
            **report,
            "ok": False,
            "status": "mismatch",
            "error": f"комментарий {number} добавлен, но не перечитан: " + jira.explain(read_reply, key),
        }
    report["comment"] = jira.comment_card(stored, root, key)
    if jira.comment_text(stored.get("body")) != wanted:
        mismatch_what = f"файлом {body_file}" if body_file else "отправленным текстом"
        return {
            **report,
            "ok": False,
            "status": "mismatch",
            "verified": False,
            "error": f"комментарий {number} записан, но его текст разошёлся с {mismatch_what}",
        }
    render_check = jiramarkup.check_rendered_field(
        stored.get("renderedBody"),
        source="renderedBody",
    )
    report["render-check"] = render_check
    if not render_check["ok"]:
        return {
            **report,
            "ok": False,
            "status": "render-error",
            "verified": False,
            "error": f"комментарий {number} отрендерился с ошибками: " + "; ".join(render_check["problems"]),
        }
    return {
        **report,
        "status": "added",
        "verified": True,
        "message": f"комментарий добавлен к {key} и перечитан: {report['comment']['url']}",
    }


__all__ = [
    "DESCRIPTION_PREVIEW",
    "ROLE_KEYS",
    "doc_new",
    "issue_comment",
    "issue_create",
    "issue_get",
    "issue_update",
]

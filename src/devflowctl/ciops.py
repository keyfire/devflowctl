"""Operations for managing GitLab CI, Package Registry files, variables, and runners.

Mutating commands (ci-run, ci-retry, ci-cancel, ci-play, ci-packages --delete-file) run in
dry-run mode by default; real changes are sent to GitLab only when --apply is passed. Parameter
validation runs before any network requests.

Security rules:
- ci-vars NEVER returns, stores, or prints secret variable values or lengths - only metadata and has-value;
- ci-run and ci-play mask values of secret-like variable names in reports and never print variable values to progress output;
- ci-packages --download is protected against path traversal in both --out and the remote package filename.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from urllib.parse import quote

from . import gitlab, gitlabread
from .errors import ConfigError
from .httpjson import save_bytes

DEFAULT_VARS_LIMIT = 50
DEFAULT_RUNNERS_LIMIT = 50
DEFAULT_PACKAGE_FILES_LIMIT = 50

# Valid GitLab CI variable name.
VAR_KEY_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")

# Variable names whose values are considered sensitive and masked in reports.
SECRET_VAR_RE = re.compile(
    r"(?:secret|token|pass(?:word|wd|phrase)?|key|cred(?:ential)?s?|"
    r"auth|private|cert|cookie|session|jwt|bearer|pwd)",
    re.IGNORECASE,
)

# SHA-256 validation (64 hexadecimal characters).
SHA256_RE = re.compile(r"\A[0-9a-fA-F]{64}\Z")


def parse_positive_int(value, param_name: str, label: str) -> int | None:
    """Parse a positive integer (None or empty string -> None); otherwise raise ConfigError."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ConfigError(
            f"некорректный {label} ({param_name}={value!r}): ожидается положительное целое число"
        )
    if isinstance(value, int):
        if value <= 0:
            raise ConfigError(
                f"некорректный {label} ({param_name}={value}): ожидается положительное целое число"
            )
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if not raw.isdigit():
            raise ConfigError(
                f"некорректный {label} ({param_name}={value!r}): ожидается положительное целое число"
            )
        number = int(raw)
        if number <= 0:
            raise ConfigError(
                f"некорректный {label} ({param_name}={value!r}): ожидается положительное целое число"
            )
        return number
    raise ConfigError(
        f"некорректный {label} ({param_name}={value!r}): ожидается положительное целое число"
    )


def parse_limit(value, default: int, *, param_name: str = "--limit") -> int:
    """Parse record limit (1..PER_PAGE); non-positive values raise ConfigError before network
    calls.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    parsed = parse_positive_int(value, param_name, "предел записей")
    return min(parsed, gitlab.PER_PAGE)


def is_secret_var_name(key: str) -> bool:
    """Return whether a variable name looks like a secret, token, password, or key."""
    return bool(SECRET_VAR_RE.search(str(key or "")))


def _iter_var_entries(source) -> list[tuple[str, str]]:
    """Normalize a single variable source (str, list[str], dict) into a list of (key, value) pairs.
    """
    if source is None:
        return []
    if isinstance(source, dict):
        pairs = []
        for raw_key, raw_val in source.items():
            key = str(raw_key or "").strip()
            if not key or not VAR_KEY_RE.fullmatch(key):
                raise ConfigError(
                    f"некорректное имя переменной \"{raw_key}\": допустимы латиница, цифры и \"_\""
                )
            pairs.append((key, "" if raw_val is None else str(raw_val)))
        return pairs
    raw_items = [source] if isinstance(source, str) else list(source)
    pairs = []
    for item in raw_items:
        if item is None:
            continue
        text = str(item)
        if not text.strip():
            continue
        if "=" not in text:
            raise ConfigError(
                f"переменная \"{text}\" должна быть в формате KEY=VALUE"
            )
        raw_key, _, raw_val = text.partition("=")
        key = raw_key.strip()
        if not key or not VAR_KEY_RE.fullmatch(key):
            raise ConfigError(
                f"некорректное имя переменной \"{raw_key}\": "
                "допустимы латиница, цифры и \"_\" (начинается с буквы или \"_\")"
            )
        pairs.append((key, raw_val))
    return pairs


def parse_variables(var=None, variables=None) -> list[tuple[str, str]]:
    """Parse and validate --var / --variables before network requests."""
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for key, value in _iter_var_entries(var) + _iter_var_entries(variables):
        if key in seen:
            raise ConfigError(f"переменная \"{key}\" указана несколько раз")
        seen.add(key)
        pairs.append((key, value))
    return pairs


def safe_variables_view(pairs: list[tuple[str, str]]) -> list[dict]:
    """Format variables for reporting: secret values are masked."""
    view = []
    for key, value in pairs:
        if is_secret_var_name(key):
            view.append({"key": key, "value": "***", "masked": True})
        else:
            view.append({"key": key, "value": value, "masked": False})
    return view


def parse_bool_filter(value, param_name: str) -> bool | None:
    """Parse an optional boolean filter (None/"" -> None; true/false -> bool)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return None
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    raise ConfigError(
        f"некорректное значение {param_name}={value!r}: ожидается true или false"
    )


def parse_tag_list(tag) -> list[str]:
    """Parse a repeatable or comma-separated list of runner tags."""
    if tag is None:
        return []
    raw_items = [tag] if isinstance(tag, str) else list(tag)
    tags: list[str] = []
    for item in raw_items:
        if item is None:
            continue
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in tags:
                tags.append(cleaned)
    return tags


def validate_safe_out_path(out: str) -> Path:
    """Validate --out path against path traversal ("..") and NUL bytes."""
    raw = str(out or "").strip()
    if not raw:
        raise ConfigError("укажите путь сохранения ключом --out <файл>")
    if "\x00" in raw:
        raise ConfigError("недопустимый путь --out: содержит нулевой байт")
    parts = [part for part in re.split(r"[/\\]", raw) if part]
    if ".." in parts:
        raise ConfigError(
            f"недопустимый путь --out \"{raw}\": сегменты \"..\" запрещены (защита от path traversal)"
        )
    return Path(raw)


def validate_safe_filename(name: str, *, label: str = "имя файла") -> str:
    """Check that a filename is safe (single path segment, no separators or "..")."""
    text = str(name or "").strip()
    if not text:
        raise ConfigError(f"{label} пустое")
    if "\x00" in text or "/" in text or "\\" in text or ":" in text or text in (".", "..") or ".." in text:
        raise ConfigError(
            f"небезопасное {label} \"{text}\": пути и переходы каталогов запрещены (защита от path traversal)"
        )
    return text


def _reader(profile, **kwargs) -> gitlabread.Reader:
    return gitlabread.Reader(profile, **kwargs)


def _proj(project) -> str:
    return gitlab._project(project)


# -- pipeline and job management ----------------------------


def ci_run(
    *,
    profile=None,
    ref: str = "",
    var=None,
    variables=None,
    apply: bool = False,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Trigger a GitLab pipeline by --ref and --var variables (dry-run by default)."""
    ref_val = (ref or "").strip()
    if not ref_val:
        raise ConfigError("укажите ветку или тег для запуска конвейера ключом --ref <ветка|тег>")
    pairs = parse_variables(var, variables)
    keys = [key for key, _ in pairs]
    masked = safe_variables_view(pairs)

    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    endpoint = f"POST /projects/{_proj(reader.project)}/pipeline"
    vars_note = f", переменные: {', '.join(keys)}" if keys else ""
    if not apply:
        reader.say(f"сухой прогон ci-run: {reader.project}, ref={ref_val}{vars_note}")
        return reader.report(
            mode="dry-run",
            action="run",
            status="planned",
            needs="--apply",
            ref=ref_val,
            **{
                "variable-keys": keys,
                "variables": masked,
                "endpoint": endpoint,
            },
            message=f"будет запущен конвейер для {ref_val} в проекте {reader.project}{vars_note}",
        )

    reader.say(f"запуск конвейера для {ref_val} в проекте {reader.project}{vars_note}")
    payload: dict = {"ref": ref_val}
    if pairs:
        payload["variables"] = [{"key": key, "value": value} for key, value in pairs]
    reply = reader.client.post(f"projects/{_proj(reader.project)}/pipeline", payload=payload)
    if not reply.ok or not isinstance(reply.data, dict):
        return reader.refuse(
            gitlab.explain(reply, f"запуск конвейера для {ref_val}"),
            mode="apply",
            action="run",
            ref=ref_val,
            **{"variable-keys": keys},
            **reply.brief(),
        )
    data = reply.data
    web_url = str(data.get("web_url") or "")
    return reader.report(
        mode="apply",
        action="run",
        id=data.get("id"),
        status=data.get("status"),
        ref=data.get("ref") or ref_val,
        sha=data.get("sha") or "",
        **{
            "web-url": web_url,
            "url": web_url,
            "pipeline": gitlab.pipeline_card(data),
            "variable-keys": keys,
            "variables": masked,
        },
        message=f"запущен конвейер #{data.get('id')} ({data.get('status')}) для {data.get('ref') or ref_val}",
    )


def resolve_positive_int_alias(
    primary,
    alias,
    primary_name: str,
    alias_name: str,
    label: str,
) -> int | None:
    """Resolve a positive integer parameter and its alias before any network call."""
    first = parse_positive_int(primary, primary_name, label)
    second = parse_positive_int(alias, alias_name, label)
    if first is not None and second is not None and first != second:
        raise ConfigError(
            f"указаны два разных {label}: {primary_name}={first} и {alias_name}={second}; оставьте один"
        )
    return first if first is not None else second


def _resolve_job_or_pipeline(
    job,
    pipeline,
    *,
    job_id=None,
    pipeline_id=None,
    action_word: str,
) -> tuple[str, int]:
    """Validate mutually exclusive --job / --pipeline pair before network requests."""
    resolved_job = resolve_positive_int_alias(
        job, job_id, "--job", "--job-id", "номера джобы"
    )
    resolved_pipeline = resolve_positive_int_alias(
        pipeline, pipeline_id, "--pipeline", "--pipeline-id", "номера конвейера"
    )
    if resolved_job is not None and resolved_pipeline is not None:
        raise ConfigError(
            f"укажите что-то одно для {action_word}: --job или --pipeline"
        )
    if resolved_job is None and resolved_pipeline is None:
        raise ConfigError(
            f"укажите цель {action_word}: --job <номер> или --pipeline <номер>"
        )
    if resolved_job is not None:
        return "job", resolved_job
    return "pipeline", resolved_pipeline


def _ci_target_action(
    *,
    action: str,
    action_noun: str,
    verb_planned: str,
    verb_done: str,
    profile=None,
    job=None,
    job_id=None,
    pipeline=None,
    pipeline_id=None,
    apply: bool = False,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Shared implementation of ci-retry and ci-cancel for --job or --pipeline."""
    target_type, target_id = _resolve_job_or_pipeline(
        job, pipeline, job_id=job_id, pipeline_id=pipeline_id, action_word=action_noun
    )
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    resource = "jobs" if target_type == "job" else "pipelines"
    id_field = "job-id" if target_type == "job" else "pipeline-id"
    label = f"джобы #{target_id}" if target_type == "job" else f"конвейера #{target_id}"
    api_path = f"projects/{_proj(reader.project)}/{resource}/{target_id}/{action}"
    endpoint = f"POST /{api_path}"

    if not apply:
        reader.say(f"сухой прогон ci-{action}: {label} в проекте {reader.project}")
        return reader.report(
            mode="dry-run",
            action=action,
            status="planned",
            needs="--apply",
            **{
                "target-type": target_type,
                "target-id": target_id,
                id_field: target_id,
                "endpoint": endpoint,
            },
            message=f"{verb_planned} {label} в проекте {reader.project}",
        )

    reader.say(f"{action_noun} {label} в проекте {reader.project}")
    reply = reader.client.post(api_path)
    if not reply.ok or not isinstance(reply.data, dict):
        return reader.refuse(
            gitlab.explain(reply, f"{action_noun} {label}"),
            mode="apply",
            action=action,
            **{"target-type": target_type, "target-id": target_id, id_field: target_id},
            **reply.brief(),
        )
    data = reply.data
    web_url = str(data.get("web_url") or "")
    extra: dict = {
        "target-type": target_type,
        "target-id": target_id,
        id_field: target_id,
        "web-url": web_url,
        "url": web_url,
    }
    if target_type == "job":
        extra["name"] = data.get("name") or ""
        extra["stage"] = data.get("stage") or ""
        extra["ref"] = data.get("ref") or ""
        extra["job"] = gitlab.job_card(data)
        if action == "retry":
            extra["requested-job-id"] = target_id
    else:
        extra["ref"] = data.get("ref") or ""
        extra["sha"] = data.get("sha") or ""
        extra["pipeline"] = gitlab.pipeline_card(data)
    return reader.report(
        mode="apply",
        action=action,
        id=data.get("id"),
        status=data.get("status"),
        **extra,
        message=f"{verb_done} #{data.get('id')} ({data.get('status')})",
    )


def ci_retry(
    *,
    profile=None,
    job=None,
    job_id=None,
    pipeline=None,
    pipeline_id=None,
    apply: bool = False,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Retry a job (--job) or pipeline (--pipeline); dry-run by default."""
    return _ci_target_action(
        action="retry",
        action_noun="перезапуска",
        verb_planned="будет выполнен перезапуск",
        verb_done="перезапущен объект",
        profile=profile,
        job=job,
        job_id=job_id,
        pipeline=pipeline,
        pipeline_id=pipeline_id,
        apply=apply,
        repo=repo,
        project=project,
        gitlab_base=gitlab_base,
        token_env=token_env,
        verify_tls=verify_tls,
        timeout=timeout,
        client=client,
        log=log,
    )


def ci_cancel(
    *,
    profile=None,
    job=None,
    job_id=None,
    pipeline=None,
    pipeline_id=None,
    apply: bool = False,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Cancel a pipeline (--pipeline) or job (--job); dry-run by default."""
    return _ci_target_action(
        action="cancel",
        action_noun="отмены",
        verb_planned="будет выполнена отмена",
        verb_done="отменен объект",
        profile=profile,
        job=job,
        job_id=job_id,
        pipeline=pipeline,
        pipeline_id=pipeline_id,
        apply=apply,
        repo=repo,
        project=project,
        gitlab_base=gitlab_base,
        token_env=token_env,
        verify_tls=verify_tls,
        timeout=timeout,
        client=client,
        log=log,
    )


def ci_play(
    *,
    profile=None,
    job=None,
    job_id=None,
    var=None,
    variables=None,
    apply: bool = False,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Start a manual job (--job) with optional variables; dry-run by default."""
    resolved_job = resolve_positive_int_alias(job, job_id, "--job", "--job-id", "номер джобы")
    if resolved_job is None:
        raise ConfigError("укажите номер ручной джобы ключом --job <номер>")
    job_id = resolved_job
    pairs = parse_variables(var, variables)
    keys = [key for key, _ in pairs]
    masked = safe_variables_view(pairs)

    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    api_path = f"projects/{_proj(reader.project)}/jobs/{job_id}/play"
    endpoint = f"POST /{api_path}"
    vars_note = f", переменные: {', '.join(keys)}" if keys else ""

    if not apply:
        reader.say(f"сухой прогон ci-play: джоба #{job_id} в проекте {reader.project}{vars_note}")
        return reader.report(
            mode="dry-run",
            action="play",
            status="planned",
            needs="--apply",
            **{
                "target-type": "job",
                "target-id": job_id,
                "job-id": job_id,
                "variable-keys": keys,
                "variables": masked,
                "endpoint": endpoint,
            },
            message=f"будет запущена ручная джоба #{job_id} в проекте {reader.project}{vars_note}",
        )

    reader.say(f"запуск ручной джобы #{job_id} в проекте {reader.project}{vars_note}")
    payload = (
        {"job_variables_attributes": [{"key": key, "value": value} for key, value in pairs]}
        if pairs
        else None
    )
    reply = reader.client.post(api_path, payload=payload)
    if not reply.ok or not isinstance(reply.data, dict):
        return reader.refuse(
            gitlab.explain(reply, f"запуск ручной джобы #{job_id}"),
            mode="apply",
            action="play",
            **{"target-type": "job", "target-id": job_id, "job-id": job_id, "variable-keys": keys},
            **reply.brief(),
        )
    data = reply.data
    web_url = str(data.get("web_url") or "")
    return reader.report(
        mode="apply",
        action="play",
        id=data.get("id"),
        status=data.get("status"),
        name=data.get("name") or "",
        stage=data.get("stage") or "",
        ref=data.get("ref") or "",
        **{
            "target-type": "job",
            "target-id": job_id,
            "job-id": job_id,
            "web-url": web_url,
            "url": web_url,
            "job": gitlab.job_card(data),
            "variable-keys": keys,
            "variables": masked,
        },
        message=f"запущена джоба #{data.get('id')} {data.get('name') or ''} ({data.get('status')})".strip(),
    )


# -- Package Registry (files/download/delete), ci-vars, ci-runners --


def _package_file_card(item: dict) -> dict:
    """Compact summary card for a Package Registry package file."""
    card = {
        "id": item.get("id"),
        "file-name": item.get("file_name") or "",
        "size": item.get("size"),
        "created-at": item.get("created_at"),
    }
    for key, src in (("sha256", "file_sha256"), ("md5", "file_md5"), ("sha1", "file_sha1")):
        if item.get(src):
            card[key] = item[src]
    return card


def _package_download_path(project, pkg: dict, file_item: dict, package_id: int) -> str:
    """Build the relative GitLab API v4 path for downloading a package file."""
    explicit = str(file_item.get("download_path") or "").strip()
    if explicit.startswith("/api/v4/"):
        return explicit[len("/api/v4/"):]
    proj = _proj(project)
    ptype = str((pkg or {}).get("package_type") or "").strip().lower()
    pkg_name = str((pkg or {}).get("name") or "").strip()
    pkg_version = str((pkg or {}).get("version") or "").strip()
    file_name = str(file_item.get("file_name") or "").strip()
    file_sha256 = str(file_item.get("file_sha256") or "").strip()
    file_id = file_item.get("id")

    if ptype == "generic" and pkg_name and pkg_version and file_name:
        return (
            f"projects/{proj}/packages/generic/"
            f"{quote(pkg_name, safe='')}/{quote(pkg_version, safe='')}/{quote(file_name, safe='')}"
        )
    if ptype == "pypi" and file_sha256 and file_name:
        return (
            f"projects/{proj}/packages/pypi/files/"
            f"{quote(file_sha256, safe='')}/{quote(file_name, safe='')}"
        )
    if ptype == "maven" and pkg_name and pkg_version and file_name:
        return (
            f"projects/{proj}/packages/maven/"
            f"{quote(pkg_name, safe='/')}/{quote(pkg_version, safe='')}/{quote(file_name, safe='')}"
        )
    if ptype == "npm" and pkg_name and file_name:
        return (
            f"projects/{proj}/packages/npm/"
            f"{quote(pkg_name, safe='')}/-/{quote(file_name, safe='')}"
        )
    if ptype == "nuget" and pkg_name and pkg_version and file_name:
        return (
            f"projects/{proj}/packages/nuget/download/"
            f"{quote(pkg_name, safe='')}/{quote(pkg_version, safe='')}/{quote(file_name, safe='')}"
        )
    return f"projects/{proj}/packages/{package_id}/package_files/{file_id}/download"


def _resolve_download_target(out_raw: str, file_name: str) -> Path:
    """Resolve the target output path and validate it against path traversal."""
    safe_name = validate_safe_filename(file_name, label="имя файла пакета")
    base_path = validate_safe_out_path(out_raw)
    as_dir = out_raw.strip().endswith(("/", "\\")) or base_path.is_dir()
    if not as_dir:
        return base_path
    dest = base_path / safe_name
    base_resolved = base_path.resolve()
    dest_resolved = dest.resolve()
    try:
        dest_resolved.relative_to(base_resolved)
    except ValueError as error:
        raise ConfigError(
            f"небезопасный путь сохранения \"{dest}\" выходит за пределы каталога \"{base_path}\""
        ) from error
    return dest


def _find_package_file(items: list, selector: str) -> tuple[dict | None, str]:
    """Find a package file by ID (if numeric) or name (exact match, otherwise case-insensitive)."""
    wanted = selector.strip()
    if wanted.isdigit():
        wanted_id = int(wanted)
        for item in items:
            if isinstance(item, dict) and item.get("id") == wanted_id:
                return item, ""
    exact = [
        item for item in items
        if isinstance(item, dict) and str(item.get("file_name") or "") == wanted
    ]
    if len(exact) == 1:
        return exact[0], ""
    if len(exact) > 1:
        ids = ", ".join(str(item.get("id")) for item in exact)
        return None, f"имени \"{wanted}\" соответствует несколько файлов (id: {ids}) – укажите file_id"
    folded = wanted.casefold()
    ci_matches = [
        item for item in items
        if isinstance(item, dict) and str(item.get("file_name") or "").casefold() == folded
    ]
    if len(ci_matches) == 1:
        return ci_matches[0], ""
    if len(ci_matches) > 1:
        ids = ", ".join(str(item.get("id")) for item in ci_matches)
        return None, f"имени \"{wanted}\" соответствует несколько файлов (id: {ids}) – укажите file_id"
    return None, ""


def validate_generic_package_segment(value: str, *, label: str) -> str:
    """Validate a Generic Package name or version segment against separators, spaces, and traversal."""
    text = str(value or "").strip()
    if not text:
        raise ConfigError(f"{label} пустое")
    if (
        any(ord(char) < 32 for char in text)
        or any(char.isspace() for char in text)
        or "/" in text
        or "\\" in text
        or text in (".", "..")
        or ".." in text
    ):
        raise ConfigError(
            f'небезопасное {label} "{text}": пробелы, разделители путей и ".." запрещены'
        )
    return text


def validate_packages_mode(
    *,
    package_id=None,
    files: bool = False,
    download: str = "",
    out: str = "",
    delete_file=None,
    upload: bool = False,
    package_version: str = "",
    file: str = "",
    remote_name: str = "",
    apply: bool = False,
    package_type: str = "",
    package_name: str = "",
) -> dict | None:
    """Validate ci-packages mode before network requests.

    Returns None for a plain package list; otherwise returns a dict of parameters for the
    selected mode (files / download / delete-file / upload).
    """
    pkg_id = parse_positive_int(package_id, "--package-id", "номер пакета")
    del_id = parse_positive_int(delete_file, "--delete-file", "идентификатор файла пакета")
    dl_val = (download or "").strip()
    out_val = (out or "").strip()
    ver_val = (package_version or "").strip()
    file_val = (file or "").strip()
    remote_val = (remote_name or "").strip()
    pname_val = (package_name or "").strip()
    ptype_val = (package_type or "").strip()
    want_files = bool(files)
    want_download = bool(dl_val)
    want_delete = del_id is not None
    want_upload = bool(upload)

    if not any((
        pkg_id is not None,
        want_files,
        want_download,
        bool(out_val),
        want_delete,
        want_upload,
        bool(ver_val),
        bool(file_val),
        bool(remote_val),
        bool(apply),
    )):
        return None

    upload_only = [
        flag for flag, given in (
            ("--package-version", bool(ver_val)),
            ("--file", bool(file_val)),
            ("--remote-name", bool(remote_val)),
        ) if given
    ]
    if upload_only and not want_upload:
        raise ConfigError(", ".join(upload_only) + " используются только вместе с --upload")

    actions = [
        flag for flag, enabled in (
            ("--files", want_files),
            ("--download", want_download),
            ("--delete-file", want_delete),
            ("--upload", want_upload),
        ) if enabled
    ]
    if len(actions) > 1:
        raise ConfigError(
            "укажите одно действие для пакета: " + ", ".join(actions) + " взаимоисключающие"
        )

    if want_upload:
        if pkg_id is not None:
            raise ConfigError("--upload не сочетается с --package-id")
        if out_val:
            raise ConfigError("--out используется только вместе с --download")
        if ptype_val and ptype_val.lower() != "generic":
            raise ConfigError(f'--upload поддерживает только тип generic, а не "{ptype_val}"')
        if not pname_val:
            raise ConfigError("для --upload укажите имя пакета ключом --package-name <имя>")
        if not ver_val:
            raise ConfigError("для --upload укажите версию пакета ключом --package-version <версия>")
        if not file_val:
            raise ConfigError("для --upload укажите локальный файл ключом --file <путь>")
        if "\x00" in file_val:
            raise ConfigError("недопустимый путь --file: содержит нулевой байт")
        safe_pkg_name = validate_generic_package_segment(pname_val, label="имя пакета --package-name")
        safe_pkg_ver = validate_generic_package_segment(ver_val, label="версия пакета --package-version")
        local_path = Path(file_val)
        if not local_path.is_file():
            raise ConfigError(f"файл не найден – {local_path}")
        target_name = remote_val or local_path.name
        safe_remote = validate_safe_filename(target_name, label="имя файла --remote-name")
        return {
            "action": "upload",
            "package_name": safe_pkg_name,
            "package_version": safe_pkg_ver,
            "file": str(local_path),
            "remote_name": safe_remote,
            "apply": bool(apply),
        }

    if pkg_id is None:
        if actions:
            raise ConfigError(f"для {actions[0]} укажите номер пакета ключом --package-id <номер>")
        if out_val:
            raise ConfigError("--out используется только вместе с --download и --package-id")
        if apply:
            raise ConfigError("--apply используется только вместе с --delete-file или --upload")
        raise ConfigError("укажите номер пакета ключом --package-id <номер>")

    if ptype_val or pname_val:
        raise ConfigError(
            "--package-id не сочетается с фильтрами списка пакетов --package-type / --package-name"
        )
    if out_val and not want_download:
        raise ConfigError("--out используется только вместе с --download")
    if apply and not want_delete:
        raise ConfigError("--apply используется только вместе с --delete-file или --upload")

    if want_download:
        validate_safe_out_path(out_val)
        if not dl_val.isdigit():
            validate_safe_filename(dl_val, label="имя файла --download")
        return {"action": "download", "package_id": pkg_id, "download": dl_val, "out": out_val}
    if want_delete:
        return {"action": "delete-file", "package_id": pkg_id, "delete_file": del_id, "apply": bool(apply)}
    return {"action": "files", "package_id": pkg_id}


def ci_packages_action(
    mode: dict,
    *,
    profile=None,
    limit: int = DEFAULT_PACKAGE_FILES_LIMIT,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Execute extended ci-packages action: files, download, delete-file, or upload."""
    action = mode["action"]
    cap = parse_limit(limit, DEFAULT_PACKAGE_FILES_LIMIT)
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )

    if action == "upload":
        pkg_name = mode["package_name"]
        pkg_version = mode["package_version"]
        local_path = Path(mode["file"])
        remote_name = mode["remote_name"]
        apply = bool(mode.get("apply"))
        try:
            content = local_path.read_bytes()
        except OSError as error:
            raise ConfigError(f"не удалось прочитать файл {local_path} – {error}") from error
        size = len(content)
        digest = hashlib.sha256(content).hexdigest()
        upload_path = (
            f"projects/{_proj(reader.project)}/packages/generic/"
            f"{quote(pkg_name, safe='')}/{quote(pkg_version, safe='')}/{quote(remote_name, safe='')}"
        )
        endpoint = f"PUT /{upload_path}"
        upload_meta = {
            "package-type": "generic",
            "package-name": pkg_name,
            "package-version": pkg_version,
            "file": str(local_path.resolve()),
            "remote-name": remote_name,
            "bytes": size,
            "size": size,
            "sha256": digest,
            "endpoint": endpoint,
        }
        if not apply:
            reader.say(
                f'сухой прогон ci-packages --upload: "{remote_name}" ({size} байт) -> '
                f"{pkg_name}@{pkg_version} проекта {reader.project}"
            )
            return reader.report(
                mode="dry-run",
                action="upload",
                status="planned",
                needs="--apply",
                **upload_meta,
                message=(
                    f'будет загружен файл "{remote_name}" ({size} байт) в пакет '
                    f'generic "{pkg_name}" версии {pkg_version} проекта {reader.project}'
                ),
            )
        reader.say(
            f'загрузка файла "{remote_name}" ({size} байт) в {pkg_name}@{pkg_version} '
            f"проекта {reader.project}"
        )
        put_reply = reader.client.put(
            upload_path,
            data=content,
            headers={"Content-Type": "application/octet-stream"},
            retry=False,
        )
        if not put_reply.ok:
            return reader.refuse(
                gitlab.explain(
                    put_reply,
                    f'загрузка файла "{remote_name}" в пакет {pkg_name}@{pkg_version}',
                ),
                mode="apply",
                action="upload",
                **upload_meta,
                **put_reply.brief(),
            )
        pkgs, pkgs_reply = gitlab.project_packages(
            reader.client,
            reader.project,
            package_type="generic",
            package_name=pkg_name,
            limit=gitlab.PER_PAGE,
        )
        matched_pkg = (
            next(
                (
                    item for item in pkgs
                    if isinstance(item, dict)
                    and str(item.get("name") or "") == pkg_name
                    and str(item.get("version") or "") == pkg_version
                ),
                None,
            )
            if pkgs_reply.ok
            else None
        )
        verified = False
        matched_file = None
        pkg_id_found = matched_pkg.get("id") if matched_pkg else None
        if pkg_id_found is not None:
            pf_path = f"projects/{_proj(reader.project)}/packages/{pkg_id_found}/package_files"
            pf_items, pf_reply, _ = gitlab.paged(reader.client, pf_path)
            if pf_reply.ok and isinstance(pf_items, list):
                candidates = [
                    item for item in pf_items
                    if isinstance(item, dict) and str(item.get("file_name") or "") == remote_name
                ]
                for item in reversed(candidates):
                    remote_sha = str(item.get("file_sha256") or "").strip().lower()
                    if remote_sha and remote_sha == digest.lower():
                        matched_file = item
                        verified = True
                        break
                if not verified:
                    for item in reversed(candidates):
                        if not str(item.get("file_sha256") or "").strip() and item.get("size") == size:
                            matched_file = item
                            verified = True
                            break
        if not verified:
            return reader.refuse(
                f'файл "{remote_name}" в пакете generic "{pkg_name}" версии {pkg_version} '
                "не подтвержден при перечитывании Package Registry",
                mode="apply",
                action="upload",
                **{**upload_meta, "package-id": pkg_id_found, "verified": False},
            )
        file_card = _package_file_card(matched_file)
        return reader.report(
            mode="apply",
            action="upload",
            status="uploaded",
            **{
                **upload_meta,
                "package-id": pkg_id_found,
                "file-id": matched_file.get("id"),
                "verified": True,
                "file-card": file_card,
            },
            message=(
                f'загружен файл "{remote_name}" ({size} байт) в пакет '
                f'generic "{pkg_name}" версии {pkg_version} (подтверждено перечитыванием)'
            ),
        )

    pkg_id = mode["package_id"]
    files_path = f"projects/{_proj(reader.project)}/packages/{pkg_id}/package_files"

    if action == "files":
        reader.say(f"файлы пакета #{pkg_id} проекта {reader.project}")
        items, reply, complete = gitlab.paged(reader.client, files_path)
        if not reply.ok or not isinstance(reply.data, list):
            return reader.refuse(
                gitlab.explain(reply, f"файлы пакета #{pkg_id}"),
                action="files",
                **{"package-id": pkg_id},
                **reply.brief(),
            )
        cards = [_package_file_card(item) for item in items if isinstance(item, dict)][:cap]
        return reader.report(
            action="files",
            **{"package-id": pkg_id},
            count=len(cards),
            total=len(items),
            complete=complete and len(items) <= cap,
            files=cards,
        )

    if action == "download":
        selector = mode["download"]
        out_raw = mode["out"]
        reader.say(f"скачивание файла \"{selector}\" из пакета #{pkg_id} проекта {reader.project}")
        pkg_reply = reader.client.get(f"projects/{_proj(reader.project)}/packages/{pkg_id}")
        if not pkg_reply.ok or not isinstance(pkg_reply.data, dict):
            return reader.refuse(
                gitlab.explain(pkg_reply, f"пакет #{pkg_id}"),
                action="download",
                **{"package-id": pkg_id},
                **pkg_reply.brief(),
            )
        pkg_data = pkg_reply.data
        items, files_reply, _ = gitlab.paged(reader.client, files_path)
        if not files_reply.ok or not isinstance(files_reply.data, list):
            return reader.refuse(
                gitlab.explain(files_reply, f"файлы пакета #{pkg_id}"),
                action="download",
                **{"package-id": pkg_id},
                **files_reply.brief(),
            )
        matched, err = _find_package_file(items, selector)
        if err:
            return reader.refuse(err, action="download", **{"package-id": pkg_id})
        if matched is None:
            names = [str(item.get("file_name") or item.get("id")) for item in items if isinstance(item, dict)]
            hint = f"; доступные: {', '.join(names[:10])}" if names else "; в пакете нет файлов"
            return reader.refuse(
                f"файл \"{selector}\" в пакете #{pkg_id} не найден{hint}",
                action="download",
                **{"package-id": pkg_id},
            )
        file_name = str(matched.get("file_name") or "")
        dest_path = _resolve_download_target(out_raw, file_name)
        dl_path = _package_download_path(reader.project, pkg_data, matched, pkg_id)
        dl_reply = reader.client.get(dl_path, headers=gitlab.BINARY)
        if not dl_reply.ok:
            return reader.refuse(
                gitlab.explain(dl_reply, f"скачивание файла \"{file_name}\" пакета #{pkg_id}"),
                action="download",
                **{"package-id": pkg_id, "file-id": matched.get("id"), "file-name": file_name},
                **dl_reply.brief(),
            )
        body = dl_reply.body or b""
        digest = hashlib.sha256(body).hexdigest()
        expected_sha256 = str(matched.get("file_sha256") or "").strip()
        sha256_verified = None
        if expected_sha256 and SHA256_RE.fullmatch(expected_sha256):
            sha256_verified = digest.lower() == expected_sha256.lower()
            if not sha256_verified:
                return reader.refuse(
                    f"контрольная сумма SHA-256 файла \"{file_name}\" не совпала "
                    f"(ожидалось {expected_sha256}, получено {digest})",
                    action="download",
                    **{
                        "package-id": pkg_id,
                        "file-id": matched.get("id"),
                        "file-name": file_name,
                        "sha256": digest,
                        "expected-sha256": expected_sha256,
                    },
                )
        saved_path = save_bytes(str(dest_path), body)
        reader.say(f"сохранен файл {saved_path} ({len(body)} байт, sha256={digest[:12]}...)")
        report_extra = {
            "package-id": pkg_id,
            "package-type": pkg_data.get("package_type") or "",
            "file-id": matched.get("id"),
            "file-name": file_name,
            "out": saved_path,
            "bytes": len(body),
            "size": len(body),
            "sha256": digest,
        }
        if sha256_verified is not None:
            report_extra["sha256-verified"] = sha256_verified
        return reader.report(
            action="download",
            **report_extra,
            message=f"скачан файл \"{file_name}\" ({len(body)} байт) -> {saved_path}",
        )

    # action == "delete-file"
    file_id = mode["delete_file"]
    apply = bool(mode.get("apply"))
    reader.say(
        f"{'удаление' if apply else 'сухой прогон удаления'} файла #{file_id} пакета #{pkg_id}"
    )
    items, files_reply, _ = gitlab.paged(reader.client, files_path)
    if not files_reply.ok or not isinstance(files_reply.data, list):
        return reader.refuse(
            gitlab.explain(files_reply, f"файлы пакета #{pkg_id}"),
            mode="apply" if apply else "dry-run",
            action="delete-file",
            **{"package-id": pkg_id, "file-id": file_id},
            **files_reply.brief(),
        )
    target_item = next(
        (item for item in items if isinstance(item, dict) and item.get("id") == file_id),
        None,
    )
    if target_item is None:
        ids = [str(item.get("id")) for item in items if isinstance(item, dict) and item.get("id") is not None]
        hint = f"; существующие file_id: {', '.join(ids[:10])}" if ids else "; файлов нет"
        return reader.refuse(
            f"файл #{file_id} в пакете #{pkg_id} не найден{hint}",
            mode="apply" if apply else "dry-run",
            action="delete-file",
            **{"package-id": pkg_id, "file-id": file_id},
        )
    card = _package_file_card(target_item)
    if not apply:
        return reader.report(
            mode="dry-run",
            action="delete-file",
            status="planned",
            needs="--apply",
            **{"package-id": pkg_id, "file-id": file_id},
            file=card,
            message=f"будет удален файл #{file_id} ({card['file-name']}) из пакета #{pkg_id}",
        )

    del_reply = reader.client.delete(f"{files_path}/{file_id}")
    if not del_reply.ok:
        return reader.refuse(
            gitlab.explain(del_reply, f"удаление файла #{file_id} пакета #{pkg_id}"),
            mode="apply",
            action="delete-file",
            **{"package-id": pkg_id, "file-id": file_id},
            file=card,
            **del_reply.brief(),
        )
    after_items, after_reply, _ = gitlab.paged(reader.client, files_path)
    if after_reply.status == 404:
        verified = True
        remaining = 0
    elif after_reply.ok and isinstance(after_reply.data, list):
        verified = not any(isinstance(item, dict) and item.get("id") == file_id for item in after_items)
        remaining = len(after_items)
    else:
        verified = False
        remaining = None

    if not verified:
        return reader.refuse(
            f"файл #{file_id} пакета #{pkg_id} не подтвержден удаленным при перечитывании списка",
            mode="apply",
            action="delete-file",
            **{"package-id": pkg_id, "file-id": file_id, "verified": False},
            file=card,
        )
    return reader.report(
        mode="apply",
        action="delete-file",
        status="ok",
        **{
            "package-id": pkg_id,
            "file-id": file_id,
            "deleted": True,
            "verified": True,
            "remaining-files": remaining,
        },
        file=card,
        message=f"удален файл #{file_id} ({card['file-name']}) из пакета #{pkg_id} (подтверждено перечитыванием)",
    )


def ci_vars(
    *,
    profile=None,
    key: str = "",
    scope: str = "",
    limit: int = DEFAULT_VARS_LIMIT,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Project CI/CD variable metadata, strictly without printing or returning values."""
    cap = parse_limit(limit, DEFAULT_VARS_LIMIT)
    key_val = (key or "").strip()
    scope_val = (scope or "").strip()
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    reader.say(f"переменные CI/CD проекта {reader.project} (только метаданные, до {cap})")
    items, reply, complete = gitlab.paged(
        reader.client, f"projects/{_proj(reader.project)}/variables"
    )
    if not reply.ok or not isinstance(reply.data, list):
        return reader.refuse(
            gitlab.explain(reply, f"переменные CI/CD проекта {reader.project}"),
            **reply.brief(),
        )
    key_fold = key_val.casefold()
    scope_fold = scope_val.casefold()
    cards = []
    truncated = False
    for item in items:
        if not isinstance(item, dict):
            continue
        var_key = str(item.get("key") or "")
        env_scope = str(item.get("environment_scope") or "*")
        if key_fold and key_fold not in var_key.casefold():
            continue
        if scope_fold and scope_fold not in env_scope.casefold():
            continue
        if len(cards) >= cap:
            truncated = True
            break
        # STRICT ALLOWLIST: value and value length are NEVER included in the report.
        card = {
            "key": var_key,
            "variable-type": item.get("variable_type") or "env_var",
            "protected": bool(item.get("protected")),
            "masked": bool(item.get("masked")),
            "raw": bool(item.get("raw")),
            "environment-scope": env_scope,
            "has-value": bool(item.get("value")),
        }
        if item.get("description"):
            card["description"] = str(item["description"])
        cards.append(card)
    filters = {
        name: value for name, value in (("key", key_val), ("scope", scope_val)) if value
    }
    extra = {"filters": filters} if filters else {}
    return reader.report(
        **extra, count=len(cards), complete=complete and not truncated, variables=cards
    )


def ci_runners(
    *,
    profile=None,
    status: str = "",
    tag=None,
    paused=None,
    limit: int = DEFAULT_RUNNERS_LIMIT,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """List GitLab project runners (read-only)."""
    cap = parse_limit(limit, DEFAULT_RUNNERS_LIMIT)
    status_val = (status or "").strip()
    tags = parse_tag_list(tag)
    paused_val = parse_bool_filter(paused, "--paused")

    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    reader.say(f"раннеры проекта {reader.project} (до {cap})")
    params: dict = {}
    if status_val:
        params["status"] = status_val
    if tags:
        params["tag_list"] = ",".join(tags)
    if paused_val is not None:
        params["paused"] = "true" if paused_val else "false"
    items, reply, complete = gitlab.paged(
        reader.client, f"projects/{_proj(reader.project)}/runners", params=params
    )
    if not reply.ok or not isinstance(reply.data, list):
        return reader.refuse(
            gitlab.explain(reply, f"раннеры проекта {reader.project}"),
            **reply.brief(),
        )
    status_fold = status_val.casefold()
    tags_fold = {t.casefold() for t in tags}
    cards = []
    truncated = False
    for item in items:
        if not isinstance(item, dict):
            continue
        item_status = str(item.get("status") or "")
        item_paused = bool(item.get("paused"))
        if status_fold and item_status and item_status.casefold() != status_fold:
            continue
        if paused_val is not None and item_paused is not paused_val:
            continue
        item_tags = item.get("tag_list") if isinstance(item.get("tag_list"), list) else None
        if tags_fold and item_tags is not None:
            present = {str(t).casefold() for t in item_tags}
            if not (tags_fold <= present):
                continue
        if len(cards) >= cap:
            truncated = True
            break
        card = {
            "id": item.get("id"),
            "description": item.get("description") or "",
            "status": item_status,
            "online": item.get("online"),
            "paused": item_paused,
            "active": item.get("active"),
            "is-shared": bool(item.get("is_shared")),
            "runner-type": item.get("runner_type") or "",
        }
        if item_tags is not None:
            card["tag-list"] = [str(t) for t in item_tags]
        cards.append(card)
    filters: dict = {}
    if status_val:
        filters["status"] = status_val
    if tags:
        filters["tag"] = tags
    if paused_val is not None:
        filters["paused"] = paused_val
    extra = {"filters": filters} if filters else {}
    return reader.report(
        **extra, count=len(cards), complete=complete and not truncated, runners=cards
    )


__all__ = [
    "DEFAULT_PACKAGE_FILES_LIMIT",
    "DEFAULT_RUNNERS_LIMIT",
    "DEFAULT_VARS_LIMIT",
    "ci_cancel",
    "ci_packages_action",
    "ci_play",
    "ci_retry",
    "ci_run",
    "ci_runners",
    "ci_vars",
    "is_secret_var_name",
    "parse_bool_filter",
    "parse_limit",
    "parse_positive_int",
    "parse_tag_list",
    "parse_variables",
    "safe_variables_view",
    "validate_packages_mode",
    "validate_safe_filename",
    "validate_safe_out_path",
]

"""Read-only GitLab inspection without a clone: pipeline jobs, job logs and artifacts, and
repository files and trees (`ci-jobs`, `ci-trace`, `ci-artifact`, `repo-file`, `repo-tree`).

Branch pipelines check both the branch name and the MR head (`refs/merge-requests/<iid>/head`),
taking the newer one; project resolution uses the workspace remote (failing cleanly if it points
to another server), and the local branch is used as default only when the project comes from
that remote. Artifacts and files are written byte-for-byte without re-encoding (shown inline
only when UTF-8 and within the size limit), zip paths are read via a 64 KB Range tail request
(`paths-source` records whether Range or full download was used), and missing items return `ok:
false` with a clear `error` instead of a traceback.
"""

from __future__ import annotations

import io
import posixpath
import re
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import gitlab, jobtime, vcs
from .errors import ConfigError, TransportError
from .httpjson import save_bytes, save_text
from .taskclose import need_profile

# Default number of trailing log lines to show, matching `task-close`.
DEFAULT_TAIL = gitlab.DEFAULT_LOG_LINES
# Default number of context lines around each match (`--grep`, `--errors`).
DEFAULT_CONTEXT = 3
# Maximum excerpt matches to return so output stays readable for humans and agents.
MAX_EXCERPT = 400
# Maximum failure-marker lines included in the summary when the full log is saved to a file.
ERRORS_SHOWN = 10

# Curated failure-start markers (Vanessa summary, feature failure lines, GitLab job verdict,
# Python tracebacks); kept short to avoid noise, while everything else uses `--grep`.
ERROR_MARKERS = (
    "Список сценариев с ошибками:",
    "произошла ошибка:",
    "ERROR: Job failed",
    "Traceback (most recent call last)",
)
# Only the first failure line of these markers appears in the log while the full text lives in a
# run artifact; print the hint only on a match.
VANESSA_MARKERS = ("Список сценариев с ошибками:", "произошла ошибка:")
VANESSA_REPORT_PATH = "testing/all_reports/data/test-cases/<uid>.json"
# Maximum artifact paths to display, since test-run archives can contain thousands of entries.
PATHS_SHOWN = 25
# Tail size (64 KB) for the initial Range request to read the zip central directory at the end
# of an archive in a single request.
ARCHIVE_TAIL = 64 * 1024
# Maximum Range requests allowed per path listing (tail plus directory fetch) to prevent
# infinite loops on misbehaving storage.
RANGE_REQUESTS_LIMIT = 4
# Maximum archive size downloaded automatically to list paths on a 404; `--list-paths` bypasses
# this limit, and 64 KB Range tail reads ignore it regardless of archive size.
ARCHIVE_SELF_LIMIT = 64 * 1024 * 1024
# Maximum file text length included inline in output; larger files require `--out`.
DEFAULT_MAX_CHARS = 20000
# Safety limits for recursive tree traversal (`repo-tree --recursive`) to avoid stalling on
# large repositories.
RECURSIVE_PAGES_LIMIT = 10
RECURSIVE_ENTRIES_LIMIT = 1000
RECURSIVE_TIMEOUT = 30.0
# Default page limits for pipeline, package, trigger, and Container Registry listings.
DEFAULT_PIPELINES_LIMIT = 20
DEFAULT_PACKAGES_LIMIT = 20
DEFAULT_TRIGGERS_LIMIT = 50
DEFAULT_REGISTRY_LIMIT = 20
# Job sampling bounds for `ci-trace --sections`: maximum project job pages (100 jobs each) to
# scan and maximum traces to fetch.
TIMING_PAGES_LIMIT = 20
TIMING_JOBS_LIMIT = 200
# Maximum job names to list as suggestions when the requested job is not found.
NAMES_SHOWN = 10

BOM = b"\xef\xbb\xbf"


def text_facts(body: bytes) -> dict:
    """Inspect raw bytes for BOM, line endings, UTF-8 validity, and line count.

    Captured from raw bytes before decoding so callers writing the file back can preserve
    BOM and line endings. Returns text without BOM, or None if binary (NUL byte) or invalid
    UTF-8.
    """
    data = body or b""
    bom = data.startswith(BOM)
    payload = data[len(BOM):] if bom else data
    binary = b"\x00" in payload
    text = None
    if not binary:
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            text = None
    crlf = payload.count(b"\r\n")
    lf = payload.count(b"\n") - crlf
    if crlf and lf:
        eol = "mixed"
    elif crlf:
        eol = "crlf"
    elif lf:
        eol = "lf"
    else:
        eol = "none"
    lines = payload.count(b"\n") + (1 if payload and not payload.endswith(b"\n") else 0)
    return {
        "bytes": len(data),
        "bom": bom,
        "eol": eol,
        "utf8": text is not None,
        "lines": lines,
        "text": text,
    }


def artifacts_of(job: dict) -> list:
    """Extract job artifacts (type, filename, size) from the job payload.

    Excludes the job log (`file_type` "trace", `job.log`), which cannot be fetched by path
    and is read via `ci-trace` instead.
    """
    return [
        {
            "type": item.get("file_type"),
            "filename": item.get("filename"),
            "size": item.get("size"),
        }
        for item in (job or {}).get("artifacts") or []
        if item.get("file_type") != "trace"
    ]


def artifacts_note(job: dict) -> str:
    """Infer why an artifact file may be missing based on the job payload.

    GitLab stores JUnit reports (`artifacts:reports:junit`) separately from the archive, so
    they must also be listed in `artifacts:paths` to be downloadable by path.
    """
    items = artifacts_of(job)
    if not items:
        return (
            "у джобы артефактов нет: она их не сохраняла либо истёк срок хранения "
            "(artifacts_expire_at)"
        )
    listed = ", ".join(
        f"{item['type']} {item['filename']}" + (f" ({item['size']} байт)" if item.get("size") else "")
        for item in items
    )
    note = f"у джобы есть: {listed}"
    if any(item.get("type") == "junit" for item in items):
        note += (
            "; отчёт junit хранится отдельно от архива и по пути не читается – чтобы "
            "забирать его файлом, перечислите его и в artifacts:paths"
        )
    expires = (job or {}).get("artifacts_expire_at")
    if expires:
        note += f"; срок хранения до {expires}"
    return note


def archive_paths(body: bytes) -> list:
    """List file paths inside a downloaded artifact archive; returns an empty list if not a zip."""
    try:
        with zipfile.ZipFile(io.BytesIO(body or b"")) as archive:
            return _names_of(archive)
    except (zipfile.BadZipFile, OSError):
        return []


def _names_of(archive) -> list:
    """Return non-directory file paths from an open zip archive."""
    return [item.filename for item in archive.infolist() if not item.is_dir()]


class RangeGaveUp(Exception):
    """Raised when Range-based reading fails because storage rejected it or exceeded the request
    limit.
    """


class RangeFile(io.RawIOBase):
    """Seekable file-like wrapper backed by HTTP Range requests to avoid downloading whole
    archives.

    Provides `seek`, `tell`, and `read` for Python's `zipfile` to parse the zip central
    directory from pre-fetched `chunks` (starting with the archive tail), fetching missing
    ranges on demand up to a fixed request cap.
    """

    def __init__(self, size: int, fetch, chunks=(), limit: int = RANGE_REQUESTS_LIMIT):
        self.size = int(size)
        self.fetch = fetch
        self.chunks = [(int(start), bytes(data)) for start, data in (chunks or ())]
        self.limit = int(limit)
        self.requests = 0
        self.position = 0

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset, whence=io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            place = offset
        elif whence == io.SEEK_CUR:
            place = self.position + offset
        else:
            place = self.size + offset
        if place < 0:
            raise OSError("чтение до начала файла")
        self.position = place
        return self.position

    def _known(self, start: int, stop: int):
        """Return bytes from already fetched chunks, or None if not fully cached."""
        for begin, data in self.chunks:
            if begin <= start and stop <= begin + len(data):
                return data[start - begin:stop - begin]
        return None

    def read(self, count=-1) -> bytes:
        stop = self.size if count is None or count < 0 else min(self.size, self.position + count)
        if stop <= self.position:
            return b""
        piece = self._known(self.position, stop)
        if piece is None:
            piece = self._buy(self.position, stop)
        self.position = stop
        return piece

    def _buy(self, start: int, stop: int) -> bytes:
        """Fetch a byte range via an HTTP Range request and cache it."""
        if self.requests >= self.limit:
            raise RangeGaveUp(
                f"кусков понадобилось больше предела ({self.limit} запросов)"
            )
        self.requests += 1
        piece = self.fetch(f"{start}-{stop - 1}", stop - start)
        self.chunks.append((start, piece))
        return piece


def nearby(paths, wanted: str, limit: int = PATHS_SHOWN) -> list:
    """Suggest alternative paths when a target path is missing: directory siblings first, then
    same-named files elsewhere, then leading entries.
    """
    items = list(paths or [])
    target = (wanted or "").strip().strip("/")
    if not target:
        return items[:limit]
    folder = posixpath.dirname(target)
    name = posixpath.basename(target)
    ranked = []
    for item in items:
        if folder and posixpath.dirname(item) == folder:
            rank = 0
        elif name and posixpath.basename(item) == name:
            rank = 1
        else:
            rank = 2
        ranked.append((rank, item))
    ranked.sort(key=lambda pair: (pair[0], pair[1]))
    return [item for _, item in ranked[:limit]]


class Reader:
    """Resolved context for a single read command: profile, GitLab client, project, and project
    source.
    """

    def __init__(
        self,
        profile,
        *,
        project="",
        repo: str = ".",
        client=None,
        gitlab_base: str = "",
        token_env: str = "",
        verify_tls=None,
        timeout=None,
        log=None,
    ):
        self.profile = need_profile(profile)
        self.repo = repo or "."
        # Read commands have no issue key; fall back to contour defaults (target branch,
        # project).
        self.settings = self.profile.settings("")
        self._log = log or (lambda message: None)
        self.client = client or gitlab.api(
            self.profile, gitlab_base, token_env=token_env, verify_tls=verify_tls, timeout=timeout
        )
        # Resolution order matching `task-close`: `--project`, then `--repo` as a GitLab project
        # path (if not a local directory), then profile and local repo remote.
        self.project = str(project or "").strip()
        self.project_source = "аргумент --project"
        self.from_repo = False
        self._project_card_loaded = False
        self._project_card = None
        if not self.project:
            repo_project = gitlab.project_path_from_repo(self.repo)
            if repo_project:
                self.project = repo_project
                self.project_source = "аргумент --repo (путь проекта GitLab; предпочтительнее --project)"
        if not self.project and self.settings.gitlab_project:
            self.project = str(self.settings.gitlab_project)
            self.project_source = "профиль контура"
        if not self.project:
            self.project, self.project_source = gitlab.project_from_remote(self.profile, self.repo)
            self.from_repo = True
        self.say(f"проект GitLab: {self.project} ({self.project_source})")

    def say(self, message):
        self._log(str(message))

    # -- reports ---------------------------------------------------------------

    def report(self, **facts) -> dict:
        return {"ok": True, "project": self.project, "project-source": self.project_source, **facts}

    def refuse(self, error: str, **facts) -> dict:
        self.say(f"отказ: {error}")
        return {
            "ok": False,
            "project": self.project,
            "project-source": self.project_source,
            **facts,
            "error": error,
        }

    # -- default branch --------------------------------------------------------

    def current_branch(self) -> str:
        """Return the current branch of `--repo` only when its remote matches the target project.

        Avoids leaking a local working branch onto an unrelated `--project` or profile
        project.
        """
        if not self.from_repo:
            if not Path(self.repo).is_dir():
                return ""
            _, path = vcs.split_remote(vcs.remote_url(self.repo))
            if not path or path.casefold() != self.project.casefold():
                return ""
        return vcs.current_branch(self.repo)

    def default_branch(self) -> str:
        """Project default branch from GitLab metadata (cached per run), or "" if unavailable."""
        if not self._project_card_loaded:
            self._project_card_loaded = True
            try:
                card, _reply = gitlab.project_card(self.client, self.project)
            except Exception:  # noqa: BLE001 - best-effort lookup must not break fallback to the profile
                card = None
            self._project_card = card if isinstance(card, dict) else None
        branch = str((self._project_card or {}).get("default_branch") or "").strip()
        return branch

    def resolve_ref(self, ref: str) -> tuple[str, str]:
        """Resolved branch or commit ref for repository reads, along with its source."""
        named = (ref or "").strip()
        if named:
            return named, "аргумент --ref"
        current = self.current_branch()
        if current:
            return current, f"текущая ветка каталога {self.repo}"
        project_default = self.default_branch()
        if project_default:
            return project_default, "основная ветка проекта в GitLab"
        return self.settings.target, "целевая ветка контура"

    # -- pipeline --------------------------------------------------------------

    def locate_pipeline(self, *, pipeline_id=0, mr_iid=0, branch: str = "") -> dict:
        """Resolve a pipeline by `--pipeline`, `--mr`, or `--branch` (defaulting to the current
        repo branch).

        Returns a dict with "pipeline" (raw GitLab payload) or "error" explaining the
        failure.
        """
        given = [
            key for key, value in (("--pipeline", pipeline_id), ("--mr", mr_iid), ("--branch", branch))
            if value
        ]
        if len(given) > 1:
            return {"error": "укажите что-то одно: " + ", ".join(given)}
        if pipeline_id:
            return self._pipeline_by_id(int(pipeline_id))
        if mr_iid:
            return self._pipeline_of_mr(int(mr_iid))
        name = (branch or "").strip()
        source = "аргумент --branch"
        if not name:
            name = self.current_branch()
            source = f"текущая ветка каталога {self.repo}"
        if not name:
            return {
                "error": (
                    "не указано, чей пайплайн: --pipeline <номер>, --mr <номер> или "
                    f"--branch <ветка>; ветку по умолчанию взять неоткуда – каталог {self.repo} "
                    "не клон этого проекта либо его голова отцеплена"
                )
            }
        return self._pipeline_of_branch(name, source)

    def _pipeline_by_id(self, pipeline_id: int) -> dict:
        found, reply = gitlab.pipeline(self.client, self.project, pipeline_id)
        if not found:
            return {"error": gitlab.explain(reply, f"пайплайн {pipeline_id}"), **reply.brief()}
        return {"pipeline": found, "pipeline-source": "аргумент --pipeline"}

    def _pipeline_of_mr(self, iid: int) -> dict:
        full = gitlab.merge_request(self.client, self.project, iid)
        if not full:
            return {"error": f"MR !{iid} в проекте {self.project} не найден (или нет доступа)"}
        card = gitlab.mr_card(full)
        pipeline = full.get("head_pipeline")
        if not pipeline:
            return {"error": f"у MR !{iid} нет пайплайна", "merge-request": card}
        return {
            "pipeline": pipeline,
            "pipeline-source": f"пайплайн головы MR !{iid}",
            "merge-request": card,
            "branch": full.get("source_branch"),
        }

    def _pipeline_of_branch(self, branch: str, branch_source: str) -> dict:
        """Return the newer pipeline between the branch ref and its open MR head pipeline."""
        by_ref, reply = gitlab.latest_pipeline(self.client, self.project, branch)
        if not reply.ok:
            return {"error": gitlab.explain(reply, f"пайплайны ветки {branch}"), **reply.brief()}
        found = gitlab.merge_requests(self.client, self.project, branch, target="")
        picked = gitlab.pick_merge_request(found, target="")
        card, via_mr = None, None
        if picked and picked.get("iid"):
            full = gitlab.merge_request(self.client, self.project, picked["iid"]) or picked
            card = gitlab.mr_card(full)
            via_mr = full.get("head_pipeline")
        candidates = [
            (item, source)
            for item, source in (
                (by_ref, f"последний пайплайн ветки {branch}"),
                (via_mr, f"пайплайн головы MR !{card['iid']}" if card else ""),
            )
            if item
        ]
        facts = {"branch": branch, "branch-source": branch_source, "merge-request": card}
        if not candidates:
            if gitlab.branch(self.client, self.project, branch) is None:
                return {"error": f"ветки {branch} в проекте {self.project} нет", **facts}
            detail = f"MR !{card['iid']} без пайплайна" if card else "MR у ветки нет"
            return {
                "error": f"у ветки {branch} нет пайплайнов: ни по имени ветки, ни у её MR ({detail})",
                **facts,
            }
        pipeline, source = max(candidates, key=lambda pair: pair[0].get("id") or 0)
        return {"pipeline": pipeline, "pipeline-source": source, **facts}

    def jobs_of(self, pipeline: dict):
        """Fetch all pipeline jobs, returning `(jobs, error_message_or_empty, is_complete)`."""
        jobs, reply, complete = gitlab.pipeline_jobs_listing(self.client, self.project, pipeline["id"])
        if not reply.ok or not isinstance(reply.data, list):
            return [], gitlab.explain(reply, f"джобы пайплайна {pipeline['id']}"), False
        return jobs, "", complete


def _reader(profile, **kwargs) -> Reader:
    return Reader(profile, **kwargs)


def compile_pattern(source: str):
    """Compile `--grep` as a case-insensitive regex, returning a clear error message if invalid.

    Regex enables matching variable lines (e.g., line numbers) in a single pass, and
    case-insensitivity catches "ERROR" / "Error" / "error" consistently.
    """
    try:
        return re.compile(str(source), re.IGNORECASE)
    except re.error as error:
        raise ConfigError(
            f"негодное выражение --grep \"{source}\": {error}; искать текст как есть "
            r"помогает экранирование (\[, \(, \.)"
        ) from error


def _patterns(patterns) -> list:
    """Compile caller-supplied patterns: strings become regex patterns, compiled regexes pass
    through as-is. Failure markers arrive pre-compiled for literal matching (see
    error_patterns).
    """
    ready = []
    for item in patterns or ():
        if isinstance(item, re.Pattern):
            ready.append(item)
        elif str(item).strip():
            ready.append(compile_pattern(str(item)))
    return ready


def error_patterns() -> list:
    """Failure markers as compiled regexes. Escaping is required so "Traceback (most recent call
    last)" is matched literally instead of treating parentheses as a capture group.
    """
    return [re.compile(re.escape(marker), re.IGNORECASE) for marker in ERROR_MARKERS]


def excerpt(lines, patterns, context: int = DEFAULT_CONTEXT, limit: int = MAX_EXCERPT) -> dict:
    """Extract log chunks around lines matching patterns (case-insensitive).

    Unlike --tail, which only shows the end, this extracts matching regions from anywhere in
    the log (such as test failures buried mid-log). Adjacent chunks are merged, each records
    its 1-based start line number, and matches are counted by line rather than by chunk;
    empty patterns yield an empty extract.
    """
    needles = _patterns(patterns)
    if not needles or not lines:
        return {"blocks": [], "lines": [], "matches": 0, "truncated": False}
    hits = [
        index for index, line in enumerate(lines)
        if any(needle.search(line) for needle in needles)
    ]
    if not hits:
        return {"blocks": [], "lines": [], "matches": 0, "truncated": False}

    span = max(0, int(context))
    ranges = []
    for index in hits:
        start, stop = max(0, index - span), min(len(lines), index + span + 1)
        if ranges and start <= ranges[-1][1]:
            ranges[-1][1] = max(ranges[-1][1], stop)
        else:
            ranges.append([start, stop])

    blocks, shown, truncated = [], [], False
    for start, stop in ranges:
        room = limit - len(shown)
        if room <= 0:
            truncated = True
            break
        piece = lines[start:stop][:room]
        truncated = truncated or len(piece) < stop - start
        blocks.append({"line": start + 1, "lines": piece})
        shown.extend(piece)
    return {"blocks": blocks, "lines": shown, "matches": len(hits), "truncated": truncated}


# -- commands --------------------------------------------------------------------


def _resolve_int_alias(primary, alias, primary_name: str, alias_name: str, label: str) -> int:
    """Resolve an integer parameter and its alias before any network call."""
    def _parse(value, name: str) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ConfigError(
                f"некорректный {label} ({name}={value!r}): ожидается положительное целое число"
            )
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return None
            try:
                num = int(raw)
            except ValueError as error:
                raise ConfigError(
                    f"некорректный {label} ({name}={value!r}): ожидается положительное целое число"
                ) from error
        else:
            num = int(value)
        return None if num == 0 else num

    first = _parse(primary, primary_name)
    second = _parse(alias, alias_name)
    if first is not None and second is not None and first != second:
        raise ConfigError(
            f"указаны два разных {label}: {primary_name}={first} и {alias_name}={second}; оставьте один"
        )
    return first if first is not None else (second if second is not None else 0)


def _resolve_str_aliases(pairs, *, label: str) -> str:
    """Resolve a string parameter and one or more aliases before any network call."""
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


def _resolve_str_alias(primary, alias, primary_name: str, alias_name: str, label: str) -> str:
    """Resolve a string parameter and its alias before any network call."""
    return _resolve_str_aliases(((primary_name, primary), (alias_name, alias)), label=label)


def _resolve_pattern_alias(grep, match) -> list[str]:
    """Resolve grep and its alias match into a list of patterns before any network call."""
    def _normalize(value) -> list[str]:
        items = [value] if isinstance(value, str) else list(value or ())
        return [str(item) for item in items if item is not None and str(item).strip()]

    first = _normalize(grep)
    second = _normalize(match)
    if first and second and first != second:
        raise ConfigError(
            f"указаны разные шаблоны поиска: grep={first!r} и match={second!r}; оставьте один"
        )
    return first or second


def _parse_positive_limit(value, param_name: str) -> int | None:
    """Parse a positive integer limit (None or empty string -> None); reject invalid values."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ConfigError(
            f"некорректный предел выдачи ({param_name}={value!r}): ожидается положительное целое число"
        )
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            num = int(raw)
        except ValueError as error:
            raise ConfigError(
                f"некорректный предел выдачи ({param_name}={value!r}): ожидается положительное целое число"
            ) from error
    else:
        num = int(value)
    if num <= 0:
        raise ConfigError(
            f"некорректный предел выдачи ({param_name}={num}): ожидается положительное целое число"
        )
    return num


def _resolve_limit_alias(
    limit,
    per_page,
    *,
    alias_name: str = "per_page",
    default: int = DEFAULT_PIPELINES_LIMIT,
) -> int:
    """Resolve `limit` and its alias (`per_page`, `max_results`, ...) before any network call."""
    first = _parse_positive_limit(limit, "limit")
    second = _parse_positive_limit(per_page, alias_name)
    if first is not None and second is not None and first != second:
        raise ConfigError(
            f"указаны два разных предела выдачи: limit={first} и {alias_name}={second}; оставьте один"
        )
    resolved = first if first is not None else second
    return default if resolved is None else resolved


def ci_jobs(
    *,
    profile=None,
    pipeline=0,
    pipeline_id=None,
    mr=0,
    branch: str = "",
    failed: bool = False,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Pipeline jobs: cards, failure summary, and plain-text verdict."""
    pipeline = _resolve_int_alias(pipeline, pipeline_id, "pipeline", "pipeline_id", "номера конвейера")
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    where = reader.locate_pipeline(pipeline_id=pipeline, mr_iid=mr, branch=branch)
    if where.get("error"):
        return reader.refuse(where.pop("error"), **where)
    found = where.pop("pipeline")
    card = gitlab.pipeline_card(found)
    reader.say(f"пайплайн {card['id']} ({card['status']}) – {where.get('pipeline-source')}")
    jobs, error, complete = reader.jobs_of(found)
    if error:
        return reader.refuse(error, pipeline=card, **where)
    summary = gitlab.summarize_jobs(jobs)
    verdict = gitlab.job_verdict(summary)
    shown = [item for item in jobs if item.get("status") == "failed"] if failed else jobs
    message = f"пайплайн {card['id']}: {card['status']}" + (f"; {verdict}" if verdict else "")
    # Keep summary complete (including running) so full JSON output (CLI without --brief, MCP
    # with full) preserves its schema for scripts and skills; brief responses are handled
    # separately by ci_jobs_answer in brief.py.
    return reader.report(
        pipeline=card,
        **where,
        **{"failed-only": bool(failed)},
        count=len(shown),
        jobs=[gitlab.job_card(item) for item in shown],
        complete=complete,
        summary=summary,
        verdict=verdict,
        message=message,
    )


def ci_trace(
    *,
    profile=None,
    job=0,
    job_id=None,
    name: str = "",
    pipeline=0,
    pipeline_id=None,
    mr=0,
    branch: str = "",
    tail=DEFAULT_TAIL,
    head=0,
    grep="",
    match="",
    errors: bool = False,
    context=DEFAULT_CONTEXT,
    raw: bool = False,
    out: str = "",
    sections: bool = False,
    last=0,
    since: str = "",
    until: str = "",
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Fetch a job log as tail, head, or pattern extract in the report, or save the full log via
    --out.

    Select a job by ID (--job) or by --name with a pipeline option; output strips ANSI codes
    and GitLab markers unless --raw is set. Use --head N for the start, --grep (repeatable
    regex) or --errors for mid-log extracts, or --sections for trace/script durations via
    jobtime (with last or since for multi-job summaries).

    When out is given, the full log is written to disk and the response returns only file
    metadata and error markers unless head, grep, or errors is explicitly requested.
    """
    job = _resolve_int_alias(job, job_id, "job", "job_id", "номера джобы")
    pipeline = _resolve_int_alias(pipeline, pipeline_id, "pipeline", "pipeline_id", "номера конвейера")
    # Validate regex before any API request; named separately because wanted below holds the job
    # name.
    texts = _resolve_pattern_alias(grep, match)
    asked = _patterns(texts)
    head_count = 0 if head is None else int(head)
    if head_count < 0:
        raise ConfigError("--head – число первых строк, не меньше нуля")
    # Validate job timing option combinations before making any API request.
    selection = _timing_selection(
        sections=sections, last=last, since=since, until=until, grep=texts, errors=errors,
        head=head_count, raw=raw, out=out, job=job, name=name, pipeline=pipeline, mr=mr, branch=branch,
    )
    if head_count:
        clash = [
            key for key, given in (
                ("--tail", tail is not None and int(tail) != DEFAULT_TAIL),
                ("--grep", bool(texts)),
                ("--errors", bool(errors)),
            ) if given
        ]
        if clash:
            raise ConfigError(
                "--head показывает первые строки лога и не сочетается с " + ", ".join(clash)
            )
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    if selection:
        return _timing_by_name(reader, name=name, selection=selection)
    facts = {}
    if job:
        found, reply = gitlab.job(reader.client, reader.project, int(job))
        if not found:
            return reader.refuse(gitlab.explain(reply, f"джоба {job}"), job=int(job), **reply.brief())
    else:
        wanted = (name or "").strip()
        if not wanted:
            return reader.refuse(
                "укажите джобу: --job <номер> либо --name <имя джобы> вместе с "
                "--pipeline / --mr / --branch"
            )
        where = reader.locate_pipeline(pipeline_id=pipeline, mr_iid=mr, branch=branch)
        if where.get("error"):
            return reader.refuse(where.pop("error"), **where)
        pipeline_raw = where.pop("pipeline")
        facts = {"pipeline": gitlab.pipeline_card(pipeline_raw), **where}
        jobs, error, _ = reader.jobs_of(pipeline_raw)
        if error:
            return reader.refuse(error, **facts)
        found, candidates = gitlab.find_job(jobs, wanted)
        if found is None:
            cards = [gitlab.job_card(item) for item in (candidates or jobs)]
            if candidates:
                named = ", ".join(f"{c['name']} (#{c['id']}, {c['status']})" for c in cards)
                error = (
                    f"имя \"{wanted}\" подходит {len(candidates)} джобам – уточните имя "
                    f"или укажите --job: {named}"
                )
            else:
                named = ", ".join(str(c["name"]) for c in cards) or "джоб нет"
                error = (
                    f"джобы с именем \"{wanted}\" в пайплайне {pipeline_raw['id']} нет; "
                    f"есть: {named}"
                )
            return reader.refuse(error, **facts, jobs=cards)
    card = gitlab.job_card(found)
    reader.say(f"джоба {card['id']} {card['name']} ({card['status']})")
    text, reply = gitlab.job_trace(reader.client, reader.project, card["id"])
    if not reply.ok:
        return reader.refuse(
            gitlab.explain(reply, f"лог джобы {card['id']}"), job=card, **facts, **reply.brief()
        )
    if sections:
        return _timing_report(reader, card, facts, text)
    if raw:
        # Split raw server lines with split("\n") instead of splitlines() because GitLab section
        # markers embed carriage returns inside lines.
        lines = (text or "").split("\n")
        if lines and lines[-1] == "":
            lines.pop()
    else:
        lines = gitlab.clean_trace(text)
    count = DEFAULT_TAIL if tail is None else max(0, int(tail))
    patterns = asked + (error_patterns() if errors else [])
    if patterns:
        # Search the entire log for extracts without tail slicing so mid-log matches are never
        # missed.
        found = excerpt(lines, patterns, context=DEFAULT_CONTEXT if context is None else int(context))
        report = reader.report(
            job=card,
            **facts,
            raw=bool(raw),
            mode="errors" if errors and not asked else "grep",
            # Store pattern text rather than re.Pattern objects for JSON serialization: a string
            # for one pattern, a list for multiple.
            pattern=(
                list(ERROR_MARKERS) if errors and not asked
                else texts[0] if len(texts) == 1 else texts
            ),
            context=DEFAULT_CONTEXT if context is None else max(0, int(context)),
            matches=found["matches"],
            tail=0,
            length=len(lines),
            truncated=found["truncated"],
            blocks=found["blocks"],
            lines=found["lines"],
        )
    elif head_count:
        shown = lines[:head_count]
        report = reader.report(
            job=card,
            **facts,
            raw=bool(raw),
            mode="head",
            head=head_count,
            tail=0,
            length=len(lines),
            truncated=len(shown) < len(lines),
            lines=shown,
        )
    elif out:
        # When saving to a file without a search pattern, return a summary scanned with --errors
        # markers so the caller knows if failures occurred.
        found = excerpt(lines, error_patterns(), context=0, limit=ERRORS_SHOWN)
        report = reader.report(
            job=card,
            **facts,
            raw=bool(raw),
            mode="file",
            tail=0,
            length=len(lines),
            truncated=False,
            errors=[
                {"line": block["line"], "text": block["lines"][0]}
                for block in found["blocks"]
            ],
        )
        report["errors-total"] = found["matches"]
    else:
        shown = lines[-count:] if count else lines
        report = reader.report(
            job=card,
            **facts,
            raw=bool(raw),
            mode="tail",
            tail=count,
            length=len(lines),
            truncated=len(shown) < len(lines),
            lines=shown,
        )
    if not lines:
        report["note"] = "лог пуст: джоба ещё не начиналась либо лог не сохранён"
    elif patterns and not report["lines"]:
        report["note"] = (
            "совпадений нет: образец не встретился ни в одной из "
            f"{len(lines)} строк лога"
        )
    # Base the artifact hint on the returned lines: error-marker lines for summaries, or
    # displayed log lines otherwise.
    shown_lines = report.get("lines") or [item["text"] for item in report.get("errors") or []]
    if any(marker.lower() in line.lower() for marker in VANESSA_MARKERS for line in shown_lines):
        # Surface the artifact hint directly because test runs only log the first failure line
        # while full details live in artifacts.
        report["note"] = (
            "полный текст падения лог не содержит – в нём только первая строка; "
            f"весь текст лежит в артефакте {VANESSA_REPORT_PATH} "
            f"(какие есть: ci-artifact --job {card['id']} --list-paths; достать: "
            f"ci-artifact --job {card['id']} --path <путь> --out <файл>)"
        )
    if out:
        body = "\n".join(lines) + ("\n" if lines else "")
        report["out"] = save_text(out, body)
        report["bytes"] = len(body.encode("utf-8"))
        reader.say(
            f"лог записан: {report['out']} ({len(lines)} строк, {report['bytes']} байт)"
        )
    return report


# -- ci-trace --sections: where job time went ------------------------------------


def _moment_of(value: str, key: str):
    """Parse a period boundary from YYYY-MM-DD (local midnight) or an ISO timestamp; naive
    timestamps default to local time.
    """
    text = str(value or "").strip()
    moment = gitlab.parse_time(text) if text.endswith("Z") else None
    if moment is None:
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            moment = None
    if moment is None:
        raise ConfigError(
            f"{key} ждёт дату ГГГГ-ММ-ДД или время ISO (2026-09-24T13:00), а не \"{text}\""
        )
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return moment


def _timing_selection(*, sections, last, since, until, grep, errors, head, raw, out, job, name,
                      pipeline, mr, branch) -> dict:
    """Build the job selection spec for --sections: {"last": N}, {"since", "until"}, or {} for a
    single job.

    Rejects invalid combinations before any network call: selection flags require
    --sections, and --sections cannot be combined with log flags (--head, --grep, --errors,
    --raw, --out).
    """
    count = int(last or 0)
    picked = [key for key, given in (("--last", count), ("--since", since), ("--until", until)) if given]
    if not sections:
        if picked:
            raise ConfigError(
                ", ".join(picked) + " – ключи выборки для --sections: без него команда "
                "показывает лог одной джобы"
            )
        return {}
    clash = [
        key for key, given in (
            ("--head", bool(head)), ("--grep", bool(grep)), ("--errors", errors),
            ("--raw", raw), ("--out", out),
        ) if given
    ]
    if clash:
        raise ConfigError(
            "--sections отвечает, куда ушло время джобы, и лога не показывает: вместе с "
            + ", ".join(clash) + " не задаётся"
        )
    if count < 0:
        raise ConfigError("--last – число джоб, больше нуля")
    if until and not since:
        raise ConfigError("--until задаёт конец периода и идёт вместе с --since")
    if count and since:
        raise ConfigError(
            "выборку задают либо числом последних джоб (--last), либо периодом (--since) – "
            "одно из двух"
        )
    if not (count or since):
        return {}
    if job:
        raise ConfigError(
            "--last и --since выбирают джобы по имени (--name) по всему проекту: --job здесь "
            "не нужен"
        )
    if not str(name or "").strip():
        raise ConfigError("--last и --since выбирают джобы по имени: укажите --name")
    keys = [key for key, given in (("--pipeline", pipeline), ("--mr", mr), ("--branch", branch)) if given]
    if keys:
        raise ConfigError(
            "--last и --since выбирают джобы по всему проекту, а не в одном пайплайне: "
            + ", ".join(keys) + " здесь не нужен"
        )
    if count:
        return {"last": count}
    start = _moment_of(since, "--since")
    end = _moment_of(until, "--until") if str(until or "").strip() else datetime.now(timezone.utc)
    if end <= start:
        raise ConfigError("конец периода (--until) не позже его начала (--since)")
    return {"since": start, "until": end}


def _timing_report(reader, card: dict, facts: dict, text: str) -> dict:
    """Single-job timing: trace sections and commands without the log body."""
    timing = jobtime.trace_timing(text)
    report = reader.report(
        job=card,
        **facts,
        mode="sections",
        runner=timing["runner"],
        stamped=timing["stamped"],
        sections=timing["sections"],
        commands=timing["commands"],
        message=jobtime.job_words(card, timing),
    )
    note = jobtime.unstamped_note(timing)
    if note:
        report["commands-note"] = note
    if not timing["sections"]:
        report["note"] = (
            "меток разделов в трассе нет: джоба ещё не начиналась, лог не сохранён или обрезан"
        )
    return report


def _selection_words(selection: dict) -> str:
    if selection.get("last"):
        return f"последние {selection['last']} успешных"
    return (
        f"успешные с {selection['since'].isoformat(timespec='minutes')} "
        f"по {selection['until'].isoformat(timespec='minutes')}"
    )


def _pick_jobs(reader, wanted: str, selection: dict) -> tuple:
    """Fetch successful project jobs matching the exact name (case-insensitive) as (jobs, error,
    notes, seen_names).

    Paginates newest-first until N jobs or the period start is reached.
    """
    folded = wanted.casefold()
    last = int(selection.get("last") or 0)
    start, end = selection.get("since"), selection.get("until")
    limit = min(last, TIMING_JOBS_LIMIT) if last else TIMING_JOBS_LIMIT
    picked, notes, names = [], [], []
    if last > TIMING_JOBS_LIMIT:
        notes.append(f"--last больше предела – взяты последние {TIMING_JOBS_LIMIT} джоб")
    page = 1
    for _ in range(TIMING_PAGES_LIMIT):
        items, reply = gitlab.project_jobs(reader.client, reader.project, page=page)
        if not reply.ok:
            return [], gitlab.explain(reply, "джобы проекта"), notes, names
        finished = not items
        for item in items:
            label = str(item.get("name") or "")
            if label and label not in names:
                names.append(label)
            created = gitlab.parse_time(item.get("created_at"))
            if start is not None and created is not None and created < start:
                finished = True
                break
            if end is not None and created is not None and created >= end:
                continue
            if label.casefold() != folded:
                continue
            picked.append(item)
            if len(picked) >= limit:
                finished = True
                if not last:
                    notes.append(
                        f"в периоде больше {TIMING_JOBS_LIMIT} джоб – сводка по последним "
                        f"{TIMING_JOBS_LIMIT}"
                    )
                break
        if finished:
            return picked, "", notes, names
        # Follow X-Next-Page when present (empty stops), otherwise paginate while pages are full
        # as in paged.
        following = reply.header("X-Next-Page")
        if following is None:
            if len(items) < gitlab.PER_PAGE:
                return picked, "", notes, names
            page += 1
        elif str(following).strip().isdigit():
            page = int(str(following).strip())
        else:
            return picked, "", notes, names
    notes.append(
        f"просмотрено {TIMING_PAGES_LIMIT} страниц перечня джоб проекта "
        f"({TIMING_PAGES_LIMIT * gitlab.PER_PAGE} джоб) – выборка может быть неполной"
    )
    return picked, "", notes, names


def _timing_by_name(reader, *, name: str, selection: dict) -> dict:
    """Multi-job timing for one job name: per-job rows (--last) and median summary."""
    wanted = str(name or "").strip()
    words = _selection_words(selection)
    shown = (
        {"last": selection["last"]}
        if selection.get("last")
        else {key: selection[key].isoformat(timespec="seconds") for key in ("since", "until")}
    )
    facts = {"mode": "sections", "name": wanted, "selection": shown}
    reader.say(f"выборка джоб \"{wanted}\": {words}")
    picked, error, notes, names = _pick_jobs(reader, wanted, selection)
    if error:
        return reader.refuse(error, **facts)
    if not picked:
        seen = ", ".join(names[:NAMES_SHOWN]) or "джоб нет"
        return reader.refuse(
            f"успешных джоб \"{wanted}\" ({words}) в проекте {reader.project} нет; в "
            f"просмотренном перечне есть: {seen}",
            **facts,
        )
    # Matching was case-insensitive, so return the canonical job name from GitLab.
    wanted = str(picked[0].get("name") or wanted)
    facts["name"] = wanted
    rows, timings, unread = [], [], []
    for number, item in enumerate(picked, 1):
        reader.say(f"трасса джобы {item.get('id')} ({number} из {len(picked)})")
        try:
            text, reply = gitlab.job_trace(reader.client, reader.project, item["id"])
        except TransportError as error:
            unread.append({"id": item.get("id"), "error": str(error)})
            continue
        if not reply.ok:
            unread.append({"id": item.get("id"), "error": gitlab.explain(reply, f"лог джобы {item.get('id')}")})
            continue
        timing = jobtime.trace_timing(text)
        timings.append({"duration": item.get("duration"), "timing": timing})
        rows.append({
            "id": item.get("id"),
            "pipeline": (item.get("pipeline") or {}).get("id"),
            "created": item.get("created_at"),
            "runner": jobtime.runner_words(timing),
            "stamped": timing["stamped"],
            "duration": round(float(item.get("duration") or 0), 1),
            "sections": jobtime.section_totals(timing),
        })
    if not timings:
        return reader.refuse(
            f"ни одна трасса из {len(picked)} джоб \"{wanted}\" не прочитана", **facts, unread=unread
        )
    digest = jobtime.summary(timings)
    report = reader.report(
        **facts,
        count=len(timings),
        # Emit per-job rows only for count-based selections (--last); time-range queries list
        # job IDs only to avoid bloating context.
        jobs=rows if selection.get("last") else [row["id"] for row in rows],
        summary=digest,
        message=jobtime.summary_words(wanted, digest),
    )
    if not selection.get("last"):
        report["jobs-note"] = "по джобе строкой – выборка ключом --last; у периода только номера"
    if unread:
        report["unread"] = unread
    if notes:
        report["notes"] = notes
    return report


def _normalize_path_prefix(prefix: str) -> str:
    """Normalize an artifact path prefix: replace backslashes with '/' and strip leading '/'."""
    return (prefix or "").strip().replace("\\", "/").lstrip("/")


def ci_artifact(
    *,
    profile=None,
    job=0,
    job_id=None,
    path: str = "",
    archive: bool = False,
    list_paths: bool = False,
    path_prefix: str = "",
    out: str = "",
    output: str = "",
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Download a single artifact file or the full archive byte-for-byte via --out, or list archive
    paths with --list-paths (optionally filtered by --path-prefix).

    Requires --out for downloads before making any request (not needed for --list-paths).
    Paths are fetched from the ZIP tail via a 64 KB Range request (falling back to a full
    download if unsupported, reported in paths-source) and are also attached on 404 errors
    with sibling entries prioritized.
    """
    job = _resolve_int_alias(job, job_id, "job", "job_id", "номера джобы")
    out = _resolve_str_alias(out, output, "out", "output", "пути сохранения")
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    wanted = (path or "").strip().lstrip("/")
    raw_prefix = (path_prefix or "").strip()
    if not job:
        return reader.refuse("укажите джобу: --job <номер> (номера показывает ci-jobs)")
    if archive and wanted:
        return reader.refuse(
            "--path и --archive вместе не имеют смысла: либо один файл из артефактов, "
            "либо весь архив"
        )
    if list_paths and wanted:
        return reader.refuse(
            "--path и --list-paths вместе не имеют смысла: либо один файл из артефактов, "
            "либо перечень путей (для фильтрации по префиксу используйте --path-prefix)"
        )
    if list_paths and archive:
        return reader.refuse(
            "--archive и --list-paths вместе не имеют смысла: либо весь архив, "
            "либо перечень путей внутри артефактов"
        )
    if raw_prefix and not list_paths:
        return reader.refuse("--path-prefix используется только вместе с --list-paths")
    if not archive and not wanted and not list_paths:
        return reader.refuse(
            "укажите --path <путь внутри артефактов>, --archive – весь архив zip, "
            "либо --list-paths – перечень путей внутри артефактов"
        )
    if not list_paths and not (out or "").strip():
        return reader.refuse(
            "укажите --out <файл>: артефакт двоичный, в stdout он не печатается, "
            "а пишется в файл побайтно"
        )
    found, reply = gitlab.job(reader.client, reader.project, int(job))
    if not found:
        return reader.refuse(gitlab.explain(reply, f"джоба {job}"), job=int(job), **reply.brief())
    card = gitlab.job_card(found)
    facts = {"job": card, "archive": bool(archive), "path": wanted or None, "artifacts": artifacts_of(found)}
    if list_paths:
        return _artifact_listing(reader, card, found, facts, path_prefix=path_prefix)
    if archive:
        body, reply = gitlab.job_artifacts_archive(reader.client, reader.project, card["id"])
        what = "архив артефактов"
    else:
        body, reply = gitlab.job_artifact(reader.client, reader.project, card["id"], wanted)
        what = f"артефакт {wanted}"
    if body is None:
        error = gitlab.explain(reply, f"{what} джобы {card['id']}")
        if reply.status == 404:
            error += "; " + artifacts_note(found)
        refusal = {**facts, **reply.brief()}
        if reply.status == 404 and not archive:
            # Attach the actual archive path listing on 404 so callers do not have to guess
            # mistyped artifact paths.
            shown, total, source = _paths_of(
                reader, card, found, wanted, at_most=ARCHIVE_SELF_LIMIT
            )
            size = _archive_size(found)
            if total:
                refusal["paths"] = shown
                refusal["paths-total"] = total
                refusal["paths-source"] = source
                error += (
                    f"; в артефактах {total} файлов, похожие пути – в поле paths "
                    f"(весь перечень: ci-artifact --job {card['id']} --list-paths)"
                )
            elif size > ARCHIVE_SELF_LIMIT:
                # Skip full-archive fallback on 404 when Range requests fail to avoid
                # downloading huge archives on a typo; the user can still run --list-paths
                # explicitly.
                error += (
                    f"; перечень путей сам не читался: {source.get('why') or 'куском не вышло'}, "
                    f"а архив весит {size} байт "
                    f"(посмотреть: ci-artifact --job {card['id']} --list-paths)"
                )
        return reader.refuse(error, **refusal)
    written = save_bytes(out, body)
    reader.say(f"{what} записан: {written} ({len(body)} байт)")
    return reader.report(
        **facts,
        **{"bytes": len(body), "content-type": reply.header("Content-Type")},
        out=written,
    )


def _archive_size(job: dict) -> int:
    """Return artifact archive size from the job payload, or 0 if no archive exists."""
    for item in artifacts_of(job):
        if item.get("type") == "archive":
            return int(item.get("size") or 0)
    return 0


def _paths_of(reader, card: dict, job: dict, wanted: str = "", at_most: int = 0) -> tuple:
    """List paths inside job artifacts as (shown_paths, total_count, source).

    Returns ([], 0, ...) when no archive exists; at_most caps full-archive fallback
    downloads in bytes (0 means unlimited) without limiting 64 KB tail Range reads.
    """
    size = _archive_size(job)
    if not size:
        return [], 0, {}
    paths, source = _read_paths(reader, card, size, at_most=at_most)
    if paths is None:
        return [], 0, source
    return nearby(paths, wanted), len(paths), source


def _read_paths(reader, card: dict, size: int, at_most: int = 0) -> tuple:
    """Read paths from an artifact archive as (paths | None, source).

    Tries a tail Range request first and falls back to downloading the full archive if Range
    is unsupported, returning the method used in source.
    """
    paths, source = _paths_by_range(reader, card, size)
    if paths is not None:
        return paths, source
    why = source.get("why", "")
    if at_most and size > at_most:
        return None, {"how": "none", "archive-bytes": size, "why": why}
    body, reply = gitlab.job_artifacts_archive(reader.client, reader.project, card["id"])
    if body is None or not reply.ok:
        return None, {"how": "none", "archive-bytes": size, "why": why}
    return archive_paths(body), {
        "how": "archive", "requests": 1, "bytes": len(body), "archive-bytes": size, "why": why,
    }


def _paths_by_range(reader, card: dict, size: int) -> tuple:
    """Read archive paths from the ZIP tail via Range requests, returning (paths | None, source).

    Returns None with a reason in why when Accept-Ranges is missing or the Range request
    does not return 206.
    """
    spent = {"requests": 0, "bytes": 0, "reply": None}

    def fetch(span: str, expected: int = 0) -> bytes:
        piece, reply = gitlab.job_artifacts_part(reader.client, reader.project, card["id"], span)
        spent["requests"] += 1
        spent["bytes"] += len(piece or b"")
        spent["reply"] = reply
        if reply.status != 206:
            raise RangeGaveUp(_range_refusal(reply))
        if expected and len(piece or b"") != expected:
            raise RangeGaveUp(
                f"хранилище прислало {len(piece or b'')} байт вместо {expected} запрошенных"
            )
        return piece or b""

    head = gitlab.job_artifacts_head(reader.client, reader.project, card["id"])
    spent["requests"] += 1
    if not head.ok:
        return None, {"why": f"хранилище не ответило на запрос заголовков (HTTP {head.status})"}
    if not gitlab.accepts_ranges(head):
        return None, {"why": "хранилище не обещает кусков: в заголовках нет Accept-Ranges"}
    total = 0
    try:
        tail = fetch(f"-{ARCHIVE_TAIL}")
        start, _, total = gitlab.content_range(spent["reply"])
        if not total:
            raise RangeGaveUp("хранилище не назвало место куска заголовком Content-Range")
        handle = RangeFile(total, fetch, chunks=[(start, tail)])
        with zipfile.ZipFile(handle) as archive:
            paths = _names_of(archive)
    except RangeGaveUp as refusal:
        return None, {"why": str(refusal)}
    except (zipfile.BadZipFile, OSError) as broken:
        return None, {"why": f"хвост архива не разобрался как zip: {broken}"}
    return paths, {
        "how": "range",
        "requests": spent["requests"],
        "bytes": spent["bytes"],
        "archive-bytes": total or size,
    }


def _artifact_listing(
    reader, card: dict, job: dict, facts: dict, path_prefix: str = ""
) -> dict:
    """Build the --list-paths response showing job artifact entries, optionally filtered by
    path_prefix.
    """
    size = _archive_size(job)
    raw_paths, source = _read_paths(reader, card, size) if size else (None, {})
    if not raw_paths:
        note = artifacts_note(job)
        if source.get("why"):
            note += f"; куском прочитать не вышло: {source['why']}"
        return reader.refuse(f"перечень путей не прочитан: {note}", **facts)
    total_paths = len(raw_paths)
    prefix = _normalize_path_prefix(path_prefix)
    matched = [item for item in raw_paths if item.startswith(prefix)] if prefix else list(raw_paths)
    shown = matched[:PATHS_SHOWN]
    if prefix:
        reader.say(
            f"в артефактах джобы {card['id']} по префиксу \"{prefix}\": "
            f"{len(matched)} из {total_paths} ({_how_read(source)})"
        )
    else:
        reader.say(f"в артефактах джобы {card['id']} файлов: {total_paths} ({_how_read(source)})")
    return reader.report(
        **facts,
        paths=shown,
        **{
            "paths-total": len(matched),
            "total-paths": total_paths,
            "path-prefix": prefix or None,
            "paths-truncated": len(matched) > len(shown),
            "paths-source": source,
        },
    )


def _how_read(source: dict) -> str:
    """Format the path-reading source label for terminal output."""
    size = int(source.get("archive-bytes") or 0)
    taken = int(source.get("bytes") or 0)
    part = f"{100.0 * taken / size:.2f}".replace(".", ",") if size else ""
    share = f", это {part} % архива" if part and taken < size else ""
    if source.get("how") == "range":
        return f"хвост архива Range-запросом: {taken} байт из {size}{share}"
    why = source.get("why") or "хранилище кусков не даёт"
    return f"архив {size} байт скачан целиком – {why}"


def _range_refusal(reply) -> str:
    """Format the reason a Range request failed from the HTTP status code."""
    if reply.status == 200:
        return "хранилище не приняло Range: на запрос куска пришёл весь архив"
    return f"хранилище не отдало кусок (HTTP {reply.status} вместо 206)"


def repo_file(
    *,
    profile=None,
    ref: str = "",
    branch: str = "",
    path: str = "",
    file: str = "",  # noqa: A002 - option name --file is user-visible
    file_path: str = "",
    out: str = "",
    output: str = "",
    max_chars=DEFAULT_MAX_CHARS,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Fetch a file from a branch without cloning: byte-for-byte to --out or as text in the report.
    """
    ref = _resolve_str_alias(ref, branch, "ref", "branch", "ветки или ревизии")
    path = _resolve_str_aliases(
        (("path", path), ("file", file), ("file_path", file_path)), label="пути файла"
    )
    out = _resolve_str_alias(out, output, "out", "output", "пути сохранения")
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    wanted = (path or "").strip().lstrip("/")
    if not wanted:
        return reader.refuse("укажите --path / --file / --file-path <путь к файлу в репозитории>")
    ref, ref_source = reader.resolve_ref(ref)
    reader.say(f"файл {wanted} в {ref} ({ref_source})")
    body, reply = gitlab.repository_file(reader.client, reader.project, wanted, ref)
    facts = {"ref": ref, "ref-source": ref_source, "path": wanted}
    if body is None:
        return reader.refuse(
            gitlab.explain(reply, f"файл {wanted} в {ref}"), **facts, **reply.brief()
        )
    features = text_facts(body)
    text = features.pop("text")
    for key, header in (
        ("blob-id", "X-Gitlab-Blob-Id"),
        ("commit-id", "X-Gitlab-Commit-Id"),
        ("last-commit-id", "X-Gitlab-Last-Commit-Id"),
    ):
        value = reply.header(header)
        if value:
            facts[key] = value
    facts.update(features)
    if out:
        facts["out"] = save_bytes(out, body)
        reader.say(f"файл записан побайтно: {facts['out']} ({features['bytes']} байт)")
        return reader.report(**facts)
    if text is None:
        return reader.refuse(
            "файл не UTF-8 или двоичный – текстом в отчёт не помещается; берите "
            "--out <файл>: запишется побайтно как есть",
            **facts,
        )
    limit = int(max_chars or DEFAULT_MAX_CHARS)
    if len(text) > limit:
        return reader.refuse(
            f"файл длиннее предела --max-chars ({len(text)} > {limit} символов): берите "
            "--out <файл> либо поднимите предел",
            **facts,
        )
    return reader.report(**facts, text=text)


def repo_tree(
    *,
    profile=None,
    ref: str = "",
    branch: str = "",
    path: str = "",
    grep=(),
    match=(),
    recursive: bool = False,
    max_pages: int = 0,
    max_entries: int = 0,
    max_seconds: float = 0.0,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
    clock=time.monotonic,
) -> dict:
    """List a branch tree without cloning, paginated with safety limits for --recursive."""
    ref = _resolve_str_alias(ref, branch, "ref", "branch", "ветки или ревизии")
    patterns = _resolve_pattern_alias(grep, match)
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except re.error as error:
            raise ConfigError(
                f"некорректное регулярное выражение в --grep ({pattern!r}): {error}"
            ) from error
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    ref, ref_source = reader.resolve_ref(ref)
    folder = (path or "").strip().strip("/")
    is_recursive = bool(recursive)
    pages_given = int(max_pages or 0)
    entries_given = int(max_entries or 0)
    seconds_given = float(max_seconds or 0.0)
    if is_recursive:
        pages_limit = pages_given if pages_given > 0 else RECURSIVE_PAGES_LIMIT
        entries_limit = entries_given if entries_given > 0 else RECURSIVE_ENTRIES_LIMIT
        budget = seconds_given if seconds_given > 0 else RECURSIVE_TIMEOUT
        deadline = clock() + budget
    else:
        pages_limit = pages_given if pages_given > 0 else gitlab.PAGES_LIMIT
        entries_limit = entries_given if entries_given > 0 else 0
        budget = seconds_given if seconds_given > 0 else 0.0
        deadline = (clock() + budget) if budget > 0 else None

    reader.say(f"дерево {folder or '/'} в {ref} ({ref_source})" + (", вглубь" if is_recursive else ""))
    reason = {}
    items, reply, complete = gitlab.repository_tree(
        reader.client, reader.project, ref, folder, is_recursive,
        limit=pages_limit,
        max_entries=0 if compiled else entries_limit,
        deadline=deadline,
        clock=clock,
        reason=reason,
    )
    facts = {"ref": ref, "ref-source": ref_source, "path": folder, "recursive": is_recursive}
    if not reply.ok or not isinstance(reply.data, list):
        return reader.refuse(
            gitlab.explain(reply, f"дерево {folder or '/'} в {ref}"), **facts, **reply.brief()
        )
    all_entries = [
        {"path": item.get("path"), "type": item.get("type"), "name": item.get("name")}
        for item in items
    ]
    total_entries = len(all_entries)
    if compiled:
        entries = [
            entry
            for entry in all_entries
            if any(
                pat.search(str(entry.get("path") or ""))
                or pat.search(str(entry.get("name") or ""))
                for pat in compiled
            )
        ]
        if entries_limit and len(entries) > entries_limit:
            entries = entries[:entries_limit]
            complete = False
            reason["truncated"] = "entries"
    else:
        entries = all_entries
    extra = {"total-entries": total_entries}
    if patterns:
        extra["grep"] = patterns[0] if len(patterns) == 1 else list(patterns)
    report = reader.report(**facts, count=len(entries), **extra, complete=complete, entries=entries)
    if not entries:
        if compiled and total_entries:
            report["note"] = (
                f"по фильтру --grep ничего не найдено среди {total_entries} записей "
                f"каталога {folder or '/'} в {ref}"
            )
        else:
            report["note"] = f"каталог {folder or '/'} в {ref} пуст либо такого пути нет"
    if not complete:
        why = reason.get("truncated") or "pages"
        report["truncated-reason"] = why
        if why == "timeout":
            report["note"] = (
                f"обход дерева остановлен по таймауту ({budget:.0f} с, прочитано {total_entries}): "
                "сузьте --path либо поднимите --max-seconds"
            )
        elif why == "entries":
            report["note"] = (
                f"перечень оборван на пределе записей ({entries_limit}): "
                "сузьте --path либо поднимите --max-entries"
            )
        else:
            report["note"] = (
                f"перечень оборван на пределе страниц ({pages_limit} по {gitlab.PER_PAGE}): "
                "сузьте --path"
            )
    return report


def _parse_mr_iid(value, param_name: str) -> int | None:
    """Parse and validate an MR number (positive integer, optional ! or # prefix)."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ConfigError(
            f"некорректный номер MR ({param_name}={value!r}): ожидается положительное целое число"
        )
    if isinstance(value, int):
        if value <= 0:
            raise ConfigError(
                f"некорректный номер MR ({param_name}={value}): номер MR должен быть положительным целым числом"
            )
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        match = re.fullmatch(r"[!#]?(\d+)", raw)
        if not match:
            raise ConfigError(
                f"некорректный номер MR ({param_name}={value!r}): ожидается положительное целое число"
            )
        number = int(match.group(1))
        if number <= 0:
            raise ConfigError(
                f"некорректный номер MR ({param_name}={value!r}): номер MR должен быть положительным целым числом"
            )
        return number
    raise ConfigError(
        f"некорректный номер MR ({param_name}={value!r}): ожидается положительное целое число"
    )


def _resolve_mr_iid(mr, iid) -> int | None:
    """Resolve mr and its alias iid to a positive MR number, raising ConfigError before any network
    call on conflict or invalid values.
    """
    parsed_mr = _parse_mr_iid(mr, "mr")
    parsed_iid = _parse_mr_iid(iid, "iid")
    if parsed_mr is not None and parsed_iid is not None:
        if parsed_mr != parsed_iid:
            raise ConfigError(
                f"указаны два разных номера MR: mr={parsed_mr} и iid={parsed_iid}; оставьте один"
            )
        return parsed_mr
    return parsed_mr if parsed_mr is not None else parsed_iid


def _filter_pipelines(items: list, *, status: str = "", source: str = "", sha: str = "") -> list:
    """Filter MR pipelines locally by status, source, and full or prefix sha."""
    result = []
    sha_lower = sha.lower()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if status and str(item.get("status") or "") != status:
            continue
        if source and str(item.get("source") or "") != source:
            continue
        if sha_lower and not str(item.get("sha") or "").lower().startswith(sha_lower):
            continue
        result.append(item)
    return result


def ci_pipelines(
    *,
    profile=None,
    mr=None,
    iid=None,
    ref: str = "",
    status: str = "",
    source: str = "",
    sha: str = "",
    limit: int | None = None,
    per_page: int | None = None,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """List pipelines for a project or a specific MR, newest first."""
    mr_iid = _resolve_mr_iid(mr, iid)
    resolved_limit = _resolve_limit_alias(limit, per_page)
    ref_val = (ref or "").strip()
    if mr_iid is not None and ref_val:
        raise ConfigError(
            "фильтр --mr/--iid не сочетается с --ref: выберите либо конвейеры MR (--mr), либо ветку/тег (--ref)"
        )
    status_val = (status or "").strip()
    source_val = (source or "").strip()
    sha_val = (sha or "").strip()
    cap = min(resolved_limit, gitlab.PER_PAGE)
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    filters: dict = {}
    if mr_iid is not None:
        filters["mr"] = mr_iid
    for key, value in (("ref", ref_val), ("status", status_val), ("source", source_val), ("sha", sha_val)):
        if value:
            filters[key] = value
    if mr_iid is not None:
        reader.say(f"конвейеры MR !{mr_iid} проекта {reader.project} (до {cap})")
        has_local_filters = bool(status_val or source_val or sha_val)
        items, reply = gitlab.pipelines_for_merge_request(
            reader.client,
            reader.project,
            mr_iid,
            limit=gitlab.PER_PAGE if has_local_filters else cap,
            pages=gitlab.PAGES_LIMIT if has_local_filters else 1,
        )
        if not reply.ok or not isinstance(reply.data, list):
            return reader.refuse(
                gitlab.explain(reply, f"конвейеры MR !{mr_iid} проекта {reader.project}"),
                **reply.brief(),
            )
        if has_local_filters:
            items = _filter_pipelines(items, status=status_val, source=source_val, sha=sha_val)
        items = items[:cap]
    else:
        reader.say(f"конвейеры проекта {reader.project} (до {cap})")
        items, reply = gitlab.project_pipelines(
            reader.client, reader.project,
            ref=ref_val,
            status=status_val,
            source=source_val,
            sha=sha_val,
            limit=cap,
        )
        if not reply.ok or not isinstance(reply.data, list):
            return reader.refuse(
                gitlab.explain(reply, f"конвейеры проекта {reader.project}"), **reply.brief()
            )
    cards = [
        {
            "id": item.get("id"),
            "iid": item.get("iid"),
            "status": item.get("status"),
            "ref": item.get("ref"),
            "sha": item.get("sha"),
            "source": item.get("source"),
            "created-at": item.get("created_at"),
            "updated-at": item.get("updated_at"),
            "url": item.get("web_url"),
        }
        for item in items
    ]
    extra = {"filters": filters} if filters else {}
    return reader.report(**extra, count=len(cards), pipelines=cards)


def ci_packages(
    *,
    profile=None,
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
    name: str = "",
    order_by: str = "created_at",
    sort: str = "desc",
    limit: int = DEFAULT_PACKAGES_LIMIT,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """List project Package Registry packages, as well as package files, download, upload, and delete."""
    from . import ciops

    package_name = _resolve_str_alias(
        package_name, name, "package_name", "name", "имени пакета"
    )
    mode = ciops.validate_packages_mode(
        package_id=package_id,
        files=files,
        download=download,
        out=out,
        delete_file=delete_file,
        upload=upload,
        package_version=package_version,
        file=file,
        remote_name=remote_name,
        apply=apply,
        package_type=package_type,
        package_name=package_name,
    )
    if mode is not None:
        return ciops.ci_packages_action(
            mode,
            profile=profile,
            limit=limit,
            repo=repo,
            project=project,
            gitlab_base=gitlab_base,
            token_env=token_env,
            verify_tls=verify_tls,
            timeout=timeout,
            client=client,
            log=log,
        )
    cap = ciops.parse_limit(limit, DEFAULT_PACKAGES_LIMIT)
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    ptype = (package_type or "").strip()
    pname = (package_name or "").strip()
    reader.say(f"пакеты Package Registry проекта {reader.project} (до {cap})")
    items, reply = gitlab.project_packages(
        reader.client, reader.project,
        package_type=ptype,
        package_name=pname,
        order_by=(order_by or "created_at").strip(),
        sort=(sort or "desc").strip(),
        limit=cap,
    )
    if not reply.ok or not isinstance(reply.data, list):
        return reader.refuse(
            gitlab.explain(reply, f"пакеты проекта {reader.project}"), **reply.brief()
        )
    cards = []
    for item in items:
        links = item.get("_links") if isinstance(item.get("_links"), dict) else {}
        cards.append({
            "id": item.get("id"),
            "name": item.get("name"),
            "version": item.get("version"),
            "type": item.get("package_type"),
            "status": item.get("status"),
            "created-at": item.get("created_at"),
            "url": links.get("web_path") or item.get("web_url") or "",
        })
    filters = {
        key: value
        for key, value in (("package-type", ptype), ("package-name", pname))
        if value
    }
    extra = {"filters": filters} if filters else {}
    return reader.report(**extra, count=len(cards), packages=cards)


def ci_triggers(
    *,
    profile=None,
    limit: int = DEFAULT_TRIGGERS_LIMIT,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """List project pipeline triggers without ever printing secret tokens."""
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    cap = min(max(1, int(limit or DEFAULT_TRIGGERS_LIMIT)), gitlab.PER_PAGE)
    reader.say(f"триггеры проекта {reader.project} (до {cap})")
    items, reply = gitlab.project_triggers(reader.client, reader.project, limit=cap)
    if not reply.ok or not isinstance(reply.data, list):
        return reader.refuse(
            gitlab.explain(reply, f"триггеры проекта {reader.project}"), **reply.brief()
        )
    cards = []
    for item in items:
        owner = item.get("owner") if isinstance(item.get("owner"), dict) else {}
        cards.append({
            "id": item.get("id"),
            "description": item.get("description") or "",
            "created-at": item.get("created_at"),
            "updated-at": item.get("updated_at"),
            "last-used": item.get("last_used"),
            "owner": owner.get("username") or owner.get("name") or "",
            # Intentionally omit the token field from the report in any form.
            "has-token": bool(item.get("token")),
        })
    return reader.report(count=len(cards), triggers=cards)


def _parse_positive_int(value, param_name: str, label: str) -> int | None:
    """Parse and validate a positive integer (None / empty string -> None)."""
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


def _registry_tag_card(item: dict) -> dict:
    """Compact summary of a Container Registry image tag."""
    return {
        "name": item.get("name") or "",
        "path": item.get("path") or "",
        "location": item.get("location") or "",
    }


def ci_registry(
    *,
    profile=None,
    repository_id=None,
    name: str = "",
    tags: bool = False,
    tag: str = "",
    limit: int = DEFAULT_REGISTRY_LIMIT,
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Project Container Registry repositories and image tags (read-only)."""
    repo_id = _parse_positive_int(
        repository_id, "repository_id", "номер репозитория Container Registry"
    )
    name_val = (name or "").strip()
    tag_val = (tag or "").strip()
    if repo_id is not None and name_val:
        raise ConfigError(
            "фильтр --repository-id не сочетается с --name: для выбранного репозитория "
            "фильтруйте теги ключом --tag"
        )
    cap = min(max(1, int(limit or DEFAULT_REGISTRY_LIMIT)), gitlab.PER_PAGE)
    reader = _reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )

    if repo_id is not None:
        reader.say(
            f"теги репозитория #{repo_id} Container Registry проекта {reader.project} (до {cap})"
        )
        has_filter = bool(tag_val)
        items, reply = gitlab.registry_repository_tags(
            reader.client,
            reader.project,
            repo_id,
            limit=gitlab.PER_PAGE if has_filter else cap,
            pages=gitlab.PAGES_LIMIT if has_filter else 1,
        )
        if not reply.ok or not isinstance(reply.data, list):
            return reader.refuse(
                gitlab.explain(
                    reply, f"теги репозитория #{repo_id} Container Registry проекта {reader.project}"
                ),
                **{"repository-id": repo_id},
                **reply.brief(),
            )
        tag_fold = tag_val.casefold()
        matched = [
            _registry_tag_card(item)
            for item in items
            if isinstance(item, dict)
            and (not tag_fold or tag_fold in str(item.get("name") or "").casefold())
        ][:cap]
        filters: dict = {"repository-id": repo_id}
        if tag_val:
            filters["tag"] = tag_val
        return reader.report(
            **{"repository-id": repo_id}, filters=filters, count=len(matched), tags=matched
        )

    include_tags = bool(tags or tag_val)
    has_filter = bool(name_val or tag_val)
    reader.say(f"репозитории Container Registry проекта {reader.project} (до {cap})")
    items, reply = gitlab.project_registry_repositories(
        reader.client,
        reader.project,
        tags=include_tags,
        tags_count=True,
        limit=gitlab.PER_PAGE if has_filter else cap,
        pages=gitlab.PAGES_LIMIT if has_filter else 1,
    )
    if not reply.ok or not isinstance(reply.data, list):
        return reader.refuse(
            gitlab.explain(reply, f"репозитории Container Registry проекта {reader.project}"),
            **reply.brief(),
        )
    name_fold = name_val.casefold()
    tag_fold = tag_val.casefold()
    cards = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_name = str(item.get("name") or "")
        item_path = str(item.get("path") or "")
        item_location = str(item.get("location") or "")
        if name_fold and not any(
            name_fold in field.casefold() for field in (item_name, item_path, item_location)
        ):
            continue
        card = {
            "id": item.get("id"),
            "name": item_name,
            "path": item_path,
            "location": item_location,
            "created-at": item.get("created_at"),
        }
        if item.get("tags_count") is not None:
            card["tags-count"] = item.get("tags_count")
        if include_tags:
            raw_tags = item.get("tags") or []
            tag_cards = [
                _registry_tag_card(t)
                for t in raw_tags
                if isinstance(t, dict)
                and (not tag_fold or tag_fold in str(t.get("name") or "").casefold())
            ]
            if tag_fold and not tag_cards:
                continue
            card["tags"] = tag_cards
        cards.append(card)
        if len(cards) >= cap:
            break
    filters = {key: value for key, value in (("name", name_val), ("tag", tag_val)) if value}
    extra = {"filters": filters} if filters else {}
    return reader.report(**extra, count=len(cards), repositories=cards)


__all__ = [
    "ARCHIVE_TAIL",
    "DEFAULT_MAX_CHARS",
    "DEFAULT_PACKAGES_LIMIT",
    "DEFAULT_PIPELINES_LIMIT",
    "DEFAULT_REGISTRY_LIMIT",
    "DEFAULT_TAIL",
    "DEFAULT_TRIGGERS_LIMIT",
    "RECURSIVE_ENTRIES_LIMIT",
    "RECURSIVE_PAGES_LIMIT",
    "RECURSIVE_TIMEOUT",
    "RangeFile",
    "RangeGaveUp",
    "Reader",
    "archive_paths",
    "artifacts_note",
    "artifacts_of",
    "ci_artifact",
    "ci_jobs",
    "ci_packages",
    "ci_pipelines",
    "ci_registry",
    "ci_trace",
    "ci_triggers",
    "repo_file",
    "repo_tree",
    "text_facts",
]

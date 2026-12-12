"""Recorded live-system responses, test contour, and stub transport.

Fixtures are real GitLab / Jira / Confluence responses for a single project (issue WEB-33, MR
!62, pipeline 165766), trimmed to the fields parsed by the code. Tests run offline with
RouteTransport replacing network calls.

Tests use their own dedicated contour rather than the built-in profile so they verify code
behavior without coupling to internal URLs or breaking when those change.
"""

from __future__ import annotations

import io
import json
import urllib.parse
import zipfile

from devflowctl import profile
from devflowctl.httpjson import HttpResponse

# Contour without project sections, used to test defaults and inferring the project from the
# working directory's git remote.
BASE_CONTOUR = {
    "name": "тест",
    "title": "Контур тестов: серверов не существует, все ответы записаны",
    "jira": {"base": "https://issues.example.com", "done-status": ["Готово"]},
    "gitlab": {
        "base": "https://git.example.com",
        "target": "master",
        "branch": "feature/{issue}",
    },
    "confluence": {"base": "https://wiki.example.com", "space": "TEST"},
    "net": {"verify-tls": False, "timeout": 5},
}

# Contour with the WEB-33 project defined: it has its own repository, so core tests do not
# depend on a temporary directory's git remote.
CONTOUR = profile.parse(
    {**BASE_CONTOUR, "projects": {"WEB": {"jira-id": 11202, "gitlab-project": 4242}}},
    source="фикстуры тестов",
)

BRANCH = "feature/WEB-33"
HEAD_SHA = "0a49e58751fa335d80bec7de6a798950b0ff4484"
MERGE_COMMIT = "7f72bdcf8f2c895a2606899f9328aa07f67bff78"
OLD_SHA = "1111111111111111111111111111111111111111"
SUMMARY = "Тёмная схема: цвет бейджа видов \"Полезного\", читаемость растровых обложек"

PIPELINE_SUCCESS = {
    "id": 165766,
    "status": "success",
    "sha": HEAD_SHA,
    "ref": "refs/merge-requests/62/head",
    "source": "merge_request_event",
    "web_url": "https://git.example.com/acme/web/-/pipelines/165766",
}
PIPELINE_RUNNING = {**PIPELINE_SUCCESS, "id": 165900, "status": "running"}
# Pipeline of the previous commit: exactly what GitLab returns in the first seconds after a
# push.
PIPELINE_STALE = {**PIPELINE_SUCCESS, "id": 165700, "sha": OLD_SHA}
PIPELINE_FAILED = {**PIPELINE_SUCCESS, "id": 165901, "status": "failed"}

JOB_OK = {
    "id": 1500909,
    "name": "code-lint",
    "stage": "lint",
    "status": "success",
    "allow_failure": False,
    "failure_reason": None,
    "web_url": "https://git.example.com/acme/web/-/jobs/1500909",
}
JOB_FAILED = {
    **JOB_OK,
    "id": 1500910,
    "status": "failed",
    "failure_reason": "runner_system_failure",
}
JOB_RUNNING = {**JOB_OK, "id": 1500911, "status": "running"}
JOB_ALLOWED = {**JOB_FAILED, "id": 1500912, "name": "typo-check", "allow_failure": True}

# Failed job log as returned by GET /jobs/<id>/trace: UTF-8 with ANSI escape sequences (colors,
# line clear) and GitLab section markers (section_start/section_end with carriage returns).
# Windows consoles garble these, so the log tail is stripped before display.
JOB_TRACE = (
    b"\x1b[0KRunning with gitlab-runner 17.2.0\x1b[0;m\n"
    + b"\x1b[0Ksection_start:1756640000:step_script\r\x1b[0K\x1b[0K\x1b[36;1mExecuting "
    + b"\"step_script\" stage of the job script\x1b[0;m\x1b[0;m\n"
    + b"\x1b[32;1m$ code-lint acme/tasks\x1b[0;m\n"
    + "src/tasks/Раздел/Главная.py:12:5 E001 неизвестный тип \"Строкa\"\n".encode("utf-8")
    + b"\x1b[0Ksection_end:1756640042:step_script\r\x1b[0K"
    + b"\x1b[31;1mERROR: Job failed: exit code 1\x1b[0;m\n"
)
# Failed test run log: the relevant error block sits in the middle, buried under upload progress
# and followed by runner cleanup at the tail. Line layout mirrors a real run with sanitized
# names and paths.
JOB_TRACE_MIDDLE = """Running with gitlab-runner 17.2.0
$ ./run-tests.sh
  % Total    % Received   Speed
100  1024k  100  1024k   512k
100  2048k  100  2048k   512k
Список сценариев с ошибками:
  Оформление заказа
В фиче "Оформление заказа" произошла ошибка: Не найдено поле "Сумма"
  дальше идёт следующий сценарий
100  4096k  100  4096k   512k
Uploading artifacts for failed job
Cleaning up project directory and file based variables
ERROR: Job failed: exit code 1
""".encode("utf-8")

# Same log in GitLab 17 format: each line starts with a timestamp and stream prefix ("01O" for
# output, "00O+" for line continuation, bare prefix for an empty line). Modeled on a live
# acme/web job trace.
JOB_TRACE_TIMESTAMPED = (
    "2026-09-01T14:35:42.352225Z 01O записано файлов: 1090 -> build-out/site-en/acme/tasks\n"
    "2026-09-01T14:35:43.489583Z 00O \n"
    "2026-09-01T14:35:43.492411Z 00O+\x1b[0;m\x1b[0K\n"
    "2026-09-01T14:35:43.492426Z 00O+Cleaning up project directory and file based variables\n"
    "2026-09-01T14:35:44.489846Z 00O \x1b[31;1mERROR: Job failed: exit code 1\x1b[0;m\n"
).encode("utf-8")

# Job trace from gitlab-runner 19.x used for duration calculations: section markers with Unix
# timestamps and per-line timestamps. Modeled on a live build job and trimmed: the runner splits
# a section-marker line mid-escape sequence with a "+" continuation chunk, a hook command in
# get_sources is not a script command, and a nested e2e section interrupts its command.
# Timestamps are aligned so line prefixes and section durations match.
TRACE_STAMPED = (
    "2026-09-24T23:47:38.611599Z 00O \x1b[0KRunning with gitlab-runner 19.2.1 (a470182f)\x1b[0;m\n"
    "2026-09-24T23:47:38.611637Z 00O \x1b[0K  on runner-01.example.com tky6W5_gH, system ID: s_46\x1b[0;m\n"
    "2026-09-24T23:47:38.612092Z 00O section_start:1790293658:prepare_executor\r\x1b[0\n"
    "2026-09-24T23:47:38.612104Z 00O+K\x1b[0K\x1b[36;1mPreparing the \"docker\" executor\x1b[0;m\n"
    "2026-09-24T23:48:21.122993Z 00O section_end:1790293701:prepare_executor\r\x1b[0\n"
    "2026-09-24T23:48:21.123304Z 00O+Ksection_start:1790293701:get_sources\r\x1b[0\n"
    "2026-09-24T23:48:21.849196Z 01O $ echo каталог сборки # хук перед получением исходников\n"
    "2026-09-24T23:48:39.860746Z 00O section_end:1790293719:get_sources\r\x1b[0\n"
    "2026-09-24T23:48:39.861000Z 00O+Ksection_start:1790293719:restore_cache\r\x1b[0K\n"
    "2026-09-24T23:49:59.000000Z 00O section_end:1790293799:restore_cache\r\x1b[0\n"
    "2026-09-24T23:49:59.100000Z 00O+Ksection_start:1790293799:step_script\r\x1b[0\n"
    "2026-09-24T23:49:59.100100Z 00O+KExecuting \"step_script\" stage of the job script\n"
    "2026-09-24T23:50:00.000000Z 01O \x1b[32;1m$ pip install --quiet pytest-cov\x1b[0;m\n"
    "2026-09-24T23:50:17.300000Z 01O \x1b[32;1m$ export ADMIN_PASSWORD=\"s3cr3t-value\"\x1b[0;m\n"
    "2026-09-24T23:50:17.400000Z 01O section_start:1790293817:e2e[collapsed=true]\r\x1b[0Ke2e\n"
    "2026-09-24T23:50:17.500000Z 01O \x1b[32;1m$ npx playwright test specs/smoke.spec.ts\x1b[0;m\n"
    "2026-09-24T23:56:55.000000Z 01O   45 passed (6.6m)\n"
    "2026-09-24T23:56:55.000000Z 01O section_end:1790294215:e2e\r\x1b[0K\n"
    "2026-09-24T23:56:55.500000Z 00O section_end:1790294215:step_script\r\x1b[0\n"
    "2026-09-24T23:56:55.500100Z 00O+Ksection_start:1790294215:archive_cache\r\x1b[0K\n"
    "2026-09-24T23:59:05.500000Z 00O section_end:1790294345:archive_cache\r\x1b[0K\n"
    "2026-09-24T23:59:05.600000Z 00O Job succeeded\n"
).encode("utf-8")
# Upload job tail from gitlab-runner 19.x: the runner splits a section-marker line
# mid-"\x1b[0K", so the continuation chunk starts with "K" (producing lines "\x1b[0", "K", and
# "KCleaning up project directory..." in ci-trace --tail). The final chunk preserves a live
# trace truncated mid-sequence.
TRACE_RELEASE_TAIL = (
    "2026-09-25T14:10:02.100000Z 01O upload: build/site.zip to s3://releases/site.zip\n"
    "2026-09-25T14:10:02.200000Z 00O section_end:1790345402:step_script\r\x1b[0\n"
    "2026-09-25T14:10:02.200100Z 00O+Ksection_start:1790345402:cleanup_file_variables\r\x1b[0\n"
    "2026-09-25T14:10:02.200200Z 00O+K\x1b[0K\x1b[36;1mCleaning up project directory and file "
    "based variables\x1b[0;m\n"
    "2026-09-25T14:10:03.000000Z 00O section_end:1790345403:cleanup_file_variables\r\x1b[0\n"
    "2026-09-25T14:10:03.000100Z 00O+K\x1b[32;1mJob succeeded\x1b[0;m\n"
    "2026-09-25T14:10:03.000200Z 00O \x1b[0"
).encode("utf-8")
# Same job on gitlab-runner 18.x: lines have no timestamps, so it cannot be broken down by
# command. Modeled on a live runner trace.
TRACE_UNSTAMPED = (
    "\x1b[0KRunning with gitlab-runner 18.0.2 (4d7093e1)\x1b[0;m\n"
    "\x1b[0K  on er236-dr18 2Yn_osAYV, system ID: s_c3\x1b[0;m\n"
    "section_start:1790282777:prepare_executor\r\x1b[0K\x1b[0K\x1b[36;1mPreparing the executor\x1b[0;m\n"
    "section_end:1790282951:prepare_executor\r\x1b[0Ksection_start:1790282951:get_sources\r"
    "\x1b[0K\x1b[0KGetting source from Git repository\n"
    "section_end:1790282960:get_sources\r\x1b[0Ksection_start:1790282960:step_script\r"
    "\x1b[0KExecuting \"step_script\" stage of the job script\n"
    "\x1b[32;1m$ pip install --quiet pytest-cov\x1b[0;m\n"
    "\x1b[32;1m$ npx playwright test specs/smoke.spec.ts\x1b[0;m\n"
    "section_end:1790283960:step_script\r\x1b[0KJob succeeded\n"
).encode("utf-8")

MR_MERGED = {
    "iid": 62,
    "title": f"WEB-33 {SUMMARY}",
    "state": "merged",
    "detailed_merge_status": "not_open",
    "merge_status": "can_be_merged",
    "merge_commit_sha": MERGE_COMMIT,
    "sha": HEAD_SHA,
    "has_conflicts": False,
    "source_branch": BRANCH,
    "target_branch": "master",
    "web_url": "https://git.example.com/acme/web/-/merge_requests/62",
    "head_pipeline": PIPELINE_SUCCESS,
}
MR_OPEN = {
    **MR_MERGED,
    "state": "opened",
    "detailed_merge_status": "mergeable",
    "merge_commit_sha": None,
}
MR_CHECKING = {**MR_OPEN, "detailed_merge_status": "checking"}
MR_CONFLICT = {**MR_OPEN, "detailed_merge_status": "conflict", "has_conflicts": True}
MR_STALE_PIPELINE = {**MR_OPEN, "head_pipeline": PIPELINE_STALE}
MR_RUNNING_PIPELINE = {**MR_OPEN, "head_pipeline": PIPELINE_RUNNING}
# MR payload right after a push: both sha and head_pipeline are stale and still point to the
# previous commit, which would falsely treat the old head's green pipeline as verifying the new
# push. The true head is fetched from the branch endpoint (BRANCH_HEAD).
MR_STALE_HEAD = {**MR_OPEN, "sha": OLD_SHA, "head_pipeline": PIPELINE_STALE}
# Empty pipeline: GitLab returns status skipped and zero jobs for a commit marked [skip ci],
# which is indistinguishable from a real failure by status alone.
PIPELINE_SKIPPED = {**PIPELINE_SUCCESS, "id": 165902, "status": "skipped"}
MR_SKIPPED = {**MR_OPEN, "head_pipeline": PIPELINE_SKIPPED}

# MR pipeline canceled by a push to the target branch. Timestamps reflect a real race: the
# pipeline started at 13:52:48, a handoff push to master arrived at 13:53:13, and the pipeline
# was canceled at 13:53:56. Commits and titles are sanitized.
PIPELINE_CANCELED = {
    **PIPELINE_SUCCESS,
    "id": 175489,
    "status": "canceled",
    "created_at": "2026-09-24T13:52:48.943+03:00",
    "finished_at": "2026-09-24T13:53:56.762+03:00",
}
TARGET_PUSH_SHA = "d8e86231" + "5" * 32


def push_event(ref: str, at: str, sha: str, title: str, *, action: str = "pushed",
               commits: int = 1) -> dict:
    """Push event payload as returned by GET /projects/<id>/events?action=pushed.

    Mirrors a live response: push timestamp is created_at, and target branch/commit info is
    in push_data (ref, ref_type, action, commit_to). Branch deletions appear in the same
    feed with action "removed".
    """
    names = {"pushed": "pushed to", "created": "pushed new", "removed": "deleted"}
    return {
        "action_name": names[action],
        "target_type": "Project",
        "created_at": at,
        "author_username": "tester",
        "push_data": {
            "commit_count": commits,
            "action": action,
            "ref_type": "branch",
            "commit_from": None,
            "commit_to": sha if action != "removed" else None,
            "ref": ref,
            "commit_title": title,
        },
    }


# Handoff push to master 25s after pipeline start - this push canceled the pipeline.
EVENT_TARGET_AFTER = push_event(
    "master", "2026-09-24T13:53:13.534+03:00", TARGET_PUSH_SHA,
    "Хэндофф: запись сессии [skip ci]",
)
# Push to master well before pipeline start, when the target branch was already merged into the
# MR branch.
EVENT_TARGET_BEFORE = push_event(
    "master", "2026-09-24T13:39:57.336+03:00", "bf6aa7f0" + "6" * 32,
    "Merge branch 'feature/WEB-270' into 'master'",
)
# Push to the MR branch itself after pipeline start - does not advance the target branch.
EVENT_BRANCH_AFTER = push_event(
    BRANCH, "2026-09-24T13:55:43.052+03:00", "f70ffeca" + "7" * 32,
    "Merge remote-tracking branch 'origin/master' into feature/WEB-33",
)

# Branch payload: provides the authoritative head commit against which the step checks the
# pipeline.
BRANCH_CARD = {"name": BRANCH, "commit": {"id": HEAD_SHA}}


def branch_card(sha: str = HEAD_SHA, name: str = BRANCH) -> dict:
    """Branch payload with a given head commit, matching GET /repository/branches/<name>."""
    return {"name": name, "commit": {"id": sha}}


# MR commits as returned by GET /merge_requests/<iid>/commits, newest (head) to oldest. Here the
# head is a [skip ci] handoff commit on top of a code commit: GitLab marks such an MR pipeline
# as skipped, and retrying via the API also stays skipped.
COMMIT_SKIP_CI = {
    "id": HEAD_SHA,
    "short_id": HEAD_SHA[:8],
    "title": "Хэндофф: задача закрыта [skip ci]",
    "message": "Хэндофф: задача закрыта [skip ci]\n",
}
COMMIT_CODE = {
    "id": OLD_SHA,
    "short_id": OLD_SHA[:8],
    "title": "Тёмная схема: цвет бейджа видов",
    "message": "Тёмная схема: цвет бейджа видов\n",
}
COMMIT_SKILLS = {
    "id": "2222222222222222222222222222222222222222",
    "short_id": "22222222",
    "title": "Скиллы: уроки сессии [skip ci]",
    "message": "Скиллы: уроки сессии [skip ci]\n",
}
# Only the head commit has [skip ci]; the code commit beneath it was never tested.
COMMITS_SKIP_CI_HEAD = [COMMIT_SKIP_CI, COMMIT_CODE]
# All MR commits carry [skip ci]: nothing to test, so skipped counts as ready.
COMMITS_ALL_SKIP_CI = [COMMIT_SKIP_CI, COMMIT_SKILLS]

ISSUE_DONE = {
    "key": "WEB-33",
    "fields": {
        "summary": SUMMARY,
        "status": {"name": "Готово", "id": "10702"},
        "issuetype": {"name": "Задача"},
    },
}
ISSUE_TODO = {
    "key": "WEB-32",
    "fields": {
        "summary": "Автоперевод содержимого сайта",
        "status": {"name": "Сделать", "id": "10700"},
        "issuetype": {"name": "Задача"},
    },
}
ISSUE_NOT_FOUND = {"errorMessages": ["ЗАПРОС НЕ СУЩЕСТВУЕТ"], "errors": {}}

TRANSITIONS = {
    "transitions": [
        {"id": "11", "name": "Нужно сделать", "to": {"name": "Сделать"}},
        {"id": "21", "name": "В работе", "to": {"name": "В работе"}},
        {"id": "31", "name": "Выполнено", "to": {"name": "Готово"}},
    ]
}

# Server resolutions as listed on the transition screen (allowedValues of the resolution field
# from GET .../transitions?expand=transitions.fields). Two distinct resolutions share the name
# "Готово" (1 and 10602), so selection must use the numeric ID.
RESOLUTIONS = [
    {"id": "1", "name": "Готово"},
    {"id": "3", "name": "Дубль"},
    {"id": "4", "name": "Отмена \\ не выполнено \\ не ошибка"},
    {"id": "5", "name": "Не воспроизводится"},
    {"id": "2", "name": "Невозможно выполнить"},
    {"id": "10200", "name": "Решается в задаче"},
    {"id": "10600", "name": "Не получится"},
    {"id": "10601", "name": "Дубликат"},
    {"id": "10602", "name": "Готово"},
]
RESOLUTION_META = {
    "name": "Решение",
    "required": True,
    "schema": {"type": "resolution", "system": "resolution"},
    "operations": ["set"],
    "allowedValues": RESOLUTIONS,
}
# Legacy "Standard Development" issue in status "Новый": two transitions lead to "Закрыт", and
# the first transition screen requires a resolution. Transition IDs, names, and payload shape
# match live Jira responses.
TRANSITIONS_OLD_PROCESS = {
    "transitions": [
        {"id": "11", "name": "В работу", "to": {"name": "Проект", "id": "10100"}, "fields": {}},
        {
            "id": "171",
            "name": "Закрыть",
            "to": {"name": "Закрыт", "id": "6"},
            "fields": {"resolution": RESOLUTION_META},
        },
        {"id": "181", "name": "Прекратить", "to": {"name": "Закрыт", "id": "6"}, "fields": {}},
    ]
}


def old_process_issue(key: str, status: str = "Новый", resolution=None) -> dict:
    """Legacy workflow issue: old issue type "Ошибка" (10603) in the given status."""
    return {
        "key": key,
        "fields": {
            "summary": SUMMARY,
            "status": {"name": status, "id": "6" if status == "Закрыт" else "1"},
            "issuetype": {"name": "Ошибка", "id": "10603"},
            "resolution": resolution,
        },
    }


PAGE_STORAGE = (
    "<h1>Оглавление</h1><p>Текст со средним тире &ndash; так правильно.</p>"
    "<h1>1.&nbsp;Общие сведения по задаче</h1>"
    "<h2>1.1. Причины &quot;необходимости&quot;</h2><p>...</p>"
    "<h3>Мелкий заголовок</h3>"
)
# Page with macros: sent without `ac:macro-id`, while Confluence adds it to each macro on save
# and strips indentation between tags. Because of this, the re-read storage length is always
# greater than what was sent, which previously caused length-based verification to fail on every
# successful publish. Fixtures match the live response shape.
MACRO_STORAGE = (
    "<h1>Оглавление</h1>\n"
    "<p><ac:structured-macro ac:name=\"toc\" ac:schema-version=\"1\"/></p>\n"
    "<h1>1.&nbsp;Общие сведения по задаче</h1>\n"
    "<p>Текст со средним тире &ndash; так правильно.</p>\n"
    "<ac:structured-macro ac:name=\"code\" ac:schema-version=\"1\">\n"
    "  <ac:parameter ac:name=\"language\">bash</ac:parameter>\n"
    "  <ac:plain-text-body><![CDATA[devflowctl task-close --issue WEB-33 --apply]]></ac:plain-text-body>\n"
    "</ac:structured-macro>"
)
MACRO_STORAGE_SAVED = (
    "<h1>Оглавление</h1>"
    "<p><ac:structured-macro ac:name=\"toc\" ac:schema-version=\"1\" "
    "ac:macro-id=\"4d6a1c53-9b1e-4d0a-8a3f-1e2c5b7d9a11\"/></p>"
    "<h1>1.&nbsp;Общие сведения по задаче</h1>"
    "<p>Текст со средним тире &ndash; так правильно.</p>"
    "<ac:structured-macro ac:name=\"code\" ac:schema-version=\"1\" "
    "ac:macro-id=\"7c0f2ab8-3d55-42e9-9f60-8b4a6d2e0c34\">"
    "<ac:parameter ac:name=\"language\">bash</ac:parameter>"
    "<ac:plain-text-body><![CDATA[devflowctl task-close --issue WEB-33 --apply]]></ac:plain-text-body>"
    "</ac:structured-macro>"
)
# Same page with modified text: substantive content mismatch.
MACRO_STORAGE_EDITED = MACRO_STORAGE_SAVED.replace(
    "Текст со средним тире &ndash; так правильно.", "Совсем другой текст."
)

PAGE = {
    "id": "200156",
    "type": "page",
    "title": "Описание задачи \"Оптимизация клиент-серверного взаимодействия\"",
    "space": {"key": "ACMEProduct"},
    "version": {"number": 4},
    "ancestors": [{"id": "200053"}, {"id": "200100"}],
    "body": {"storage": {"value": PAGE_STORAGE, "representation": "storage"}},
    "_links": {"base": "https://wiki.example.com", "webui": "/pages/viewpage.action?pageId=200156"},
}


# -- cycle start: create screens, field catalog, pages --------------------
#
# Responses captured from a live server and trimmed to the fields under test. Key difference:
# WEB has two issue types named "Задача" and no stage or project-document fields, whereas APP
# includes both fields, so the workflow must branch per project rather than per instance.

STAGE_FIELD = "customfield_10701"
DOCUMENT_FIELD = "customfield_10102"
ESTIMATE_FIELD = "customfield_10702"

FIELDS_CATALOG = [
    {"id": "summary", "name": "Тема", "schema": {"type": "string", "system": "summary"}},
    {
        "id": STAGE_FIELD,
        "name": "Этап релиза",
        "schema": {"type": "array", "items": "option", "customId": 10701},
    },
    {"id": DOCUMENT_FIELD, "name": "Проектный документ", "schema": {"type": "string", "customId": 10102}},
    {
        "id": ESTIMATE_FIELD,
        "name": "Плановые трудозатраты в днях",
        "schema": {"type": "number", "customId": 10702},
    },
]

STAGE_META = {
    "name": "Этап релиза",
    "required": False,
    "schema": {"type": "array", "items": "option"},
    "allowedValues": [{"id": "1", "value": "52"}, {"id": "2", "value": "53"}, {"id": "3", "value": "54"}],
}
DOCUMENT_META = {"name": "Проектный документ", "required": False, "schema": {"type": "string"}}
ESTIMATE_META = {
    "name": "Плановые трудозатраты в днях",
    "required": False,
    "schema": {"type": "number"},
}
PLAIN_FIELDS = {
    "summary": {"name": "Тема", "required": True, "schema": {"type": "string"}},
    "description": {"name": "Описание", "required": False, "schema": {"type": "string"}},
    # Reporter is required on both WEB and APP screens; the fixture mirrors the live response
    # where omitting it causes issue creation to fail with 400.
    "reporter": {"name": "Автор", "required": True, "schema": {"type": "user"}},
}

# WEB: two issue types share the same name; no role-specific fields on the create screen.
CREATEMETA_ESITE = {
    "projects": [
        {
            "id": "11202",
            "key": "WEB",
            "name": "Веб-портал Acme",
            "issuetypes": [
                {"id": "10601", "name": "Задача", "subtask": False, "fields": dict(PLAIN_FIELDS)},
                {"id": "10603", "name": "Ошибка", "subtask": False, "fields": dict(PLAIN_FIELDS)},
                {"id": "10001", "name": "Задача", "subtask": False, "fields": dict(PLAIN_FIELDS)},
            ],
        }
    ]
}


def createmeta_server(createmeta: dict):
    """Create screen handler mirroring live Jira query filters for `RouteTransport.serve`.

    Filtering by `issuetypeIds` returns all requested types, whereas `issuetypeNames` is
    case-sensitive and returns only the first matching type per name (e.g. only 10601 for
    "Задача" in WEB, even though unfiltered results also include 10001). Types omit `fields`
    unless `expand` is requested.
    """

    def handler(method, url, headers):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        ids = {one for value in query.get("issuetypeIds", []) for one in value.split(",") if one}
        names = [one for value in query.get("issuetypeNames", []) for one in value.split(",") if one]
        projects = []
        for project in createmeta.get("projects") or []:
            types = list(project.get("issuetypes") or [])
            if ids or names:
                chosen = [item for item in types if str(item.get("id")) in ids]
                for name in names:
                    first = next((item for item in types if item.get("name") == name), None)
                    if first is not None and first not in chosen:
                        chosen.append(first)
                types = [item for item in types if item in chosen]
            if not query.get("expand"):
                types = [{key: value for key, value in item.items() if key != "fields"} for item in types]
            projects.append({**project, "issuetypes": types})
        return 200, json.dumps({"projects": projects}, ensure_ascii=False).encode("utf-8"), {}

    return handler


# APP: unique issue type name; role-specific fields are present on the screen.
CREATEMETA_MC = {
    "projects": [
        {
            "id": "10105",
            "key": "APP",
            "name": "Сервис Управления",
            "issuetypes": [
                {
                    "id": "10001",
                    "name": "Задача",
                    "subtask": False,
                    "fields": {
                        **PLAIN_FIELDS,
                        STAGE_FIELD: STAGE_META,
                        ESTIMATE_FIELD: ESTIMATE_META,
                        DOCUMENT_FIELD: DOCUMENT_META,
                    },
                }
            ],
        }
    ]
}
# Live APP Bug create screen fixture capturing two quirks.
#
# First, "Затронуты версии" (Affects Versions) is a version-list field (`items: version`) that
# expects `{"name": ...}` objects rather than plain strings or option values.
#
# Second, `createmeta` reports `required: false` for this field because the requirement lives in
# a hidden workflow validator, yet creating a Bug without a version fails with HTTP 400.
# Additionally, "Ошибка" only requires
# summary, project, and issue type; "Автор" is required for other APP types but not for this
# one.
VERSIONS_FIELD = "versions"
COMPONENTS_FIELD = "components"
VERSIONS_META = {
    "name": "Затронуты версии",
    "required": False,
    "schema": {"type": "array", "items": "version", "system": "versions"},
    "allowedValues": [
        {"id": "10500", "name": "1.1.55", "archived": False, "released": True},
        {"id": "10501", "name": "1.1.56", "archived": False, "released": True},
        {"id": "10502", "name": "1.1.57", "archived": False, "released": False},
    ],
}
COMPONENTS_META = {
    "name": "Компоненты",
    "required": False,
    "schema": {"type": "array", "items": "component", "system": "components"},
    "allowedValues": [
        {"id": "10700", "name": "Внешняя регистрация"},
        {"id": "10701", "name": "Личный кабинет"},
    ],
}
BUG_FIELDS = {
    "summary": {"name": "Тема", "required": True, "schema": {"type": "string"}},
    "description": {"name": "Описание", "required": False, "schema": {"type": "string"}},
    VERSIONS_FIELD: VERSIONS_META,
    COMPONENTS_FIELD: COMPONENTS_META,
}
CREATEMETA_MC_BUG = {
    "projects": [
        {
            "id": "10105",
            "key": "APP",
            "name": "Сервис Управления",
            "issuetypes": [
                {"id": "1", "name": "Ошибка", "subtask": False, "fields": dict(BUG_FIELDS)}
            ],
        }
    ]
}

# Trimmed WEB Bug create screen under the "Acme: разработка" workflow scheme: only one Bug type
# remains (former 10603 is gone). Here too, "Затронуты версии" has `required: false`, while the
# "Fresh Task (bug)" workflow validator rejects Bug creation without a version. The versions
# list matches the live project, with two archived versions alongside active ones and listed as
# allowed by the screen.
ESITE_VERSIONS = [
    {"id": "18034", "name": "1.0.2-2209", "archived": False, "released": False},
    {"id": "18035", "name": "1.0.3.1", "archived": True, "released": False},
    {"id": "18036", "name": "1.0.3.2", "archived": True, "released": False},
    {"id": "18037", "name": "1.0.3-3", "archived": False, "released": False},
    {"id": "18038", "name": "1.0.3-4", "archived": False, "released": False},
    {"id": "18039", "name": "1.0.3-5", "archived": False, "released": False},
    {"id": "18040", "name": "1.0.3-6", "archived": False, "released": False},
    {"id": "18041", "name": "1.0.3-7", "archived": False, "released": False},
]
CREATEMETA_ESITE_BUG = {
    "projects": [
        {
            "id": "11202",
            "key": "WEB",
            "name": "Веб-портал Acme",
            "issuetypes": [
                {
                    "id": "1",
                    "name": "Ошибка",
                    "subtask": False,
                    "fields": {
                        "summary": {"name": "Тема", "required": True, "schema": {"type": "string"}},
                        "description": {
                            "name": "Описание", "required": False, "schema": {"type": "string"},
                        },
                        VERSIONS_FIELD: {
                            "name": "Затронуты версии",
                            "required": False,
                            "schema": {"type": "array", "items": "version", "system": "versions"},
                            "allowedValues": ESITE_VERSIONS,
                        },
                        COMPONENTS_FIELD: {
                            "name": "Компоненты",
                            "required": False,
                            "schema": {"type": "array", "items": "component", "system": "components"},
                            "allowedValues": [{"id": "12300", "name": "Сайт"}],
                        },
                    },
                },
            ],
        }
    ]
}

CREATED_ISSUE = {"id": "78901", "key": "WEB-35", "self": "https://issues.example.com/rest/api/2/issue/78901"}

# Edit screen: configured separately from the create screen, so two fixtures are provided (with
# and without the document field).
EDITMETA_WITH_DOCUMENT = {"fields": {**PLAIN_FIELDS, DOCUMENT_FIELD: DOCUMENT_META}}
EDITMETA_WITHOUT_DOCUMENT = {"fields": dict(PLAIN_FIELDS)}

ISSUE_NEW = {
    "key": "WEB-35",
    "fields": {
        "summary": "Переключатель языка в шапке сайта",
        "status": {"name": "Сделать", "id": "10700"},
        "issuetype": {"name": "Задача", "id": "10001"},
    },
}
# Stage field of a long-lived issue: an issue accumulates all planned stages with the oldest
# element first, and past stages are marked `disabled: true` by an administrator. Uses a
# synthetic issue key to avoid extra stub routes.
STAGE_OPTIONS_LONG_LIVED = [
    {"id": "12106", "value": "40", "disabled": True},
    {"id": "12107", "value": "41", "disabled": True},
    {"id": "12114", "value": "45", "disabled": True},
    {"id": "12200", "value": "46", "disabled": True},
    {"id": "12506", "value": "51", "disabled": True},
    {"id": "12700", "value": "53", "disabled": False},
    {"id": "12701", "value": "54", "disabled": False},
]
ISSUE_LONG_LIVED = {
    "key": "WEB-35",
    "fields": {**ISSUE_NEW["fields"], STAGE_FIELD: STAGE_OPTIONS_LONG_LIVED},
}
# Same issue with a stage and an existing document link.
ISSUE_WITH_STAGE = {
    "key": "WEB-35",
    "fields": {
        **ISSUE_NEW["fields"],
        STAGE_FIELD: [{"value": "54"}],
    },
}

STAGE_PAGE = {
    "id": "200053",
    "title": "Этап #53 01.06.2026 &ndash; 31.08.2026",
    "space": {"key": "ACMEProduct"},
    "version": {"number": 12},
}
TEMPLATE_STORAGE = "<h1>Оглавление</h1><p>Эталон проектного документа &ndash; текст WEB-5.</p>"
#: Reference page storage markup as returned by Confluence: header with a `jira` macro,
#: milestone table (checkbox, attempts, date), and a work-log row. Trimmed from a real reference
#: page to the elements checked by template cleanup.
TEMPLATE_HEAD_STORAGE = (
    "<table><tbody><tr><th>Задача</th><td><div class=\"content-wrapper\"><p>"
    "<ac:structured-macro ac:name=\"jira\" ac:schema-version=\"1\">"
    "<ac:parameter ac:name=\"server\">Acme Tracker</ac:parameter>"
    "<ac:parameter ac:name=\"key\">WEB-5</ac:parameter>"
    "</ac:structured-macro></p></div></td></tr></tbody></table>"
    "<p><strong>Контрольные точки проекта</strong></p>"
    "<table><tbody>"
    "<tr><th>№</th><th>Контрольная точка</th><th>Попыток</th><th>Пройдена</th><th>Дата</th></tr>"
    "<tr><td>КТ1</td><td>Согласование проекта</td><td>3</td>"
    "<td><ac:task-list><ac:task><ac:task-id>1</ac:task-id>"
    "<ac:task-status>complete</ac:task-status><ac:task-body>&nbsp;</ac:task-body>"
    "</ac:task></ac:task-list></td>"
    "<td><div class=\"content-wrapper\"><p><time datetime=\"2026-07-08\" />&nbsp;</p></div></td>"
    "</tr></tbody></table>"
    "<h1>Работа над проектом</h1>"
    "<table><tbody><tr><th>№</th><th>Дата</th><th>Результат</th></tr>"
    "<tr><td>1</td><td><time datetime=\"2026-07-08\" /></td>"
    "<td>Подготовил описание проекта.</td></tr></tbody></table>"
)
TEMPLATE_PAGE = {
    "id": "200100",
    "title": "WEB-5 Оптимизация клиент-серверного взаимодействия",
    "space": {"key": "ACMEProduct"},
    "version": {"number": 30},
    "body": {"storage": {"value": TEMPLATE_STORAGE, "representation": "storage"}},
    "_links": {"base": "https://wiki.example.com", "webui": "/pages/viewpage.action?pageId=200100"},
}
DOC_STORAGE = "<h1>Тема</h1><p>Свой текст задачи &ndash; его написал человек.</p>"
DOC_PAGE = {
    "id": "141880700",
    "title": "WEB-35 Переключатель языка в шапке сайта",
    "space": {"key": "ACMEProduct"},
    "version": {"number": 1},
    "ancestors": [{"id": "200053"}],
    "body": {"storage": {"value": DOC_STORAGE, "representation": "storage"}},
    "_links": {"base": "https://wiki.example.com", "webui": "/pages/viewpage.action?pageId=141880700"},
}
DOC_URL = "https://wiki.example.com/pages/viewpage.action?pageId=141880700"
# Same page as returned by title search: the base URL is absent from each result item and lives
# in the response envelope instead. Because omitting it once produced a relative page URL, the
# fixture preserves the exact live response shape.
DOC_PAGE_FOUND = {**DOC_PAGE, "_links": {"webui": "/pages/viewpage.action?pageId=141880700"}}
SEARCH_BASE = {"_links": {"base": "https://wiki.example.com", "context": ""}}

# Environment configured with role fields and a stages table; cycle-start commands fail without
# them.
FULL_CONTOUR_SOURCE = {
    **BASE_CONTOUR,
    "jira": {
        **BASE_CONTOUR["jira"],
        "stage-field": "Этап релиза",
        "document-field": "Проектный документ",
        "estimate-field": "Плановые трудозатраты в днях",
    },
    "projects": {
        "WEB": {
            "jira-id": 11202,
            "gitlab-project": 4242,
            "issue-type-id": "10001",
            "stage": "53",
            "document-template": "200100",
            "confluence-space": "ACMEProduct",
        },
        "APP": {"issue-type": "Задача"},
    },
    "stages": {"53": "200053", "54": "141899999"},
}
FULL_CONTOUR = profile.parse(FULL_CONTOUR_SOURCE, source="фикстуры тестов")

# Same environment where the project document is based on a space template and the document's
# `jira` macro includes the Jira application link (name and ID matching the live instance).
SPACE_TEMPLATE_CONTOUR = profile.parse(
    {
        **BASE_CONTOUR,
        "jira": dict(FULL_CONTOUR_SOURCE["jira"]),
        "confluence": {
            **BASE_CONTOUR["confluence"],
            "jira-server": "Acme Tracker",
            "jira-server-id": "00000000-0000-0000-0000-000000000001",
        },
        "projects": {
            "WEB": {
                **FULL_CONTOUR_SOURCE["projects"]["WEB"],
                "document-space-template": "10010",
            },
        },
        "stages": dict(FULL_CONTOUR_SOURCE["stages"]),
    },
    source="фикстуры тестов",
)


# -- reading an issue and a space template --------------------------------------------
#
# Shapes captured from live Jira Server 8.13.1 and Confluence Server 7.4.6 responses and trimmed
# to relevant fields, with anonymized people and text. The description exceeds 1,000 characters
# and uses `\r\n` line endings, matching how Jira stores rich-editor text.

ISSUE_DESCRIPTION = (
    "h2. Что сделать\r\nРазнести объекты сайта по пакетам подсистем.\r\n" + "Подробность. " * 100
)
ISSUE_FULL = {
    "key": "WEB-236",
    "fields": {
        "summary": "Разнесение объектов сайта по пакетам подсистем",
        "description": ISSUE_DESCRIPTION,
        "status": {"name": "Готово", "id": "10702", "statusCategory": {"key": "done"}},
        "issuetype": {"name": "Задача", "id": "10001"},
        "priority": {"name": "Основной", "id": "3"},
        "resolution": {"name": "Готово", "id": "10000"},
        "assignee": {
            "name": "tester",
            "key": "tester",
            "displayName": "Тестов Тест",
            "emailAddress": "tester@example.test",
        },
        "reporter": {"name": "author", "key": "author", "displayName": "Авторов Автор"},
        "created": "2026-09-12T10:00:00.000+0300",
        "updated": "2026-09-13T21:00:00.000+0300",
        "labels": ["пакеты"],
        "components": [{"id": "11644", "name": "Сайт"}],
        "fixVersions": [],
        "issuelinks": [
            {
                "type": {"name": "Relates", "inward": "относится к", "outward": "относится к"},
                "outwardIssue": {
                    "key": "WEB-235",
                    "fields": {"summary": "Снять капс смыслового ударения", "status": {"name": "В работе"}},
                },
            },
            {
                "type": {"name": "Blocks", "inward": "блокируется", "outward": "блокирует"},
                "inwardIssue": {
                    "key": "WEB-230",
                    "fields": {"summary": "Разметка вставок файлами ресурсов", "status": {"name": "Готово"}},
                },
            },
        ],
        "subtasks": [],
    },
}
# Remote links: the Confluence page link includes the application block, whereas the MR mention
# omits it.
REMOTE_LINKS = [
    {
        "id": 101,
        "application": {"type": "com.atlassian.confluence", "name": "Confluence"},
        "relationship": "mentioned in",
        "object": {"url": "https://wiki.example.com/pages/viewpage.action?pageId=200236", "title": "Page"},
    },
    {
        "id": 102,
        "relationship": "mentioned on",
        "object": {
            "url": "https://git.example.com/acme/web/-/merge_requests/463",
            "title": "WEB-236 Разнесение объектов сайта по пакетам подсистем (!463)",
        },
    },
]

TEMPLATE_STORAGE_BODY = (
    "<h1>Оглавление</h1><p><ac:structured-macro ac:name=\"toc\" ac:schema-version=\"1\"/></p>"
    "<h1>1.&nbsp;Общие сведения по задаче</h1>"
    "<h2>1.1. Причины необходимости</h2><p>...</p>"
)
SPACE_TEMPLATE = {
    "templateId": "10020",
    "originalTemplate": None,
    "referencingBlueprint": None,
    "name": "Описание задачи",
    "description": "Описание задачи. Заполняется перед передачей новой задачи на тестирование.",
    "space": {"id": 8519681, "key": "ACMEProduct", "name": "Acme - Product"},
    "labels": [],
    "templateType": "page",
    "body": {"storage": {"value": TEMPLATE_STORAGE_BODY, "representation": "storage"}},
    "_links": {
        "base": "https://wiki.example.com",
        "context": "",
        "self": "https://wiki.example.com/rest/experimental/template/10020",
    },
}


#: "Проектный документ" space template (`templateId` 10010) matching the live `GET
#: /rest/experimental/template/10010` response, trimmed to sections touched by draft assembly:
#: header (empty author, ellipsis issue link, pre-filled approver, stage "Сбор требований"),
#: `tip` callout, guided sections, and work log.
SPACE_TEMPLATE_STORAGE = (
    "<at:declarations /><table class=\"wrapped\"><tbody>"
    "<tr><th>Автор проекта</th><td><br /></td></tr>"
    "<tr><th>Задача</th><td>https://issues.example.com/browse/...</td></tr>"
    "<tr><th>Согласовать</th><td><div class=\"content-wrapper\"><ac:link>"
    "<ri:user ri:userkey=\"4028ecfd4c312707014ebec23ef50010\" /></ac:link></div></td></tr>"
    "<tr><th colspan=\"1\">Стадия разработки</th><td colspan=\"1\"><div class=\"content-wrapper\">"
    "<ac:structured-macro ac:name=\"status\" ac:schema-version=\"1\" "
    "ac:macro-id=\"445e9dbc-6b4e-4717-b331-a787dcfcd15c\"><ac:parameter ac:name=\"colour\">Yellow"
    "</ac:parameter><ac:parameter ac:name=\"title\">Сбор требований</ac:parameter>"
    "</ac:structured-macro>&nbsp;&rarr; КТ1 &rarr;&nbsp;Анализ</div></td></tr>"
    "</tbody></table>"
    "<p><strong>Контрольные точки проекта</strong></p>"
    "<table><tbody><tr><td>КТ1</td><td>Согласование проекта</td><td colspan=\"1\"><br /></td>"
    "<td><ac:task-list><ac:task><ac:task-id>1</ac:task-id><ac:task-status>incomplete"
    "</ac:task-status><ac:task-body>&nbsp;</ac:task-body></ac:task></ac:task-list></td>"
    "<td><br /></td></tr></tbody></table>"
    "<ac:structured-macro ac:name=\"tip\" ac:schema-version=\"1\" "
    "ac:macro-id=\"480a5175-16f6-4ff3-9d03-b26b67435874\"><ac:rich-text-body>Для больших "
    "проектных документов рекомендуется выносить составные части на отдельные страницы."
    "</ac:rich-text-body></ac:structured-macro>"
    "<h1>Оглавление</h1><p><ac:structured-macro ac:name=\"toc\" ac:schema-version=\"1\" /></p>"
    "<h1>Тема</h1><p><ac:placeholder>Цели, задачи.</ac:placeholder></p>"
    "<h1>Требования</h1><p><ac:placeholder>Список собранных требований.</ac:placeholder></p>"
    "<h1>Аудит кода</h1><p>Описание процесса: <ac:link><ri:page ri:space-key=\"ACMEProduct\" "
    "ri:content-title=\"Аудит кода\" /><ac:plain-text-link-body><![CDATA[Аудит разработки задач]]>"
    "</ac:plain-text-link-body></ac:link></p>"
    "<h1>Работа над проектом</h1><p><ac:placeholder>Результаты всех встреч.</ac:placeholder></p>"
    "<table class=\"wrapped\"><tbody><tr><th class=\"numberingColumn\">№</th><th>Дата</th>"
    "<th>Участники</th><th>Результат</th></tr>"
    "<tr><td class=\"numberingColumn\">1</td><td><div class=\"content-wrapper\"><br /></div></td>"
    "<td><br /></td><td>Подготовил описание проекта.</td></tr>"
    "<tr><td class=\"numberingColumn\" colspan=\"1\">2</td><td colspan=\"1\"><br /></td>"
    "<td colspan=\"1\"><br /></td><td colspan=\"1\"><p>Согласование:</p><ul><li>КТ1</li>"
    "</ul></td></tr></tbody></table>"
)
SPACE_TEMPLATE_DOC = {
    "templateId": "10010",
    "name": "Проектный документ",
    "description": "",
    "space": {"key": "ACMEProduct"},
    "labels": [],
    "templateType": "page",
    "body": {"storage": {"value": SPACE_TEMPLATE_STORAGE, "representation": "storage"}},
    "_links": {"base": "https://wiki.example.com", "context": ""},
}
#: Confluence user object as returned by `GET /rest/api/user/current`: mentions in storage
#: markup use `userKey` rather than username.
CONFLUENCE_USER = {
    "type": "known",
    "username": "alice",
    "userKey": "4028ecfd4c312707014c60945cc50006",
    "displayName": "Иванов Алексей",
}


def listed_template(template_id: str, name: str) -> dict:
    """Template entry in the space listing: omits body markup, with base URL in the response
    envelope.
    """
    return {
        "templateId": template_id,
        "name": name,
        "description": f"{name}: образец",
        "space": {"key": "ACMEProduct"},
        "labels": [],
        "templateType": "page",
        "_links": {"self": f"https://wiki.example.com/rest/experimental/template/{template_id}"},
    }


# -- reading GitLab without cloning -------------------------------------------------------
#
# Branch-name pipelines (`ref` is branch, `source` is `push`) lag behind MR pipelines for the
# same branch: when pipelines trigger on merge request events, `?ref=feature/...` returns at
# best a stale run. Job artifact metadata and repository tree entries match trimmed live
# responses.
PIPELINE_BRANCH = {
    **PIPELINE_SUCCESS,
    "id": 165000,
    "sha": OLD_SHA,
    "ref": BRANCH,
    "source": "push",
    "web_url": "https://git.example.com/acme/web/-/pipelines/165000",
}
JOB_WITH_ARTIFACTS = {
    **JOB_FAILED,
    "artifacts": [
        {"file_type": "archive", "filename": "artifacts.zip", "size": 2048},
        {"file_type": "junit", "filename": "junit.xml.gz", "size": 512},
    ],
    "artifacts_expire_at": "2026-10-06T10:00:00.000Z",
}
# JUnit XML as stored in the archive, with BOM and CRLF; byte-for-byte writes must preserve
# both.
ARTIFACT_JUNIT = (
    b"\xef\xbb\xbf<?xml version=\"1.0\" encoding=\"UTF-8\"?>\r\n"
    b"<testsuite name=\"regress\" tests=\"1\" failures=\"1\">\r\n"
    + "  <testcase name=\"Проверка\"><failure>упало</failure></testcase>\r\n".encode("utf-8")
    + b"</testsuite>\r\n"
)
# Test run artifacts zip as returned by `GET /jobs/<id>/artifacts`: internal archive paths are
# not exposed elsewhere by the API, since the job payload lists only the archive filename and
# GitLab's browser view returns an HTML page.
ARTIFACT_PATHS = (
    "testing/all_reports/data/test-cases/8a1f4c2e.json",
    "testing/all_reports/data/test-cases/91bd07aa.json",
    "testing/all_reports/data/attachments/91bd07aa-log.txt",
    "reports/junit.xml",
)


def _zip_of(paths, body: str = "{}") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in paths:
            archive.writestr(name, body)
    return buffer.getvalue()


ARTIFACT_ARCHIVE = _zip_of(ARTIFACT_PATHS)
# Same path list, but member files exceed the tail window so tests verify that only the zip tail
# is fetched rather than the whole archive, while the central directory still fits in the tail.
ARTIFACT_HEAVY = _zip_of(ARTIFACT_PATHS, "x" * (40 * 1024))

# Large test-run archive whose zip central directory exceeds the initial 64 KB tail and requires
# a second `Range` request (modeled after a `Test:flow` job with 2,109 files and a 642 KB
# central directory).
ARTIFACT_MANY_PATHS = tuple(
    f"testing/all_reports/data/test-cases/{number:04d}-8a1f4c2e91bd07aa.json"
    for number in range(900)
)
ARTIFACT_MANY = _zip_of(ARTIFACT_MANY_PATHS)


def artifact_storage(body: bytes, *, ranges: bool = True, promises=None):
    """Stub artifact store: `HEAD` returns content length, `GET` serves `Range` slices.

    `ranges` controls whether byte ranges are actually honored; `promises` controls the
    `Accept-Ranges` header (defaults to `ranges`). Keeping them separate lets tests simulate
    a server that advertises `Accept-Ranges` yet replies with 200 and the full payload.
    """
    promised = ranges if promises is None else promises

    def handler(method, url, headers):
        common = {"Content-Type": "application/zip"}
        if promised:
            common["Accept-Ranges"] = "bytes"
        if method == "HEAD":
            return 200, b"", {**common, "Content-Length": str(len(body))}
        span = (headers or {}).get("Range", "")
        if span and ranges:
            start, stop = _span_of(span, len(body))
            piece = body[start:stop]
            return 206, piece, {
                **common,
                "Content-Range": f"bytes {start}-{stop - 1}/{len(body)}",
                "Content-Length": str(len(piece)),
            }
        return 200, body, {**common, "Content-Length": str(len(body))}

    return handler


def _span_of(header: str, size: int) -> tuple:
    """Parse byte bounds from a `Range` header (`bytes=-N` suffix or `bytes=A-B`)."""
    value = str(header).split("=", 1)[-1].strip()
    begin, _, end = value.partition("-")
    if not begin:
        return max(0, size - int(end)), size
    return int(begin), (min(size, int(end) + 1) if end else size)

# Branch source file with BOM and CRLF, matching how EDT stores project files.
FILE_BOM_CRLF = b"\xef\xbb\xbf" + "def main():\r\n    return 1\r\n# end\r\n".encode("utf-8")
FILE_PLAIN = "первая строка\nвторая строка\n".encode("utf-8")
TREE_PAGE_1 = [
    {"id": "a1", "name": "app", "type": "tree", "path": "app", "mode": "040000"},
    {"id": "b2", "name": "README.md", "type": "blob", "path": "README.md", "mode": "100644"},
]
TREE_PAGE_2 = [
    {"id": "c3", "name": "tools", "type": "tree", "path": "tools", "mode": "040000"},
]


class RouteTransport:
    """Stub HTTP transport mapping `(method, url_substring)` to a response or response queue.

    Queuing reproduces the main GitLab race condition where the first poll after a push
    returns the stale pipeline and the next returns the new one.
    """

    def __init__(self, routes=None):
        self.routes = list(routes or [])
        self.calls = []

    def add(self, method, fragment, status, payload, headers=None):
        """Single response; `headers` specifies response headers (`X-Next-Page`, `Content-Type`).
        """
        self.routes.append([method, fragment, [(status, payload, headers or {})]])
        return self

    def sequence(self, method, fragment, replies):
        """Sequential responses for repeated matching requests (the last item repeats).

        Each entry is `(status, body)` or `(status, body, headers)` so tests can set
        `X-Next-Page` explicitly for GitLab pagination.
        """
        self.routes.append([method, fragment, list(replies)])
        return self

    def serve(self, fragment, handler):
        """Callable route handler whose response depends on request method and headers.

        Used by the stub artifact store to answer `HEAD` with headers only and `Range`
        requests with 206 partial content. Since the method is passed to the handler,
        the route matches any HTTP method.
        """
        self.routes.append(["*", fragment, handler])
        return self

    def request(self, method, url, *, headers=None, data=None, timeout=60.0):
        self.calls.append(
            {"method": method, "url": url, "data": data, "headers": dict(headers or {})}
        )
        for route in self.routes:
            if route[0] not in ("*", method) or route[1] not in url:
                continue
            replies = route[2]
            if callable(replies):
                status, payload, answer = replies(method, url, dict(headers or {}))
                return HttpResponse(status, answer, payload)
            status, payload, *rest = replies[0] if len(replies) == 1 else replies.pop(0)
            if isinstance(payload, bytes):
                # Raw byte response (non-JSON), as GitLab returns for job logs, artifacts, and
                # branch files.
                body = payload
            else:
                body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            return HttpResponse(status, rest[0] if rest else {}, body)
        raise AssertionError(f"тест не задал ответ на {method} {url}")

    def made(self, method, fragment) -> bool:
        """Return whether a matching request was recorded (used to assert no write occurred)."""
        return any(c["method"] == method and fragment in c["url"] for c in self.calls)

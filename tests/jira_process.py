"""Stateful Jira workflow stub: issue status changes via transitions as on the live server.

Transition screens are trimmed `GET .../transitions?expand=transitions.fields` snapshots covered
across statuses of the "Acme: разработка" workflow scheme (shared by WEB and APP): transition ID
and name, target status, and screen fields with required flags, schemas, and allowed values.
Transition 181 ("Успешно запущена" from "Продуктив" to "На закрытие" with a required resolution)
was recorded during a live issue closure.

Workflow validators are not exposed via REST, so they are modeled from observed server behavior:
required fields on transitions and open auto-created subtasks blocking parent transitions.
Violations fail with 400 and field error messages matching the live server.
"""

from __future__ import annotations

import copy
import json
import urllib.parse

from devflowctl import profile as _profiles
from devflowctl.httpjson import HttpResponse

from fixtures import ESITE_VERSIONS, RESOLUTION_META, RESOLUTIONS

TASK = "Standard Workflow"
BUG = "Standard Task (bug)"
FAST = "Fast Track"

SYNTHETIC_WORKFLOW_DATA = {
    "name": "synthetic",
    "title": "Synthetic multi-project contour",
    "jira": {
        "base": "https://issues.example.com",
        "done-status": ["Готово"],
        "stage-field": "Этап релиза",
        "document-field": "Проектный документ",
        "estimate-field": "Плановые трудозатраты в днях",
    },
    "gitlab": {"base": "https://git.example.com", "target": "master", "branch": "feature/{issue}"},
    "confluence": {
        "base": "https://wiki.example.com",
        "space": "ACMEProduct",
        "jira-server": "Acme Tracker",
        "jira-server-id": "00000000-0000-0000-0000-000000000001",
    },
    "net": {"verify-tls": False, "timeout": 20, "no-proxy": True},
    "projects": {
        "WEB": {
            "jira-id": 11202,
            "gitlab-project": "acme/web",
            "confluence-space": "ACMEProduct",
            "done-status": ["Закрыт"],
            "issue-type-id": "10001",
            "stage": "54",
            "document-space-template": "10010",
            "document-template": "200100",
            "required-fields": {"Ошибка": ["versions"]},
            "workflow": {
                BUG: {
                    "types": ["1"],
                    "path": ["Новый", "Проработка", "В плане", "В работе", "Проверка", "Закрыт"],
                    "required": {"Проработка": ["versions"], "Закрыт": ["resolution"]},
                    "values": {"resolution": "1"},
                },
                TASK: {
                    "types": ["10001", "10200"],
                    "path": [
                        "Новый", "Проработка", "Согласование", "В плане", "Анализ", "Проект",
                        "Разработка", "Аудит", "Проверка", "Развертывание", "Продуктив", "На закрытие",
                    ],
                    "done-status": ["На закрытие", "Закрыт"],
                    "wait-subtasks": ["Аудит:", "Тестирование:", "Документирование:", "Запуск задачи:"],
                    "required": {
                        "Проработка": ["description"],
                        "Согласование": ["Плановые трудозатраты в днях"],
                        "В плане": ["Разработчик", "Этап релиза", "Плановые трудозатраты в днях"],
                        "Анализ": ["Проектный документ", "Этап релиза"],
                        "Разработка": ["Автотесты"],
                        "Аудит": ["Порядок выкладки", "Ссылка на merge request"],
                        "Проверка": ["Исправить в версиях", "Описание задачи"],
                        "На закрытие": ["resolution"],
                    },
                    "values": {
                        "Разработчик": "{login}",
                        "Этап релиза": "{stage}",
                        "Ссылка на merge request": "{mr}",
                        "Автотесты": "Нет",
                        "Порядок выкладки": "Не требуется",
                        "resolution": "1",
                    },
                },
            },
        },
        "APP": {
            "gitlab-project": "acme/app",
            "document-space-template": "10010",
            "document-template": "200100",
            "required-fields": {"Ошибка": ["versions"]},
        },
    },
    "stages": {"53": "200053", "54": "200054"},
}


def synthetic_contour():
    return _profiles.parse(SYNTHETIC_WORKFLOW_DATA, name="synthetic", source="тест")


def _meta(name, kind, *, items=None, system=None, required=False, allowed=None):
    schema = {"type": kind}
    if items:
        schema["items"] = items
    if system:
        schema["system"] = system
    found = {"name": name, "required": required, "schema": schema}
    if allowed is not None:
        found["allowedValues"] = allowed
    return found


def _to(status, number):
    return {"name": status, "id": number}


ASSIGNEE = _meta("Исполнитель", "user", system="assignee")
DESCRIPTION = _meta("Описание", "string", system="description")
ESTIMATE = _meta("Плановые трудозатраты в днях", "number")
STAGE = _meta(
    "Этап релиза", "array", items="option",
    allowed=[
        {"id": "12700", "value": "53", "disabled": True},
        {"id": "12701", "value": "54", "disabled": False},
    ],
)
DEVELOPER = _meta("Разработчик", "user")
DIRECTION = _meta(
    "Направление продукта", "option",
    allowed=[
        {"id": "10901", "value": "Новые возможности", "disabled": False},
        {"id": "10903", "value": "Надежность и масштабирование", "disabled": False},
    ],
)
DOCUMENT = _meta("Проектный документ", "string")
AUTOTEST = _meta(
    "Автотесты", "option",
    allowed=[{"id": "12101", "value": "Да"}, {"id": "12102", "value": "Нет"}],
)
ROLLOUT = _meta(
    "Порядок выкладки", "option",
    allowed=[
        {"id": "12602", "value": "До обновления"},
        {"id": "11000", "value": "Сразу после обновления"},
        {"id": "11001", "value": "Отложенное"},
        {"id": "11002", "value": "Не требуется"},
    ],
)
MR_LINK = _meta("Ссылка на merge request", "string")
FIX_VERSIONS = _meta(
    "Исправить в версиях", "array", items="version", system="fixVersions", allowed=ESITE_VERSIONS
)
TASK_DESCRIPTION = _meta("Описание задачи", "string")
DUEDATE = _meta("Срок исполнения", "date", system="duedate")
CLOSING = {"resolution": RESOLUTION_META}

#: Transitions by workflow and status: `workflow -> status -> [transitions]`.
SCREENS = {
    TASK: {
        "Новый": [
            {"id": "231", "name": "В проработку", "to": _to("Проработка", "10306"),
             "fields": {"description": DESCRIPTION, "assignee": ASSIGNEE}},
        ],
        "Проработка": [
            {"id": "11", "name": "На согласование", "to": _to("Согласование", "10600"),
             "fields": {"customfield_10702": ESTIMATE, "customfield_10701": STAGE,
                        "assignee": ASSIGNEE}},
            {"id": "241", "name": "На закрытие", "to": _to("На закрытие", "10602"), "fields": CLOSING},
            {"id": "261", "name": "Уточнить", "to": _to("Проработка", "10306"),
             "fields": {"assignee": ASSIGNEE}},
        ],
        "Согласование": [
            {"id": "21", "name": "Уточнить", "to": _to("Согласование", "10600"),
             "fields": {"assignee": ASSIGNEE}},
            {"id": "31", "name": "На закрытие", "to": _to("На закрытие", "10602"), "fields": CLOSING},
            {"id": "41", "name": "В план", "to": _to("В плане", "10601"),
             "fields": {"customfield_10206": DEVELOPER, "customfield_10800": DIRECTION,
                        "customfield_10701": STAGE, "customfield_10702": ESTIMATE}},
        ],
        "В плане": [
            {"id": "51", "name": "Начать анализ", "to": _to("Анализ", "10304"),
             "fields": {"customfield_10102": DOCUMENT}},
            {"id": "211", "name": "На закрытие", "to": _to("На закрытие", "10602"), "fields": CLOSING},
            {"id": "301", "name": "В новое", "to": _to("Новый", "1"), "fields": {}},
        ],
        "Анализ": [
            {"id": "61", "name": "Начать проектирование", "to": _to("Проект", "10100"), "fields": {}},
            {"id": "71", "name": "Отложить", "to": _to("Отложен", "10200"),
             "fields": {"duedate": DUEDATE}},
            {"id": "91", "name": "На закрытие", "to": _to("На закрытие", "10602"), "fields": CLOSING},
            {"id": "321", "name": "Вернуть в план", "to": _to("В плане", "10601"), "fields": {}},
        ],
        "Проект": [
            {"id": "111", "name": "Начать разработку", "to": _to("Разработка", "10101"),
             "fields": {"customfield_11300": AUTOTEST}},
            {"id": "331", "name": "Вернуть в план", "to": _to("В плане", "10601"), "fields": {}},
        ],
        "Разработка": [
            {"id": "121", "name": "На аудит", "to": _to("Аудит", "10102"),
             "fields": {"customfield_10900": ROLLOUT, "customfield_10700": MR_LINK}},
            {"id": "371", "name": "Отложить", "to": _to("Отложен", "10200"), "fields": {}},
        ],
        "Аудит": [
            {"id": "131", "name": "На тестирование", "to": _to("Проверка", "10104"),
             "fields": {"fixVersions": FIX_VERSIONS, "customfield_10703": TASK_DESCRIPTION}},
        ],
        "Проверка": [
            {"id": "141", "name": "Проверка пройдена", "to": _to("Развертывание", "10201"),
             "fields": {}},
        ],
        "Развертывание": [
            {"id": "151", "name": "Запуск задачи", "to": _to("Продуктив", "10303"), "fields": {}},
            {"id": "311", "name": "Вернуть на проверку", "to": _to("Проверка", "10104"),
             "fields": {}},
        ],
        "Продуктив": [
            {"id": "181", "name": "Успешно запущена", "to": _to("На закрытие", "10602"),
             "fields": CLOSING},
        ],
        "На закрытие": [
            {"id": "341", "name": "В запуск", "to": _to("Продуктив", "10303"), "fields": {}},
            {"id": "361", "name": "В план", "to": _to("В плане", "10601"), "fields": {}},
        ],
    },
    BUG: {
        "Новый": [
            {"id": "211", "name": "Ошибка описана", "to": _to("Проработка", "10306"),
             "fields": {"versions": _meta("Затронуты версии", "array", items="version",
                                          system="versions", allowed=ESITE_VERSIONS)}},
        ],
        "Проработка": [
            {"id": "221", "name": "В план на исправление", "to": _to("В плане", "10601"),
             "fields": {"assignee": ASSIGNEE}},
            {"id": "31", "name": "Закрыть", "to": _to("На закрытие", "10602"), "fields": CLOSING},
        ],
        "В плане": [
            {"id": "11", "name": "В работу", "to": _to("В работе", "3"), "fields": {}},
            {"id": "321", "name": "В проработку", "to": _to("Проработка", "10306"), "fields": {}},
        ],
        "В работе": [
            {"id": "41", "name": "Аудит", "to": _to("Аудит", "10102"),
             "fields": {"assignee": ASSIGNEE}},
            {"id": "191", "name": "Отложить", "to": _to("Ожидание", "10500"),
             "fields": {"duedate": DUEDATE}},
            {"id": "301", "name": "Проверка", "to": _to("Проверка", "10104"), "fields": {}},
            {"id": "311", "name": "Закрыть", "to": _to("На закрытие", "10602"), "fields": CLOSING},
        ],
        "Аудит": [
            {"id": "331", "name": "Вернуть разработчику", "to": _to("Аудит", "10102"), "fields": {}},
            {"id": "341", "name": "Исправить", "to": _to("В работе", "3"), "fields": {}},
        ],
        "Проверка": [
            {"id": "111", "name": "Исправить", "to": _to("В работе", "3"), "fields": {}},
            {"id": "121", "name": "Закрыть", "to": _to("Закрыт", "6"), "fields": CLOSING},
        ],
    },
    FAST: {
        "Новый": [
            {"id": "11", "name": "В план", "to": _to("В плане", "10601"), "fields": {}},
            {"id": "131", "name": "Закрыть", "to": _to("Закрыт", "6"), "fields": {}},
        ],
        "В плане": [
            {"id": "141", "name": "В работу", "to": _to("В работе", "3"), "fields": {}},
            {"id": "151", "name": "Закрыть", "to": _to("Закрыт", "6"), "fields": {}},
        ],
        "В работе": [
            {"id": "91", "name": "Проверить", "to": _to("Проверка", "10104"),
             "fields": {"assignee": ASSIGNEE}},
            {"id": "161", "name": "Закрыть", "to": _to("Закрыт", "6"), "fields": {}},
        ],
    },
}

#: Validator requirements: `(workflow, target_status) -> required non-empty fields` based on
#: observed live transitions.
VALIDATORS = {
    (TASK, "Согласование"): ("customfield_10702",),
    (TASK, "В плане"): ("customfield_10206", "customfield_10701", "customfield_10702"),
    (TASK, "Анализ"): ("customfield_10102",),
    (TASK, "Разработка"): ("customfield_11300",),
    (TASK, "Аудит"): ("customfield_10900", "customfield_10700"),
    (TASK, "Проверка"): ("fixVersions", "customfield_10703"),
    (TASK, "На закрытие"): ("resolution",),
}
#: Subtasks automatically created by the workflow on entering a status (summary prefixes).
ON_ENTRY = {
    (TASK, "Аудит"): ("Аудит:",),
    (TASK, "Проверка"): ("Тестирование:", "Документирование:"),
    (TASK, "Развертывание"): ("Запуск задачи:",),
}
#: Default resolution set automatically by the workflow on transition when omitted (e.g. closing
#: a bug).
SETS_RESOLUTION = {(BUG, "121"): {"id": "1", "name": "Готово"}}

#: Server field catalog (GET /field): used by profiles to resolve fields by name.
CATALOG = [
    {"id": "summary", "name": "Тема", "schema": {"type": "string", "system": "summary"}},
    {"id": "resolution", "name": "Решение", "schema": {"type": "resolution", "system": "resolution"}},
    {"id": "fixVersions", "name": "Исправить в версиях",
     "schema": {"type": "array", "items": "version", "system": "fixVersions"}},
    {"id": "versions", "name": "Затронуты версии",
     "schema": {"type": "array", "items": "version", "system": "versions"}},
    {"id": "customfield_10702", "name": "Плановые трудозатраты в днях", "schema": {"type": "number"}},
    {"id": "customfield_10701", "name": "Этап релиза",
     "schema": {"type": "array", "items": "option"}},
    {"id": "customfield_10206", "name": "Разработчик", "schema": {"type": "user"}},
    {"id": "customfield_10102", "name": "Проектный документ", "schema": {"type": "string"}},
    {"id": "customfield_11300", "name": "Автотесты", "schema": {"type": "option"}},
    {"id": "customfield_10900", "name": "Порядок выкладки", "schema": {"type": "option"}},
    {"id": "customfield_10700", "name": "Ссылка на merge request", "schema": {"type": "string"}},
    {"id": "customfield_10703", "name": "Описание задачи", "schema": {"type": "string"}},
]

_STATUS_IDS = {
    "Новый": "1", "Проработка": "10306", "Согласование": "10600", "В плане": "10601",
    "Анализ": "10304", "Проект": "10100", "Разработка": "10101", "Аудит": "10102",
    "Проверка": "10104", "Развертывание": "10201", "Продуктив": "10303",
    "На закрытие": "10602", "Закрыт": "6", "В работе": "3",
}


def status_card(name: str) -> dict:
    """Jira issue status representation: name, id, and category."""
    category = "done" if name == "Закрыт" else ("new" if name == "Новый" else "indeterminate")
    return {"name": name, "id": _STATUS_IDS.get(name, "0"), "statusCategory": {"key": category}}


def issue(key, process, status, *, kind=("10001", "Задача"), summary="Список пользователей админки",
          parent=None, **fields) -> dict:
    """Mock issue entry: workflow, status, type, and fields; internal keys are not exposed."""
    return {
        "key": key,
        "process": process,
        "parent": parent,
        "fields": {
            "summary": summary,
            "status": status_card(status),
            "issuetype": {"id": kind[0], "name": kind[1]},
            "resolution": None,
            **fields,
        },
    }


class ProcessJira:
    """Stateful Jira mock transport driving issues through a workflow.\\n\\nIssue GET includes
    subtasks, transitions GET returns the current status screen,\\nand transition POST
    validates screen fields and validators before advancing\\nstatus. Entering a status
    creates configured subtasks and blocks further\\ntransitions while they remain open.
    Every request is recorded in `calls`,\\nmatching `RouteTransport`.
    """

    def __init__(self, *issues, login="tester"):
        self.issues = {item["key"]: copy.deepcopy(item) for item in issues}
        self.calls = []
        self.login = login
        self.counter = 400
        # Queued out-of-band responses for issue reads per key: `[(status_code, body)]`.\nUsed
        # by tests to inject 5xx or 401 errors mid-wait.
        self.replies = {}

    # -- transport --------------------------------------------------------------

    def request(self, method, url, *, headers=None, data=None, timeout=60.0):
        self.calls.append({"method": method, "url": url, "data": data, "headers": dict(headers or {})})
        path = urllib.parse.urlsplit(url).path.split("/rest/api/2/", 1)[-1].strip("/")
        parts = [urllib.parse.unquote(part) for part in path.split("/")]
        if parts == ["field"]:
            return self._reply(200, CATALOG)
        if len(parts) >= 2 and parts[0] == "issue":
            key = parts[1]
            if key not in self.issues:
                return self._reply(404, {"errorMessages": ["ЗАПРОС НЕ СУЩЕСТВУЕТ"], "errors": {}})
            if len(parts) == 2 and method == "GET":
                queued = self.replies.get(key)
                if queued:
                    status, payload = queued.pop(0)
                    return self._reply(status, payload)
                return self._reply(200, self.card(key))
            if len(parts) == 3 and parts[2] == "editmeta" and method == "GET":
                # Edit screen: `issue-update` also reads it before transitioning status.
                return self._reply(200, {"fields": {"summary": {"name": "Тема"}, "description": DESCRIPTION}})
            if len(parts) == 3 and parts[2] == "transitions":
                if method == "GET":
                    return self._reply(200, {"transitions": self.screen(key)})
                if method == "POST":
                    return self.move(key, json.loads((data or b"{}").decode("utf-8")))
        raise AssertionError(f"заглушка процесса не знает {method} {url}")

    def made(self, method, fragment) -> bool:
        return any(call["method"] == method and fragment in call["url"] for call in self.calls)

    def moves(self, key: str = "") -> list:
        """Recorded transitions: `[(key, transition_id, fields)]`."""
        found = []
        for call in self.calls:
            if call["method"] != "POST" or "/transitions" not in call["url"]:
                continue
            where = urllib.parse.unquote(urllib.parse.urlsplit(call["url"]).path).split("/issue/", 1)[-1]
            owner = where.split("/", 1)[0]
            payload = json.loads(call["data"].decode("utf-8"))
            if not key or owner == key:
                found.append((owner, payload["transition"]["id"], payload.get("fields") or {}))
        return found

    @staticmethod
    def _reply(status, payload):
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return HttpResponse(status, {}, body)

    # -- issue ------------------------------------------------------------------

    def card(self, key: str) -> dict:
        item = self.issues[key]
        subtasks = [
            {"key": other["key"], "fields": {
                "summary": other["fields"]["summary"],
                "status": other["fields"]["status"],
            }}
            for other in self.issues.values() if other.get("parent") == key
        ]
        return {"key": key, "fields": {**copy.deepcopy(item["fields"]), "subtasks": subtasks}}

    def status(self, key: str) -> str:
        return self.issues[key]["fields"]["status"]["name"]

    def children(self, parent: str, *, opened: bool = False) -> list:
        """Subtask keys for an issue; `opened` filters to open subtasks only."""
        return [
            key for key, other in self.issues.items()
            if other.get("parent") == parent
            and (not opened or other["fields"]["status"]["name"] != "Закрыт")
        ]

    # -- human actions in Jira UI (bypassing REST) ------------------------------

    def delete(self, key: str) -> None:
        """Issue deleted: removed from both direct reads and parent subtasks."""
        del self.issues[key]

    def close_by_hand(self, key: str) -> None:
        """Issue closed without deletion: remains in parent subtasks as closed."""
        self.issues[key]["fields"]["status"] = status_card("Закрыт")

    def screen(self, key: str) -> list:
        item = self.issues[key]
        return copy.deepcopy(SCREENS[item["process"]].get(self.status(key), []))

    def move(self, key: str, payload: dict):
        item = self.issues[key]
        process = item["process"]
        number = str((payload.get("transition") or {}).get("id"))
        chosen = next((one for one in self.screen(key) if one["id"] == number), None)
        if chosen is None:
            return self._reply(400, {"errorMessages": [f"Переход {number} недоступен"], "errors": {}})
        screen = chosen.get("fields") or {}
        sent = payload.get("fields") or {}
        stray = [name for name in sent if name not in screen]
        if stray:
            return self._reply(400, {"errorMessages": [], "errors": {
                stray[0]: f"Field '{stray[0]}' cannot be set. It is not on the appropriate screen, or unknown."
            }})
        opened = [
            other["key"] for other in self.issues.values()
            if other.get("parent") == key and other["fields"]["status"]["name"] != "Закрыт"
        ]
        if opened:
            return self._reply(400, {"errorMessages": [
                "Для перехода должны быть закрыты все подзадачи: " + ", ".join(opened)
            ], "errors": {}})
        fields = copy.deepcopy(item["fields"])
        for name, value in sent.items():
            fields[name] = self._stored(screen[name], value)
        target = chosen["to"]["name"]
        for name in VALIDATORS.get((process, target), ()):
            value = fields.get(name)
            if value in (None, "", [], {}):
                return self._reply(400, {"errorMessages": [], "errors": {
                    name: "Необходимо заполнить поле"
                }})
        fields["status"] = status_card(target)
        if (process, number) in SETS_RESOLUTION and not sent.get("resolution"):
            fields["resolution"] = dict(SETS_RESOLUTION[(process, number)])
        item["fields"] = fields
        for prefix in ON_ENTRY.get((process, target), ()):
            self.counter += 1
            child = f"{key.split('-')[0]}-{self.counter}"
            self.issues[child] = issue(
                child, FAST, "Новый", kind=("5", "Подзадача"),
                summary=f"{prefix}{fields['summary']}", parent=key,
            )
        return self._reply(204, None)

    @staticmethod
    def _stored(meta: dict, value):
        """Submitted value in the exact shape later returned by issue reads."""
        allowed = {str(one.get("id")): one for one in meta.get("allowedValues") or []}
        if isinstance(value, list):
            return [allowed.get(str((one or {}).get("id")), one) for one in value]
        if isinstance(value, dict) and "id" in value:
            return dict(allowed.get(str(value["id"]), value))
        return value


__all__ = [
    "BUG",
    "CATALOG",
    "FAST",
    "ON_ENTRY",
    "ProcessJira",
    "RESOLUTIONS",
    "SCREENS",
    "TASK",
    "VALIDATORS",
    "issue",
    "status_card",
]

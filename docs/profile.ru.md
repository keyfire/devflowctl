---
title: "Профили и настройка"
description: "Настройка контуров Jira, GitLab и Confluence через профили TOML, переопределения проектов, переменные окружения и диагностику doctor."
sidebar:
  label: Профили и настройка
  order: 2
---

## Настройка

devflowctl разделяет описание контура и секреты доступа:

1. **Декларативный профиль TOML** задает адреса серверов, роли пользовательских полей, маршруты статусов, ограничения по числу слов в разделах документов, переопределения по проектам и **имена** переменных окружения с реквизитами. Профиль не хранит секретов – его безопасно класть в репозиторий или поставлять отдельным плагином Python.
2. **Переменные окружения** хранят сами токены, логины и пароли. Отчеты команд и диагностика печатают только имена переменных и признак их наличия, но никогда не выводят значения.

### Порядок поиска профиля

При запуске любой команды активный профиль выбирается из первого сработавшего источника:

1. Явный параметр `--profile <имя-или-путь>` в командной строке (или `profile` в вызове MCP). Значение с суффиксом `.toml` или разделителем пути читается как файл на диске, иначе ищется по имени среди профилей плагинов и встроенных шаблонов.
2. Переменная окружения `DEVFLOWCTL_PROFILE` (также поддерживается совместимое имя `DEVFLOW_PROFILE`).
3. Локальный файл вверх по дереву от рабочего каталога (`--repo`): `devflowctl.toml`, `.devflowctl.toml`, `devflow.toml` или `.devflow.toml`.
4. Пользовательский файл `profile.toml` в каталоге `DEVFLOWCTL_CONFIG_DIR` (либо в подкаталоге `devflowctl` внутри `XDG_CONFIG_HOME`, по умолчанию `~/.config/devflowctl/profile.toml`).
5. Профиль плагина, зарегистрированный через точку расширения `devflowctl.profiles` с признаком `default = True`.
6. Встроенный профиль-образец `example`.

Сохранить готовый шаблон с комментариями и проверить, какой профиль видит текущая оболочка:

```bash
devflowctl profile --example > devflowctl.toml
devflowctl profile --issue WEB-42
devflowctl doctor
```

### Структура профиля TOML

```toml
name = "acme"
title = "Инженерный контур Acme"

[jira]
base = "https://issues.example.com/rest/api/2"
done-status = ["Готово", "Закрыт"]
stage-field = "Этап релиза"
document-field = "Проектный документ"
estimate-field = "Исходная оценка"
user-env = ["JIRA_USER"]
password-env = ["JIRA_PWD"]
# Необязательный токен Bearer PAT (при наличии используется вместо Basic-авторизации):
# token-env = ["JIRA_TOKEN"]

[jira.workflows."Standard Workflow"]
types = ["Задача", "Ошибка"]
path = ["Открыт", "В работе", "Проверка кода", "Готово"]
resolution = "Готово"

[gitlab]
base = "https://git.example.com/api/v4"
target = "main"
branch = "feature/{issue}"
token-env = ["GITLAB_TOKEN"]

[confluence]
base = "https://wiki.example.com/rest/api"
space = "ENG"
jira-server = "Acme Jira"
jira-server-id = "00000000-0000-0000-0000-000000000000"
user-env = ["CONFLUENCE_USER"]
password-env = ["CONFLUENCE_PWD"]
# token-env = ["CONFLUENCE_TOKEN"]

[net]
verify-tls = true
timeout = 20.0
no-proxy = false

[docs]
journal-section = "Работа над проектом"
budgets = { "Тема" = 100, "Требования" = 300, "Анализ" = 700 }
expand-budgets = { "Анализ" = 1900 }

[projects.WEB]
gitlab-project = "acme/web-portal"
target = "main"
branch = "feature/{issue}"
done-status = ["Готово"]
workflow = "Standard Workflow"
confluence-space = "WEB"
```

Секции `[projects.<КЛЮЧ>]` подбираются автоматически по префиксу ключа задачи Jira (`WEB-42` выбирает `[projects.WEB]`) и переопределяют для проекта путь репозитория GitLab, целевую ветку, шаблон ветки задачи, целевые статусы, маршрут переходов, обязательные поля валидаторов и пространство Confluence.

### Переменные окружения

| Переменная | Назначение |
|---|---|
| `DEVFLOWCTL_PROFILE` | имя профиля или путь к файлу `.toml` по умолчанию (также поддерживается совместимое имя `DEVFLOW_PROFILE`) |
| `DEVFLOWCTL_CONFIG_DIR` | каталог пользовательского `profile.toml`; если не задан, проверяется `XDG_CONFIG_HOME` (`$XDG_CONFIG_HOME/devflowctl`) или `~/.config/devflowctl` |
| `DEVFLOWCTL_LANG` | язык сообщений оболочки и справки `--help` (`ru` или `en`; ключ `--lang` имеет приоритет) |
| `DEVFLOWCTL_NO_PLUGINS` | при значении `1` / `true` отключает поиск плагинов `devflowctl.profiles` и `devflowctl.commands` |
| `DEVFLOWCTL_NO_PROXY` | при значении `1` / `true` отправляет запросы напрямую в обход прокси-серверов окружения и ОС (также читается `DEVFLOW_NO_PROXY`, а на уровне профиля – `[net] no-proxy = true`) |
| `JIRA_BASE` | необязательное переопределение адреса `[jira] base` (свои имена переменных задаются в `base-env`) |
| `JIRA_USER` | переменная логина Jira для Basic-авторизации по умолчанию (`user-env` или `--user`) |
| `JIRA_PWD` | переменная пароля Jira для Basic-авторизации по умолчанию (`password-env` или `--password-env`); для токенов Bearer PAT задайте `token-env` |
| `GITLAB_BASE` | необязательное переопределение адреса `[gitlab] base` (`base-env`) |
| `GITLAB_TOKEN` | переменная токена доступа GitLab по умолчанию (`token-env` или `--token-env`) |
| `CONFLUENCE_BASE` | необязательное переопределение адреса `[confluence] base` (`base-env`) |
| `CONFLUENCE_USER` | переменная логина Confluence по умолчанию (`user-env`) |
| `CONFLUENCE_PWD` | переменная пароля Confluence по умолчанию (`password-env`); для токенов Bearer PAT задайте `token-env` |
| `CONFLUENCE_FALLBACK_HOST` | запасной адрес или IP Confluence (`fallback-env`), на который клиент автоматически переключается с заголовком `Host`, если корпоративный прокси блокирует основное доменное имя |

### Сверка окружения CLI и MCP

Редакторы с ИИ-агентами нередко запускают MCP-сервер с другим набором переменных окружения или рабочим каталогом, чем интерактивный терминал. Запустите `devflowctl doctor` в терминале и вызовите инструмент `doctor` через MCP: оба вызова вернут отчет о выбранном профиле и наличии всех переменных с реквизитами без сетевых запросов и без печати секретов.

## Язык

Сообщения об ошибках параметров и верхнеуровневая справка `--help` доступны на русском и английском языках (`--lang ru` или `--lang en`, либо `DEVFLOWCTL_LANG=en`). Ключи ответов JSON во всех режимах остаются нейтральными идентификаторами на латинице.

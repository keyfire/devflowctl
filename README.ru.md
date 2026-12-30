# Devflowctl

[English](https://github.com/keyfire/devflowctl/blob/main/README.md) · **Русский**

**Документация: [docs.keyfire.ru/devflowctl](https://docs.keyfire.ru/devflowctl/ru/)**

Инструмент командной строки, встроенный stdio MCP-сервер и библиотека Python для сквозного ведения задач разработки в **Jira Server / Data Center**, **GitLab** и **Confluence Server / Data Center** через единый движок.

devflowctl связывает три системы без зашитых в код адресов серверов, идентификаторов пользовательских полей и номеров переходов. Контур описывается декларативным профилем TOML, реквизиты доступа читаются только из переменных окружения, изменяющие команды по умолчанию возвращают план действий без записи (запись включается ключом `--apply`, необратимые шаги требуют `--force`), а результат каждой записи подтверждается повторным чтением состояния с сервера.

Движок один, а обращаться к нему можно тремя способами: командой `devflowctl` из терминала и CI, встроенным сервером `devflowctl mcp` для ИИ-агентов (Claude Code и другие клиенты MCP) и модулем Python `devflowctl` из своих сценариев и плагинов.

*devflowctl is an agent-safe CLI tool, MCP server and Python library for Jira, GitLab and Confluence development workflows: declarative TOML profiles, dry-run by default with post-write verification, end-to-end task closure, CI log analysis and section-level Confluence publishing. Documentation is available in English and Russian.*

Заметки о разработке и новости – в Telegram-канале [1С × ИИ: инженерный цех](https://t.me/ceh_1c_ai).

![Как устроен devflowctl](https://raw.githubusercontent.com/keyfire/devflowctl/main/docs/architecture.ru.png)

## Возможности

<!-- features:start -->

- **Профили контура в TOML**: адреса серверов Jira, GitLab и Confluence, имена переменных окружения с реквизитами, привязка полей по ролям (`stage-field`, `document-field`, `estimate-field`), маршруты статусов и переопределения проектов `[projects.<КЛЮЧ>]` описываются в одном файле TOML без правки кода.
- **План без записи и сверка результата**: изменяющие команды читают текущее состояние и возвращают план действий, пока не передан `--apply`. Необратимые операции (слияние запроса, закрытие задачи, перезапись чужой страницы) требуют `--force`, а после записи состояние перечитывается с сервера.
- **Задачи и переходы Jira**: создание, чтение и обновление задач, вложения, связи между карточками, добавление и правка комментариев с защитой от дублей и проверкой исходного текста, перевод Markdown в разметку Jira Wiki со сверкой итогового HTML и автоматический обход цепочки переходов статуса.
- **Запросы на слияние GitLab и закрытие задачи**: `mr-create` и `task-close` проверяют отставание ветки от целевой, блокируют посторонние ключи задач в истории коммитов без `--allow-keys`, заранее вычисляют правила `.gitlab-ci.yml`, подтверждают слияние через `git merge-base --is-ancestor` и переводят карточку Jira в целевой статус.
- **Разбор конвейеров CI и чтение репозитория**: списки конвейеров, заданий, пакетов и образов реестра, чтение журналов заданий (`ci-trace`) с выборкой ошибок, поиском по регулярному выражению и хронометражем секций, скачивание артефактов, а также чтение файлов и дерева репозитория без локального клона.
- **Страницы и проектные документы Confluence**: выгрузка и публикация разметки Confluence Storage XHTML, посекционное редактирование документов в Markdown (`doc-pull`, `confluence-publish --section --from-md`, `doc-journal`, `doc-cp`, `doc-check`) с побайтовым сохранением соседних разделов, `ac:task-id`, `ac:macro-id` и встроенных комментариев.
- **MCP-сервер**: `devflowctl mcp` предоставляет 53 инструмента по транспорту stdio с компактными ответами по умолчанию (`full=true` возвращает полный отчет JSON) и строгой проверкой имен параметров.
- **Плагины**: внешние пакеты Python регистрируют собственные профили (`devflowctl.profiles`) и дополнительные команды CLI и MCP (`devflowctl.commands`) через точки расширения `importlib.metadata`.

<!-- features:end -->

## Установка

<!-- installation:start -->

```bash
pipx install devflowctl            # или: pip install devflowctl
pip install "devflowctl[mcp]"      # со встроенным сервером MCP
```

Требуется Python 3.10 или новее. На Python 3.11+ ядро и командная строка работают на одной стандартной библиотеке (на Python 3.10 автоматически ставится `tomli`); пакет `[mcp]` добавляет библиотеку `mcp` (`1.x` или `2.x`).

Чтобы обновить уже установленный пакет, не затрагивая подключенные плагины в окружении `pipx` и не ломая файлы, занятые сервером MCP на Windows, используйте `devflowctl self-update`:

```bash
devflowctl self-update --check          # проверить новую версию и держателей без изменений (--dry-run)
devflowctl self-update                  # распаковать свежий пакет .whl и проверить импорт
devflowctl self-update --stop-holders   # сначала остановить MCP-сессии (с =all – и идущие команды)
devflowctl self-update --version 0.11.0 # поставить указанную версию
```

<!-- installation:end -->

## Настройка

<!-- configuration:start -->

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

<!-- configuration:end -->

## Быстрый старт

<!-- quickstart:start -->

```bash
# сохранить шаблон профиля TOML и проверить диагностику окружения
devflowctl profile --example > devflowctl.toml
devflowctl doctor

# прочитать карточку Jira и посмотреть план смены статуса (без записи по умолчанию)
devflowctl issue-get WEB-42
devflowctl issue-update --issue WEB-42 --status "В работе"
devflowctl issue-update --issue WEB-42 --status "В работе" --apply --force

# создать или обновить запрос на слияние в GitLab и проверить задания конвейера
devflowctl mr-create --issue WEB-42 --apply
devflowctl ci-jobs --mr 128
devflowctl ci-trace 90451 --errors

# выгрузить документ Confluence по разделам в Markdown, проверить объем и обновить один раздел
devflowctl doc-pull 200156 --dir ./doc-web-42
devflowctl doc-check ./doc-web-42/02-анализ.md
devflowctl confluence-publish --page 200156 --section "Анализ" --from-md ./doc-web-42/02-анализ.md --issue WEB-42 --apply

# посмотреть план и выполнить сквозное закрытие задачи (ветка -> запрос -> CI -> слияние -> статус Jira)
devflowctl task-close --issue WEB-42
devflowctl task-close --issue WEB-42 --apply --force
```

Каждая команда печатает объект JSON в stdout (или компактную сводку по шагам с ключом `--brief`), а ход работы и предупреждения выводит в stderr. Ключ `--quiet` отключает сообщения в stderr, а `--out report.json` (`--report report.json`) сохраняет полный отчет в UTF-8 независимо от кода возврата.

<!-- quickstart:end -->

## Язык

<!-- language:start -->

Сообщения об ошибках параметров и верхнеуровневая справка `--help` доступны на русском и английском языках (`--lang ru` или `--lang en`, либо `DEVFLOWCTL_LANG=en`). Ключи ответов JSON во всех режимах остаются нейтральными идентификаторами на латинице.

<!-- language:end -->

## MCP-сервер

<!-- mcp:start -->

Команда `devflowctl mcp` запускает встроенный stdio MCP-сервер, совместимый с пакетом `mcp` версий `1.x` и `2.x`:

```bash
pip install "devflowctl[mcp]"
claude mcp add devflowctl -- devflowctl mcp
```

Ключ `--profile <имя-или-путь>` при запуске `devflowctl mcp` закрепляет профиль по умолчанию для всего процесса сервера; при необходимости профиль можно переопределять в отдельном вызове через параметр `profile`.

### Компактные ответы и модель безопасности

- **Краткие ответы по умолчанию**: каждый инструмент MCP убирает громоздкие сырые поля ответа сервера и оставляет вердикт, идентификаторы, счетчики и измененные значения, экономя контекст ИИ-агента. Передайте `full=true` в любом инструменте, когда требуется полный отчет JSON.
- **План без записи по умолчанию**: изменяющие инструменты возвращают план действий, пока не передан `apply=true`; необратимые операции (слияние запроса, перевод статуса задачи, перезапись чужой страницы) требуют одновременно `apply=true` и `force=true`.
- **Строгая проверка аргументов и структурированные ошибки**: неизвестные имена параметров, неверные значения и отказы API возвращаются как JSON `{"ok": false, "error": ..., "hint": ...}` вместо необработанного исключения инструмента.
- **Фоновый запуск CLI для долгих ожиданий**: инструменты ожидания конвейера (`task_close`, `mr_create` со слиянием, `target_push`, `wait`) ограничивают время ожидания внутри вызова MCP, чтобы транспорт клиента не оборвался по таймауту; многоминутное ожидание конвейеров запускайте фоновой командой `devflowctl` из оболочки.

### Инструменты

| Инструмент | Назначение |
|---|---|
| `issue_create` | Создать задачу или подзадачу (`parent`) Jira: подобрать тип по имени, заполнить поля по ролям и экранные поля, перевести Markdown и назначить исполнителя. |
| `issue_update` | Обновить тему, описание, исполнителя и поля экрана задачи Jira либо провести карточку по маршруту статусов. |
| `issue_get` | Прочитать карточку задачи Jira: статус, связи, подзадачи, вложения, внешние ссылки, пользовательские поля, экран редактирования и описание. |
| `issue_search` | Найти задачи Jira по запросу JQL с выбором полей и постраничным сдвигом. |
| `issue_comment` | Добавить комментарий в задачу Jira с защитой от дублей и проверкой отрендеренного HTML. |
| `issue_comments` | Прочитать комментарии задачи Jira с отбором по автору, порядком и ограничением числа. |
| `issue_comment_edit` | Прочитать или обновить существующий комментарий Jira со сверкой автора и исходного текста. |
| `issue_attach` | Прикрепить файл к задаче Jira со сверкой размера вложения повторным чтением. |
| `issue_link` | Создать связь между двумя задачами Jira. |
| `issue_unlink` | Удалить связь между двумя задачами Jira. |
| `issue_transitions` | Показать доступные переходы статуса задачи Jira и обязательные поля их экранов. |
| `task_close` | Сквозное закрытие задачи через git, запрос на слияние и конвейер GitLab и маршрут статусов Jira. |
| `mr_create` | Создать или переиспользовать запрос на слияние GitLab с проверкой ключей задач и правил CI (при `merge=true, force=true` – со слиянием). |
| `mr_list` | Показать запросы на слияние проекта GitLab с отбором по состоянию, автору, ревьюеру, веткам, поиску и черновикам. |
| `mr_ready` | Проверить готовность одного или нескольких запросов на слияние GitLab к немедленному вливанию. |
| `mr_update` | Обновить описание или признак черновика существующего запроса на слияние GitLab. |
| `mr_get` | Прочитать карточку запроса на слияние GitLab (`mr` / `iid` / `mr_iid`): состояние, готовность к слиянию, обсуждения и головной конвейер. |
| `mr_discussions` | Прочитать общие и построчные обсуждения запроса на слияние GitLab. |
| `mr_comment` | Открыть общее или построчное обсуждение в запросе на слияние GitLab либо ответить в цепочку (с необязательным `resolve=true`). |
| `mr_discussion_resolve` | Закрыть или заново открыть одно либо все открытые обсуждения запроса на слияние GitLab. |
| `target_push` | Отправить одиночный коммит в целевую ветку после завершения конвейеров открытых запросов на слияние. |
| `wait` | Дождаться слияния запроса, освобождения целевой ветки, завершения головного конвейера или конвейера по номеру (необязательный `out` записывает полный отчет JSON в UTF-8). |
| `ci_pipelines` | Показать конвейеры проекта или запроса на слияние GitLab с отбором по ветке, статусу, источнику и коммиту. |
| `ci_jobs` | Показать задания конвейера GitLab по номеру конвейера, запросу на слияние или ветке (`failed_only`). |
| `ci_trace` | Прочитать журнал задания GitLab CI: очистка ANSI, срез начала/конца, блоки ошибок, поиск и хронометраж секций. |
| `ci_artifact` | Скачать отдельный файл или архив артефактов из задания GitLab CI. |
| `ci_run` | Запустить новый конвейер GitLab по ссылке с переменными CI (список `KEY=VALUE` или словарь `{KEY: VALUE}`; план по умолчанию). |
| `ci_retry` | Перезапустить задание или конвейер GitLab CI (план по умолчанию). |
| `ci_cancel` | Отменить выполняющийся конвейер или задание GitLab CI (план по умолчанию). |
| `ci_play` | Запустить ручное (`manual`) задание GitLab CI с необязательными переменными (список `KEY=VALUE` или словарь `{KEY: VALUE}`; план по умолчанию). |
| `ci_vars` | Показать метаданные переменных CI/CD проекта GitLab строго без секретных значений. |
| `ci_runners` | Показать исполнителей (runners) проекта GitLab с отбором по статусу, тегу и паузе. |
| `ci_packages` | Показать пакеты в реестре пакетов проекта GitLab, их файлы, скачать, загрузить файл в Generic Package Registry или удалить файл. |
| `ci_registry` | Показать репозитории реестра контейнеров GitLab и теги образов. |
| `ci_triggers` | Показать триггеры конвейера GitLab с маскированием секретных токенов. |
| `repo_file` | Прочитать текстовый или двоичный файл из любой ветки, тега или коммита GitLab без локального клона. |
| `repo_tree` | Показать файлы и каталоги ветки или коммита GitLab без локального клона. |
| `confluence_get` | Прочитать страницу Confluence в формате storage, текста, Markdown или HTML, либо построить сравнение версий. |
| `confluence_search` | Найти страницы Confluence по запросу CQL или фильтрам заголовка, текста и пространства. |
| `confluence_versions` | Показать историю версий страницы Confluence или выгрузить разметку прошлой версии. |
| `confluence_template` | Показать шаблоны пространства Confluence или выгрузить разметку выбранного шаблона. |
| `confluence_children` | Показать прямые дочерние страницы выбранной страницы Confluence. |
| `confluence_publish` | Создать или обновить страницу Confluence либо точечно заменить один раздел из Markdown со сверкой базовой версии и автора. |
| `confluence_attach` | Показать, загрузить или удалить вложения страницы Confluence. |
| `confluence_tasks` | Показать и переключить встроенные флажки списка задач на странице Confluence. |
| `confluence_comments` | Прочитать встроенные в текст и нижние комментарии с цепочками ответов на странице Confluence. |
| `confluence_comment_resolve` | Закрыть или заново открыть встроенные комментарии ревью на странице Confluence. |
| `doc_new` | Создать проектный документ в Confluence по шаблону пространства или из Markdown и связать его с задачей Jira. |
| `doc_pull` | Выгрузить проектный документ Confluence в пронумерованные файлы Markdown по разделам. |
| `doc_journal` | Добавить или обновить сегодняшнюю запись в таблице журнала работ на странице Confluence. |
| `doc_cp` | Обновить статус контрольной точки согласования и плашек стадий разработки в шапке документа Confluence. |
| `doc_check` | Проверить ограничения по числу слов в разделах, типографику, сущности XHTML и вложения перед публикацией. |
| `doctor` | Сравнить источники настроек и наличие переменных окружения с реквизитами (CLI и MCP) без сетевых вызовов и без печати секретов. |

<!-- mcp:end -->

## Плагины

<!-- plugins:start -->

Внешние пакеты расширяют devflowctl через стандартные точки расширения `importlib.metadata` без правки публичного ядра. Внутренний профиль компании и команды управления собственными стендами удобно вынести в небольшой приватный пакет и установить в то же окружение (`pipx inject devflowctl my-company-plugin`).

- **`devflowctl.profiles`**: регистрирует один или несколько объектов `ProfileEntry` (либо путь `Path` или вызываемый объект без аргументов). Признак `default=True` делает этот профиль выбором по умолчанию, когда не указаны `--profile`, `DEVFLOWCTL_PROFILE` и локальный `devflowctl.toml`.
- **`devflowctl.commands`**: регистрирует одно или несколько объявлений `Spec` из `devflowctl.commands` (или функцию без аргументов, возвращающую их). Каждое объявление `Spec` становится подкомандой CLI и, если не выставлен флаг `cli_only=True`, инструментом на сервере `devflowctl mcp`.

```toml
# pyproject.toml внутреннего пакета-плагина
[project]
name = "acme-devflow"
version = "0.1.0"
dependencies = ["devflowctl>=0.1.0"]

[project.entry-points."devflowctl.profiles"]
acme = "acme_devflow:profile_entry"

[project.entry-points."devflowctl.commands"]
stand = "acme_devflow:STAND_SPEC"
```

```python
# acme_devflow/__init__.py
from pathlib import Path
from devflowctl.commands import Option, Spec
from devflowctl.plugins import ProfileEntry


def profile_entry() -> ProfileEntry:
    return ProfileEntry(
        name="acme",
        path=Path(__file__).parent / "acme.toml",
        default=True,
    )


def stand_status(runtime, /, *, env="staging"):
    runtime.say(f"проверка {env} (surface={runtime.surface})")
    return {"ok": True, "env": env, "status": "healthy"}


STAND_SPEC = Spec(
    name="stand-status",
    help="проверить готовность внутреннего тестового стенда",
    handler=stand_status,
    cli_only=True,
    arguments=[Option("--env", default="staging", help="имя целевого стенда")],
)
```

Функция команды должна возвращать сериализуемый в JSON словарь. Целое число `0..255` в поле `"exit-code"` явно задает код возврата CLI; если оно не указано, `"ok": False` дает код возврата `1`, а `"ok": True` – `0`. Вызывать `sys.exit()` внутри команды нельзя, так как та же функция выполняется внутри процесса `devflowctl mcp`.

Посмотреть подключенные плагины можно командой `devflowctl plugins`, а временно отключить их загрузку – переменной `DEVFLOWCTL_NO_PLUGINS=1`.

<!-- plugins:end -->

## Использование как библиотеки

<!-- library:start -->

```python
from devflowctl import gitlabread, profile, taskstart

contour = profile.load("devflowctl.toml")

issue = taskstart.issue_get("WEB-42", profile=contour)
print(issue["status"], issue["summary"])

jobs = gitlabread.ci_jobs(profile=contour, project="acme/web-portal", mr="128", failed_only=True)
for job in jobs.get("jobs", []):
    print(job["id"], job["name"], job["status"])
```

<!-- library:end -->

## Ограничения и статус

<!-- limitations:start -->

- **Поддерживаемые редакции серверов**: команды Jira рассчитаны на **Jira Server / Data Center REST API v2** (поля с разметкой Wiki и проверка отрендеренного HTML), команды GitLab – на **GitLab REST API v4**, команды Confluence – на **Confluence Server / Data Center REST API v1** (разметка Storage XHTML). Формат документов Atlassian Cloud v3 ADF не используется.
- **Локальный клиент `git`**: команды, проверяющие локальные ветки, предков коммитов и `.gitlab-ci.yml` в рабочей копии (`task-close`, `mr-create`, `target-push`), вызывают `git` из `PATH`. Команды чтения и записи через API (`issue-*`, `ci-*`, `repo-file`, `repo-tree`, `confluence-*`) работают без локального клона.
- **Долгое ожидание конвейеров и лимиты MCP**: клиенты MCP обычно ограничивают один вызов интервалом 1–3 минуты. Инструменты ожидания конвейера (`task_close`, `mr_create` со слиянием, `target_push`, `wait`) автоматически ограничивают ожидание внутри MCP и подсказывают команду фонового запуска `devflowctl` из командной строки.

<!-- limitations:end -->

## Происхождение и правовые заметки

Код написан с нуля по открытой документации публичных REST API Jira Server / Data Center, GitLab и Confluence Server / Data Center. Принципы разработки и гарантии чистоты описаны в [ORIGIN.md](ORIGIN.md). Уведомления о товарных знаках третьих лиц приведены в файле [NOTICE](NOTICE).

## Лицензия

[MIT](LICENSE)

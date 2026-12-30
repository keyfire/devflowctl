"""Command declarations for GitLab workflows: task-close, mr-create, mr-ready, mr-update, mr-get,
mr-discussions, mr-comment, mr-discussion-resolve, target-push, wait.
"""

from __future__ import annotations

from .. import brief, gitlab, mrdiscussions, mrget, mrready, mrupdate, taskclose
from .common import (
    MR_COMMENT_NOTE,
    MR_DISCUSSION_RESOLVE_NOTE,
    MR_DISCUSSIONS_NOTE,
    MR_GET_NOTE,
    MR_UPDATE_NOTE,
    PROCEDURE_NOTE,
    PROFILE_HELP,
    READ_ONLY,
    RESOLUTION_HELP,
    TRANSITION_FIELDS_HELP,
    TRANSITION_HELP,
    Option,
    Spec,
    _gitlab_options,
    _profile,
    _reading,
    credentials,
    joined,
    listed,
    tls_choice,
)

# -- task closing --------------------------------------------------------------

TASK_CLOSE_HELP = (
    "закрытие задачи: влить целевую ветку в ветку задачи, MR, пайплайн, слияние, "
    "статус в Jira; по умолчанию сухой прогон – печатает план и фактическое "
    "состояние шагов; у упавшего пайплайна называет джобы и показывает хвост их "
    "логов. Полный прогон с --apply ДОЛГИЙ: шаги pipeline и merge ждут "
    "пайплайн (по умолчанию до 45 минут каждый; исчерпанный предел при живом "
    "конвейере – статус timeout, а не failed) – запускайте его CLI-командой в "
    "фоне, а не синхронным вызовом MCP; инструменту MCP оставляйте сухой прогон "
    "и быстрые отдельные шаги. MR, помеченный черновиком, сливается с --ready: "
    "пометка снимается правкой заголовка перед слиянием. Конвейер MR, снятый пушем в "
    "целевую ветку, шаг pipeline называет вместе с пушем и зовёт перезапустить процедуру "
    "с шага mr (--from-step mr). Уже слитый MR шаги pipeline и merge считают пройденными, "
    "даже когда GitLab снял ветку в origin, и прогон идет к шагу jira; под --apply шаг merge "
    "у слитого MR дожидается конвейера целевой ветки его merge-коммита. Прогон, который "
    "могут снять посреди ожидания, заранее печатает команду продолжения (поле resume в "
    "файле --report). Подзадачи, которые процесс Jira заводит сам, шаг jira закрывает либо, "
    "если их удаляет человек (wait-subtasks профиля), не трогает, а называет и "
    "ждет, пока их не станет, – до --pipeline-timeout на волну"
)

# Shared wording for task-close and mr-create: both pass the description to the same mr step.
DESCRIPTION_HELP = (
    "текст описания MR строкой (взаимоисключающе с --description-file; для многострочной "
    "кириллицы в CLI предпочтителен --description-file)"
)
DESCRIPTION_FILE_HELP = (
    "файл UTF-8 с описанием MR: текст пишет человек, инструмент только переносит "
    "(взаимоисключающе с --description). У уже открытого MR шаг mr заменяет описание, "
    "если оно отличается от файла. Описание слитого MR или MR без рабочего дерева ветки "
    "правит команда mr-update. Ключи других задач в описании и в заголовке MR (свой ключ – "
    "из имени ветки) сухой прогон называет предупреждением, а под --apply шаг mr такой текст "
    "не пишет без --allow-keys: интеграция GitLab-Jira повесит MR внешней ссылкой в каждую из них"
)

# Shared wording for task-close, mr-create, and mr-update: permissions are checked by the same
# code (gitlab.allowed_keys), so help texts must stay in sync.
ALLOW_KEYS_HELP = (
    "ключи задач через запятую, с которыми MR связывать МОЖНО, например WEB-292,APP-17995. "
    "Интеграция GitLab-Jira вешает MR внешней ссылкой и комментарием в каждую задачу, чей ключ "
    "стоит в описании или заголовке, и правкой описания их уже не снять. Поэтому под --apply "
    "текст с ключами других задач проекта контура, не названными здесь, не пишется: отказ "
    "до записи называет ключи. Шаг mr (task-close и mr-create) так же проверяет сообщения "
    "коммитов, которые пушит: коммит с таким ключом интеграция вешает в задачу тем же путем. "
    "Сухой прогон называет их предупреждением. --force этого разрешения не дает: он нужен и "
    "обычному закрытию"
)

READY_HELP = (
    "снять пометку черновика с открытого MR (\"Draft:\", \"[Draft]\", \"(Draft)\" в начале "
    "заголовка): шаг mr правит заголовок, шаг merge снимает пометку перед слиянием; "
    "итог сверяется полем draft перечитанного MR. Шаг mr по пути вливает целевую ветку, "
    "если её в ветке нет, и пушит – конвейер пойдёт заново; снять только пометку, не трогая "
    "ветку, – mr-update --ready. Поля draft в запросе правки MR у REST API GitLab нет – "
    "пометка живёт в заголовке"
)

# Shared wording for task-close and mr-create: both run three pipeline waits through the same
# code (taskclose._poll), so help texts must stay in sync.
POLL_FAILURES_HELP = (
    "сколько сетевых сбоев опроса (нет ответа, DNS, обрыв, таймаут) подряд терпеть, "
    "прежде чем прервать ожидание отказом (по умолчанию "
    f"{taskclose.DEFAULT_POLL_FAILURES}); успешный опрос обнуляет счёт. Ответы сервера "
    "HTTP 5xx считаются отдельно (поле server-errors в поле poll-failures отчёта) и в "
    "этот предел не входят – ожидание переживает их до --pipeline-timeout, как обрыв "
    "сети до появления счётчика; но и они, как и успех, обнуляют счёт СЕТЕВЫХ сбоев "
    "подряд – сервер ответил, а значит сеть работает. Доступ, отклонённый GitLab "
    "(401/403), и 404 – перечня MR ветки или карточки конкретного MR по номеру – "
    "отказывают СРАЗУ, не тактом опроса (проект или сам MR не виден токену), – ни "
    "этот счётчик, ни server-errors их не видят. Удалённый посреди ожидания MR "
    "перечень не выдаёт кодом ответа: обычный 200 с пустым списком – это по-прежнему "
    "\"ещё нет\" вплоть до --pipeline-timeout, а не отказ"
)

# How the target is resolved - shared wording for task-close, mr-create, and wait, which share
# target resolution (taskclose.Closing.settle_target).
TARGET_HELP = (
    "целевая ветка. По умолчанию её называет секция проекта в профиле, а у ветки без задачи "
    "секцию находит ключ gitlab-project. Без секции целью становится основная ветка проекта "
    "GitLab, default_branch его карточки. Источник цели отчёт называет полем target-source"
)

# Machine sleep mid-wait (taskclose.SLEEP_GAP) - shared wording across all waits, since their
# deadline is tracked by the same code (taskclose.Closing.clock).
ASLEEP_HELP = (
    "сон машины в предел не входит: пауза опроса, затянувшаяся больше чем вдвое и больше "
    f"чем на {taskclose.SLEEP_GAP} с, считается сном, и строка хода называет его отдельно"
)

# Same shared text for the same reason as POLL_FAILURES_HELP above: task-close and mr-create run
# several sequential waits (MR lookup, MR readiness, post-merge target pipeline), and EACH wait
# gets its own full timeout budget rather than sharing one.
PIPELINE_TIMEOUT_HELP = (
    "сколько ждать пайплайн, секунды. Это бюджет ОДНОЙ фазы ожидания, а не всего шага "
    "целиком: чтение MR (пока не придёт ответ), ожидание его готовности и (у merge) "
    "ожидание конвейера целевой ветки после слияния – каждое ждёт до этого предела "
    "само по себе, так что шаг в сумме может прождать несколько --pipeline-timeout. Тот же "
    "предел у шага jira получает ожидание каждой волны подзадач процесса, которые удаляет "
    "человек; " + ASLEEP_HELP
)


# Issue transition options - shared wording for task-close and issue-update, which share
# transition and resolution selection (workflow.pick_transition, jira.field_choice).

def task_close(
    runtime,
    /,
    *,
    issue="",
    profile="",
    branch="",
    repo=".",
    project="",
    target="",
    step="",
    from_step="",
    to_step="",
    apply=False,
    force=False,
    ready=False,
    skip_ci=False,
    remove_source_branch=False,
    keep_source_branch=False,
    title="",
    description="",
    description_file="",
    allow_keys="",
    transition="",
    resolution="",
    fields="",
    transitions_out="",
    done_status="",
    no_wait=False,
    no_wait_target=False,
    poll=taskclose.DEFAULT_POLL,
    pipeline_timeout=taskclose.DEFAULT_PIPELINE_TIMEOUT,
    poll_failures=taskclose.DEFAULT_POLL_FAILURES,
    log_lines=taskclose.DEFAULT_LOG_LINES,
    out="",
    gitlab_base="",
    jira_base="",
    user="",
    token_env="",
    password_env="",
    verify_tls=False,
    insecure=False,
):
    """Command handler: collect parameters and delegate to taskclose."""
    contour = _profile(profile, repo or ".")
    settings = contour.settings(issue or "")
    runtime.say(f"контур: {contour.name} ({contour.source})")
    runtime.say(
        f"проект {settings.project_key}: "
        + ("описан в профиле" if settings.described else "умолчания контура")
    )
    runtime.say(f"закрытие {issue}: {'выполнение' if apply else 'сухой прогон'}")
    report = taskclose.close(
        issue or "",
        profile=contour,
        branch=branch or "",
        repo=repo or ".",
        project=str(project or ""),
        target=target or "",
        apply=bool(apply),
        force=bool(force),
        ready=bool(ready),
        skip_ci=bool(skip_ci),
        remove_source_branch=bool(remove_source_branch),
        keep_source_branch=bool(keep_source_branch),
        step=step or "",
        from_step=from_step or "",
        to_step=to_step or "",
        title=title or "",
        description="" if description is None else str(description),
        description_file=description_file or "",
        allow_keys=joined(allow_keys, ","),
        transition=str(transition or ""),
        resolution=resolution or "",
        fields=joined(fields, "&"),
        transitions_out=transitions_out or "",
        done_status=done_status or "",
        # Both names mean the same thing: waiting for the TARGET branch pipeline after merge.
        # The MR pipeline is always awaited, as that is the purpose of the pipeline step.
        wait_target=not (bool(no_wait) or bool(no_wait_target)),
        poll=int(poll or taskclose.DEFAULT_POLL),
        pipeline_timeout=int(pipeline_timeout or 0),
        poll_failures=int(poll_failures or taskclose.DEFAULT_POLL_FAILURES),
        # Zero is a meaningful value (do not read the log), so "or" cannot be used here.
        log_lines=taskclose.DEFAULT_LOG_LINES if log_lines is None else int(log_lines),
        out=out or "",
        report_path=runtime.report or "",
        gitlab_base=gitlab_base or "",
        jira_base=jira_base or "",
        user=user or "",
        token_env=token_env or "",
        password_env=password_env or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
        log=runtime.say,
        events=runtime.events,
        live=runtime.live,
    )
    return report


TASK_CLOSE = Spec(
    name="task-close",
    help=TASK_CLOSE_HELP,
    handler=task_close,
    brief=True,
    compact=brief.procedure_answer,
    compact_note=PROCEDURE_NOTE,
    arguments=[
        Option("--issue", help="ключ задачи, например WEB-33", required=True),
        Option("--profile", help=PROFILE_HELP),
        Option(
            "--branch",
            help=(
                "ветка задачи (по умолчанию текущая ветка --repo, если она содержит ключ "
                "задачи, иначе шаблон из профиля)"
            ),
        ),
        Option("--repo", default=".", help="каталог рабочего дерева ветки (по умолчанию текущий)"),
        Option(
            "--step",
            help="выполнить ОДИН шаг: " + " | ".join(taskclose.STEPS) + " (по умолчанию все)",
            choices=taskclose.STEPS + ("all",),
        ),
        Option(
            "--from-step",
            help=(
                "выполнить названный шаг и все следующие за ним: "
                + " | ".join(taskclose.STEPS)
                + " – так процедура продолжается с середины одной командой; шаг merge без "
                "шага pipeline перед ним сверяет MR и конвейер головы через API и не ждёт его"
            ),
            choices=taskclose.STEPS + ("all",),
        ),
        Option(
            "--to-step",
            help=(
                "остановиться после названного шага: "
                + " | ".join(taskclose.STEPS)
                + " – например --to-step merge или пара --from-step pipeline --to-step merge"
            ),
            choices=taskclose.STEPS + ("all",),
        ),
        Option("--apply", type=bool, help="выполнять шаги, а не показывать план"),
        Option(
            "--force",
            type=bool,
            help="разрешить необратимое (слияние, перевод задачи) вдобавок к --apply",
        ),
        Option("--ready", type=bool, help=READY_HELP),
        Option(
            "--skip-ci",
            type=bool,
            help=(
                "передать в merge_commit_message суффикс [skip ci] при слиянии MR "
                "(не запускает конвейер целевой ветки)"
            ),
        ),
        Option(
            "--remove-source-branch",
            type=bool,
            help=(
                "удалить исходную ветку после слияния (включено по умолчанию; "
                "чтобы сохранить ветку, укажите --keep-source-branch)"
            ),
        ),
        Option(
            "--keep-source-branch",
            type=bool,
            help="не удалять исходную ветку после слияния MR",
        ),
        Option("--title", help="заголовок MR (по умолчанию \"<КЛЮЧ> <название задачи из Jira>\")"),
        Option("--description", help=DESCRIPTION_HELP),
        Option("--description-file", help=DESCRIPTION_FILE_HELP),
        Option("--allow-keys", help=ALLOW_KEYS_HELP, multiple=True),
        Option(
            "--project",
            cli_short="-p",
            help=(
                "проект GitLab: номер или \"группа/проект\"; по умолчанию – секция проекта "
                "в профиле, иначе remote рабочего каталога"
            ),
        ),
        Option("--target", help=TARGET_HELP),
        Option("--transition", help=TRANSITION_HELP),
        Option("--resolution", help=RESOLUTION_HELP),
        Option("--fields", help=TRANSITION_FIELDS_HELP, multiple=True),
        Option(
            "--transitions-out",
            help=(
                "каталог для полных ответов Jira с transitions.fields перед переходами "
                "шага jira; в сухом прогоне сохраняется ответ из текущего статуса"
            ),
        ),
        Option(
            "--done-status",
            help=(
                "имя закрывающего статуса (по умолчанию из профиля: конец пути процесса либо "
                "done-status проекта); статус на пути процесса кончает путь на нём"
            ),
        ),
        Option(
            "--no-wait-target",
            type=bool,
            help=(
                "не ждать пайплайн целевой ветки после слияния; пайплайн MR ждётся "
                "всегда – не ждать и его позволяет --pipeline-timeout 0"
            ),
        ),
        Option("--no-wait", type=bool, help="прежнее имя --no-wait-target, значит то же самое"),
        Option("--poll", type=int, default=taskclose.DEFAULT_POLL, help="период опроса, секунды"),
        Option(
            "--pipeline-timeout",
            type=int,
            default=taskclose.DEFAULT_PIPELINE_TIMEOUT,
            help=PIPELINE_TIMEOUT_HELP,
        ),
        Option(
            "--poll-failures",
            type=int,
            default=taskclose.DEFAULT_POLL_FAILURES,
            help=POLL_FAILURES_HELP,
        ),
        Option(
            "--log-lines",
            type=int,
            default=taskclose.DEFAULT_LOG_LINES,
            help=(
                "сколько последних строк лога упавшей джобы показывать (в отчёте – "
                "failed-jobs, в прогрессе – построчно); 0 – лог не читать"
            ),
        ),
        Option("--out", help="записать отчёт в файл UTF-8", report_alias=True),
        *credentials(gitlab=True, jira=True),
    ],
)


# -- branch MR without a Jira issue --------------------------------------------

#: What the mr step does to the target branch - shared wording in command help and README: the
#: behavior is non-obvious and costly if misunderstood (see merged_target_words).
MR_STEP_MERGES_TARGET = (
    "Шаг mr сам вливает целевую ветку в ветку задачи, когда её там ещё нет, и пушит "
    "слияние: после этого голова ветки ДРУГАЯ, конвейер пойдёт по новому sha, а сторож, "
    "поставленный по прежнему коммиту, не дождётся ничего. Новый sha называет итоговая "
    "строка шага"
)

MR_CREATE_HELP = (
    "MR для ветки, которую не закрывают – без задачи Jira (документация, инфраструктура) либо "
    "черновиком (--draft, с --issue заголовок берётся из задачи, реквизиты Jira – теми же "
    "ключами, что у task-close): влить целевую ветку, запушить, создать MR, дождаться "
    "зелёного пайплайна; слияние – по --merge вместе с --force, а слить уже созданный MR "
    "с зеленым конвейером – --from-step merge --apply --merge --force (тот же вызов после "
    "слияния второй раз не сливает, а дожидается конвейера целевой ветки). Пометку черновика "
    "снимает --ready: --step mr --ready --apply правит заголовок (и вливает целевую ветку, "
    "если её в ветке нет), слияние с --ready снимает пометку перед слиянием, а снять только "
    "пометку, не трогая ветку и конвейер, – mr-update --ready. Без --source берётся текущая "
    "ветка каталога --repo. "
    "По умолчанию сухой прогон. Полный прогон с --apply "
    "ДОЛГИЙ (ждёт пайплайн) – запускайте его CLI-командой в фоне; в синхронном вызове MCP "
    f"ожидание автоматически ограничивается {taskclose.MCP_SAFE_WAIT_BUDGET} с (защита от "
    "3-минутного таймаута MCP) с возвратом адреса MR, номера конвейера и команды продолжения. "
    + MR_STEP_MERGES_TARGET
)

NO_PIPELINE_OK_HELP = (
    "слить MR, у головы которого своего конвейера нет: CI проекта запускает джобы по changes, "
    "и MR, который правит только документы, конвейера не получает вовсе. Шаг pipeline ждет "
    f"появления конвейера до {taskclose.NO_PIPELINE_GRACE} с (и не дольше --pipeline-timeout), "
    "а не дождавшись – принимает голову без него; идущий конвейер ждется как обычно, красный "
    "остается отказом. Шаг merge без шага pipeline принимает отсутствие сразу. Файлы MR "
    "сверяются с шаблонами changes заданий из .gitlab-ci.yml головы: файл под шаблоном – "
    "отказ и с ключом (конвейер должен быть). Сводка называет слияние без конвейера строкой "
    "\"внимание\" вместе с тем, что проверено, а чего нет (include, workflow, условия if); "
    "файл CI не прочитан или не разобран – слияние по ключу с оговоркой"
)


def mr_create(
    runtime,
    /,
    *,
    source="",
    branch="",
    source_branch="",
    profile="",
    issue="",
    draft=False,
    ready=False,
    title="",
    description="",
    description_file="",
    allow_keys="",
    reviewer="",
    repo=None,
    project="",
    target="",
    target_branch="",
    apply=False,
    force=False,
    merge=False,
    skip_ci=False,
    remove_source_branch=False,
    keep_source_branch=False,
    no_pipeline_ok=False,
    step="",
    from_step="",
    no_wait_target=False,
    poll=taskclose.DEFAULT_POLL,
    pipeline_timeout=taskclose.DEFAULT_PIPELINE_TIMEOUT,
    poll_failures=taskclose.DEFAULT_POLL_FAILURES,
    log_lines=taskclose.DEFAULT_LOG_LINES,
    out="",
    gitlab_base="",
    token_env="",
    jira_base="",
    user="",
    password_env="",
    verify_tls=False,
    insecure=False,
):
    """Command handler: collect parameters and delegate to taskclose."""
    resolved_source = taskclose._resolve_str_aliases(
        (("source", source), ("branch", branch), ("source_branch", source_branch)),
        label="ветки MR",
    )
    resolved_target = taskclose._resolve_str_alias(
        target,
        target_branch,
        primary_name="target",
        alias_name="target_branch",
        label="целевой ветки",
    )
    repo_explicit = bool(repo is not None and str(repo).strip())
    repo_arg = str(repo).strip() if repo_explicit else "."
    contour = _profile(profile, "." if gitlab.project_path_from_repo(repo_arg) else repo_arg)
    taskclose._reject_repo_slug(repo_arg, project)
    runtime.say(f"контур: {contour.name} ({contour.source})")
    runtime.say(
        (f"MR ветки {resolved_source}" if resolved_source else f"MR текущей ветки каталога {repo_arg}")
        + f": {'выполнение' if apply else 'сухой прогон'}"
    )
    mcp_budget = taskclose.MCP_SAFE_WAIT_BUDGET if runtime.surface == "mcp" else None
    if mcp_budget is not None and apply and int(pipeline_timeout or 0) > mcp_budget:
        runtime.say(
            f"MCP: ожидание ограничено {int(mcp_budget)} с (защита от 3-минутного таймаута MCP; "
            "для долгого ожидания запускайте CLI в фоне)"
        )
    report = taskclose.mr_create(
        source or "",
        branch=branch or "",
        source_branch=source_branch or "",
        profile=contour,
        issue=issue or "",
        draft=bool(draft),
        ready=bool(ready),
        title=title or "",
        description="" if description is None else str(description),
        description_file=description_file or "",
        allow_keys=joined(allow_keys, ","),
        reviewer=reviewer or "",
        repo=repo_arg,
        repo_explicit=repo_explicit,
        project=str(project or ""),
        target=resolved_target,
        apply=bool(apply),
        force=bool(force),
        merge=bool(merge),
        skip_ci=bool(skip_ci),
        remove_source_branch=bool(remove_source_branch),
        keep_source_branch=bool(keep_source_branch),
        no_pipeline_ok=bool(no_pipeline_ok),
        step=step or "",
        from_step=from_step or "",
        wait_target=not bool(no_wait_target),
        poll=int(poll or taskclose.DEFAULT_POLL),
        pipeline_timeout=int(pipeline_timeout or 0),
        mcp_budget=mcp_budget,
        poll_failures=int(poll_failures or taskclose.DEFAULT_POLL_FAILURES),
        log_lines=taskclose.DEFAULT_LOG_LINES if log_lines is None else int(log_lines),
        out=out or "",
        report_path=runtime.report or "",
        gitlab_base=gitlab_base or "",
        token_env=token_env or "",
        # Jira credentials are only needed with --issue: the issue is read for its summary and
        # link.
        jira_base=jira_base or "",
        user=user or "",
        password_env=password_env or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
        log=runtime.say,
        events=runtime.events,
        live=runtime.live,
    )
    return report


MR_CREATE = Spec(
    name="mr-create",
    help=MR_CREATE_HELP,
    handler=mr_create,
    brief=True,
    compact=brief.procedure_answer,
    compact_note=PROCEDURE_NOTE,
    arguments=[
        Option(
            "--source",
            help=(
                "ветка, из которой заводится MR (по умолчанию текущая ветка каталога --repo; "
                "отцепленная голова – отказ; принимается и --branch / --source-branch)"
            ),
        ),
        Option(
            "--branch",
            alias_of="source",
            help="синоним --source: ветка, из которой заводится MR",
        ),
        Option(
            "--source-branch",
            alias_of="source",
            help="синоним --source: ветка, из которой заводится MR",
        ),
        Option(
            "--issue",
            help=(
                "ключ задачи Jira: заголовок берётся из неё (реквизиты Jira – --user, "
                "--password-env, --jira-base), шаги Jira не идут"
            ),
        ),
        Option(
            "--draft",
            type=bool,
            help=(
                "черновик: префикс \"Draft:\" в заголовке создаваемого MR, процедура кончается "
                "созданием MR; пометку уже открытого MR ключ не трогает"
            ),
        ),
        Option("--ready", type=bool, help=READY_HELP),
        Option("--title", help="заголовок MR (текст пишет человек: задачи, из которой его взять, нет)"),
        Option("--profile", help=PROFILE_HELP),
        Option(
            "--repo",
            help=(
                "каталог рабочего дерева ветки (по умолчанию текущий; при явных --project, "
                "--source и --target MR можно создать и без локального git-дерева)"
            ),
        ),
        Option("--description", help=DESCRIPTION_HELP),
        Option("--description-file", help=DESCRIPTION_FILE_HELP),
        Option("--allow-keys", help=ALLOW_KEYS_HELP, multiple=True),
        Option(
            "--reviewer",
            help=(
                "логин ревьюера GitLab (или несколько через запятую); разрешается в id через "
                "GET /users?username=... и передается в reviewer_ids"
            ),
        ),
        Option(
            "--project",
            cli_short="-p",
            help=(
                "проект GitLab: номер или \"группа/проект\"; по умолчанию – секция проекта "
                "в профиле, иначе remote рабочего каталога"
            ),
        ),
        Option(
            "--target",
            help=TARGET_HELP + " (принимается и --target-branch)",
        ),
        Option(
            "--target-branch",
            alias_of="target",
            help="синоним --target: целевая ветка MR",
        ),
        Option("--apply", type=bool, help="выполнять шаги, а не показывать план"),
        Option("--merge", type=bool, help="слить MR после зелёного пайплайна (нужен и --force)"),
        Option(
            "--skip-ci",
            type=bool,
            help=(
                "передать в merge_commit_message суффикс [skip ci] при слиянии MR "
                "(не запускает конвейер целевой ветки)"
            ),
        ),
        Option(
            "--remove-source-branch",
            type=bool,
            help=(
                "удалить исходную ветку после слияния (включено по умолчанию; "
                "чтобы сохранить ветку, укажите --keep-source-branch)"
            ),
        ),
        Option(
            "--keep-source-branch",
            type=bool,
            help="не удалять исходную ветку после слияния MR",
        ),
        Option(
            "--force",
            type=bool,
            help="разрешить необратимое (слияние) вдобавок к --apply и --merge",
        ),
        Option("--no-pipeline-ok", type=bool, help=NO_PIPELINE_OK_HELP),
        Option(
            "--step",
            help=(
                "выполнить ОДИН шаг: " + " | ".join(taskclose.MR_STEPS)
                + " (по умолчанию mr и pipeline, с --merge – все три)"
            ),
            choices=taskclose.MR_STEPS + ("all",),
        ),
        Option(
            "--from-step",
            help=(
                "выполнить названный шаг и все следующие за ним: " + " | ".join(taskclose.MR_STEPS)
                + "; слить уже созданный MR с зелёным конвейером, не опрашивая его заново, – "
                "--from-step merge --apply --merge --force"
            ),
            choices=taskclose.MR_STEPS + ("all",),
        ),
        Option(
            "--no-wait-target",
            type=bool,
            help=(
                "не ждать пайплайн целевой ветки после слияния; пайплайн MR ждётся "
                "всегда – не ждать и его позволяет --pipeline-timeout 0"
            ),
        ),
        Option("--poll", type=int, default=taskclose.DEFAULT_POLL, help="период опроса, секунды"),
        Option(
            "--pipeline-timeout",
            type=int,
            default=taskclose.DEFAULT_PIPELINE_TIMEOUT,
            help=PIPELINE_TIMEOUT_HELP,
        ),
        Option(
            "--poll-failures",
            type=int,
            default=taskclose.DEFAULT_POLL_FAILURES,
            help=POLL_FAILURES_HELP,
        ),
        Option(
            "--log-lines",
            type=int,
            default=taskclose.DEFAULT_LOG_LINES,
            help="сколько последних строк лога упавшей джобы показывать; 0 – лог не читать",
        ),
        Option("--out", help="записать отчёт в файл UTF-8", report_alias=True),
        *credentials(gitlab=True, jira=True),
    ],
)


# -- push commit to target branch ----------------------------------------------

TARGET_PUSH_HELP = (
    "запушить запись (хэндофф, скиллы, документы) одним коммитом прямо в целевую ветку, не "
    "снимая чужих конвейеров MR: пуш в целевую ветку, даже [skip ci], снимает идущий "
    "конвейер MR. Первым делом команда проверяет, открыт ли push в цель учётной записи "
    "токена (can_push карточки ветки и правило защиты): закрытый push – отказ сразу, и в "
    "сухом прогоне, с тем, куда вести запись (MR либо отдельный репозиторий). Дальше она "
    "показывает идущие конвейеры MR проекта, ждёт их вердикта одним "
    "ожиданием (--poll, --pipeline-timeout, --poll-failures – как у wait), делает git fetch, "
    "сверяет HEAD~1 с головой целевой ветки (пушится ровно один коммит поверх актуальной). "
    "Цель ушла вперёд, пока ждали, – запись из одного коммита переносится на свежую голову "
    "(git rebase, только без конфликтов: конфликт – отказ с файлами, каталог не тронут). "
    "Перед пушем конвейеры MR читаются ещё раз: новый конвейер – отказ, пуш снял бы его. "
    "Только тогда – git push origin HEAD:<цель>; force-push не бывает никогда. Ключи других "
    "задач в сообщении коммита записи под --apply держат пуш до ожидания, без --allow-keys "
    "запись не уходит; сухой прогон называет их предупреждением. По умолчанию "
    "сухой прогон: он читает конвейеры и голову ветки у GitLab и ничего не меняет, даже git "
    "fetch не делает; пуш – по --apply. Ожидание ДОЛГОЕ – прогон с --apply запускайте "
    "CLI-командой в фоне"
)

TARGET_PUSH_ALLOW_KEYS_HELP = (
    "ключи задач через запятую, с которыми коммит записи связывать МОЖНО, например WEB-325. "
    "Интеграция GitLab-Jira вешает коммит ссылкой и комментарием в каждую задачу, чей ключ "
    "стоит в его сообщении, и после пуша это уже не снять. Поэтому под --apply запись с "
    "ключами задач проектов контура, не названными здесь, не пушится: отказ приходит до "
    "ожидания конвейеров и называет ключи. Сухой прогон называет их предупреждением"
)


def target_push(
    runtime,
    /,
    *,
    profile="",
    repo=".",
    project="",
    target="",
    apply=False,
    allow_keys="",
    poll=taskclose.DEFAULT_POLL,
    pipeline_timeout=taskclose.DEFAULT_PIPELINE_TIMEOUT,
    poll_failures=taskclose.DEFAULT_POLL_FAILURES,
    out="",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for target-push: collect parameters and delegate to taskclose."""
    contour = _profile(profile, repo or ".")
    runtime.say(f"контур: {contour.name} ({contour.source})")
    runtime.say(f"пуш записи в целевую ветку: {'выполнение' if apply else 'сухой прогон'}")
    return taskclose.target_push(
        profile=contour,
        repo=repo or ".",
        project=str(project or ""),
        target=target or "",
        apply=bool(apply),
        allow_keys=joined(allow_keys, ","),
        poll=int(poll or taskclose.DEFAULT_POLL),
        pipeline_timeout=int(pipeline_timeout or 0),
        poll_failures=int(poll_failures or taskclose.DEFAULT_POLL_FAILURES),
        out=out or "",
        report_path=runtime.report or "",
        gitlab_base=gitlab_base or "",
        token_env=token_env or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
        log=runtime.say,
        events=runtime.events,
        live=runtime.live,
    )


TARGET_PUSH = Spec(
    name="target-push",
    help=TARGET_PUSH_HELP,
    handler=target_push,
    brief=True,
    compact=brief.procedure_answer,
    compact_note=PROCEDURE_NOTE,
    arguments=[
        Option("--profile", help=PROFILE_HELP),
        Option(
            "--repo",
            default=".",
            help=(
                "каталог с коммитом записи: HEAD пушится в целевую ветку (по умолчанию "
                "текущий; ветка каталога не важна, годится и отцепленная голова)"
            ),
        ),
        Option(
            "--project",
            cli_short="-p",
            help=(
                "проект GitLab: номер или \"группа/проект\"; по умолчанию – remote рабочего "
                "каталога"
            ),
        ),
        Option("--target", help=TARGET_HELP),
        Option(
            "--apply",
            type=bool,
            help="ждать конвейеры MR и пушить, а не показывать план (force-push не бывает)",
        ),
        Option("--allow-keys", help=TARGET_PUSH_ALLOW_KEYS_HELP, multiple=True),
        Option("--poll", type=int, default=taskclose.DEFAULT_POLL, help="период опроса, секунды"),
        Option(
            "--pipeline-timeout",
            type=int,
            default=taskclose.DEFAULT_PIPELINE_TIMEOUT,
            help=(
                "сколько ждать конвейеры MR, секунды; не дождались – статус timeout, и пуша "
                "нет; 0 – не ждать, пушить только если конвейеров MR не идёт; "
                + ASLEEP_HELP
            ),
        ),
        Option(
            "--poll-failures",
            type=int,
            default=taskclose.DEFAULT_POLL_FAILURES,
            help=POLL_FAILURES_HELP,
        ),
        Option("--out", help="записать отчёт в файл UTF-8", report_alias=True),
        *credentials(gitlab=True),
    ],
)


# -- waiting on external work --------------------------------------------------

WAIT_HELP = (
    "дождаться завершения работы в GitLab и ничего не менять. --until merged – MR ветки "
    "влит (отчет указывает учетную запись и время слияния). --until target-free ждет "
    "окончания активных конвейеров целевой ветки и чужих слияний (MR с автослиянием тоже "
    "удерживает ожидание). --until mr-pipelines ждет конвейеры MR проекта, которые может "
    "отменить пуш в целевую ветку (этот пуш с проверкой делает target-push). --pipeline <id> "
    "ждет конкретный конвейер без MR до терминального статуса (success/failed/canceled/skipped) "
    "с ранним сообщением о первом упавшем задании. В синхронном вызове MCP ожидание "
    f"автоматически ограничивается {taskclose.MCP_SAFE_WAIT_BUDGET} с (защита от 3-минутного "
    "таймаута MCP). Для долгого ожидания используйте CLI-команду в фоне. По истечении срока "
    "команда возвращает timeout и сообщает причину"
)


def wait(
    runtime,
    /,
    *,
    until="",
    pipeline=None,
    pipeline_id=None,
    profile="",
    issue="",
    branch="",
    repo=".",
    project="",
    target="",
    poll=taskclose.DEFAULT_POLL,
    pipeline_timeout=taskclose.DEFAULT_PIPELINE_TIMEOUT,
    poll_failures=taskclose.DEFAULT_POLL_FAILURES,
    out="",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Command handler: collect parameters and delegate to taskclose."""
    taskclose._resolve_report_out(runtime.report or "", out or "")
    resolved_pipeline = taskclose._resolve_pipeline_alias(pipeline, pipeline_id)
    profile_start = "." if (not project and gitlab.project_path_from_repo(repo)) else (repo or ".")
    contour = _profile(profile, profile_start)
    runtime.say(f"контур: {contour.name} ({contour.source})")
    label = (
        f"конвейер {resolved_pipeline}"
        if resolved_pipeline is not None and not until
        else (until or f"конвейер {resolved_pipeline}")
    )
    runtime.say(f"ожидание: {label}")
    mcp_budget = taskclose.MCP_SAFE_WAIT_BUDGET if runtime.surface == "mcp" else None
    if mcp_budget is not None and int(pipeline_timeout or 0) > mcp_budget:
        runtime.say(
            f"MCP: ожидание ограничено {int(mcp_budget)} с (защита от 3-минутного таймаута MCP; "
            "для долгого ожидания запускайте CLI в фоне)"
        )
    return taskclose.wait(
        until or "",
        pipeline=resolved_pipeline,
        profile=contour,
        issue=issue or "",
        branch=branch or "",
        repo=repo or ".",
        project=str(project or ""),
        target=target or "",
        poll=int(poll or taskclose.DEFAULT_POLL),
        pipeline_timeout=int(pipeline_timeout or 0),
        mcp_budget=mcp_budget,
        poll_failures=int(poll_failures or taskclose.DEFAULT_POLL_FAILURES),
        out=out or "",
        report_path=runtime.report or "",
        gitlab_base=gitlab_base or "",
        token_env=token_env or "",
        verify_tls=tls_choice(verify_tls, insecure),
        timeout=runtime.timeout,
        log=runtime.say,
        events=runtime.events,
        live=runtime.live,
    )


WAIT = Spec(
    name="wait",
    help=WAIT_HELP,
    handler=wait,
    brief=True,
    compact=brief.procedure_answer,
    compact_note=PROCEDURE_NOTE,
    arguments=[
        Option(
            "--until",
            help=(
                "чего ждать: merged – MR ветки влит | target-free – целевая ветка свободна | "
                "mr-pipelines – конвейеры MR проекта не идут | pipeline – конкретный конвейер "
                "(вместе с --pipeline; можно опустить, если указан --pipeline)"
            ),
            required=False,
            choices=taskclose.WAIT_KINDS,
        ),
        Option(
            "--pipeline",
            type=int,
            help=(
                "номер конвейера GitLab для ожидания до терминального статуса без MR "
                "(не сочетается с другим --until; принимается и --pipeline-id)"
            ),
        ),
        Option(
            "--pipeline-id",
            type=int,
            alias_of="pipeline",
            help="синоним --pipeline: номер конвейера GitLab",
        ),
        Option("--profile", help=PROFILE_HELP),
        Option(
            "--issue",
            help=(
                "ключ задачи: по нему берётся ветка (шаблон проекта) и секция проекта в "
                "профиле; у --until target-free не нужен"
            ),
        ),
        Option(
            "--branch",
            help=(
                "ветка задачи: чей MR ждать (--until merged) и чей MR не считать помехой "
                "(--until target-free); по умолчанию шаблон из профиля"
            ),
        ),
        Option("--repo", default=".", help="каталог рабочего дерева ветки (по умолчанию текущий)"),
        Option(
            "--project",
            cli_short="-p",
            help=(
                "проект GitLab: номер или \"группа/проект\"; по умолчанию – секция проекта "
                "в профиле, иначе remote рабочего каталога"
            ),
        ),
        Option("--target", help=TARGET_HELP),
        Option("--poll", type=int, default=taskclose.DEFAULT_POLL, help="период опроса, секунды"),
        Option(
            "--pipeline-timeout",
            type=int,
            default=taskclose.DEFAULT_PIPELINE_TIMEOUT,
            help="предел ожидания, секунды; 0 – не ждать, ответить по первому чтению; " + ASLEEP_HELP,
        ),
        Option(
            "--poll-failures",
            type=int,
            default=taskclose.DEFAULT_POLL_FAILURES,
            help=POLL_FAILURES_HELP,
        ),
        Option("--out", help="записать отчёт в файл UTF-8", report_alias=True),
        *credentials(gitlab=True),
    ],
)



# -- MR merge readiness --------------------------------------------------------
#
# Declared here among GitLab read commands because it uses the same options (_gitlab_options and
# _reading), while in the command list it sits at its workflow position right after mr-create:
# "MR created - check if ready to merge - wait in queue".

MR_READY_HELP = (
    "сводка готовности MR к слиянию: строка вердикта на каждый названный MR и причины "
    "отказа. Собирается то, что перед слотом слияния всё равно спрашивают по частям: "
    "состояние MR и detailed_merge_status, конвейер ГОЛОВЫ (и то, её ли это конвейер: "
    "после пуша карточка какое-то время держит прежний), идущий конвейер целевой ветки, "
    "пробное слияние локальным git без рабочего дерева, что целевая ветка набрала с базы "
    "ветки MR и какие файлы правят соседние открытые MR. Несколько номеров – через "
    "запятую; непрочитанный MR (нет доступа, нет такого) – строка, а не отказ всей "
    "сводки. Общие файлы с соседом слиянию не мешают – это предупреждение, порядок "
    "слияния решает человек. " + READ_ONLY
)

MR_READY_NOTE = (
    "Через инструмент MCP ответ краткий: общий итог и по "
    "строке на MR (номер, готов ли, причины, адрес); карточки конвейеров, пробного "
    "слияния, изменений целевой ветки и пересечений файлов – параметр full"
)


def mr_ready(
    runtime,
    /,
    *,
    mr="",
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the mr-ready command."""
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return mrready.mr_ready(mr=joined(mr, ","), **common)


MR_READY = Spec(
    name="mr-ready",
    help=MR_READY_HELP,
    handler=mr_ready,
    compact=brief.mr_ready_answer,
    compact_note=MR_READY_NOTE,
    arguments=[
        Option(
            "mr",
            help=(
                "номера MR (iid) через запятую, например 485,486 (принимается и ключом "
                "--mr; знак \"!\" перед номером допускается)"
            ),
            required=True,
            cli_alias="--mr",
            multiple=True,
        ),
        *_gitlab_options(),
    ],
)


# -- edit description of an existing MR ----------------------------------------

MR_UPDATE_HELP = (
    "правка уже созданного MR без git и шагов процедуры: заголовок – ключом --title, описание – "
    "текстом файла (--description-file), в каком бы состоянии MR ни был (открыт, слит или "
    "закрыт), пометка черновика – ключом --ready, только у открытого MR. Ветку команда не "
    "трогает: целевая ветка не вливается, ничего не пушится, конвейер не перезапускается. "
    "Поэтому зелёный черновик, у которого целевая ветка тем временем ушла вперёд, готовят к "
    "слиянию ею, а не шагом mr с --ready: тот сперва вольёт целевую ветку и запустит конвейер "
    "заново. MR называют номером либо веткой ключом --source, а без них берётся MR текущей ветки "
    "каталога --repo. По умолчанию сухой прогон: он показывает первый изменённый блок строк "
    "описания и новый заголовок. С --apply правка записывается и перечитывается для сверки; "
    "то, что уже совпадает, не пишется. Заголовок и описание с ключами других задач --apply не "
    "пишет, пока связь с ними не разрешена ключом --allow-keys"
)


def mr_update(
    runtime,
    /,
    *,
    mr="",
    source="",
    title=None,
    description_file="",
    ready=False,
    reviewer="",
    apply=False,
    allow_keys="",
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the mr-update command."""
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    runtime.say(f"правка MR: {'выполнение' if apply else 'сухой прогон'}")
    report = mrupdate.mr_update(
        mr=str(mr or ""),
        source=source or "",
        title=title,
        description_file=description_file or "",
        ready=bool(ready),
        reviewer=reviewer or "",
        apply=bool(apply),
        allow_keys=joined(allow_keys, ","),
        **common,
    )
    if report.get("message"):
        runtime.say(report["message"])
    return report


MR_UPDATE = Spec(
    name="mr-update",
    help=MR_UPDATE_HELP,
    handler=mr_update,
    compact=brief.mr_update_answer,
    compact_note=MR_UPDATE_NOTE,
    arguments=[
        Option(
            "mr",
            help=(
                "номер MR (iid), например 502 (принимается и ключом --mr; знак \"!\" перед "
                "номером допускается)"
            ),
            cli_alias="--mr",
        ),
        Option(
            "--source",
            help=(
                "ветка, чей MR правится, когда номер не назван (по умолчанию текущая ветка "
                "каталога --repo)"
            ),
        ),
        Option(
            "--title",
            help=(
                "новый заголовок MR (непустая одна строка). Ключи других задач в заголовке "
                "проверяются так же, как в описании (--allow-keys). С --ready префикс "
                "черновика (\"Draft:\", \"[Draft]\", \"(Draft)\") в --title запрещён"
            ),
        ),
        Option(
            "--description-file",
            help=(
                "файл UTF-8 с новым описанием MR: текст пишет человек, команда переносит и "
                "сверяет; без него команда меняет заголовок (--title) и/или снимает пометку "
                "черновика (--ready). Ключи других задач в тексте (свои – ветки MR и начала "
                "заголовка) сухой прогон называет предупреждением, а --apply без --allow-keys "
                "текст с ними не пишет: интеграция GitLab-Jira повесит MR в каждую из них"
            ),
        ),
        Option("--allow-keys", help=ALLOW_KEYS_HELP, multiple=True),
        Option(
            "--ready",
            type=bool,
            help=(
                "снять пометку черновика (\"Draft:\", \"[Draft]\", \"(Draft)\" в начале "
                "заголовка) правкой заголовка – и больше ничего: ни вливания целевой ветки, "
                "ни пуша, конвейер не перезапускается; итог сверяется полем draft "
                "перечитанного MR. Только у открытого MR"
            ),
        ),
        Option(
            "--reviewer",
            help=(
                "назначить ревьюера MR по логину GitLab (или несколько через запятую); "
                "разрешается в id через GET /users?username=... и проверяется перечитыванием"
            ),
        ),
        Option("--apply", type=bool, help="записать правку, а не показывать план"),
        *_gitlab_options(),
    ],
)


# -- read MR by number ---------------------------------------------------------

MR_GET_HELP = (
    "прочитать MR по номеру: заголовок, ветки, автор, состояние (открыт, слит – кем, когда и "
    "каким merge-коммитом, закрыт), detailed_merge_status и готовность к слиянию, конфликты, "
    "конвейер ГОЛОВЫ (голова открытого MR – у ветки, конвейер ищется по её коммиту) с идущими "
    "и упавшими джобами. MR называют номером либо веткой ключом --source, без них берётся MR "
    "текущей ветки каталога --repo. Описание – длиной, целиком ключом --body, в файл UTF-8 "
    "ключом --out. Можно ли сливать прямо сейчас (пробное слияние, соседние MR) – mr-ready. "
    + READ_ONLY
)


def mr_get(
    runtime,
    /,
    *,
    mr="",
    iid="",
    mr_iid="",
    source="",
    body=False,
    out="",
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the mr-get command."""
    resolved_mr = mrget._resolve_mr(mr, iid, mr_iid)
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return mrget.mr_get(
        mr=resolved_mr,
        source=source or "",
        body=bool(body),
        out=out or "",
        **common,
    )


MR_GET = Spec(
    name="mr-get",
    help=MR_GET_HELP,
    handler=mr_get,
    arguments=[
        Option(
            "mr",
            help=(
                "номер MR (iid), например 581 (принимается и ключом --mr, --iid или --mr-iid; "
                "знак \"!\" перед номером допускается)"
            ),
            cli_alias="--mr",
        ),
        Option(
            "--iid",
            help="синоним mr: номер MR (iid), например 581 (знак \"!\" перед номером допускается)",
            alias_of="mr",
        ),
        Option(
            "--mr-iid",
            help="синоним mr: номер MR (iid), например 581 (знак \"!\" перед номером допускается)",
            alias_of="mr",
        ),
        Option(
            "--source",
            help=(
                "ветка, чей MR читается, когда номер не назван (по умолчанию текущая ветка "
                "каталога --repo)"
            ),
        ),
        Option("--body", type=bool, help="отдать описание MR целиком, а не только его длину"),
        Option(
            "--out",
            help="записать описание MR в файл UTF-8 как есть",
            cli_help="записать описание MR в файл UTF-8 как есть; отчёт – ключом --report",
        ),
        *_gitlab_options(),
    ],
    compact=brief.mr_get_answer,
    compact_note=MR_GET_NOTE,
)


# -- read MR discussions -------------------------------------------------------

MR_DISCUSSIONS_HELP = (
    "обсуждения (discussions) merge request GitLab: неразрешенные и разрешенные ветки "
    "диффа, общие комментарии, позиции в файлах, авторы и сводные счетчики. MR называют "
    "номером либо веткой ключом --source, без них берется MR текущей ветки каталога --repo. "
    "Фильтр --status по умолчанию open показывает неразрешенные обсуждения (open) и общие "
    "комментарии без resolution (note), чтобы итоги ревью не терялись; resolved – только "
    "разрешенные, all – все. Системные заметки GitLab скрыты без --include-system. "
    + READ_ONLY
)


def mr_discussions(
    runtime,
    /,
    *,
    mr="",
    iid="",
    source="",
    status="open",
    include_system=False,
    out="",
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the mr-discussions command."""
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return mrdiscussions.mr_discussions(
        mr="" if mr is None else str(mr),
        iid="" if iid is None else str(iid),
        source=source or "",
        status=status or "open",
        include_system=bool(include_system),
        out=out or "",
        **common,
    )


MR_DISCUSSIONS = Spec(
    name="mr-discussions",
    help=MR_DISCUSSIONS_HELP,
    handler=mr_discussions,
    arguments=[
        Option(
            "mr",
            help=(
                "номер MR (iid), например 581 (принимается и ключом --mr или --iid; знак \"!\" "
                "перед номером допускается)"
            ),
            cli_alias="--mr",
        ),
        Option(
            "--iid",
            help="синоним mr: номер MR (iid), например 581 (знак \"!\" перед номером допускается)",
            alias_of="mr",
        ),
        Option(
            "--source",
            help=(
                "ветка, чей MR читается, когда номер не назван (по умолчанию текущая ветка "
                "каталога --repo)"
            ),
        ),
        Option(
            "--status",
            default="open",
            choices=mrdiscussions.DISCUSSION_STATUSES,
            help=(
                "фильтр по статусу обсуждений: open – неразрешенные и общие комментарии (note), "
                "resolved – только разрешенные, all – все (по умолчанию open)"
            ),
        ),
        Option(
            "--include-system",
            type=bool,
            help="включать системные заметки GitLab (по умолчанию скрыты)",
        ),
        Option(
            "--out",
            help="записать полный отчет в файл UTF-8 при любом исходе",
            report_alias=True,
        ),
        *_gitlab_options(),
    ],
    compact=brief.mr_discussions_answer,
    compact_note=MR_DISCUSSIONS_NOTE,
)


# -- post and reply in MR discussions ------------------------------------------

MR_COMMENT_HELP = (
    "создать общее обсуждение MR, построчное (inline) замечание на строке диффа "
    "(--file и --line / --old-line) либо ответить в существующее обсуждение (--reply-to, "
    "опционально с закрытием --resolve). Текст принимается параметром --body или файлом "
    "UTF-8 --body-file. Для inline-замечания diff_refs берутся из карточки MR; если строка "
    "вне diff hunk (HTTP 400), комментарий по умолчанию уходит общим обсуждением с заголовком "
    "файл:строка (отключается ключом --no-fallback). По умолчанию сухой прогон – в GitLab "
    "пишет только --apply"
)


def mr_comment(
    runtime,
    /,
    *,
    mr="",
    iid="",
    source="",
    body="",
    body_file="",
    file="",
    old_path="",
    line=None,
    old_line=None,
    reply_to="",
    resolve=False,
    no_fallback=False,
    apply=False,
    out="",
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the mr-comment command."""
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return mrdiscussions.mr_comment(
        mr="" if mr is None else str(mr),
        iid="" if iid is None else str(iid),
        source=source or "",
        body=body or "",
        body_file=body_file or "",
        file=file or "",
        old_path=old_path or "",
        line=line,
        old_line=old_line,
        reply_to=reply_to or "",
        resolve=bool(resolve),
        no_fallback=bool(no_fallback),
        apply=bool(apply),
        out=out or "",
        **common,
    )


MR_COMMENT = Spec(
    name="mr-comment",
    help=MR_COMMENT_HELP,
    handler=mr_comment,
    arguments=[
        Option(
            "mr",
            help=(
                "номер MR (iid), например 581 (принимается и ключом --mr или --iid; знак \"!\" "
                "перед номером допускается)"
            ),
            cli_alias="--mr",
        ),
        Option(
            "--iid",
            help="синоним mr: номер MR (iid), например 581 (знак \"!\" перед номером допускается)",
            alias_of="mr",
        ),
        Option(
            "--source",
            help=(
                "ветка, чей MR комментируется, когда номер не назван (по умолчанию текущая ветка "
                "каталога --repo)"
            ),
        ),
        Option("--body", help="текст комментария строкой (взаимоисключающе с --body-file)"),
        Option(
            "--body-file",
            help="файл UTF-8 с текстом комментария (рекомендуется для многострочной кириллицы в CLI)",
        ),
        Option(
            "--file",
            help="путь к файлу в диффе (new_path) для построчного inline-замечания",
        ),
        Option(
            "--old-path",
            help="прежний путь файла при переименовании (по умолчанию совпадает с --file)",
        ),
        Option("--line", type=int, help="номер новой строки в диффе (new_line, >= 1)"),
        Option("--old-line", type=int, help="номер старой строки в диффе (old_line, >= 1)"),
        Option(
            "--reply-to",
            help="идентификатор существующего обсуждения (discussion_id) для ответа",
        ),
        Option(
            "--resolve",
            type=bool,
            help="пометить обсуждение решенным сразу после ответа (только вместе с --reply-to)",
        ),
        Option(
            "--no-fallback",
            type=bool,
            help="не публиковать общим обсуждением при отказе GitLab HTTP 400 на inline-позицию",
        ),
        Option("--apply", type=bool, help="опубликовать комментарий в GitLab, а не показывать план"),
        Option(
            "--out",
            help="записать полный отчет в файл UTF-8 при любом исходе",
            report_alias=True,
        ),
        *_gitlab_options(),
    ],
    compact=brief.mr_comment_answer,
    compact_note=MR_COMMENT_NOTE,
)


# -- resolve and reopen MR discussions -----------------------------------------

MR_DISCUSSION_RESOLVE_HELP = (
    "пометить обсуждения MR GitLab решенными или переоткрыть (--reopen) по --id "
    "(повторяется или через запятую) либо пакетно все открытые обсуждения MR (--all-open). "
    "По умолчанию сухой прогон – статус в GitLab меняет только --apply, итог подтверждается "
    "перечитыванием обсуждений MR"
)


def mr_discussion_resolve(
    runtime,
    /,
    *,
    mr="",
    iid="",
    source="",
    id=(),  # noqa: A002 - option name --id is user-visible
    all_open=False,
    reopen=False,
    apply=False,
    out="",
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the mr-discussion-resolve command."""
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return mrdiscussions.mr_discussion_resolve(
        mr="" if mr is None else str(mr),
        iid="" if iid is None else str(iid),
        source=source or "",
        ids=listed(id),
        all_open=bool(all_open),
        reopen=bool(reopen),
        apply=bool(apply),
        out=out or "",
        **common,
    )


MR_DISCUSSION_RESOLVE = Spec(
    name="mr-discussion-resolve",
    help=MR_DISCUSSION_RESOLVE_HELP,
    handler=mr_discussion_resolve,
    arguments=[
        Option(
            "mr",
            help=(
                "номер MR (iid), например 581 (принимается и ключом --mr или --iid; знак \"!\" "
                "перед номером допускается)"
            ),
            cli_alias="--mr",
        ),
        Option(
            "--iid",
            help="синоним mr: номер MR (iid), например 581 (знак \"!\" перед номером допускается)",
            alias_of="mr",
        ),
        Option(
            "--source",
            help=(
                "ветка, чей MR обрабатывается, когда номер не назван (по умолчанию текущая ветка "
                "каталога --repo)"
            ),
        ),
        Option(
            "--id",
            help="идентификатор обсуждения (discussion_id); несколько – повтором ключа или через запятую",
            multiple=True,
        ),
        Option(
            "--all-open",
            type=bool,
            help="выбрать все открытые resolvable-обсуждения MR (не совмещается с --id и --reopen)",
        ),
        Option(
            "--reopen",
            type=bool,
            help="переоткрыть выбранные обсуждения (resolved: false) вместо пометки решенными",
        ),
        Option("--apply", type=bool, help="изменить статус обсуждений в GitLab, а не показывать план"),
        Option(
            "--out",
            help="записать полный отчет в файл UTF-8 при любом исходе",
            report_alias=True,
        ),
        *_gitlab_options(),
    ],
    compact=brief.mr_discussion_resolve_answer,
    compact_note=MR_DISCUSSION_RESOLVE_NOTE,
)


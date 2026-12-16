"""Command definitions for GitLab CI, variables, and runners: ci-run, ci-retry, ci-cancel, ci-play,
ci-vars, ci-runners.
"""

from __future__ import annotations

from .. import ciops
from .common import READ_ONLY, Option, Spec, _gitlab_options, _reading

CI_RUN_HELP = (
    "запуск конвейера GitLab по ветке или тегу (--ref) с опциональными переменными "
    "(--var KEY=VALUE, можно повторять; синоним --variables). По умолчанию сухой прогон: "
    "проверяет параметры до сети, показывает проект, ref и имена переменных (значения "
    "секретных имен маскируются); реальный POST /projects/:id/pipeline – только с --apply"
)

CI_RETRY_HELP = (
    "перезапуск упавшей или завершенной джобы (--job) либо конвейера (--pipeline) – "
    "взаимоисключающе, валидация до сети. По умолчанию сухой прогон; реальный POST – "
    "только с --apply"
)

CI_CANCEL_HELP = (
    "отмена конвейера (--pipeline) либо джобы (--job) – взаимоисключающе, валидация до "
    "сети. По умолчанию сухой прогон; реальный POST – только с --apply"
)

CI_PLAY_HELP = (
    "запуск ручной (manual) джобы (--job) с опциональными переменными (--var KEY=VALUE, "
    "синоним --variables, уходят в job_variables_attributes). По умолчанию сухой прогон; "
    "реальный POST /projects/:id/jobs/:id/play – только с --apply"
)

CI_VARS_HELP = (
    "метаданные CI/CD-переменных проекта GitLab (key, variable-type, protected, masked, "
    "raw, environment-scope, description, has-value) с фильтрами --key и --scope. "
    "Значения (value) переменных НИКОГДА не возвращаются и не печатаются. " + READ_ONLY
)

CI_RUNNERS_HELP = (
    "список раннеров проекта GitLab (id, description, status, online, paused, active, "
    "is-shared, runner-type, tag-list) с фильтрами --status, --tag и --paused. " + READ_ONLY
)


def ci_run(
    runtime,
    /,
    *,
    ref="",
    var=None,
    variables=None,
    apply=False,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-run command."""
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return ciops.ci_run(
        ref=ref or "",
        var=var,
        variables=variables,
        apply=bool(apply),
        **common,
    )


CI_RUN = Spec(
    name="ci-run",
    help=CI_RUN_HELP,
    handler=ci_run,
    arguments=[
        Option("--ref", help="ветка или тег для запуска конвейера", required=True),
        Option(
            "--var",
            help="переменная конвейера вида KEY=VALUE (секретные значения маскируются в отчете)",
            multiple=True,
            accepts_mapping=True,
        ),
        Option(
            "--variables",
            alias_of="var",
            help="синоним --var: переменная конвейера вида KEY=VALUE",
            multiple=True,
            accepts_mapping=True,
        ),
        Option("--apply", type=bool, help="запустить конвейер в GitLab (без ключа – сухой прогон)"),
        *_gitlab_options(),
    ],
)


def ci_retry(
    runtime,
    /,
    *,
    job=None,
    job_id=None,
    pipeline=None,
    pipeline_id=None,
    apply=False,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-retry command."""
    resolved_job = ciops.resolve_positive_int_alias(job, job_id, "job", "job_id", "номера джобы")
    resolved_pipeline = ciops.resolve_positive_int_alias(
        pipeline, pipeline_id, "pipeline", "pipeline_id", "номера конвейера"
    )
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return ciops.ci_retry(
        job=resolved_job,
        pipeline=resolved_pipeline,
        apply=bool(apply),
        **common,
    )


CI_RETRY = Spec(
    name="ci-retry",
    help=CI_RETRY_HELP,
    handler=ci_retry,
    arguments=[
        Option(
            "--job",
            type=int,
            help="номер джобы для перезапуска (взаимоисключающе с --pipeline; принимается и --job-id)",
        ),
        Option(
            "--job-id",
            type=int,
            alias_of="job",
            help="синоним --job: номер джобы для перезапуска",
        ),
        Option(
            "--pipeline",
            type=int,
            help="номер конвейера для перезапуска (взаимоисключающе с --job; принимается и --pipeline-id)",
        ),
        Option(
            "--pipeline-id",
            type=int,
            alias_of="pipeline",
            help="синоним --pipeline: номер конвейера для перезапуска",
        ),
        Option("--apply", type=bool, help="выполнить перезапуск в GitLab (без ключа – сухой прогон)"),
        *_gitlab_options(),
    ],
)


def ci_cancel(
    runtime,
    /,
    *,
    pipeline=None,
    pipeline_id=None,
    job=None,
    job_id=None,
    apply=False,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-cancel command."""
    resolved_pipeline = ciops.resolve_positive_int_alias(
        pipeline, pipeline_id, "pipeline", "pipeline_id", "номера конвейера"
    )
    resolved_job = ciops.resolve_positive_int_alias(job, job_id, "job", "job_id", "номера джобы")
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return ciops.ci_cancel(
        pipeline=resolved_pipeline,
        job=resolved_job,
        apply=bool(apply),
        **common,
    )


CI_CANCEL = Spec(
    name="ci-cancel",
    help=CI_CANCEL_HELP,
    handler=ci_cancel,
    arguments=[
        Option(
            "--pipeline",
            type=int,
            help="номер конвейера для отмены (взаимоисключающе с --job; принимается и --pipeline-id)",
        ),
        Option(
            "--pipeline-id",
            type=int,
            alias_of="pipeline",
            help="синоним --pipeline: номер конвейера для отмены",
        ),
        Option(
            "--job",
            type=int,
            help="номер джобы для отмены (взаимоисключающе с --pipeline; принимается и --job-id)",
        ),
        Option(
            "--job-id",
            type=int,
            alias_of="job",
            help="синоним --job: номер джобы для отмены",
        ),
        Option("--apply", type=bool, help="выполнить отмену в GitLab (без ключа – сухой прогон)"),
        *_gitlab_options(),
    ],
)


def ci_play(
    runtime,
    /,
    *,
    job=None,
    job_id=None,
    var=None,
    variables=None,
    apply=False,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-play command."""
    resolved_job = ciops.resolve_positive_int_alias(job, job_id, "job", "job_id", "номера джобы")
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return ciops.ci_play(
        job=resolved_job,
        var=var,
        variables=variables,
        apply=bool(apply),
        **common,
    )


CI_PLAY = Spec(
    name="ci-play",
    help=CI_PLAY_HELP,
    handler=ci_play,
    arguments=[
        Option("--job", type=int, help="номер ручной (manual) джобы (принимается и --job-id)", required=True),
        Option("--job-id", type=int, alias_of="job", help="синоним --job: номер ручной (manual) джобы"),
        Option(
            "--var",
            help="переменная джобы вида KEY=VALUE (job_variables_attributes)",
            multiple=True,
            accepts_mapping=True,
        ),
        Option(
            "--variables",
            alias_of="var",
            help="синоним --var: переменная джобы вида KEY=VALUE",
            multiple=True,
            accepts_mapping=True,
        ),
        Option("--apply", type=bool, help="запустить ручную джобу в GitLab (без ключа – сухой прогон)"),
        *_gitlab_options(),
    ],
)


def ci_vars(
    runtime,
    /,
    *,
    key="",
    scope="",
    limit=ciops.DEFAULT_VARS_LIMIT,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-vars command."""
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return ciops.ci_vars(
        key=key or "",
        scope=scope or "",
        limit=limit,
        **common,
    )


CI_VARS = Spec(
    name="ci-vars",
    help=CI_VARS_HELP,
    handler=ci_vars,
    arguments=[
        Option("--key", help="фильтр по имени переменной (подстрока без учета регистра)"),
        Option("--scope", help="фильтр по environment_scope (подстрока без учета регистра)"),
        Option(
            "--limit",
            type=int,
            default=ciops.DEFAULT_VARS_LIMIT,
            help=f"сколько переменных вернуть (по умолчанию {ciops.DEFAULT_VARS_LIMIT}, до 100)",
        ),
        *_gitlab_options(),
    ],
)


def ci_runners(
    runtime,
    /,
    *,
    status="",
    tag=None,
    paused="",
    limit=ciops.DEFAULT_RUNNERS_LIMIT,
    profile="",
    project="",
    repo=".",
    gitlab_base="",
    token_env="",
    verify_tls=False,
    insecure=False,
):
    """Handler for the ci-runners command."""
    common = _reading(runtime, profile, repo, project, gitlab_base, token_env, verify_tls, insecure)
    return ciops.ci_runners(
        status=status or "",
        tag=tag,
        paused=paused,
        limit=limit,
        **common,
    )


CI_RUNNERS = Spec(
    name="ci-runners",
    help=CI_RUNNERS_HELP,
    handler=ci_runners,
    arguments=[
        Option("--status", help="фильтр по статусу раннера (online, offline, stale, never_contacted)"),
        Option("--tag", help="фильтр по тегу раннера (можно повторять или через запятую)", multiple=True),
        Option(
            "--paused",
            choices=("true", "false"),
            help="фильтр по паузе раннера: true или false",
        ),
        Option(
            "--limit",
            type=int,
            default=ciops.DEFAULT_RUNNERS_LIMIT,
            help=f"сколько раннеров вернуть (по умолчанию {ciops.DEFAULT_RUNNERS_LIMIT}, до 100)",
        ),
        *_gitlab_options(),
    ],
)

"""CI rules by changes: custom .gitlab-ci.yml parser matching MR files against patterns.

Used by --no-pipeline-ok: an MR file matching a job's changes pattern means a pipeline is
required and merge will not proceed without it. The check is one-sided: simple if expressions
are evaluated for MR pipelines and include: local files are read from the same head, while
workflow, unknown conditions, and cross-project includes are reported as unverified.
"""

from __future__ import annotations

import subprocess

import pytest

from devflowctl import cirules, vcs

SITE_CI = """\
# Задания MR идут по changes, задания master - по ветке.
stages:
  - lint
  - build

default:
  retry:
    max: 2
    when: runner_system_failure

code-lint:
  stage: lint
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
      changes:
        - "app/**/*"
        - "tools/**/*"   # скрипты сборки
        - ".gitlab-ci.yml"
  before_script:
    - pip install --quiet pytest-cov
        --index-url https://git.example.com/api/v4/projects/210/packages/pypi/simple
  script:
    - >
      code-lint app --baseline .lint-baseline
      --enable code/unused-method

Latest to S3:
  stage: build
  rules:
    - if: '$CI_COMMIT_BRANCH == "master"'
  script:
    - |
      changes: это текст скрипта, а не ключ
      echo "it's # не комментарий"

Compile on Element:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
      changes: ["app/**/*", "tests/e2e/**/*", ".gitlab-ci.yml"]
    - if: '$CI_PIPELINE_SOURCE == "web"'
      when: manual
      allow_failure: true
  script:
    - ': "${ELEMENT_CLIENT_ID:?переменная не задана}"'
"""


def test_the_site_file_gives_the_changes_of_every_job():
    rules = cirules.changes_rules(cirules.parse(SITE_CI))

    assert [(item["job"], item["pattern"]) for item in rules.patterns] == [
        ("code-lint", "app/**/*"),
        ("code-lint", "tools/**/*"),
        ("code-lint", ".gitlab-ci.yml"),
        ("Compile on Element", "app/**/*"),
        ("Compile on Element", "tests/e2e/**/*"),
        ("Compile on Element", ".gitlab-ci.yml"),
    ]
    assert rules.patterns[0]["if"] == '$CI_PIPELINE_SOURCE == "merge_request_event"'
    assert rules.jobs == ["code-lint", "Compile on Element"]
    # Block scalar lines are script text, so "changes:" inside them is not a rule. Rules
    # $CI_COMMIT_BRANCH == "master" and $CI_PIPELINE_SOURCE == "web" evaluate to false in an MR
    # pipeline, with no caveats about rules without changes.
    assert rules.unchecked == []
    assert rules.incomplete == []
    assert [(job, len(plan)) for job, plan in rules.plans] == [
        ("code-lint", 1), ("Latest to S3", 0), ("Compile on Element", 1),
    ]


def test_files_of_mr_584_fall_under_no_pattern_and_code_does():
    rules = cirules.changes_rules(cirules.parse(SITE_CI))

    assert cirules.matches(rules.patterns, ["CLAUDE.md"]) == []
    found = cirules.matches(rules.patterns, ["README.md", "app/webapp/module.py"])
    assert [(item["file"], item["job"]) for item in found] == [
        ("app/webapp/module.py", "code-lint"),
        ("app/webapp/module.py", "Compile on Element"),
    ]
    words = cirules.demand_words({"matches": found, "matches-total": len(found)})
    assert words.startswith(
        "конвейер должен быть: файл app/webapp/module.py попадает под changes задания "
        "code-lint (шаблон \"app/**/*\")"
    )
    assert words.endswith("совпадений всего 2")


def test_anchors_merge_keys_and_extends_bring_the_rules_of_templates():
    text = """\
.mr: &mr
  rules:
    - if: $CI_MERGE_REQUEST_IID
      changes: [docs/**/*.md]
job:
  <<: *mr
  script: [build]
child:
  extends: [.base, .override]
  script: [build]
.base:
  rules:
    - changes: ["base/*"]
.override:
  rules:
    - changes:
        paths: ["src/*.py"]
        compare_to: refs/heads/main
variables-job:
  rules:
    - changes: ["$DIR/**/*"]
"""
    rules = cirules.changes_rules(cirules.parse(text))

    assert [(item["job"], item["pattern"]) for item in rules.patterns] == [("job", "docs/**/*.md")]
    # The last parent in extends wins; comparisons against another ref and variables are not
    # evaluated.
    assert "changes с compare_to (child (refs/heads/main))" in rules.unchecked
    assert "шаблоны с переменными (variables-job: $DIR/**/*)" in rules.unchecked
    assert rules.incomplete == []


def test_rules_the_parser_cannot_open_make_the_check_incomplete():
    text = """\
include: ci/common.yml
workflow:
  rules:
    - if: $CI_MERGE_REQUEST_IID
lint:
  rules:
    - !reference [.mr, rules]
build:
  extends: .missing
test:
  only: [merge_requests]
plain:
  script: [echo]
"""
    rules = cirules.changes_rules(cirules.parse(text))

    assert rules.incomplete == [
        "lint: правило задано тегом !reference",
        "build: шаблон .missing из extends не в этом файле",
    ]
    # A workflow rule with $CI_MERGE_REQUEST_IID evaluates to true in an MR pipeline: a pipeline
    # is triggered, with no workflow caveat.
    assert rules.workflow == {"creates": True, "rule": "if: $CI_MERGE_REQUEST_IID"}
    assert rules.unchecked == [
        "include (подключаемые файлы не читались)",
        "задания без rules (plain)",
        "only/except (test)",
    ]


@pytest.mark.parametrize(
    "text",
    [
        "job:\n  rules:\n   - if: x\n  - bad\n",
        "key: 'не закрыта\n",
        "job: [a, b\n",
        "list:\n  - a\nplain text without key\n",
    ],
)
def test_a_file_outside_the_subset_is_a_parse_error(text):
    with pytest.raises(cirules.ParseError):
        cirules.changes_rules(cirules.parse(text))


@pytest.mark.parametrize(
    "pattern, path, expected",
    [
        ("app/**/*", "app/module.py", True),
        ("app/**/*", "app/a/b/c.py", True),
        ("app/**/*", "app", False),
        # "**" as a partial path segment behaves like "*": it does not cross "/".
        ("app/**", "app/a/b", False),
        ("app/**", "app/a", True),
        ("*.md", "docs/a.md", False),
        ("**/*.md", "a.md", True),
        ("**/*.md", "docs/deep/a.md", True),
        ("*.{md,txt}", "a.txt", True),
        ("*.{md,txt}", "a.py", False),
        ("docs/{a,b/{c,d}}.md", "docs/b/d.md", True),
        ("[!a]*.py", "b.py", True),
        ("[!a]*.py", "a.py", False),
        ("?.py", "ab.py", False),
        ("*", ".gitlab-ci.yml", True),
        ("a\\*b", "a*b", True),
        ("a\\*b", "axb", False),
        (".gitlab-ci.yml", ".gitlab-ci.yml", True),
        (".gitlab-ci.yml", "x.gitlab-ci.yml", False),
    ],
)
def test_patterns_match_as_gitlab_matches_them(pattern, path, expected):
    """File.fnmatch? with FNM_PATHNAME, FNM_DOTMATCH, and FNM_EXTGLOB - matching GitLab's changes
    evaluation.
    """
    assert bool(cirules.compile_pattern(pattern).match(path)) is expected


# -- head check on real git -----------------------------------------------------


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, stdin=subprocess.DEVNULL)


@pytest.fixture
def work(tmp_path):
    origin = tmp_path / "origin.git"
    tree = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "master", str(origin)], check=True, stdin=subprocess.DEVNULL, capture_output=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(tree)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    git(tree, "config", "user.email", "test@example.test")
    git(tree, "config", "user.name", "Тест")
    (tree / "old").mkdir()
    (tree / "old" / "раздел.md").write_text("текст\n", encoding="utf-8")
    git(tree, "add", ".")
    git(tree, "commit", "-qm", "начало")
    git(tree, "push", "-q", "-u", "origin", "master")
    git(tree, "checkout", "-qb", "chore/заметки")
    return tree


def test_a_head_without_the_ci_file_is_not_checked(work):
    (work / "новое.md").write_text("текст\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    head = vcs.local_sha(work, "HEAD")

    report = cirules.check(str(work), head, "master")

    assert report == {"checked": False, "reason": f"у головы {head[:8]} нет .gitlab-ci.yml"}


def test_a_renamed_file_is_checked_by_both_paths(work):
    """GitLab also checks the previous path of a renamed file: moving a file out of a watched
    directory requires a pipeline just like editing inside it.
    """
    (work / ".gitlab-ci.yml").write_text(
        "docs:\n  rules:\n    - changes: [\"old/**/*\"]\n  script: [build]\n", encoding="utf-8"
    )
    git(work, "add", ".")
    git(work, "commit", "-qm", "CI")
    git(work, "push", "-q", "origin", "HEAD:master")
    git(work, "fetch", "-q", "origin")
    (work / "new").mkdir()
    git(work, "mv", "old/раздел.md", "new/раздел.md")
    git(work, "commit", "-qm", "перенос")
    head = vcs.local_sha(work, "HEAD")

    report = cirules.check(str(work), head, "master")

    assert report["checked"] is True
    assert sorted(report["files"]) == ["new/раздел.md", "old/раздел.md"]
    assert [item["file"] for item in report["matches"]] == ["old/раздел.md"]


def test_a_head_missing_from_the_repo_is_named(work):
    report = cirules.check(str(work), "0" * 40, "master")
    assert report["checked"] is False and "git fetch origin" in report["reason"]


def ci_head(work, ci: str, *, extra=None, path="old/раздел.md") -> str:
    """CI config (and extra files) live on master, with the branch modifying path on top."""
    (work / ".gitlab-ci.yml").write_text(ci, encoding="utf-8")
    for name, text in (extra or {}).items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text, encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "CI")
    git(work, "push", "-q", "origin", "HEAD:master")
    git(work, "fetch", "-q", "origin")
    (work / path).parent.mkdir(parents=True, exist_ok=True)
    (work / path).write_text("правка\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "правка")
    return vcs.local_sha(work, "HEAD")


MASTER_BUILD = (
    "master-build:\n"
    "  rules:\n"
    "    - if: '$CI_COMMIT_BRANCH == \"master\"'\n"
    "      changes: [\"old/**/*\"]\n"
    "  script: [build]\n"
)


def test_a_rule_false_in_an_mr_pipeline_does_not_demand_a_pipeline(work):
    """A $CI_COMMIT_BRANCH == "master" rule with changes previously caused a false --no-pipeline-ok
    rejection, even though $CI_COMMIT_BRANCH is unset in MR pipelines and the rule does not
    match.
    """
    head = ci_head(work, MASTER_BUILD)

    report = cirules.check(str(work), head, "master", source="chore/заметки")

    assert report["checked"] is True, report
    assert report["matches"] == [] and cirules.demand_words(report) == ""
    assert report["jobs"] == [] and report["patterns"] == 0
    assert "unchecked" not in report


def test_the_refusal_names_first_the_rule_that_surely_runs_in_an_mr(work):
    """Matching a rule guaranteed to run in an MR pipeline is reported as the primary failure,
    while a rule with an unevaluated condition is reported with a caveat.
    """
    head = ci_head(
        work,
        "deploy:\n"
        "  rules:\n"
        "    - if: '$DEPLOY == \"yes\"'\n"
        "      changes: [\"old/**/*\"]\n"
        "  script: [deploy]\n"
        + MASTER_BUILD
        + "mr-lint:\n"
        "  rules:\n"
        "    - if: '$CI_PIPELINE_SOURCE == \"merge_request_event\"'\n"
        "      changes: [\"old/**/*\"]\n"
        "  script: [lint]\n",
    )

    report = cirules.check(str(work), head, "master")

    assert [item["job"] for item in report["matches"]] == ["mr-lint", "deploy"]
    assert [item["certain"] for item in report["matches"]] == [True, False]
    words = cirules.demand_words(report)
    assert "задания mr-lint" in words and "не вычислил" not in words
    only_guess = {**report, "matches": report["matches"][1:], "matches-total": 1}
    assert (
        "условие правила if: $DEPLOY == \"yes\" инструмент не вычислил (переменная $DEPLOY "
        "инструменту не известна)"
    ) in cirules.demand_words(only_guess)


# -- if conditions in MR pipelines -----------------------------------------------


@pytest.mark.parametrize(
    "condition, expected",
    [
        ('$CI_PIPELINE_SOURCE == "merge_request_event"', True),
        ("$CI_PIPELINE_SOURCE == 'merge_request_event'", True),
        ('$CI_PIPELINE_SOURCE == "push"', False),
        ('$CI_PIPELINE_SOURCE != "web"', True),
        ("$CI_MERGE_REQUEST_IID", True),
        ("$CI_MERGE_REQUEST_ID", True),
        ("$CI_COMMIT_BRANCH", False),
        ('$CI_COMMIT_BRANCH == "master"', False),
        ("$CI_COMMIT_TAG", False),
        ("$CI_COMMIT_TAG == null", True),
        # The default branch is unknown yet defined: an unset $CI_COMMIT_BRANCH is not equal to
        # it.
        ("$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH", False),
        ('$CI_MERGE_REQUEST_TARGET_BRANCH_NAME == "master"', True),
        ('"master" == $CI_MERGE_REQUEST_TARGET_BRANCH_NAME', True),
        ('$CI_MERGE_REQUEST_TARGET_BRANCH_NAME =~ /^release\\//', False),
        ("$CI_MERGE_REQUEST_SOURCE_BRANCH_NAME =~ /^chore\\//", True),
        ("$CI_MERGE_REQUEST_SOURCE_BRANCH_NAME !~ /^CHORE/i", False),
        ('$CI_COMMIT_REF_NAME == "chore/заметки"', True),
        # && binds tighter than ||, and parentheses override precedence.
        ('$CI_COMMIT_BRANCH || $CI_PIPELINE_SOURCE == "merge_request_event" && $CI_MERGE_REQUEST_IID', True),
        ('($CI_COMMIT_BRANCH || $CI_MERGE_REQUEST_IID) && $CI_COMMIT_TAG', False),
        # An unknown clause does not block evaluation if the other side determines the
        # expression.
        ('$DEPLOY == "yes" && $CI_COMMIT_BRANCH', False),
        ('$DEPLOY =~ $PATTERN || $CI_MERGE_REQUEST_IID', True),
        ('$DEPLOY == "yes"', None),
        ('$DEPLOY == "yes" || $CI_COMMIT_BRANCH', None),
        ('$CI_MERGE_REQUEST_EVENT_TYPE == "merge_train"', None),
        ("$CI_MERGE_REQUEST_EVENT_TYPE != null", True),
        ("$CI_MERGE_REQUEST_LABELS =~ /ci/", None),
        ('${CI_COMMIT_BRANCH} == "master"', None),
        ('$A == "a" == "b"', None),
        ("$CI_COMMIT_BRANCH == 'master' && (", None),
        ("$CI_MERGE_REQUEST_SOURCE_BRANCH_NAME =~ /^chore/U", None),
        # GitLab evaluates nested quantifiers with RE2, whereas Python's re would backtrack
        # endlessly.
        ("$CI_MERGE_REQUEST_SOURCE_BRANCH_NAME =~ /^(\\w+\\/?)+$/", None),
        ("$CI_MERGE_REQUEST_SOURCE_BRANCH_NAME =~ /^(chore|fix)\\/.*$/", True),
    ],
)
def test_conditions_are_evaluated_for_an_mr_pipeline(condition, expected):
    variables = cirules.mr_variables(source="chore/заметки", target="master")
    truth, doubt = cirules.evaluate(condition, variables)
    assert truth is expected, doubt
    assert bool(doubt) is (expected is None)


def rules_of(text):
    return cirules.changes_rules(cirules.parse(text))


def test_the_first_rule_that_fires_decides_and_when_never_excludes_the_job():
    """Rules are evaluated in order: a never rule that is true in an MR pipeline excludes the job,
    so its changes patterns no longer require a pipeline.
    """
    text = """\
branch-only:
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
      when: never
    - changes: ["docs/**/*"]
docs-skipped:
  rules:
    - changes: ["docs/**/*"]
      when: never
    - if: $CI_MERGE_REQUEST_IID
      changes: ["**/*"]
"""
    rules = rules_of(text)

    # Rules after an unconditional MR-pipeline never are unreachable and omitted from the list.
    assert rules.jobs == ["docs-skipped"]
    assert cirules.demands(rules, ["docs/раздел.md"]) == []
    found = cirules.demands(rules, ["src/модуль.py"])
    assert [(item["job"], item["file"], item["certain"]) for item in found] == [
        ("docs-skipped", "src/модуль.py", True)
    ]


def test_a_job_that_runs_in_every_mr_pipeline_demands_one_without_changes():
    """A job guaranteed to run in an MR pipeline requires one for any changed files: the changes
    rule did not match, and the next rule is an unconditional when: manual.
    """
    text = """\
build:
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
      changes: ["src/**/*"]
    - when: manual
"""
    found = cirules.demands(rules_of(text), ["CLAUDE.md"])

    assert found == [{
        "file": "", "job": "build", "pattern": "", "if": "", "certain": True, "always": True,
    }]
    assert cirules.demand_words({"matches": found}) == (
        "конвейер должен быть: задание build идет в каждом конвейере MR (правило без условий)"
    )


def test_an_undecided_rule_stays_a_caveat_or_a_refusal_with_its_condition():
    """An unevaluated condition behaves as before: without changes it is a caveat, with a matching
    changes it fails with a caveat, and on never it makes all subsequent rules uncertain.
    """
    text = """\
deploy:
  rules:
    - if: $DEPLOY
lint:
  rules:
    - if: $SKIP_LINT
      when: never
    - changes: ["src/**/*"]
"""
    rules = rules_of(text)

    assert rules.unchecked == ["rules с if без changes (deploy)"]
    found = cirules.demands(rules, ["src/модуль.py"])
    assert [(item["job"], item["certain"]) for item in found] == [("lint", False)]
    assert "when: never, которое инструмент не решил" in found[0]["doubt"]
    assert "$SKIP_LINT" in cirules.demand_words({"matches": found})
    assert cirules.demands(rules, ["docs/a.md"]) == []


# -- include: local and ci_config_path ------------------------------------------


INCLUDING = """\
include:
  - local: /ci/lint.yml
  - "ci/jobs/*.yml"
  - project: utilites/ci-templates
    file: [python.yml, docker.yml]
  - remote: https://example.test/ci.yml
  - template: Security/SAST.gitlab-ci.yml
  - local: ci/master-only.yml
    rules:
      - if: $CI_COMMIT_BRANCH == "master"
lint:
  script: [lint]
"""


def test_local_includes_are_read_from_the_head_and_merged(work):
    """Included jobs are checked like local ones, merging their rules with overrides from the host
    file. Wildcard paths expand against head files, includes with false MR-pipeline
    conditions are skipped (no ci/master-only.yml exists and no failure is raised), and
    remote project files, URLs, and templates remain caveats.
    """
    head = ci_head(
        work,
        INCLUDING,
        extra={
            "ci/lint.yml": (
                "lint:\n  rules:\n    - if: $CI_MERGE_REQUEST_IID\n      changes: [\"src/**/*\"]\n"
            ),
            "ci/jobs/docs.yml": "docs:\n  rules:\n    - changes: [\"old/**/*\"]\n  script: [docs]\n",
            "ci/jobs/nested.yml": "include: ci/deep.yml\n",
            "ci/deep.yml": "deep:\n  rules:\n    - changes: [\"deep/**/*\"]\n  script: [deep]\n",
        },
    )

    report = cirules.check(str(work), head, "master")

    assert report["checked"] is True, report
    assert report["includes"] == ["ci/lint.yml", "ci/jobs/docs.yml", "ci/jobs/nested.yml", "ci/deep.yml"]
    assert report["jobs"] == ["lint", "docs", "deep"]
    assert [(item["job"], item["file"]) for item in report["matches"]] == [("docs", "old/раздел.md")]
    assert report["unchecked"] == [
        "include project (utilites/ci-templates: python.yml, docker.yml)",
        "include remote (https://example.test/ci.yml)",
        "include template (Security/SAST.gitlab-ci.yml)",
    ]


def test_a_missing_local_include_makes_the_check_incomplete(work):
    head = ci_head(work, "include: ci/нет.yml\nlint:\n  script: [lint]\n")

    report = cirules.check(str(work), head, "master")

    assert report["checked"] is False
    assert report["reason"] == (
        f"подключаемые файлы не прочитаны: include ci/нет.yml: у головы {head[:8]} нет ci/нет.yml"
    )
    assert "подключаемые файлы не прочитаны" in cirules.unchecked_words(report)


def test_an_include_with_an_undecided_condition_is_a_caveat(work):
    head = ci_head(
        work,
        "include:\n  - local: ci/opt.yml\n    rules:\n      - if: $USE_OPT\nlint:\n  script: [lint]\n",
        extra={"ci/opt.yml": "opt:\n  rules:\n    - changes: [\"old/**/*\"]\n"},
    )

    report = cirules.check(str(work), head, "master")

    assert report["checked"] is True and report["matches"] == []
    assert report["unchecked"][0].startswith("include local с rules, которые инструмент не решил (ci/opt.yml")


@pytest.mark.parametrize(
    "value, path, refused",
    [
        (None, ".gitlab-ci.yml", ""),
        ("", ".gitlab-ci.yml", ""),
        ("ci/pipeline.yml", "ci/pipeline.yml", ""),
        ("/ci/pipeline.yml", "ci/pipeline.yml", ""),
        (".gitlab-ci.yml@utilites/ci-templates", "", "в другом проекте"),
        ("ci.yml@utilites/ci:main", "", "в другом проекте"),
        ("https://example.test/ci.yml", "", "по адресу"),
    ],
)
def test_the_config_path_of_the_project_is_where_the_rules_are(value, path, refused):
    found, error = cirules.config_location(value)
    assert found == path
    assert (refused in error) if refused else error == ""


def test_the_check_reads_the_file_that_ci_config_path_names(work):
    """Project ci_config_path takes precedence over .gitlab-ci.yml: both exist at head, and the
    configured file is used.
    """
    head = ci_head(
        work,
        "lint:\n  script: [lint]\n",
        extra={"ci/pipeline.yml": "docs:\n  rules:\n    - changes: [\"old/**/*\"]\n  script: [docs]\n"},
    )

    report = cirules.check(str(work), head, "master", ci_config_path="ci/pipeline.yml")
    assert report["config"] == f"ci/pipeline.yml головы {head[:8]}"
    assert [item["job"] for item in report["matches"]] == ["docs"]

    default = cirules.check(str(work), head, "master", ci_config_path="")
    assert default["matches"] == [] and default["config"].startswith(".gitlab-ci.yml")

    elsewhere = cirules.check(str(work), head, "master", ci_config_path="ci.yml@group/ci")
    assert elsewhere["checked"] is False and "в другом проекте" in elsewhere["reason"]

    unread = cirules.check(str(work), head, "master", ci_config_error="HTTP 403")
    assert unread["unchecked"][0] == "ci_config_path проекта (не прочитан: HTTP 403; сверен .gitlab-ci.yml)"


@pytest.mark.parametrize(
    "include, extra, reason",
    [
        ("include: ci/notes.txt\n", {"ci/notes.txt": "текст\n"}, "include ci/notes.txt: не .yml и не .yaml"),
        ("include:\n  - local: ''\n", {}, "include в .gitlab-ci.yml: local без пути"),
        ("include: 'ci/*.yml'\n", {}, "include ci/*.yml: файлов под путем у головы нет"),
    ],
)
def test_an_include_gitlab_would_refuse_makes_the_check_incomplete(work, include, extra, reason):
    head = ci_head(work, include + "lint:\n  script: [lint]\n", extra=extra)

    report = cirules.check(str(work), head, "master")

    assert report["checked"] is False and reason in report["reason"], report


def test_a_broken_included_file_is_named_in_the_parse_error(work):
    head = ci_head(work, "include: ci/lint.yml\n", extra={"ci/lint.yml": "lint: [a, b\n"})

    report = cirules.check(str(work), head, "master")

    assert report["checked"] is False
    assert report["reason"].startswith(f"конфигурация CI головы {head[:8]} не разобрана: ci/lint.yml: строка 1")
    assert report["files"] == ["old/раздел.md"]


# -- workflow, exists, and include changes ---------------------------------------
#
# A job that runs in every MR pipeline requires a pipeline at head, provided workflow rules
# actually create one. Previously, workflow rules were not evaluated and only noted as caveats,
# and include with changes/exists or job rules with exists remained unresolved.

ALWAYS_BUILD = "build:\n  rules:\n    - when: always\n  script: [build]\n"


def test_workflow_that_starts_no_mr_pipeline_lifts_the_demand(work):
    """Workflow rules do not trigger an MR pipeline, so an unconditional job requires no pipeline:
    none will run at head regardless of how many jobs run in every MR pipeline.
    """
    head = ci_head(
        work,
        "workflow:\n"
        "  rules:\n"
        "    - if: $CI_PIPELINE_SOURCE == \"merge_request_event\"\n"
        "      when: never\n"
        "    - when: always\n"
        + ALWAYS_BUILD,
    )

    report = cirules.check(str(work), head, "master", source="chore/заметки")

    assert report["workflow"] == {
        "creates": False, "rule": "if: $CI_PIPELINE_SOURCE == \"merge_request_event\", when: never",
    }
    assert report["matches"] == [] and cirules.demand_words(report) == ""
    assert cirules.passed_words(report).startswith(
        "правила workflow конвейер MR не заводят (if: $CI_PIPELINE_SOURCE == "
        "\"merge_request_event\", when: never)"
    )
    assert not any("workflow" in words for words in report.get("unchecked") or [])


def test_workflow_without_a_rule_that_fires_starts_no_pipeline(work):
    """If no workflow rule matches, GitLab does not create a pipeline."""
    head = ci_head(
        work, "workflow:\n  rules:\n    - if: $CI_COMMIT_BRANCH == \"master\"\n" + ALWAYS_BUILD
    )

    report = cirules.check(str(work), head, "master")

    assert report["workflow"] == {"creates": False, "rule": "ни одно правило не сработало"}
    assert report["matches"] == []


def test_workflow_that_starts_mr_pipelines_keeps_the_demand_certain(work):
    head = ci_head(
        work,
        "workflow:\n"
        "  rules:\n"
        "    - if: $CI_PIPELINE_SOURCE == \"merge_request_event\"\n"
        "    - if: $CI_COMMIT_BRANCH == \"master\"\n"
        + ALWAYS_BUILD,
    )

    report = cirules.check(str(work), head, "master")

    assert report["workflow"]["creates"] is True
    assert [(item["job"], item["certain"]) for item in report["matches"]] == [("build", True)]
    assert cirules.demand_words(report) == (
        "конвейер должен быть: задание build идет в каждом конвейере MR (правило без условий)"
    )
    assert not any("workflow" in words for words in report.get("unchecked") or [])


def test_undecided_workflow_makes_every_refusal_name_it(work):
    """An unresolved workflow rule might not trigger an MR pipeline: the check still fails, but
    with a caveat naming the rule instead of a guaranteed failure.
    """
    head = ci_head(work, "workflow:\n  rules:\n    - if: $RUN_PIPELINES\n" + ALWAYS_BUILD)

    report = cirules.check(str(work), head, "master")

    assert report["workflow"]["creates"] is None
    assert [(item["job"], item["certain"]) for item in report["matches"]] == [("build", False)]
    words = cirules.demand_words(report)
    assert words.startswith(
        "конвейер должен быть: задание build идет в каждом конвейере MR (правило без условий; "
        "правила workflow инструмент не решил (if: $RUN_PIPELINES – переменная $RUN_PIPELINES"
    ), words
    assert report["unchecked"][0].startswith(
        "workflow (правила создания конвейера инструмент не решил: if: $RUN_PIPELINES"
    )


@pytest.mark.parametrize(
    "path, creates, jobs",
    [("docs/глава.md", False, []), ("src/модуль.py", True, ["build"])],
)
def test_workflow_changes_are_matched_against_the_files_of_the_mr(work, path, creates, jobs):
    """changes in a workflow rule are matched against MR files: editing docs does not trigger a
    pipeline, while editing code does.
    """
    workflow = (
        "workflow:\n"
        "  rules:\n"
        "    - changes: [\"docs/**/*\"]\n"
        "      when: never\n"
        "    - when: always\n"
    )
    head = ci_head(work, workflow + ALWAYS_BUILD, path=path)

    report = cirules.check(str(work), head, "master")

    assert report["workflow"]["creates"] is creates
    assert [item["job"] for item in report["matches"]] == jobs


def test_include_rules_with_changes_and_exists_are_decided(work):
    """include with changes is loaded when an MR file matches the pattern, and include with exists
    when a matching file exists at head; previously both were caveats.
    """
    head = ci_head(
        work,
        "include:\n"
        "  - local: ci/docs.yml\n"
        "    rules:\n"
        "      - changes: [\"old/**/*\"]\n"
        "  - local: ci/node.yml\n"
        "    rules:\n"
        "      - exists: [package.json]\n"
        "  - local: ci/python.yml\n"
        "    rules:\n"
        "      - exists: [\"**/pyproject.toml\"]\n"
        "lint:\n  script: [lint]\n",
        extra={
            "ci/docs.yml": "docs:\n  rules:\n    - changes: [\"old/**/*\"]\n  script: [docs]\n",
            "ci/node.yml": "node:\n  rules:\n    - when: always\n  script: [npm]\n",
            "ci/python.yml": "python:\n  rules:\n    - when: always\n  script: [pytest]\n",
            "tools/pyproject.toml": "[project]\nname = \"инструмент\"\n",
        },
    )

    report = cirules.check(str(work), head, "master")

    assert report["checked"] is True, report
    # package.json is absent at head: ci/node.yml is not included and the node job does not
    # exist.
    assert report["includes"] == ["ci/docs.yml", "ci/python.yml"]
    assert sorted(item["job"] for item in report["matches"]) == ["docs", "python"]
    assert not any("include local с rules" in words for words in report.get("unchecked") or [])


def test_exists_in_the_rules_of_a_job_is_checked_against_the_head(work):
    """exists in a job rule: if the file exists at head the job runs in every MR pipeline;
    otherwise the rule does not match and raises no caveat.
    """
    head = ci_head(
        work,
        "docker-image:\n  rules:\n    - exists: [Dockerfile]\n  script: [docker]\n"
        "node:\n  rules:\n    - exists: [package.json]\n  script: [npm]\n",
        extra={"Dockerfile": "FROM python:3.12\n"},
    )

    report = cirules.check(str(work), head, "master")

    assert [(item["job"], item["certain"]) for item in report["matches"]] == [
        ("docker-image", True)
    ]
    assert cirules.demand_words(report) == (
        "конвейер должен быть: задание docker-image идет в каждом конвейере MR (правило "
        "exists – файл у головы есть)"
    )
    assert not any("node" in words for words in report.get("unchecked") or [])


def test_exists_of_another_project_stays_undecided():
    """exists with project inspects another repository, which is invisible to the checker and
    remains uncertain.
    """
    facts = cirules.Facts(files=["a.md"], tree=lambda: (["Dockerfile"], ""))
    truth, why = cirules.exists_truth({"paths": ["Dockerfile"], "project": "group/other"}, facts)
    assert truth is None and "в другом проекте" in why
    assert cirules.exists_truth(["Docker*"], facts) == (True, "")
    assert cirules.exists_truth(["$DOCKERFILE"], facts)[0] is None
    assert cirules.exists_truth(["Dockerfile"], None)[0] is None
    assert cirules.changes_truth({"paths": ["a.md"], "compare_to": "main"}, facts)[0] is None
    assert cirules.changes_truth(["*.md"], facts) == (True, "")
    assert cirules.changes_truth(["*.md"], cirules.Facts())[0] is None

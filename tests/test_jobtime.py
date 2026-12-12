"""Job time breakdown: parsing CI traces by sections and commands and summarizing samples.

Verifies core trace-analysis invariants offline from raw trace text: sections use section
markers on any runner, commands use 19.x runner line timestamps only, a command ends no later
than its enclosing section, and sample summaries aggregate by median.
"""

from __future__ import annotations

from devflowctl import jobtime

from fixtures import TRACE_STAMPED, TRACE_UNSTAMPED

STAMPED = TRACE_STAMPED.decode("utf-8")
UNSTAMPED = TRACE_UNSTAMPED.decode("utf-8")


def seconds_of(timing: dict) -> dict:
    return {item["name"]: item["seconds"] for item in timing["sections"]}


def test_sections_are_timed_by_their_marks_on_any_runner():
    """Section markers are emitted by every runner, with or without per-line timestamps."""
    stamped = jobtime.trace_timing(STAMPED)
    assert [item["name"] for item in stamped["sections"]] == [
        "prepare_executor", "get_sources", "restore_cache", "step_script", "e2e", "archive_cache",
    ]
    assert seconds_of(stamped) == {
        "prepare_executor": 43, "get_sources": 18, "restore_cache": 80, "step_script": 416,
        "e2e": 398, "archive_cache": 130,
    }
    # Nested sections track their depth: their duration is included in step_script.
    assert {item["name"]: item["depth"] for item in stamped["sections"]}["e2e"] == 1

    plain = jobtime.trace_timing(UNSTAMPED)
    assert seconds_of(plain) == {"prepare_executor": 174, "get_sources": 9, "step_script": 1000}


def test_the_runner_is_named_with_its_version():
    assert jobtime.trace_timing(STAMPED)["runner"] == {"version": "19.2.1", "name": "runner-01.example.com"}
    assert jobtime.trace_timing(UNSTAMPED)["runner"] == {"version": "18.0.2", "name": "er236-dr18"}


def test_commands_are_timed_by_line_stamps_and_end_with_their_section():
    """A command runs until the next command or the end of its section: npx ends with the e2e
    section, and a hook in get_sources is not treated as a script command.
    """
    timing = jobtime.trace_timing(STAMPED)

    assert timing["stamped"] is True
    assert timing["commands-found"] == 3
    assert [(item["section"], item["seconds"]) for item in timing["commands"]] == [
        ("step_script", 17.3), ("step_script", 0.2), ("e2e", 397.5),
    ]
    assert timing["commands"][0]["command"] == "pip install --quiet pytest-cov"
    assert not any("каталог сборки" in item["command"] for item in timing["commands"])


def test_a_runner_without_line_stamps_says_commands_cannot_be_timed():
    """Runners like er236-dr* omit per-line timestamps - report that explicitly instead of
    guessing.
    """
    timing = jobtime.trace_timing(UNSTAMPED)

    assert timing["stamped"] is False
    assert timing["commands"] == [] and timing["commands-found"] == 2
    note = jobtime.unstamped_note(timing)
    assert "er236-dr18" in note and "18.0.2" in note and "не разложить" in note
    assert jobtime.unstamped_note(jobtime.trace_timing(STAMPED)) == ""


def test_a_secret_in_a_command_is_not_carried_into_the_report():
    commands = [item["command"] for item in jobtime.trace_timing(STAMPED)["commands"]]
    assert "export ADMIN_PASSWORD=***" in commands
    assert not any("s3cr3t" in command for command in commands)


def test_a_mark_cut_by_the_runner_in_the_middle_is_glued_back():
    """Runner 19.x wraps long lines at arbitrary points, including inside a section name."""
    text = (
        "2026-09-24T23:48:21.100000Z 00O section_sta\n"
        "2026-09-24T23:48:21.100100Z 00O+rt:1790293701:get_sou\n"
        "2026-09-24T23:48:21.100200Z 00O+rces\r\x1b[0KGetting source\n"
        "2026-09-24T23:48:39.000000Z 00O section_end:1790293719:get_sources\r\x1b[0K\n"
    )
    assert seconds_of(jobtime.trace_timing(text)) == {"get_sources": 18}


def test_an_unfinished_job_leaves_its_section_open():
    """A canceled job leaves step_script unclosed (no duration), and the last command ends at the
    final line timestamp.
    """
    text = STAMPED.split("2026-09-24T23:56:55.000000Z 01O section_end")[0]
    timing = jobtime.trace_timing(text)

    step = next(item for item in timing["sections"] if item["name"] == "step_script")
    assert step["open"] is True and step["seconds"] is None
    assert timing["commands"][-1]["seconds"] == 397.5


def test_the_job_is_described_in_one_line():
    card = {"id": 1593785, "name": "Compile on Element", "duration": 1209.4}
    words = jobtime.job_words(card, jobtime.trace_timing(STAMPED))
    assert words.startswith("джоба 1593785 \"Compile on Element\" – 1209.4 с")
    assert "runner-01.example.com (gitlab-runner 19.2.1)" in words
    # Sections sorted by descending duration; slowest commands first.
    assert "секции: step_script 416 с, e2e 398 с, archive_cache 130 с, restore_cache 80 с" in words
    assert "\"npx playwright test specs/smoke.spec.ts\" 397.5 с" in words


def test_the_summary_takes_medians_and_keeps_the_order_of_the_job():
    """Sample summary reports median and spread; a section absent from the first job (e.g. cache)
    is placed in execution order rather than at the end.
    """
    plain = jobtime.trace_timing(UNSTAMPED)
    stamped = jobtime.trace_timing(STAMPED)
    rows = [
        {"duration": 1275.8, "timing": plain},
        {"duration": 1209.4, "timing": stamped},
        {"duration": 1300.0, "timing": stamped},
    ]
    digest = jobtime.summary(rows)

    assert digest["jobs"] == 3
    assert digest["duration"] == {"median": 1275.8, "min": 1209.4, "max": 1300}
    assert [item["name"] for item in digest["sections"]] == [
        "prepare_executor", "get_sources", "restore_cache", "step_script", "e2e", "archive_cache",
    ]
    step = next(item for item in digest["sections"] if item["name"] == "step_script")
    assert step == {"name": "step_script", "count": 3, "median": 416, "min": 416, "max": 1000}
    cache = next(item for item in digest["sections"] if item["name"] == "restore_cache")
    assert cache["count"] == 2
    # Commands aggregate only jobs with line timestamps, sorted slowest first.
    assert (digest["stamped-jobs"], digest["unstamped-jobs"]) == (2, 1)
    assert digest["commands"][0]["command"] == "npx playwright test specs/smoke.spec.ts"
    assert digest["commands"][0]["count"] == 2 and digest["commands"][0]["median"] == 397.5
    assert {item["runner"]: item["jobs"] for item in digest["runners"]} == {
        "er236-dr18 (gitlab-runner 18.0.2)": 1, "runner-01.example.com (gitlab-runner 19.2.1)": 2,
    }
    words = jobtime.summary_words("Compile on Element", digest)
    assert "джоб в выборке: 3" in words and "медиана 1275.8 с" in words
    assert "по командам разложено джоб: 2 из 3" in words

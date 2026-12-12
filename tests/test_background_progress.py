"""Background runs flush progress to the output file incrementally instead of\\nbuffering until
exit.\\n\\nLong-running commands (e.g., `mr-create --from-step pipeline`,
`task-close`,\\n`target-push`) run as a real `python -m devflowctl` subprocess with stdout
and\\nstderr merged into one file against an HTTP GitLab stub. The stub keeps the\\npipeline
running until the test observes a polling line in the output file,\\nensuring output is not
buffered until completion.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SHA = "0a49e58751fa335d80bec7de6a798950b0ff4484"
PIPELINE = {
    "id": 175666,
    "sha": SHA,
    "ref": "refs/merge-requests/562/head",
    "source": "merge_request_event",
    "web_url": "http://git.example.com/pipelines/175666",
}
MR = {
    "iid": 562,
    "state": "opened",
    "title": "Доки: раздел о конвейерах",
    "source_branch": "chore/book",
    "target_branch": "master",
    "sha": SHA,
    "detailed_merge_status": "mergeable",
    "draft": False,
    "web_url": "http://git.example.com/merge_requests/562",
}


class GitLab(ThreadingHTTPServer):
    """Single-MR, single-pipeline GitLab stub: stays `running` until `release` is set."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Answer)
        self.release = threading.Event()

    def pipeline(self) -> dict:
        return {**PIPELINE, "status": "success" if self.release.is_set() else "running"}

    def jobs(self) -> list:
        if self.release.is_set():
            return [{"id": 1, "name": "test", "stage": "test", "status": "success", "duration": 40.0}]
        return [{"id": 1, "name": "test", "stage": "test", "status": "running", "duration": 12.0}]


class Answer(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - method name required by `BaseHTTPRequestHandler`
        path = urlsplit(self.path).path
        server = self.server
        if path.endswith("/merge_requests"):
            self._send(200, [{**MR, "head_pipeline": server.pipeline()}])
        elif path.endswith("/merge_requests/562"):
            self._send(200, {**MR, "head_pipeline": server.pipeline()})
        elif "/repository/branches/" in path:
            self._send(200, {"name": "chore/book", "commit": {"id": SHA}})
        elif path.endswith("/pipelines/175666/jobs"):
            self._send(200, server.jobs())
        elif path.endswith("/pipelines/175666"):
            self._send(200, server.pipeline())
        elif path.endswith("/pipelines"):
            self._send(200, [server.pipeline()])
        else:
            self._send(404, {"message": "404 Not Found"})

    def _send(self, status: int, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # suppress test output noise
        pass


def test_a_background_run_writes_the_wait_to_its_file_while_it_waits(tmp_path):
    server = GitLab()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    log = tmp_path / "run.log"
    env = {
        **os.environ,
        "GITLAB_TOKEN": "test-token",
        "DEVFLOWCTL_NO_PROXY": "1",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(ROOT / "src") + os.pathsep + os.environ.get("PYTHONPATH", ""),
    }
    env.pop("DEVFLOW_PROFILE", None)
    command = [
        sys.executable, "-m", "devflowctl", "mr-create", "--source", "chore/book",
        "--repo", str(tmp_path), "--project", "4242", "--target", "master",
        "--gitlab-base", base, "--profile", "example",
        "--from-step", "pipeline", "--apply", "--poll", "1", "--pipeline-timeout", "120",
    ]
    with open(log, "wb") as out:
        process = subprocess.Popen(command, stdout=out, stderr=subprocess.STDOUT, env=env, cwd=ROOT, stdin=subprocess.DEVNULL)
        try:
            seen = ""
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and process.poll() is None:
                seen = log.read_text(encoding="utf-8", errors="replace")
                if "опрос через" in seen:
                    break
                time.sleep(0.2)
            running = process.poll() is None
            seen = log.read_text(encoding="utf-8", errors="replace")
            assert "опрос через" in seen, seen
            assert running, "строка ожидания должна прийти, пока процесс ждёт"
            assert "конвейер 175666 у головы 0a49e587: running (джоба test 12 с)" in seen, seen
            server.release.set()
            process.wait(timeout=60)
        finally:
            if process.poll() is None:
                process.kill()
            server.shutdown()
    printed = log.read_text(encoding="utf-8", errors="replace")
    assert process.returncode == 0, printed
    assert "конвейер 175666 у головы 0a49e587: success" in printed, printed
    assert "pipeline ok       конвейер 175666 success" in printed, printed


# -- killed waiter after merge ----------------------------------------------\n\nTests a real subprocess killed mid-wait after merging an MR (e.g., via\n`taskkill /F` or a stop signal): the interrupted run must record the completed\n`merge` step in the report file (and print the merge and resume command when\nsignaled), and re-running the same command must wait for the `master` pipeline\nverdict without re-merging.

MERGED_SOURCE = "chore/book"
MR_590 = {
    "iid": 590,
    "title": "Доки: обновлены примеры конфигурации",
    "source_branch": MERGED_SOURCE,
    "target_branch": "master",
    "draft": False,
    "has_conflicts": False,
    "web_url": "http://git.example.com/merge_requests/590",
}


def git(path, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    , stdin=subprocess.DEVNULL, encoding="utf-8").stdout.strip()


def merged_work(tmp_path) -> tuple:
    """Origin repository where the branch is already merged into `master`, matching\\nGitLab's
    state after merge.\\n\\nThe merge commit exists in `origin` upfront because the process
    runs `git fetch`\\nimmediately after `PUT .../merge` returns.
    """
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "master", str(origin)], check=True, stdin=subprocess.DEVNULL, capture_output=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    git(work, "config", "user.email", "test@example.test")
    git(work, "config", "user.name", "Тест")
    (work / "README.md").write_text("заметки\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "начало")
    git(work, "push", "-q", "-u", "origin", "master")
    git(work, "checkout", "-qb", MERGED_SOURCE)
    (work / "кадры.md").write_text("кадры публики\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "кадры публики")
    git(work, "push", "-q", "-u", "origin", MERGED_SOURCE)
    head = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "-q", "master")
    git(work, "merge", "-q", "--no-ff", "-m", "слияние MR !590", MERGED_SOURCE)
    git(work, "push", "-q", "origin", "master")
    merge_commit = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "-q", MERGED_SOURCE)
    return work, head, merge_commit


class MergingGitLab(ThreadingHTTPServer):
    """GitLab stub for a single MR before and after merge; the `master` pipeline runs\\nuntil
    `release` is set.
    """

    daemon_threads = True

    def __init__(self, head: str, merge_commit: str):
        super().__init__(("127.0.0.1", 0), MergingAnswer)
        self.head = head
        self.merge_commit = merge_commit
        self.merged = threading.Event()
        self.release = threading.Event()

    def mr_pipeline(self) -> dict:
        return {
            "id": 176290, "sha": self.head, "status": "success", "source": "merge_request_event",
            "ref": "refs/merge-requests/590/head", "web_url": "http://git.example.com/pipelines/176290",
        }

    def master_pipeline(self) -> dict:
        return {
            "id": 176303, "sha": self.merge_commit, "ref": "master", "source": "push",
            "status": "success" if self.release.is_set() else "running",
            "web_url": "http://git.example.com/pipelines/176303",
        }

    def mr(self) -> dict:
        card = {**MR_590, "sha": self.head, "head_pipeline": self.mr_pipeline()}
        if self.merged.is_set():
            return {**card, "state": "merged", "merge_commit_sha": self.merge_commit,
                    "detailed_merge_status": "not_open"}
        return {**card, "state": "opened", "merge_commit_sha": None,
                "detailed_merge_status": "mergeable"}

    def master_jobs(self) -> list:
        status = "success" if self.release.is_set() else "running"
        return [{"id": 1600942, "name": "Docs to S3", "stage": "build", "status": status,
                 "duration": 316.0}]


class MergingAnswer(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - method name required by `BaseHTTPRequestHandler`
        split = urlsplit(self.path)
        path, query = split.path, parse_qs(split.query)
        server = self.server
        if path.endswith("/merge_requests"):
            self._send(200, [server.mr()])
        elif path.endswith("/merge_requests/590"):
            self._send(200, server.mr())
        elif "/repository/branches/" in path:
            self._send(200, {"name": MERGED_SOURCE, "commit": {"id": server.head}})
        elif path.endswith("/pipelines/176290/jobs"):
            self._send(200, [{"id": 1600900, "name": "code-lint", "stage": "lint",
                              "status": "success", "duration": 40.0}])
        elif path.endswith("/pipelines/176303/jobs"):
            self._send(200, server.master_jobs())
        elif path.endswith("/pipelines"):
            sha = (query.get("sha") or [""])[0]
            if sha == server.merge_commit:
                self._send(200, [server.master_pipeline()])
            elif sha == server.head:
                self._send(200, [server.mr_pipeline()])
            else:
                self._send(200, [])
        else:
            self._send(404, {"message": "404 Not Found"})

    def do_PUT(self):  # noqa: N802 - method name required by `BaseHTTPRequestHandler`
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if urlsplit(self.path).path.endswith("/merge_requests/590/merge"):
            self.server.merged.set()
            self._send(200, self.server.mr())
        else:
            self._send(404, {"message": "404 Not Found"})

    def _send(self, status: int, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # suppress test output noise
        pass


def _environment() -> dict:
    env = {
        **os.environ,
        "GITLAB_TOKEN": "test-token",
        "DEVFLOWCTL_NO_PROXY": "1",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(ROOT / "src") + os.pathsep + os.environ.get("PYTHONPATH", ""),
    }
    env.pop("DEVFLOW_PROFILE", None)
    return env


def _merge_command(work, base: str, *extra) -> list:
    return [
        sys.executable, "-m", "devflowctl", "mr-create", "--source", MERGED_SOURCE,
        "--repo", str(work), "--project", "4242", "--target", "master",
        "--gitlab-base", base, "--profile", "example", "--poll", "1", "--pipeline-timeout", "120",
        "--from-step", "merge", "--apply", "--merge", "--force", *extra,
    ]


def _wait_for(check, process, seconds: float = 60):
    """Poll until `check()` returns truthy; the process must remain alive throughout."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and process.poll() is None:
        if check():
            return True
        time.sleep(0.2)
    return check()


def _report(path):
    """Report file overwritten incrementally by the process; returns `None` while incomplete."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def test_a_killed_waiter_leaves_the_merge_and_the_continuation_that_reaches_the_verdict(tmp_path):
    work, head, merge_commit = merged_work(tmp_path)
    server = MergingGitLab(head, merge_commit)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    report = tmp_path / "report.json"
    log = tmp_path / "merge.log"
    try:
        with open(log, "wb") as out:
            process = subprocess.Popen(
                _merge_command(work, base, "--report", str(report)),
                stdout=out, stderr=subprocess.STDOUT, env=_environment(), cwd=ROOT,
             stdin=subprocess.DEVNULL)
            try:
                def waiting():
                    saved = _report(report) or {}
                    return "конвейер master 176303: running" in str(saved.get("waiting"))

                assert _wait_for(waiting, process), log.read_text(encoding="utf-8", errors="replace")
                assert process.poll() is None, "процесс должен ждать конвейер master"
                # Hard kill matching `taskkill /F` (`TerminateProcess` on Windows, `SIGKILL`
                # on\nPOSIX): the process cannot write any final output.
                process.kill()
                process.wait(timeout=30)
            finally:
                if process.poll() is None:
                    process.kill()
        printed = log.read_text(encoding="utf-8", errors="replace")
        assert process.returncode != 0, printed
        if sys.platform == "win32":
            # Matches the exit code of a `taskkill /F`-killed waiter (exit code 1).
            assert process.returncode == 1, printed
        short = merge_commit[:8]
        assert f"слито в master, merge-коммит {short}" in printed, printed
        assert "если прогон снимут, продолжить – devflowctl mr-create --source chore/book" in printed
        assert (
            "--from-step merge --apply --merge --force (MR !590 уже слит: второй раз шаг его не "
            "сольет, а дождется конвейера master)"
        ) in printed, printed
        # Process was killed - no summary or final outcome appears in output,
        # matching\nreal-world behavior.
        assert "итог:" not in printed, printed
        saved = _report(report)
        assert saved["complete"] is False and saved["running-step"] == "merge", saved
        assert saved["resume"].endswith("--from-step merge --apply --merge --force"), saved
        step = saved["steps"][-1]
        assert (step["step"], step["status"], step["merge-commit"]) == ("merge", "ok", merge_commit)
        assert step["post-check"]["reason"] == "не закончена: шаг ждет конвейер master после слияния"

        # Resuming with the same command does not re-merge the already-merged MR, and\ninstead
        # waits for the `master` pipeline and reports its verdict.
        again = tmp_path / "again.log"
        with open(again, "wb") as out:
            resumed = subprocess.Popen(
                _merge_command(work, base), stdout=out, stderr=subprocess.STDOUT,
                env=_environment(), cwd=ROOT,
             stdin=subprocess.DEVNULL)
            try:
                def resumed_waiting():
                    return "конвейер master 176303: running" in again.read_text(
                        encoding="utf-8", errors="replace"
                    )

                assert _wait_for(resumed_waiting, resumed), again.read_text(
                    encoding="utf-8", errors="replace"
                )
                server.release.set()
                resumed.wait(timeout=60)
            finally:
                if resumed.poll() is None:
                    resumed.kill()
        continued = again.read_text(encoding="utf-8", errors="replace")
        assert resumed.returncode == 0, continued
        assert "конвейер master 176303: success" in continued, continued
        assert f"merge    done     merge-коммит {short} в master; конвейер master 176303 success" in (
            continued
        ), continued
    finally:
        server.shutdown()


def test_a_soft_stop_prints_the_reason_and_the_continuation(tmp_path):
    """Graceful termination (`SIGTERM`, or `Ctrl+Break` on Windows) prints a summary\\nincluding
    the merge, stop reason, and resume command, then exits with code 1.
    """
    work, head, merge_commit = merged_work(tmp_path)
    server = MergingGitLab(head, merge_commit)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    report = tmp_path / "report.json"
    log = tmp_path / "merge.log"
    windows = sys.platform == "win32"
    try:
        with open(log, "wb") as out:
            process = subprocess.Popen(
                _merge_command(work, base, "--report", str(report)),
                stdout=out, stderr=subprocess.STDOUT, env=_environment(), cwd=ROOT,
                # `Ctrl+Break` is delivered only to the process's own process group.
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
             stdin=subprocess.DEVNULL)
            try:
                def waiting():
                    saved = _report(report) or {}
                    return "конвейер master 176303: running" in str(saved.get("waiting"))

                assert _wait_for(waiting, process), log.read_text(encoding="utf-8", errors="replace")
                process.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGTERM)
                process.wait(timeout=30)
            finally:
                if process.poll() is None:
                    process.kill()
        printed = log.read_text(encoding="utf-8", errors="replace")
        words = "Ctrl+Break" if windows else "сигнал SIGTERM"
        assert process.returncode == 1, printed
        assert f"итог: прогон снят ({words}) на шаге merge" in printed, printed
        assert f"проверка после слияния: ожидание конвейера master прервано ({words})" in printed
        assert (
            f"дальше: прогон снят ({words}) на шаге merge; продолжить – devflowctl mr-create "
            "--source chore/book"
        ) in printed, printed
        saved = _report(report)
        assert saved["complete"] is True and saved["interrupted"] == words, saved
    finally:
        server.shutdown()

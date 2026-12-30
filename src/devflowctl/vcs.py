"""Local git operations for task closing, where merge completion is verified locally via `git
merge-base --is-ancestor <branch> origin/master` rather than trusting GitLab's `state: merged`.

Two actions are intentionally NOT automated:
- Conflict resolution: shared files often contain sections from concurrent tasks that must all be preserved, so conflicts stop the procedure, list affected files, and leave the working tree conflicted for manual resolution.
- Branch switching: the directory may be another session's worktree with uncommitted edits that switching would clobber.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from .errors import ConfigError

# Exit codes for git merge-base --is-ancestor: 0 if ancestor, 1 if not, other (usually 128) on
# git error such as an unknown revision.
ANCESTOR_YES = 0
ANCESTOR_NO = 1

# Exit code reported when git is killed on timeout (timeout(1) convention); callers handle it
# like any other git failure.
TIMEOUT_CODE = 124

# By default (core.quotePath), git quotes non-ASCII filenames using octal escapes. Commands that
# list filenames (status, diff, merge-tree) disable quotePath so git emits raw UTF-8 bytes for
# run() to decode.
QUOTE_PATH_OFF = ("-c", "core.quotePath=false")


def _kill_tree(process):
    """Terminate the process along with its child processes.

    A plain kill only terminates git itself while children (e.g. git-remote-https or
    credential helpers) keep stdout/stderr pipes open and block reads indefinitely.
    """
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
    else:  # pragma: no cover - other OS branch
        process.kill()


def run(repo, *args, timeout: float = 120.0, strip: bool = True):
    """Run git in repo and return (returncode, stdout, stderr).

    Decodes output as UTF-8 with replacement to handle non-UTF-8 branch names or locale
    messages. Set strip=False when leading whitespace is significant (e.g. `status
    --porcelain` two-column status). Interactive prompts are disabled (closed stdin,
    GIT_TERMINAL_PROMPT=0, GCM_INTERACTIVE=never) so unattended runs fail fast instead of
    hanging.
    """
    try:
        proc = subprocess.Popen(
            ["git", "-C", str(repo), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
        )
    except FileNotFoundError as error:  # pragma: no cover - git not installed
        raise ConfigError("не найден git в PATH") from error
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - child process survived termination
            pass
        message = (
            f"git {' '.join(str(a) for a in args)} не уложился в {timeout:.0f} с "
            "и снят вместе с потомками (частая причина – ожидание учётных данных "
            "или недоступный сервер)"
        )
        return TIMEOUT_CODE, "", message
    out = out or ""
    err = err or ""
    return proc.returncode, (out.strip() if strip else out), err.strip()


def is_repo(repo) -> bool:
    """Return whether the directory is inside a git working tree."""
    if not Path(repo).is_dir():
        return False
    code, out, _ = run(repo, "rev-parse", "--is-inside-work-tree")
    return code == 0 and out == "true"


def current_branch(repo) -> str:
    """Return the current branch name, or "" when detached.

    Falls back to a second query for unborn branches, since `rev-parse HEAD` fails in an
    empty repository even when HEAD names a branch.
    """
    code, out, _ = run(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if code == 0 and out and out != "HEAD":
        return out
    code, out, _ = run(repo, "symbolic-ref", "--short", "--quiet", "HEAD")
    return out if code == 0 else ""


def find_branch_worktree(repo, branch: str) -> str:
    """Return the resolved path of an existing worktree checked out on `branch`, or "".

    Read-only: inspects `git worktree list --porcelain` and ignores bare or missing
    (prunable) entries. Since git allows at most one worktree per local branch, the match
    is unique when present.
    """
    name = (branch or "").strip()
    if not name or not Path(repo).is_dir():
        return ""
    code, out, _ = run(repo, *QUOTE_PATH_OFF, "worktree", "list", "--porcelain", strip=False)
    if code != 0 or not out:
        return ""
    target_ref = f"refs/heads/{name}"
    wt_path = ""
    wt_branch = ""
    is_bare = False

    def match() -> str:
        if wt_path and not is_bare and wt_branch == target_ref:
            candidate = Path(wt_path)
            if candidate.is_dir():
                return str(candidate.resolve())
        return ""

    for raw in out.splitlines():
        line = raw.strip()
        if not line:
            found = match()
            if found:
                return found
            wt_path = ""
            wt_branch = ""
            is_bare = False
            continue
        if line.startswith("worktree "):
            wt_path = line[len("worktree "):].strip()
        elif line.startswith("branch "):
            wt_branch = line[len("branch "):].strip()
        elif line == "bare":
            is_bare = True
    return match()


def local_sha(repo, ref: str) -> str:
    """Return the SHA of a local ref, or "" if it does not exist."""
    code, out, _ = run(repo, "rev-parse", "--verify", "--quiet", ref)
    return out if code == 0 else ""


def remote_sha(repo, branch: str, remote: str = "origin") -> str:
    """Return the remote branch SHA, or "" if absent.

    Uses ls-remote to query the server without modifying local state (safe for dry runs,
    unlike fetch).
    """
    code, out, _ = run(repo, "ls-remote", "--heads", remote, f"refs/heads/{branch}")
    if code != 0 or not out:
        return ""
    return out.split()[0]


def remote_url(repo, remote: str = "origin") -> str:
    """Return the remote URL, or "" if the remote does not exist."""
    code, out, _ = run(repo, "remote", "get-url", remote)
    return out if code == 0 else ""


def split_remote(url: str) -> tuple[str, str]:
    """Parse a remote URL into (host, project path), or empty strings if unparseable.

    Pure function supporting both SSH (`git@host:group/project.git`) and HTTP
    (`https://host/group/project.git`) forms. Because the path is a ready-to-use GitLab API
    project identifier, a numeric project ID in config is usually unnecessary.
    """
    text = (url or "").strip()
    if not text:
        return "", ""
    if "://" in text:
        rest = text.split("://", 1)[1]
        host, _, path = rest.partition("/")
    elif "@" in text and ":" in text:
        host, _, path = text.partition(":")
        host = host.split("@", 1)[1]
    else:
        return "", ""
    host = host.split("@")[-1].split(":")[0]
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return host, path


def is_clean(repo) -> tuple[bool, list[str]]:
    """Return whether the working tree is clean and the list of changed files."""
    code, out, err = run(repo, *QUOTE_PATH_OFF, "status", "--porcelain", strip=False)
    if code != 0:
        raise ConfigError(f"git status не выполнился в {repo}: {err}")
    # Line format is "XY path": two status columns, a space, and the filename. Do not lstrip
    # lines because modified unstaged files have a leading space.
    files = [line[3:].strip() for line in out.splitlines() if line.strip()]
    return (not files), files


def is_ancestor(repo, ancestor: str, descendant: str):
    """Return whether `ancestor` is an ancestor of `descendant`, or None if git failed.

    None is intentionally distinct from False so reports never confuse a missing branch with
    an unmerged one.
    """
    code, _, _ = run(repo, "merge-base", "--is-ancestor", ancestor, descendant)
    if code == ANCESTOR_YES:
        return True
    if code == ANCESTOR_NO:
        return False
    return None


def commit_exists(repo, rev: str) -> bool:
    """Return whether the given commit object exists locally.

    Queries the object (`^{commit}`) rather than a ref because `rev-parse --verify` accepts
    a full SHA even when the commit is missing locally, which would falsely report unfetched
    MR heads as present.
    """
    if not (rev or "").strip():
        return False
    code, _, _ = run(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    return code == 0


# The first line of `merge-tree` output is a tree OID, distinguishing an actual merge (clean or
# conflicted) from a git error: both can exit with 1, but errors omit the tree OID line.
OBJECT_ID = re.compile(r"\A[0-9a-f]{40,64}\Z")


def trial_merge(repo, target: str, head: str) -> tuple:
    """Perform a dry-run merge without touching the working tree: (clean, conflicted files, error
    message).

    Uses `git merge-tree --write-tree` to compute the merge in memory and write an
    unreferenced tree object without modifying branches, the index, or the working tree.
    With `--name-only`, the first line is the tree OID followed by conflicted paths up to a
    blank line; exit code 1 indicates either conflicts or a git failure (distinguished by
    the presence of the tree OID line).
    """
    code, out, err = run(
        repo, *QUOTE_PATH_OFF, "merge-tree", "--write-tree", "--name-only", target, head
    )
    lines = (out or "").splitlines()
    if code == 0:
        return True, [], ""
    if not lines or not OBJECT_ID.match(lines[0].strip()):
        return None, [], (err or out or f"git merge-tree ответил кодом {code}")
    conflicts = []
    for line in lines[1:]:
        if not line.strip():
            break
        conflicts.append(line.strip())
    return False, conflicts, ""


def merge_base(repo, first: str, second: str) -> str:
    """Return the merge-base commit of two commits, or "" if git fails."""
    code, out, _ = run(repo, "merge-base", first, second)
    return out if code == 0 else ""


def diff_files(repo, first: str, second: str, *, renames: bool = True) -> tuple:
    """Return files changed between two commits as (paths, error message).

    When `renames=False`, both old and new paths are included for renamed files, matching
    GitLab's `modified_paths` behavior for CI `changes` rules.
    """
    extra = () if renames else ("--no-renames",)
    code, out, err = run(repo, *QUOTE_PATH_OFF, "diff", "--name-only", *extra, first, second)
    if code != 0:
        return [], (err or out or f"git diff ответил кодом {code}")
    return [line.strip() for line in out.splitlines() if line.strip()], ""


def file_at(repo, rev: str, path: str) -> tuple:
    """Return file contents at a commit as (text, error message).

    Returns `(None, "")` if the commit exists but the file does not. Preserves leading and
    trailing whitespace as-is since YAML first-line indentation is significant.
    """
    if not commit_exists(repo, rev):
        return None, f"коммита {str(rev)[:8]} в каталоге {repo} нет – сделайте git fetch origin"
    code, _, _ = run(repo, "cat-file", "-e", f"{rev}:{path}")
    if code != 0:
        return None, ""
    code, out, err = run(repo, "show", f"{rev}:{path}", strip=False)
    if code != 0:
        return None, (err or f"git show ответил кодом {code}")
    return out, ""


def tree_files(repo, rev: str) -> tuple:
    """Return full paths of files in a commit in git order: (paths, error message)."""
    code, out, err = run(repo, *QUOTE_PATH_OFF, "ls-tree", "-r", "--name-only", rev)
    if code != 0:
        return [], (err or out or f"git ls-tree ответил кодом {code}")
    return [line for line in out.splitlines() if line.strip()], ""


def commit_log(repo, *revs) -> tuple:
    """Return commits matching `git log` args as ([{sha, title, message}], error message).

    Fields and records are delimited with control characters `%x1f` and `%x1e` so newlines
    and arbitrary characters in commit messages do not break parsing.
    """
    code, out, err = run(repo, "log", "--format=%H%x1f%s%x1f%B%x1e", *revs, strip=False)
    if code != 0:
        return [], (err or out or f"git log ответил кодом {code}")
    commits = []
    for record in out.split("\x1e"):
        if not record.strip():
            continue
        sha, title, message = (record.strip("\n").split("\x1f", 2) + ["", ""])[:3]
        commits.append({"sha": sha.strip(), "title": title.strip(), "message": message.strip()})
    return commits, ""


def count_commits(repo, first: str, second: str) -> tuple:
    """Return how many commits `second` is ahead of `first`: (count, error message)."""
    code, out, err = run(repo, "rev-list", "--count", f"{first}..{second}")
    if code != 0 or not out.strip().isdigit():
        return 0, (err or out or f"git rev-list ответил кодом {code}")
    return int(out.strip()), ""


# Git error emitted when `git fetch <remote> --prune` fails because a specific branch listed in
# `remote.<remote>.fetch` no longer exists on the remote (common after a single-branch clone or
# `git remote set-branches --add` once that foreign branch is deleted).
_MISSING_REMOTE_REF = re.compile(
    r"couldn't find remote ref|не удалось найти внешнюю ссылку",
    re.IGNORECASE,
)


def fetch(repo, remote: str = "origin", target: str = ""):
    """Fetch remote tracking refs; modifies only `refs/remotes`.

    When `target` is given and a general `git fetch <remote> --prune` fails because
    `remote.<remote>.fetch` lists a deleted foreign branch, falls back to a targeted fetch of
    `target` (`+refs/heads/<target>:refs/remotes/<remote>/<target>`). Other errors (network,
    auth, timeout) and a missing `target` branch itself still fail.
    """
    code, out, err = run(repo, "fetch", remote, "--prune", timeout=300.0)
    if code == 0:
        return True, (err or out)
    detail = err or out
    branch = (target or "").strip()
    if branch.startswith("refs/heads/"):
        branch = branch[len("refs/heads/"):]
    if branch and _MISSING_REMOTE_REF.search(detail):
        refspec = f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"
        t_code, t_out, t_err = run(repo, "fetch", remote, refspec, timeout=300.0)
        return t_code == 0, (t_err or t_out)
    return False, detail


def unmerged_files(repo) -> list[str]:
    """Return unmerged conflicted files after a failed merge."""
    code, out, _ = run(repo, *QUOTE_PATH_OFF, "diff", "--name-only", "--diff-filter=U")
    return [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []


def tracked_changes(repo) -> list[str]:
    """Return modified tracked files (staged or unstaged), excluding untracked files.

    Untracked files do not block a rebase, whereas uncommitted changes to tracked files
    abort it upfront, so checking them beforehand yields an actionable file list.
    """
    code, out, err = run(
        repo, *QUOTE_PATH_OFF, "status", "--porcelain", "--untracked-files=no", strip=False
    )
    if code != 0:
        raise ConfigError(f"git status не выполнился в {repo}: {err}")
    return [line[3:].strip() for line in out.splitlines() if line.strip()]


def rebase_in_progress(repo) -> bool:
    """Return whether a rebase is in progress (`.git/rebase-merge` or `.git/rebase-apply` exists).

    During an unfinished rebase, HEAD points to an intermediate commit and cannot be used to
    determine push status.
    """
    for name in ("rebase-merge", "rebase-apply"):
        code, out, _ = run(repo, "rev-parse", "--git-path", name)
        if code != 0 or not out:
            continue
        path = Path(out)
        if not path.is_absolute():
            path = Path(repo) / path
        if path.exists():
            return True
    return False


def rebase_onto(repo, onto: str):
    """Rebase HEAD commits onto `onto`, returning (ok, message, conflicts).

    Unlike a merge, conflicts are not left in the working tree: `git rebase --abort`
    restores the repository to its original state so the caller can report the conflicting
    files.
    """
    code, out, err = run(repo, "rebase", onto, timeout=300.0)
    if code == 0:
        return True, (out or err), []
    conflicts = unmerged_files(repo)
    run(repo, "rebase", "--abort")
    return False, (err or out), conflicts


def merge(repo, ref: str):
    """Merge `ref` into the current branch, returning (ok, message, conflicts).

    Conflicts are left unresolved in the working tree without aborting so a user can resolve
    them manually in place.
    """
    code, out, err = run(repo, "merge", ref, "--no-edit")
    if code == 0:
        return True, (out or err), []
    return False, (err or out), unmerged_files(repo)


def push(repo, branch: str, remote: str = "origin"):
    """Push a branch and set its upstream tracking reference."""
    code, out, err = run(repo, "push", "-u", remote, branch, timeout=300.0)
    return code == 0, (err or out)


def push_head(repo, target: str, remote: str = "origin"):
    """Push HEAD to the remote `target` branch using fast-forward only.

    Never uses `--force` or a `+` refspec so non-fast-forward updates cannot overwrite
    remote history, and qualifies the full ref name to avoid tag collisions.
    """
    code, out, err = run(repo, "push", remote, f"HEAD:refs/heads/{target}", timeout=300.0)
    return code == 0, (err or out)


def parents(repo, rev: str = "HEAD") -> list:
    """Return commit parents in order, or an empty list for a root commit or unknown revision."""
    code, out, _ = run(repo, "rev-list", "--parents", "-n", "1", rev)
    if code != 0 or not out:
        return []
    return out.split()[1:]


def commit_message(repo, rev: str = "HEAD") -> str:
    """Return the full commit message, or "" if the revision does not exist."""
    code, out, _ = run(repo, "log", "-1", "--format=%B", rev)
    return out if code == 0 else ""


def branch_state(repo, branch: str, target: str = "master", remote: str = "origin") -> dict:
    """Capture a read-only branch state snapshot for dry runs.

    Only performs network reads via `ls-remote` and modifies nothing locally, not even
    remote tracking refs.
    """
    local = local_sha(repo, f"refs/heads/{branch}")
    remote_ref = f"refs/remotes/{remote}/{target}"
    state = {
        "repo": str(Path(repo).resolve()),
        "branch": branch,
        "current-branch": current_branch(repo),
        "local-sha": local,
        "remote-sha": remote_sha(repo, branch, remote),
        "target-ref": remote_ref,
        "target-sha": local_sha(repo, remote_ref),
    }
    clean, changed = is_clean(repo)
    state["clean"] = clean
    state["changed-files"] = changed[:20]
    state["pushed"] = bool(state["local-sha"]) and state["local-sha"] == state["remote-sha"]
    state["target-merged-in"] = (
        is_ancestor(repo, remote_ref, f"refs/heads/{branch}") if local else None
    )
    state["merged-into-target"] = (
        is_ancestor(repo, f"refs/heads/{branch}", remote_ref) if local else None
    )
    return state


def branch_absence_reason(state: dict, remote: str = "origin") -> str:
    """Return a human-readable reason if the branch is missing, or "" if it exists.

    Distinguishes missing everywhere, local-only, and remote-only branches.
    """
    if state["local-sha"] and state["remote-sha"]:
        return ""
    branch = state["branch"]
    if not state["local-sha"] and not state["remote-sha"]:
        return (
            f"ветки {branch} нет ни локально, ни в {remote}: "
            "проверьте имя ветки, каталог (--repo) или то, что задача уже закрыта "
            "и ветка удалена после слияния"
        )
    if not state["local-sha"]:
        return f"ветка {branch} есть в {remote}, но не в этом каталоге ({state['repo']})"
    return f"ветка {branch} есть локально, но ещё не запушена в {remote}"


__all__ = [
    "branch_absence_reason",
    "branch_state",
    "commit_exists",
    "commit_log",
    "commit_message",
    "count_commits",
    "current_branch",
    "diff_files",
    "fetch",
    "file_at",
    "find_branch_worktree",
    "is_ancestor",
    "is_clean",
    "is_repo",
    "local_sha",
    "merge",
    "merge_base",
    "parents",
    "push",
    "push_head",
    "rebase_in_progress",
    "rebase_onto",
    "remote_sha",
    "remote_url",
    "run",
    "split_remote",
    "tracked_changes",
    "trial_merge",
    "unmerged_files",
]

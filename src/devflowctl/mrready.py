"""Check MR merge readiness and emit a verdict line per MR. Read-only.

Evaluates six checks: the MR card, detailed_merge_status, head pipeline commit match,
target branch pipeline, a local trial merge, and file overlap with open sibling MRs.
- detailed_merge_status "mergeable" reflects only GitLab's own checks and ignores the
target pipeline and sibling MRs.
- The head pipeline is matched by commit SHA because the card's head_pipeline can lag
after a push; the trial merge uses "git merge-tree --write-tree" without touching the
working tree (missing local commits report as unverified rather than conflict-free).
- File overlaps with sibling MRs are warnings, not blockers, and errors (missing MR,
access denied, or failing auxiliary checks) are recorded per-MR in notes without
aborting the batch. Uses only GitLab GET requests.
"""

from __future__ import annotations

from . import gitlab, vcs
from .errors import TransportError
from .gitlabread import Reader

#: Max number of open sibling MRs to check for file overlaps, preventing dozens of requests in
#: repos with many long-lived MRs; when hit, the report notes truncation.
NEIGHBOURS_LIMIT = 20

#: Max number of filenames to list per report for sibling overlaps and target branch changes;
#: remaining files are summarized as a count.
FILES_SHOWN = 10


def wanted_iids(value) -> tuple:
    """Parse MR numbers from a string like "485, !486 487": returns (unique numbers, invalid
    token).

    Accepts the leading "!" prefix used by GitLab and tool messages so callers do not have
    to strip it manually.
    """
    numbers = []
    for word in str(value or "").replace(",", " ").split():
        cleaned = word.strip().lstrip("!#")
        if not cleaned.isdigit():
            return tuple(numbers), word
        number = int(cleaned)
        if number not in numbers:
            numbers.append(number)
    return tuple(numbers), ""


class Ready:
    """Single readiness-check run: GitLab reads, local git checks, and shared response cache.

    Caching ensures consistency across MRs targeting the same branch within one call, so the
    target pipeline and open MR list do not drift between verdict rows.
    """

    def __init__(self, reader: Reader):
        self.reader = reader
        self.client = reader.client
        self.project = reader.project
        self.repo = reader.repo
        self._targets = {}
        self._neighbours = {}
        self._files = {}

    def say(self, message):
        self.reader.say(message)

    # -- shared reads ----------------------------------------------------------

    def target_pipeline(self, target: str) -> tuple:
        """Active pipeline of the target branch while running: (card | None, refusal reason).

        A finished pipeline (green or red) does not block the branch, and a pipeline
        paused at a manual job will not advance on its own (same criterion as
        target-free). Access errors are caught here just like in files(), returning an
        empty result with the reason as the second item instead of crashing the summary
        with GitLabRefusal.
        """
        if target not in self._targets:
            try:
                found, _ = gitlab.latest_pipeline(self.client, self.project, target, strict=True)
            except TransportError as error:
                self._targets[target] = (None, str(error))
                return self._targets[target]
            running = found if gitlab.pipeline_state(found) == "running" else None
            self._targets[target] = (running, "")
        return self._targets[target]

    def neighbours(self, target: str) -> tuple:
        """Open MRs targeting this branch: (cards, truncated flag, refusal reason).

        Access errors are handled like in files(): return an empty list with the reason
        as the third item instead of raising, so neither the target MR nor its siblings
        in the same call lose their results.
        """
        if target not in self._neighbours:
            try:
                found = gitlab.open_merge_requests(self.client, self.project, target, strict=True)
            except TransportError as error:
                self._neighbours[target] = ([], False, str(error))
                return self._neighbours[target]
            self._neighbours[target] = (
                found[:NEIGHBOURS_LIMIT], len(found) > NEIGHBOURS_LIMIT, "",
            )
        return self._neighbours[target]

    def files(self, iid: int) -> tuple:
        """Files modified by the MR: (paths, refusal reason)."""
        if iid not in self._files:
            try:
                diffs, reply, complete = gitlab.merge_request_diffs(
                    self.client, self.project, iid, strict=True
                )
            except TransportError as error:
                self._files[iid] = ([], str(error))
                return self._files[iid]
            if reply is not None and not reply.ok:
                self._files[iid] = ([], gitlab.explain(reply, f"изменения MR !{iid}"))
            elif not complete:
                self._files[iid] = (gitlab.diff_paths(diffs), "перечень файлов оборван")
            else:
                self._files[iid] = (gitlab.diff_paths(diffs), "")
        return self._files[iid]

    # -- single MR checks ------------------------------------------------------

    def head_pipeline(self, mr, card: dict, reasons: list, facts: list):
        """MR head pipeline: record freshness and status in the card, and errors in reasons."""
        pipeline = mr.get("head_pipeline") or None
        head = str(mr.get("sha") or "")
        short = head[:8] if head else "неизвестна"
        fresh = gitlab.pipeline_fresh(pipeline, head)
        if card.get("pipeline"):
            card["pipeline"]["fresh"] = fresh
        if not pipeline:
            reasons.append(f"конвейера у головы {short} нет")
            return
        number = pipeline.get("id")
        status = pipeline.get("status")
        if not fresh:
            reasons.append(
                f"конвейер {number} относится к коммиту {(pipeline.get('sha') or '')[:8]}, "
                f"а голова MR – {short}"
            )
            return
        state = gitlab.pipeline_state(pipeline)
        if state == "success":
            facts.append(f"конвейер {number} зелёный у головы {short}")
        elif state == "running":
            reasons.append(f"конвейер {number} у головы {short} ещё идёт ({status})")
        else:
            reasons.append(f"конвейер {number} у головы {short} в состоянии \"{status}\"")

    def trial_merge(self, mr, target: str) -> dict:
        """Dry-run merge of the MR head into the target branch using local git without modifying
        the working tree.

        The directory does not need to be verified as a clone of this project: either
        both full commit SHAs exist locally or they do not, in which case an unrelated
        repo simply reports "not checked".
        """
        head = str(mr.get("sha") or "")
        target_ref = f"refs/remotes/origin/{target}"
        if not vcs.is_repo(self.repo):
            return {"checked": False, "reason": f"каталог {self.repo} не рабочее дерево git"}
        if not vcs.commit_exists(self.repo, target_ref):
            return {
                "checked": False,
                "reason": f"в каталоге нет {target_ref} – сделайте git fetch origin",
            }
        if not vcs.commit_exists(self.repo, head):
            return {
                "checked": False,
                "reason": (
                    f"коммита {head[:8]} в каталоге {self.repo} нет – сделайте git fetch origin"
                ),
            }
        clean, conflicts, error = vcs.trial_merge(self.repo, target_ref, head)
        if clean is None:
            return {"checked": False, "reason": error}
        return {"checked": True, "clean": bool(clean), "conflicts": conflicts}

    def target_moved(self, mr, target: str) -> dict:
        """Commits and files added to the target branch since the MR branch base.

        Answers the immediate follow-up to a clean dry-run merge: master has moved
        ahead, and the branch pipeline passed before those changes.
        """
        head = str(mr.get("sha") or "")
        target_ref = f"refs/remotes/origin/{target}"
        base = vcs.merge_base(self.repo, target_ref, head)
        if not base:
            return {"checked": False, "reason": f"общий предок {target_ref} и {head[:8]} не найден"}
        commits, error = vcs.count_commits(self.repo, base, target_ref)
        if error:
            return {"checked": False, "reason": error}
        files, error = vcs.diff_files(self.repo, base, target_ref)
        if error:
            return {"checked": False, "reason": error}
        return {
            "checked": True,
            "base": base,
            "commits": commits,
            "files": files[:FILES_SHOWN],
            "files-total": len(files),
        }

    def shared_files(self, iid: int, target: str, notes: list) -> list:
        """Files modified by both this MR and other open MRs targeting the same branch."""
        neighbours, cut, error = self.neighbours(target)
        if error:
            notes.append(f"открытые MR в {target} не прочитаны: {error}")
            return []
        others = [item for item in neighbours if item.get("iid") and item["iid"] != iid]
        if not others:
            return []
        if cut:
            notes.append(
                f"открытых MR в {target} больше {NEIGHBOURS_LIMIT} – пересечение файлов "
                "считано по первым"
            )
        ours, error = self.files(iid)
        if error:
            notes.append(f"файлы MR !{iid} не прочитаны: {error}")
            return []
        shared = []
        for other in others:
            theirs, error = self.files(other["iid"])
            if error:
                notes.append(f"файлы MR !{other['iid']} не прочитаны: {error}")
                continue
            common = [path for path in ours if path in theirs]
            if common:
                shared.append(
                    {"iid": other["iid"], "files": common[:FILES_SHOWN], "count": len(common)}
                )
        return shared

    # -- verdict ---------------------------------------------------------------

    def verdict(self, iid: int) -> dict:
        """Single summary card: check results, refusal reasons, and verdict line."""
        try:
            mr = gitlab.merge_request(self.client, self.project, iid, strict=True)
        except TransportError as error:
            return self._unread(iid, str(error))
        if not mr:
            return self._unread(iid, f"MR !{iid} в проекте {self.project} не прочитан")
        card = gitlab.mr_card(mr)
        target = str(mr.get("target_branch") or self.reader.settings.target or "")
        reasons, facts, notes = [], [], []

        readiness = gitlab.merge_readiness(mr)
        if readiness["state"] == "ready":
            facts.append(f"статус GitLab: {readiness.get('detailed') or 'mergeable'}")
        elif readiness.get("draft"):
            # Draft status blocks merging until cleared, and it should be cleared without git:
            # running the mr step with --ready would first merge an advanced target branch and
            # re-trigger the pipeline.
            reasons.append(
                f"{readiness['reason']} – снять пометку, не трогая ветку: "
                f"mr-update {iid} --ready --apply"
            )
        else:
            reasons.append(readiness["reason"])
        self.head_pipeline(mr, card, reasons, facts)

        running, pipeline_error = self.target_pipeline(target)
        card["target-pipeline"] = gitlab.pipeline_card(running) if running else None
        if pipeline_error:
            notes.append(f"конвейер целевой ветки {target} не проверен: {pipeline_error}")
        elif running:
            reasons.append(
                f"целевую ветку {target} занимает конвейер {running.get('id')} "
                f"({running.get('status')})"
            )
        else:
            facts.append(f"ветка {target} свободна")

        trial = self.trial_merge(mr, target)
        card["trial-merge"] = trial
        if trial.get("checked") and trial.get("clean"):
            facts.append("пробное слияние чисто")
            card["target-moved"] = self.target_moved(mr, target)
        elif trial.get("checked"):
            conflicts = trial.get("conflicts") or []
            reasons.append(
                "пробное слияние конфликтует: "
                + (", ".join(conflicts[:FILES_SHOWN]) or "файлы не названы")
            )
        else:
            notes.append(f"пробное слияние не проверено: {trial.get('reason')}")

        shared = self.shared_files(iid, target, notes)
        card["shared-files"] = shared

        card.update({
            "target": target,
            "ready": not reasons,
            "reasons": reasons,
            "notes": notes,
        })
        card["message"] = self._words(iid, reasons, facts, shared, notes)
        self.say(card["message"])
        return card

    def _unread(self, iid: int, error: str) -> dict:
        """Unreadable MR: record a per-MR error entry instead of failing."""
        self.say(f"MR !{iid}: {error}")
        return {
            "iid": iid,
            "ready": False,
            "read": False,
            "error": error,
            "message": f"!{iid} не прочитан: {error}",
        }

    @staticmethod
    def _words(iid: int, reasons: list, facts: list, shared: list, notes: list) -> str:
        """Single-line verdict: whether the MR is ready, why not, and what was left unchecked."""
        parts = list(reasons) if reasons else list(facts)
        for item in shared:
            parts.append(
                f"общие файлы с !{item['iid']}: " + ", ".join(item["files"])
                + (f" и ещё {item['count'] - len(item['files'])}"
                   if item["count"] > len(item["files"]) else "")
            )
        parts.extend(notes)
        head = f"!{iid} " + ("не готов" if reasons else "готов к слиянию")
        return head + (": " + "; ".join(parts) if parts else "")


def mr_ready(
    *,
    profile=None,
    mr="",
    repo: str = ".",
    project="",
    gitlab_base: str = "",
    token_env: str = "",
    verify_tls=None,
    timeout=None,
    client=None,
    log=None,
) -> dict:
    """Merge-readiness summary for the specified MRs. Read-only."""
    reader = Reader(
        profile, project=project, repo=repo, client=client, gitlab_base=gitlab_base,
        token_env=token_env, verify_tls=verify_tls, timeout=timeout, log=log,
    )
    iids, bad = wanted_iids(mr)
    if bad:
        return reader.refuse(
            f"номер MR – число, а \"{bad}\" им не является; несколько номеров – через "
            "запятую, например 485,486"
        )
    if not iids:
        return reader.refuse("укажите номера MR (iid), например 485,486")
    ready = Ready(reader)
    cards = [ready.verdict(iid) for iid in iids]
    unread = [card["iid"] for card in cards if card.get("read") is False]
    good = [card["iid"] for card in cards if card.get("ready")]
    bad_ones = [
        card["iid"] for card in cards
        if card.get("read") is not False and not card.get("ready")
    ]
    parts = [
        words + ", ".join(f"!{iid}" for iid in group)
        for words, group in (
            ("готовы к слиянию: ", good),
            ("не готовы: ", bad_ones),
            ("не прочитаны: ", unread),
        )
        if group
    ]
    return {
        **reader.report(
            count=len(cards),
            ready=bool(good) and not bad_ones and not unread,
            message="; ".join(parts),
        ),
        # Merge-queue readiness is separate from command status: ok means the summary was
        # collected, while ready means the MRs can be merged. An unreadable MR breaks ok because
        # no answer could be retrieved for the requested IID.
        "ok": not unread,
        "merge-requests": cards,
    }


__all__ = ["FILES_SHOWN", "NEIGHBOURS_LIMIT", "Ready", "mr_ready", "wanted_iids"]

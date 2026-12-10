"""Run inspection, abortion, and garbage collection."""

from __future__ import annotations

import shutil
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .. import gitx, hook, telemetry, worktree
from ..cli_contract import AbortData, EventsData, GcData, HookStatus, StatusData
from ..config import ConfigError, load_config
from ..envelope import Envelope
from ..errors import (
    START_COMMAND,
    MaxRestarts,
    StageEvidenceInvalid,
    UnmergedWork,
    WrongState,
)
from ..machine import TERMINAL_STATES, Action, State
from ..models import ABORT_REASONS, AbortReason, FindingStatus, RunDoc
from ..store import RUN_READ_RECOVERY, RunReadError, Store, StoreError, UnknownRun
from ._session import (
    RESTART_LIMIT_INSTRUCTION,
    Session,
    apply_action,
    assess_risk,
    envelope_for,
    head_moved,
    is_in_place,
    load_current,
    max_restarts,
    release_run_worktree,
    require_event_chain,
    restart_limit_reached,
    start_command,
    unpublishable,
    unresolved_findings,
    unresolved_next_hint,
    worktree_mode,
)
from .fix_commits import (
    UnreadableFixHistory,
    _branch_only_commits,
    branch_fix_commits,
    listed_branch_commits,
    patch_unlanded,
    unlanded_after_mergeback,
    unlanded_fix_commits,
)


def events(session: Session, *, limit: int | None = None, verify: bool = False) -> Envelope:
    """Return the current run's event history, and check its hash chain on request."""
    run = load_current(session)
    chain = require_event_chain(session, run) if verify else None
    log = session.store.read_events(run.run_id)
    history = log.events
    if limit:
        history = history[-limit:]
    data = EventsData(events=history, count=len(history), skipped_lines=log.skipped_lines)
    if chain is not None:
        data.chain = chain.as_dict()
    return envelope_for(run, data=data)


#: States a run reaches only after merge-back succeeded and before it closes.
_AFTER_MERGEBACK_STATES = frozenset({State.VERIFIED, State.AWAITING_PUSH_CONFIRM, State.PUSHED})


def _abort_fix_commits(
    session: Session, run: RunDoc, *, force: bool
) -> tuple[list[str], str | None]:
    """The fix commits an isolated abort protects, or with ``force`` reports discarding.

    The second item is why the branch history could not be read, or ``None``.
    Without ``--force``, such a history may hold work, so the abort stops, as ``gc``
    does, unless nothing follows the reviewed head. ``--force`` is the way out of a
    run, so with it such a history is listed as fully as a plain ``rev-list``
    allows, and any failure only narrows the report to the recorded commits.
    """
    if not force:
        if run.state in _AFTER_MERGEBACK_STATES:
            return _fix_commits_after_mergeback(session, run)
        try:
            return branch_fix_commits(session, run), None
        except UnreadableFixHistory as exc:
            # Nothing after the reviewed head on HEAD or the branch: nothing at risk.
            with suppress(Exception):
                if not listed_branch_commits(session, run):
                    return list(run.fix_commits), None
            return _listed_fix_commits(session, run), str(exc)
    with suppress(Exception):  # the report must not block the forced abort
        return branch_fix_commits(session, run), None
    return _listed_fix_commits(session, run), None


def _fix_commits_after_mergeback(session: Session, run: RunDoc) -> tuple[list[str], str | None]:
    """The commits a plain abort protects once merge-back has finished.

    Merge-back cherry-picks the recorded fixes onto the source branch and keeps the
    list on the record, so a fix that :func:`unlanded_after_mergeback` reports as
    landed is not at risk. Landing the fixes does not make the rest of the branch
    disposable: a commit made on it since is still deleted with it, whether or not
    the run recorded a fix. So every commit the branch or the checkout's ``HEAD``
    holds beyond the recorded head counts, unless it is a landed fix or a copy: a
    commit below a recorded fix that has a patch-equivalent commit in the merged
    history. Only a commit below a fix can be a copy, because a commit above one
    was made after merge-back and may repeat the patch of an older commit, as a
    new revert repeats an older one. The copy exception covers a
    base that moved before ``start``: the base synchronization rebases the
    validation branch and merge-back rebases the source branch, so the two hold
    different commits for the same changes.

    Fixes that did not land stay listed, followed by whatever else the branch
    holds under the same rule. A listing that fails, or a merged history Git
    cannot read, is reported as unreadable history with a plain listing.
    """
    recorded = list(run.fix_commits)
    unlanded = unlanded_after_mergeback(session, run)
    if recorded and len(unlanded) == len(recorded):
        error = _merged_history_error(session, run)
        if error:
            return _listed_fix_commits(session, run), error
    try:
        listed = [sha for sha in listed_branch_commits(session, run) if sha not in recorded]
        # Only a commit below a recorded fix can be a copy the base synchronization
        # made. A commit above them was made after merge-back, and a patch-equivalent
        # commit in the merged history proves nothing about it: a new revert matches
        # an older revert of the same change.
        copies = [sha for sha in listed if _below_a_fix(session, sha, recorded)]
        new_work = [sha for sha in listed if sha not in copies]
        beyond = new_work + patch_unlanded(
            session.repo_root, copies, run.merge_base_sha, run.head_sha
        )
    except (gitx.GitError, OSError) as exc:
        return _listed_fix_commits(session, run), str(exc) or type(exc).__name__
    return unlanded + beyond, None


def _below_a_fix(session: Session, sha: str, fixes: list[str]) -> bool:
    """Whether ``sha`` is an ancestor of one of the recorded fix commits."""
    return any(gitx.is_ancestor(session.repo_root, sha, fix) for fix in fixes)


def _merged_history_error(session: Session, run: RunDoc) -> str | None:
    """Git's error when the merged history cannot be read, or ``None`` when it can.

    :func:`unlanded_after_mergeback` reports every fix as unlanded both when none
    landed and when the history is unreadable; a refusal should say which.
    """
    try:
        patch_unlanded(session.repo_root, list(run.fix_commits), run.merge_base_sha, run.head_sha)
    except (gitx.GitError, OSError) as exc:
        return str(exc) or type(exc).__name__
    return None


def _listed_fix_commits(session: Session, run: RunDoc) -> list[str]:
    """The recorded fix commits plus a plain listing of the branch, for a report.

    Used when the history cannot be derived, so the commits can still be found and
    recovered. Any failure narrows the list to the recorded commits.
    """
    recorded = list(run.fix_commits)
    try:
        listed = listed_branch_commits(session, run, best_effort=True)
    except Exception:  # noqa: BLE001 - a report must not fail the command
        return recorded
    return recorded + [sha for sha in listed if sha not in recorded]


def abort(session: Session, *, force: bool = False, reason: AbortReason | None = None) -> Envelope:
    """End the run and reclaim its worktree.

    Unmerged fix commits and, in isolated modes, uncommitted changes in the
    validation worktree are reported rather than discarded: the agent may have
    done real work in there, and silently deleting it is the one outcome nobody
    can undo.

    ``reason`` is the agent's label for why the run ended. The state the run was
    in is taken from the transition itself, never from the caller.
    """
    if reason is not None and reason not in ABORT_REASONS:
        raise ValueError(f"abort reason must be one of {', '.join(ABORT_REASONS)}, not {reason!r}")
    run = load_current(session)

    isolated = not is_in_place(run)
    # Before merge-back, a commit made after the last `respond` is on the validation
    # branch but not yet recorded; releasing the worktree would delete it too.
    fix_commits, unreadable = (
        _abort_fix_commits(session, run, force=force) if isolated else (list(run.fix_commits), None)
    )
    if isolated and not force:
        uncommitted, inspection_error = _abort_uncommitted_paths(run)
        if fix_commits or unreadable or uncommitted or inspection_error:
            raise _unmerged_work(
                run, fix_commits, uncommitted, inspection_error, unreadable_history=unreadable
            )

    release_run_worktree(session, run)

    # The marker commits with the transition, so the run summary written at the
    # terminal commit can record whether the abort was forced, why, and from where.
    marker: dict[str, object] = {"event": "aborted", "forced": force, "reason": reason}
    if isolated and force:
        # Unregistered commits are recorded nowhere else, so keep them for recovery.
        marker["discarded_fix_commits"] = fix_commits
    with session.store.transaction(run.run_id, events=[marker]) as doc:
        # The state the transition leaves: the ``from`` of its state_transition event.
        marker["aborted_from_state"] = doc.state.value
        apply_action(doc, Action.ABORT)
        doc.worktree_released = True
        run = doc

    session.store.clear_run(run.run_id)

    return envelope_for(
        run,
        data=AbortData(
            discarded_fix_commits=fix_commits if isolated and force else [],
            preserved_in_place_commits=run.fix_commits if not isolated else [],
        ),
        next_instruction="Run aborted. Start a fresh one when ready.",
        next_command=start_command(
            run.intent,
            base_ref=run.base_ref,
            default_base_ref=session.config.general.base_ref,
            producer=run.producer,
        ),
    )


#: How many uncommitted paths a refusal message names.
_MESSAGE_PATH_LIMIT = 10
#: How many uncommitted paths a refusal lists in ``data``; an untracked tree such as
#: a dependency directory can hold far more, and ``uncommitted_path_count`` has the total.
_DATA_PATH_LIMIT = 200


def _abort_uncommitted_paths(run: RunDoc) -> tuple[list[str] | None, str | None]:
    """Uncommitted paths that releasing an isolated run's worktree would discard.

    Copied files do not count, as in ``gc``. A worktree that is gone holds nothing.
    One that exists but cannot be inspected may hold work: the paths are then
    ``None`` and the second item is Git's error, and the abort stops.
    """
    path = run.worktree_path
    if not path or run.worktree_released or not Path(path).is_dir():
        return [], None
    try:
        return _uncommitted_paths(run, path), None
    except (gitx.GitError, OSError) as exc:
        return None, str(exc) or type(exc).__name__


def _unmerged_work(
    run: RunDoc,
    fix_commits: list[str],
    uncommitted: list[str] | None,
    inspection_error: str | None = None,
    *,
    unreadable_history: str | None = None,
) -> UnmergedWork:
    """The refusal that names everything a forced abort would discard.

    With ``unreadable_history``, ``fix_commits`` is a plain listing of the branch,
    named for inspection rather than as verified fix commits.
    """
    lost: list[str] = []
    if unreadable_history:
        lost.append(
            "a validation branch whose history cannot be read, so it may hold commits "
            f"that were never merged back ({unreadable_history}): "
            f"{', '.join(fix_commits) or 'none listed'}"
        )
    elif fix_commits:
        lost.append(
            f"{len(fix_commits)} fix commit(s) that were never merged back: "
            f"{', '.join(fix_commits)}"
        )
    if uncommitted:
        named = ", ".join(uncommitted[:_MESSAGE_PATH_LIMIT])
        if len(uncommitted) > _MESSAGE_PATH_LIMIT:
            named += f", and {len(uncommitted) - _MESSAGE_PATH_LIMIT} more"
        lost.append(
            f"uncommitted changes to {len(uncommitted)} path(s) in the validation worktree: {named}"
        )
    if inspection_error:
        lost.append(
            "a validation worktree that could not be inspected for uncommitted changes: "
            f"{inspection_error}"
        )
    copy = bool(uncommitted or inspection_error)
    if unreadable_history:
        keep = "Inspect the commits in data.fix_commits and cherry-pick anything worth keeping" + (
            ", and copy the changes worth keeping" if copy else ""
        )
    elif fix_commits and copy:
        keep = "Cherry-pick the commits and copy the changes worth keeping"
    elif copy:
        keep = "Copy anything worth keeping into your checkout"
    else:
        keep = "Cherry-pick anything worth keeping"
    # Unregistered commits may be read from the branch after the checkout is gone.
    where = "on the validation branch or in its worktree" if fix_commits else "in the worktree"
    return UnmergedWork(
        f"this run has {'; and '.join(lost)}",
        state=run.state.value,
        run_id=run.run_id,
        data={
            "fix_commits": fix_commits,
            # ``None``, not ``[]``, when the worktree could not be inspected: unknown
            # is not clean.
            "uncommitted_paths": None if uncommitted is None else uncommitted[:_DATA_PATH_LIMIT],
            "uncommitted_path_count": None if uncommitted is None else len(uncommitted),
            "inspection_error": inspection_error,
            "worktree_path": run.worktree_path,
        },
        next_instruction=(
            f"That work exists only {where}, which abort deletes. {keep}, then abort "
            "again with --force to discard the rest."
        ),
        next_command="agentic-preflight abort --force",
    )


def _inventory(session: Session):
    """Reconcile the three inventories before classifying run records."""
    store = session.store
    repo = session.repo_root
    known_runs = set(store.list_runs())
    active = store.list_active()
    for owner_id, active_run_id in list(active.items()):
        if active_run_id not in known_runs:
            try:
                store.load_run(active_run_id)
            except UnknownRun:
                store.clear_active_if(owner_id, active_run_id)
            except RunReadError:
                known_runs.add(active_run_id)
            else:
                known_runs.add(active_run_id)
    active = store.list_active()
    active_run_ids = set(active.values())
    known_runs.update(active_run_ids)
    live_worktrees = {
        record["branch"].removeprefix("refs/heads/ap/"): record["worktree"]
        for record in gitx.list_worktrees(repo)
        if "worktree" in record and record.get("branch", "").startswith("refs/heads/ap/")
    }
    # ``for-each-ref`` prints bare names. ``git branch`` decorates the current
    # branch with ``*`` and one checked out in a linked worktree with ``+``.
    ap_branches = {
        line
        for line in gitx.out(
            repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/ap/"
        ).splitlines()
        if line
    }
    return known_runs, active, active_run_ids, live_worktrees, ap_branches


def _classify_abandoned(
    session: Session, run: RunDoc, active: dict[str, str], active_ids: set[str]
):
    """Return the first applicable abandonment reason."""
    start_in_progress = run.state in {
        State.CREATED,
        State.WORKTREE_READY,
        State.SYNC_RUNNING,
        State.SETUP_FAILED,
    }
    if not Path(run.source_worktree_path).exists():
        return "source worktree disappeared"
    if active.get(run.source_worktree_id) != run.run_id:
        return "source worktree lease disappeared"
    if not start_in_progress and head_moved(session, run) is not None:
        return "source worktree moved"
    if run.run_id not in active_ids:
        return "run has no active worktree lease"
    return None


def _collect_run(
    session: Session,
    run_id: str,
    active: dict[str, str],
    active_run_ids: set[str],
    *,
    force: bool,
) -> tuple[bool, dict | None, bool]:
    """Classify and, when safe, reclaim one run record."""
    store = session.store
    try:
        run = store.load_run(run_id)
    except RunReadError as exc:
        return False, exc.details(), True
    except UnknownRun:
        return (
            False,
            {
                "run_id": run_id,
                "path": str(store.run_path(run_id)),
                "reason": "missing",
                "diagnostic": "Run record disappeared during collection.",
            },
            False,
        )
    terminal = run.state in (State.ABORTED, State.DONE, State.ORPHANED)
    if not terminal:
        abandoned_reason = _classify_abandoned(session, run, active, active_run_ids)
        if abandoned_reason:
            with store.try_operation(run_id) as idle:
                if not idle:
                    return (
                        False,
                        {"run_id": run_id, "reason": "run command is still executing"},
                        False,
                    )
                with store.transaction(run_id) as doc:
                    apply_action(doc, Action.ORPHAN)
                    doc.orphaned_reason = abandoned_reason
                    run = doc
                store.clear_run(run_id)
                store.append_event(run_id, {"event": "orphaned", "reason": abandoned_reason})
                terminal = True
    if not terminal:
        retained = None
        if run.fix_commits:
            # Merge-back keeps the list on the record after it lands the fixes.
            landed = not is_in_place(run) and not unlanded_after_mergeback(session, run)
            retained = {
                "run_id": run_id,
                "reason": ACTIVE_LANDED_FIXES if landed else ACTIVE_UNMERGED_FIXES,
                "fix_commits": run.fix_commits,
            }
        return False, retained, False
    store.clear_run(run_id)
    unlanded = [] if force else _unlanded_terminal_fixes(session, run)
    if unlanded:
        return (
            False,
            {
                "run_id": run_id,
                "reason": "unmerged fix commits",
                "fix_commits": unlanded,
            },
            False,
        )
    if not run.worktree_released and run.worktree_path and Path(run.worktree_path).exists():
        if not force and not is_in_place(run):
            unrecorded = _unrecorded_work(run, run.worktree_path)
            if unrecorded is not None:
                return (
                    False,
                    {"run_id": run_id, "reason": unrecorded, "worktree_path": run.worktree_path},
                    False,
                )
        try:
            release_run_worktree(session, run)
        except worktree.WorktreeLocked:
            return (
                False,
                {
                    "run_id": run_id,
                    "reason": LOCKED_WORKTREE,
                    "worktree_path": run.worktree_path,
                },
                False,
            )
        with store.transaction(run_id) as doc:
            doc.worktree_released = True
    return True, None, False


ACTIVE_UNMERGED_FIXES = "run still active with unmerged fix commits"
ACTIVE_LANDED_FIXES = "run still active; merge-back landed its fix commits"
LOCKED_WORKTREE = "validation worktree is locked"
LOCKED_WORKTREE_INSTRUCTION = (
    "A validation worktree is locked with `git worktree lock`, so it was retained; "
    "show the user each `worktree_path` in `data.retained` and ask whether to unlock it. "
    "Do not unlock it yourself."
)


def _unlanded_terminal_fixes(session: Session, run: RunDoc) -> list[str]:
    """The fix commits of a terminal isolated run that collection would lose."""
    if not run.fix_commits or is_in_place(run):
        return []
    if run.state is State.DONE:
        return unlanded_fix_commits(session.repo_root, run)
    if _fix_commits_discarded(session.store, run):
        return []
    # Orphaned, or aborted without --force: merge-back may already have landed them.
    return unlanded_after_mergeback(session, run)


def _fix_commits_discarded(store: Store, run: RunDoc) -> bool:
    """Whether ``abort --force`` already discarded this run's fix commits.

    That abort records its decision as an ``aborted`` event with ``forced``
    true. An unreadable event log, or a run that ended any other way, keeps the
    commits retained.
    """
    if run.state is not State.ABORTED:
        return False
    try:
        events = store.load_events(run.run_id)
    except OSError:
        return False
    for event in reversed(events):
        if event.get("event") == "aborted":
            return event.get("forced") is True
    return False


UNCOMMITTED_CHANGES = "validation worktree has uncommitted changes"
UNRECORDED_COMMITS = "validation worktree holds unrecorded commits"
UNINSPECTABLE_WORKTREE = "validation worktree could not be inspected"
UNRECORDED_WORK_REASONS = frozenset(
    {UNCOMMITTED_CHANGES, UNRECORDED_COMMITS, UNINSPECTABLE_WORKTREE}
)
UNRECORDED_WORK_INSTRUCTION = (
    "Validation worktrees that hold uncommitted changes or commits that `respond` never "
    "recorded, or that could not be inspected, were retained; inspect each "
    "`worktree_path` in `data.retained` and its run's `ap/<run_id>` branch, which a "
    "detached checkout does not show. `gc --force` discards any work they hold."
)


def _unrecorded_work(run: RunDoc, path: str) -> str | None:
    """Name the work that releasing a validation checkout would discard, if any.

    ``fix_commits`` lists only fixes answered with ``respond``. A commit made but
    not yet answered, or an uncommitted file, lives only in the checkout, and
    releasing it removes the worktree and branch or resets and cleans the
    runner. The checkout is releasable only when it is clean apart from copied
    files, its HEAD is the recorded head, a recorded fix, or a commit with the
    tree of the recorded head or the last recorded fix, and its validation
    branch holds no unrecorded commit that HEAD does not reach. A branch history
    that cannot be read counts as uninspectable.
    """
    try:
        uncommitted = _uncommitted_paths(run, path)
        head = gitx.rev_parse(path, "HEAD")
    except (gitx.GitError, OSError):
        # OSError: Git could not start, for example in a directory it cannot enter.
        return UNINSPECTABLE_WORKTREE
    if uncommitted:
        return UNCOMMITTED_CHANGES
    if not _head_is_recorded(run, path, head):
        return UNRECORDED_COMMITS
    # Releasing deletes the validation branch, and a checkout detached at the
    # recorded head hides what the branch holds beyond it.
    try:
        hidden = _branch_only_commits(run, path, list(run.fix_commits), head=head)
    except (UnreadableFixHistory, gitx.GitError, OSError):
        return UNINSPECTABLE_WORKTREE
    return UNRECORDED_COMMITS if hidden else None


def _head_is_recorded(run: RunDoc, path: str, head: str) -> bool:
    """Whether the checkout's ``HEAD`` adds nothing to the recorded history."""
    if head == run.head_sha or head in run.fix_commits:
        return True
    # A sync that rewrote commits, a tree-equivalent merge-back, or an empty
    # commit after the last fix can leave HEAD on a different commit with the
    # recorded head's or last fix's tree: no work is lost.
    try:
        recorded = {gitx.tree_sha(path, ref) for ref in (run.head_sha, *run.fix_commits[-1:])}
        return gitx.tree_sha(path, head) in recorded
    except (gitx.GitError, OSError):
        return False


def _uncommitted_paths(run: RunDoc, path: str) -> list[str]:
    """Paths with uncommitted changes in a validation checkout, apart from copied files.

    Untracked files count; ignored ones do not. Raises :class:`gitx.GitError` or
    :class:`OSError` when Git cannot inspect the checkout.
    """
    status = gitx.run(
        path,
        "status",
        "--porcelain",
        "-z",
        "--untracked-files=all",
        "--ignore-submodules=none",
    ).stdout
    copied = [entry.rstrip("/") for entry in run.copied_files]
    return [
        changed
        for changed in _porcelain_paths(status)
        if not any(changed == entry or changed.startswith(entry + "/") for entry in copied)
    ]


def _porcelain_paths(status: str) -> list[str]:
    """Return every path in NUL-separated ``git status --porcelain`` output."""
    paths: list[str] = []
    entries = iter(status.split("\0"))
    for entry in entries:
        if len(entry) < 4:
            continue
        paths.append(entry[3:])
        if "R" in entry[:2] or "C" in entry[:2]:
            # A rename or copy is followed by its original path.
            paths.append(next(entries, ""))
    return paths


def gc(session: Session, *, force: bool = False) -> Envelope:
    """Reconcile three sources of truth: run dirs, git worktrees, and ap/* branches.

    Anything still holding unmerged fix commits is *reported*, never removed
    without ``--force``. Reclaiming disk is not worth destroying work.
    """
    store = session.store

    known_runs, active, active_run_ids, live_worktrees, ap_branches = _inventory(session)

    removed: list[str] = []
    retained: list[dict] = []
    orphans: list[str] = []
    unreadable_retained = False

    for run_id in sorted(known_runs):
        reclaimed, retained_item, unreadable = _collect_run(
            session, run_id, active, active_run_ids, force=force
        )
        if reclaimed:
            removed.append(run_id)
        if retained_item is not None:
            retained.append(retained_item)
        unreadable_retained = unreadable_retained or unreadable

    # A worktree or branch git knows about but the store does not: reconcile by
    # reporting, so a half-created run is visible rather than silently leaked.
    orphans.extend(name for name in live_worktrees if name not in known_runs)
    for branch in ap_branches:
        run_id = branch.removeprefix("ap/")
        if run_id not in known_runs and run_id not in orphans:
            orphans.append(run_id)

    reclaimed_runners = _reclaim_released_runners(
        session, known_runs, {item["run_id"] for item in retained if "run_id" in item}
    )
    # After runner reclamation, which reads the records that name each runner.
    pruned, prune_failures = _prune_expired_records(session, removed)
    retained.extend(prune_failures)
    known_runs.difference_update(pruned)

    legacy = worktree.legacy_worktrees(session.repo_root, session.config.worktree.root)
    unrecorded_retained = any(item.get("reason") in UNRECORDED_WORK_REASONS for item in retained)
    locked_retained = any(item.get("reason") == LOCKED_WORKTREE for item in retained)
    # An interrupted notes fetch or publication can leave its temporary ref.
    with store.resource("notes"):
        gitx.sweep_notes_staging_refs(session.repo_root)

    return Envelope(
        data=GcData(
            removed=removed,
            pruned=pruned,
            retained=retained,
            orphans=orphans,
            reclaimed_runners=reclaimed_runners,
            legacy_worktrees=legacy,
            runs_known=sorted(known_runs),
            active=store.list_active(),
            # Summaries written for the runs this collection orphaned.
            telemetry=[
                report
                for run_id in sorted(known_runs)
                if (report := telemetry.take_report(run_id)) is not None
            ],
        ),
        next_instruction=_gc_instruction(
            unreadable=unreadable_retained,
            unrecorded=unrecorded_retained,
            locked=locked_retained,
            orphans=bool(orphans),
            legacy=bool(legacy),
        ),
        next_command=(
            "agentic-preflight gc --force"
            if orphans
            and not force
            and not unreadable_retained
            and not unrecorded_retained
            and not locked_retained
            else None
        ),
    )


LEGACY_WORKTREES_INSTRUCTION = (
    "Validation worktrees remain at the old sibling default location; "
    "inspect each and remove it with `git worktree remove <path>` if unneeded."
)


def _gc_instruction(
    *, unreadable: bool, unrecorded: bool, locked: bool, orphans: bool, legacy: bool
) -> str | None:
    """Every instruction that applies to this collection, in a fixed order.

    One retained run must not hide the guidance for another, such as an
    uncommitted-changes run hiding that a locked worktree must not be unlocked.
    """
    parts = [
        text
        for applies, text in (
            (unreadable, RUN_READ_RECOVERY),
            (unrecorded, UNRECORDED_WORK_INSTRUCTION),
            (locked, LOCKED_WORKTREE_INSTRUCTION),
            (orphans, "Orphans were found; inspect them before removing."),
            (legacy, LEGACY_WORKTREES_INSTRUCTION),
        )
        if applies
    ]
    return " ".join(dict.fromkeys(parts)) or None


def _retention_days(session: Session) -> int:
    """Read ``[retention] run_days`` from the files; snapshots never carry it.

    A repository section overrides the user's, including with a shorter window:
    unlike ``[telemetry]``, retention is deliberately not restricted to the user
    file. Configuration that cannot be read deletes nothing.
    """
    try:
        return load_config(session.repo_root, tolerate_removed_keys=True).retention.run_days
    except ConfigError:
        return 0


def _prune_expired_records(
    session: Session, reclaimed: list[str]
) -> tuple[list[str], list[dict[str, str]]]:
    """Delete reclaimed run records that last changed before the retention window.

    Only runs this collection just reclaimed are candidates: terminal, with no
    unlanded fix commits and a released worktree. A run whose command is still
    executing is left for the next collection.
    """
    days = _retention_days(session)
    if days == 0:
        return [], []
    store = session.store
    cutoff = datetime.now(UTC) - timedelta(days=days)
    pruned: list[str] = []
    failures: list[dict[str, str]] = []
    for run_id in reclaimed:
        try:
            run = store.load_run(run_id)
        except StoreError:
            continue
        if run.state not in TERMINAL_STATES or run.updated_at is None:
            continue
        try:
            updated = datetime.fromisoformat(run.updated_at)
        except ValueError:
            continue
        if (updated if updated.tzinfo else updated.replace(tzinfo=UTC)) >= cutoff:
            continue
        with store.try_operation(run_id) as idle:
            if not idle:
                continue
            error = _delete_run_contents(store, run_id)
        if error is not None:
            failures.append(
                {
                    "run_id": run_id,
                    "reason": "expired run record could not be deleted",
                    "error": error[:500],
                }
            )
            continue
        # The lock file goes after release: Windows cannot delete an open file. A
        # command that took the lock in between finds no record and leaves it.
        with suppress(OSError):
            store.operation_lock_path(run_id).unlink()
            store.run_dir(run_id).rmdir()
        pruned.append(run_id)
    return pruned, failures


def _delete_run_contents(store: Store, run_id: str) -> str | None:
    """Delete everything in a run's directory but its operation lock, record last.

    Called under the run's operation lock, so no command can start on the run
    while its files disappear. Keeping ``run.json`` until the end means a deletion
    that fails partway leaves a record the next collection prunes again.
    """
    lock = store.operation_lock_path(run_id)
    record = store.run_path(run_id)
    try:
        for entry in store.run_dir(run_id).iterdir():
            if entry in (lock, record):
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        record.unlink(missing_ok=True)
    except OSError as exc:
        return str(exc)
    return None


def _reclaim_released_runners(
    session: Session, known_runs: set[str], retained_run_ids: set[str]
) -> list[str]:
    """Remove released reusable runners that no existing source worktree can use.

    Candidates are the current reusable runner location plus any ``runner``
    checkout a run record names and registered runners under the old sibling
    default, covering runners left at older per-checkout locations. A runner is
    kept while it is leased on a branch or
    while any run record naming it still has an existing source worktree, or
    while a record naming it fails validation or is retained by collection.
    Locked or dirty runners are preserved, and Git removal failures never trigger
    direct directory deletion. An unreadable record that names
    another path blocks nothing; a record whose top-level fields cannot be read
    at all blocks reclamation of every runner, because it might name any of them.
    """
    repo = session.repo_root
    registered = {
        Path(record["worktree"]).resolve(): record
        for record in gitx.list_worktrees(repo)
        if "worktree" in record
    }

    # (runner path, source worktree path, record preserved)
    users: list[tuple[Path, str | None, bool]] = []
    for run_id in sorted(known_runs):
        fields = session.store.peek(run_id, "worktree_path", "source_worktree_path")
        if fields is None:
            return []  # cannot tell which runner this record names
        if not fields.get("worktree_path"):
            continue
        try:
            # Only lifecycle fields matter here, so read the way gc orphaning
            # does: a snapshot holding a removed config key does not pin a runner.
            session.store.load_run(run_id)
            preserved = run_id in retained_run_ids
        except RunReadError:
            preserved = True
        except UnknownRun:
            continue
        source = fields.get("source_worktree_path")
        users.append(
            (
                Path(str(fields["worktree_path"])).resolve(),
                str(source) if source else None,
                preserved,
            )
        )

    candidates = {(session.store.worktrees_dir / "runner").resolve()}
    candidates.update(path for path, _, _ in users if path.name == "runner")
    candidates.update(
        path
        for path in registered
        if path.name == "runner" and worktree.LEGACY_DIRNAME in path.parts
    )

    reclaimed: list[str] = []
    for runner in sorted(candidates):
        record = registered.get(runner)
        if record is None:
            continue
        missing = "prunable" in record or not runner.exists()
        if "detached" not in record or "locked" in record:
            continue  # leased on a branch: a run may still own commits there
        in_use = any(
            path == runner and (preserved or (source is not None and Path(source).exists()))
            for path, source, preserved in users
        )
        if any(path == runner and preserved for path, _, preserved in users):
            continue
        if in_use and not missing:
            continue
        try:
            if runner.exists() and not gitx.is_clean(runner):
                continue
            removed = gitx.run(repo, "worktree", "remove", "--force", str(runner), check=False)
        except gitx.GitError:
            continue
        if removed.returncode == 0:
            reclaimed.append(str(runner))
    return reclaimed


def _hook_status(repo: Path) -> HookStatus:
    """Inspect the effective hook without compromising status as the recovery path."""
    path: Path | None = None
    try:
        path = gitx.hook_path(repo, "pre-push")
        return HookStatus(path=str(path), active=hook.contains_hook_check(path))
    except Exception as exc:  # noqa: BLE001 - status must survive every hook-path failure
        message = str(exc).strip()
        reason = message.splitlines()[0][:200] if message else type(exc).__name__
        return HookStatus(
            path=str(path) if path is not None else None,
            active=False,
            error=reason,
        )


def _status_all(session: Session) -> Envelope:
    """Return the clone-wide run inventory, including unreadable records."""
    active = session.store.list_active()
    active_run_ids = set(active.values())
    summaries = []
    for known_run_id in sorted(set(session.store.list_runs()) | active_run_ids):
        try:
            known = session.store.load_run(known_run_id)
        except RunReadError as exc:
            summaries.append(
                {**exc.details(), "readable": False, "active": known_run_id in active_run_ids}
            )
            continue
        except UnknownRun:
            summaries.append(
                {
                    "run_id": known_run_id,
                    "path": str(session.store.run_path(known_run_id)),
                    "reason": "missing",
                    "diagnostic": "Run record is missing.",
                    "readable": False,
                    "active": known_run_id in active_run_ids,
                }
            )
            continue
        summaries.append(
            {
                "run_id": known.run_id,
                "state": known.state.value,
                "branch": known.branch,
                "source_worktree_path": known.source_worktree_path,
                "worktree_path": known.worktree_path,
                "active": known.run_id in active_run_ids,
                "orphaned_reason": known.orphaned_reason,
                "updated_at": known.updated_at,
            }
        )
    return Envelope(
        data=StatusData(active=active, runs=summaries, count=len(summaries)),
        next_instruction=RUN_READ_RECOVERY
        if any(item.get("readable") is False and item["reason"] != "missing" for item in summaries)
        else None,
    )


def _try_advance_evidence(session: Session, run: RunDoc, findings):
    """Discover reusable evidence without compromising status as recovery."""
    reuse_error = None
    if (
        run.state
        not in {
            State.REVIEW_AWAITING_FINDINGS,
            State.REVIEW_GREEN,
            State.DOCS_AWAITING_FINDINGS,
            State.DOCS_GREEN,
            State.LINT_GREEN,
        }
        or head_moved(session, run) is not None
        or restart_limit_reached(run)
        # Advancing could reopen review on a run that must be aborted.
        or unpublishable(run)
    ):
        return run, findings, reuse_error
    from . import evidence

    with session.store.try_operation(run.run_id) as idle:
        if idle:
            try:
                if not run.evidence_discovered:
                    run = evidence.discover(session, run)
                run = evidence.advance(session, run)
                findings = session.store.load_findings(run.run_id)
            except (WrongState, MaxRestarts, OSError, gitx.GitError) as exc:
                reuse_error = str(exc)
                try:
                    recovered = session.store.load_run(run.run_id)
                    recovered_findings = session.store.load_findings(run.run_id)
                except (OSError, ValueError, StoreError):
                    pass
                else:
                    run, findings = recovered, recovered_findings
    return run, findings, reuse_error


def _set_status_next(
    session: Session, run: RunDoc, envelope: Envelope, data: StatusData, *, stale: bool
) -> None:
    """Choose the recovery instruction for the current run state; ``data`` is the envelope's."""
    if not session.source_worktree_available:
        envelope.next_instruction = (
            "The recorded source worktree no longer exists. Inspection remains available; "
            "run `gc` from another worktree in this clone to reconcile the abandoned run."
        )
        envelope.next_command = "agentic-preflight gc"
    elif restart_limit_reached(run):
        # Ahead of the stale hint: starting again would reset the counter, and
        # that is the person's decision, not the default next move.
        envelope.next_instruction = RESTART_LIMIT_INSTRUCTION
        envelope.next_command = None
    elif unpublishable(run):
        # The envelope already points at `abort`. No hint below may replace it:
        # each one leads back to a command that refuses this run.
        return
    elif stale:
        envelope.next_instruction = (
            "This run is stale: the source worktree moved after review began. From that "
            "source worktree, start again with the same intent; the stale run will be "
            "preserved as ORPHANED."
        )
        envelope.next_command = start_command(
            run.intent,
            base_ref=run.base_ref,
            default_base_ref=session.config.general.base_ref,
            producer=run.producer,
        )
    elif run.setup_failure is not None and run.setup_failure.scope == "baseline":
        envelope.next_instruction = run.setup_failure.next_instruction
        envelope.next_command = run.setup_failure.next_command
    elif run.state is State.MERGEBACK_CONFLICT:
        conflict = next(
            (
                event
                for event in reversed(session.store.load_events(run.run_id))
                if event.get("event") == "mergeback_conflict"
            ),
            None,
        )
        data.mergeback_conflict = conflict
        envelope.next_instruction = (
            "Use the durable conflict report below, resolve the affected paths, "
            "then retry mergeback; completed verification stages are retained."
        )
        envelope.next_command = "agentic-preflight mergeback"
    elif run.state in (State.REVIEW_GREEN, State.DOCS_GREEN):
        # The stage is green, but the run cannot leave it until each open
        # finding is answered, and `respond` is legal only here.
        unresolved = unresolved_findings(session, session.store.load_findings(run.run_id))
        unresolved_next_hint(session, envelope, unresolved)


def status(session: Session, *, all_runs: bool = False) -> Envelope:
    """Legal in every state, and the universal recovery entry point.

    Expected record-read failures remain inspectable. Unexpected programming or
    global inventory failures still surface rather than claiming records vanished.
    """
    if all_runs:
        return _status_all(session)

    hook_status = _hook_status(session.caller_root)
    run_id = session.active_run_id()
    if not run_id:
        return Envelope(
            data=StatusData(has_run=False, hook=hook_status),
            next_instruction="No run is active. Start one.",
            next_command=START_COMMAND,
        )

    try:
        run = session.store.load_run(run_id)
    except UnknownRun:
        if session.selected_run_id is None:
            session.store.clear_active_if(session.owner_id, run_id)
        return Envelope(
            data=StatusData(has_run=False, dangling_run_id=run_id, hook=hook_status),
            next_instruction="The recorded run is missing. Start a fresh one.",
            next_command=START_COMMAND,
        )
    except RunReadError as exc:
        return Envelope(
            run_id=run_id,
            data=StatusData(
                has_run=True,
                readable=False,
                read_failure=exc.details(),
                hook=hook_status,
            ),
            next_instruction=RUN_READ_RECOVERY,
        )

    if run.state in (State.ABORTED, State.DONE, State.ORPHANED) and session.selected_run_id is None:
        session.store.clear_run(run.run_id)
        return Envelope(
            data=StatusData(
                has_run=False,
                previous_run_id=run.run_id,
                previous_state=run.state.value,
                hook=hook_status,
            ),
            next_instruction="The previous run is terminal. Start a new one.",
            next_command=START_COMMAND,
        )

    # A run this release will not publish is reported as it stands, with `abort`
    # as its next move; an evidence failure would name a repair it cannot use.
    if not unpublishable(run) and run.state not in {State.ABORTED, State.DONE, State.ORPHANED}:
        from . import evidence

        try:
            evidence.verify_origins(session, run, run.evidence)
        except StageEvidenceInvalid as exc:
            data = StatusData(
                has_run=True,
                readable=True,
                evidence_valid=False,
                evidence_failure={"code": exc.code, **exc.data},
                hook=hook_status,
            )
            envelope = envelope_for(
                run,
                data=data,
                next_instruction=exc.next_instruction,
                next_command=exc.next_command,
            )
            if not session.source_worktree_available:
                _set_status_next(session, run, envelope, data, stale=False)
            return envelope

    findings = session.store.load_findings(run_id)
    run, findings, reuse_error = _try_advance_evidence(session, run, findings)
    summary = {status.value: 0 for status in FindingStatus}
    for finding in findings:
        summary[finding.status.value] += 1
    assessment = assess_risk(session, run.changed_files, findings)

    tip = head_moved(session, run)
    pending_mergeback = run.state is State.MERGEBACK_PENDING and run.mergeback_attempt is not None
    stale = run.state is not State.MERGEBACK_CONFLICT and (
        run.stale or (not pending_mergeback and tip is not None)
    )

    status_data = StatusData(
        has_run=True,
        hook=hook_status,
        seq=run.seq,
        branch=run.branch,
        base_ref=run.base_ref,
        head_sha=run.head_sha,
        source_head_sha=run.source_head_sha,
        intent=run.intent,
        intent_source=run.intent_source,
        producer=run.producer.model_dump(mode="json") if run.producer else None,
        sync={
            "remote": run.sync_remote,
            "base_ref": run.sync_base_ref,
            "base_sha": run.sync_base_sha,
        },
        current_tip=tip or run.head_sha,
        stale=stale,
        worktree_path=run.worktree_path,
        source_worktree_id=run.source_worktree_id,
        source_worktree_path=run.source_worktree_path,
        source_worktree_available=session.source_worktree_available,
        owner_ids=run.owner_ids,
        worktree_branch=run.worktree_branch,
        worktree_mode=worktree_mode(run),
        worktree_released=run.worktree_released,
        config_digest=run.config_digest,
        pr_mode=session.config.pr.mode,
        automated_cleanup=session.config.pr.automated_cleanup,
        approval_mode=session.config.approval.mode,
        gate_token=run.gate_token,
        pushed_sha=run.pushed_sha,
        fix_commits=run.fix_commits,
        validation_restarts=run.validation_restarts,
        max_restarts=max_restarts(run),
        needs_human=restart_limit_reached(run),
        mergeback_attempt=(
            run.mergeback_attempt.model_dump(mode="json") if run.mergeback_attempt else None
        ),
        review_coverage=(
            run.review_coverage.summary() if run.review_coverage is not None else None
        ),
        stages={
            stage.value: record.model_dump(mode="json") for stage, record in run.stages.items()
        },
        setup_failure=(
            run.setup_failure.model_dump(mode="json") if run.setup_failure is not None else None
        ),
        # Names only: contents are never read, logged, or echoed anywhere.
        copied_files=run.copied_files,
        findings=[f.model_dump(mode="json") for f in findings],
        findings_summary=summary,
        applicability={
            stage.value: value.model_dump(mode="json") for stage, value in run.applicability.items()
        },
        risk=assessment.model_dump(mode="json"),
    )
    if reuse_error is not None:
        status_data.reuse_error = reuse_error
    envelope = envelope_for(run, data=status_data)
    _set_status_next(session, run, envelope, status_data, stale=stale)
    return envelope

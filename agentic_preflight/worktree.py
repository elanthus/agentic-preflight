"""Validation checkout lifecycle, and containment of local environment files.

In-place runs use the caller's already-dedicated checkout. Isolated runs happen
on ``ap/<run_id>``: strict worktrees die at the end of a run, while the reusable
runner is reset and detached while retaining ignored caches for its next lease.

The copied-file guards deserve their own note, because they defend against a
*secret leak*, not an inconvenience. The agent commits inside the worktree, so
an un-ignored ``.env`` copied in could be swept up by ``git add -A``,
cherry-picked onto the real branch at merge-back, and pushed. Git's
``info/exclude`` lives in the common dir and is shared across worktrees, so
there is no clean per-worktree exclude to lean on. Two independent guards
instead:

1. **Preflight refusal** (:func:`copy_files`): refuse to copy anything git is
   not already ignoring.
2. **Commit-content invariant** (:func:`assert_commit_is_clean_of`): reject any
   commit whose changed-file set intersects ``copy_files``, checked against the
   commit itself rather than against ignore rules.

They are independent on purpose: a ``.gitignore`` edited mid-run cannot open the
hole, because guard 2 never consults ``.gitignore``.
"""

from __future__ import annotations

import os
import shutil
from hashlib import sha256
from pathlib import Path

from . import fileperms, gitx
from .stages import shellstage


class WorktreeError(Exception):
    """The worktree could not be created or removed."""


class WorktreeLocked(WorktreeError):
    """Git refused to remove a worktree that ``git worktree lock`` protects."""


class CopyRefused(Exception):
    """A ``copy_files`` entry is not gitignored, so copying it is unsafe."""


class CopiedFileInCommit(Exception):
    """A commit touches a path that was copied into the worktree."""


def default_root(repo: Path | str) -> Path:
    """Return a stable per-clone directory under the user cache, outside ``.git``.

    Keeping worktrees under the git common directory makes Jest ignore the
    entire checkout. A cache directory avoids making the repository
    itself dirty and keeps identically named clones separate.

    The location is keyed on the clone, not the checkout: the main checkout
    and every linked worktree of one clone resolve to the same directory, so
    reusable mode keeps a single runner per clone.
    """
    common = gitx.git_common_dir(Path(repo).resolve()).resolve()
    identity = sha256(str(common).encode()).hexdigest()[:12]
    repo = common.parent if common.name == ".git" else common
    name = repo.name.removesuffix(".git") or "repo"
    return cache_parent() / f"{name}-{identity}"


def resolve_root(repo: Path | str, configured: str | None = None) -> Path:
    """Resolve an optional root while preserving external-worktree isolation."""
    repo = Path(repo).resolve()
    path = Path(configured).expanduser() if configured else default_root(repo)
    resolved = (path if path.is_absolute() else repo.parent / path).resolve()
    if resolved.is_relative_to(repo):
        raise WorktreeError(
            f"[worktree] root must be outside the repository; got {resolved}. "
            "An external path keeps git status clean and lets Jest discover tests."
        )
    # A linked checkout's Git common directory lies outside the checkout itself.
    common = gitx.git_common_dir(repo).resolve()
    if resolved.is_relative_to(common):
        raise WorktreeError(
            f"[worktree] root must be outside the Git directory; got {resolved}. "
            "Test runners such as Jest ignore checkouts inside it."
        )
    return resolved


def cache_parent() -> Path:
    """Return the shared parent of every default validation worktree.

    ``$XDG_CACHE_HOME/agentic-preflight/worktrees`` when ``XDG_CACHE_HOME`` is
    an absolute path (relative values are invalid per the XDG spec and are
    ignored), otherwise ``~/.cache/agentic-preflight/worktrees``.
    """
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".cache"
    return base / "agentic-preflight" / "worktrees"


LEGACY_DIRNAME = ".agentic-preflight-worktrees"
"""Sibling directory that held isolated worktrees before the cache default."""


def legacy_worktrees(repo: Path | str, configured: str | None = None) -> list[str]:
    """Return registered worktrees still under the old sibling default location.

    Report remaining registered worktrees after preserve-first reclamation. A
    worktree under an explicitly configured ``[worktree] root`` is in use, even
    when that root reuses the old directory name, so it is not reported.
    """
    current = resolve_root(repo, configured) if configured else None
    return [
        record["worktree"]
        for record in gitx.list_worktrees(repo)
        if "worktree" in record
        and LEGACY_DIRNAME in Path(record["worktree"]).parts
        and not (current and Path(record["worktree"]).resolve().is_relative_to(current))
    ]


def create(repo: Path | str, *, path: Path | str, branch: str, head_sha: str) -> Path:
    """Add a worktree at ``head_sha`` and put it on its own branch.

    Detached-then-branch rather than ``worktree add -b``: it keeps the failure
    mode legible when the branch name is already taken, instead of git picking
    something surprising.
    """
    path = Path(path)
    repo = Path(repo)

    existing = gitx.run(repo, "rev-parse", "--verify", branch, check=False)
    if existing.returncode == 0:
        raise WorktreeError(f"branch {branch} already exists; refusing to reuse it for a new run")

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        gitx.run(repo, "worktree", "add", "--detach", str(path), head_sha)
    except gitx.GitError as exc:
        raise WorktreeError(str(exc)) from exc

    try:
        gitx.run(path, "switch", "-c", branch)
    except gitx.GitError as exc:
        gitx.run(repo, "worktree", "remove", "--force", str(path), check=False)
        raise WorktreeError(str(exc)) from exc

    return path


def reusable_lease(path: Path | str) -> str | None:
    """What the reusable runner at ``path`` is leased on, or ``None`` when it is free.

    A released runner is detached, and a runner that does not exist yet is free.
    A path that is not a linked worktree raises :class:`WorktreeError`.
    """
    path = Path(path)
    if not path.exists():
        return None
    if not (path / ".git").is_file():
        raise WorktreeError(f"reusable runner path exists but is not a linked worktree: {path}")
    try:
        current = gitx.current_branch(path)
    except gitx.NotOnBranch as exc:
        return exc.ref
    return None if current == "HEAD" else f"branch {current!r}"


def leased_message(path: Path | str, lease: str) -> str:
    """The refusal for a leased runner when the run that holds it is not known."""
    return (
        f"reusable runner {path} is still leased on {lease}; "
        "run `agentic-preflight status --all` to find the run that holds it. "
        "`agentic-preflight gc` releases the runner of a run that has ended"
    )


def acquire_reusable(repo: Path | str, *, path: Path | str, branch: str, head_sha: str) -> Path:
    """Create or lease the repository's single persistent validation runner.

    A released runner is always detached. Finding it on a branch means a prior
    run may still own commits there, so acquisition refuses instead of guessing
    that the branch is disposable.
    """
    repo = Path(repo)
    path = Path(path)
    if not path.exists():
        return create(repo, path=path, branch=branch, head_sha=head_sha)

    lease = reusable_lease(path)
    if lease is not None:
        raise WorktreeError(leased_message(path, lease))
    if gitx.run(repo, "rev-parse", "--verify", branch, check=False).returncode == 0:
        raise WorktreeError(f"branch {branch} already exists; refusing to reuse it for a new run")

    # Non-ignored leftovers are never caches. Ignored directories deliberately
    # survive so dependency and build caches do not churn between validations.
    gitx.run(path, "reset", "--hard", head_sha)
    gitx.run(path, "clean", "-fd")
    gitx.run(path, "switch", "-c", branch, head_sha)
    return path


def release_reusable(
    repo: Path | str,
    path: Path | str,
    *,
    branch: str | None,
    copied_files: list[str] | tuple[str, ...] = (),
) -> None:
    """Release a persistent runner while retaining only ignored caches.

    Copied secret-bearing files are removed explicitly because ``git clean``
    correctly preserves ignored files. The run branch is deleted only after the
    checkout is detached, leaving commits protected by the caller's lifecycle
    checks until the final release step.
    """
    repo = Path(repo)
    path = Path(path)
    if not path.exists():
        return
    for entry in copied_files:
        candidate = path / entry
        if candidate.is_symlink() or candidate.is_file():
            candidate.unlink(missing_ok=True)

    gitx.run(path, "reset", "--hard")
    gitx.run(path, "clean", "-fd")
    gitx.run(path, "switch", "--detach")
    if branch:
        gitx.run(repo, "branch", "-D", branch, check=False)


def remove(repo: Path | str, path: Path | str, *, branch: str | None = None) -> None:
    """Tear down the worktree and its branch. Copied files die with it.

    A worktree that ``git worktree lock`` protects is refused on purpose, so it
    is reported with :class:`WorktreeLocked` and left in place with its branch.
    Any other refusal falls back to deleting the directory.
    """
    removal = gitx.run(repo, "worktree", "remove", "--force", str(path), check=False)
    if removal.returncode != 0 and Path(path).exists():
        reason = lock_reason(repo, path)
        if reason is not None:
            raise WorktreeLocked(locked_message(path, reason, "so it was not removed"))
    if Path(path).exists():
        shutil.rmtree(path, ignore_errors=True)
    if branch:
        gitx.run(repo, "branch", "-D", branch, check=False)
    gitx.run(repo, "worktree", "prune", check=False)


def locked_message(path: Path | str, reason: str, consequence: str) -> str:
    """The user-facing refusal for a locked worktree; never invites the agent to unlock it."""
    detail = f" ({reason})" if reason else ""
    return (
        f"worktree {path} is locked{detail}, {consequence}. "
        "Someone locked it on purpose: show this to the user and do not unlock "
        "it yourself. Retry only after the user unlocks it."
    )


def lock_reason(repo: Path | str, path: Path | str) -> str | None:
    """The lock reason of the registered worktree at ``path``, or ``None`` if unlocked.

    An empty string means locked without a reason. A worktree list that cannot
    be read is treated as unlocked, which keeps the previous removal behavior.
    """
    try:
        records = gitx.list_worktrees(repo)
        target = Path(path).resolve()
    except (gitx.GitError, OSError):
        return None
    for record in records:
        listed = record.get("worktree")
        if listed is None or "locked" not in record:
            continue
        try:
            if Path(listed).resolve() == target:
                return record["locked"]
        except OSError:
            continue
    return None


def _copy_owner_only(source: Path, destination: Path) -> None:
    """Copy bytes and timestamps into a new file that is owner-only from creation.

    A copy left by an earlier run, or a symlink planted in its place, is removed
    rather than written through, and ``O_EXCL`` refuses anything that reappears.
    Creating the file at ``0o600`` leaves no window in which a secret is readable
    under the umask's mode before :func:`fileperms.restrict_to_owner` runs.
    """
    destination.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(destination, flags, fileperms.OWNER_ONLY_MODE)
    with os.fdopen(fd, "wb") as target, open(source, "rb") as origin:
        shutil.copyfileobj(origin, target)
    info = source.stat()
    os.utime(destination, ns=(info.st_atime_ns, info.st_mtime_ns))


def copy_files(
    repo: Path | str,
    worktree_path: Path | str,
    entries: list[str] | tuple[str, ...],
) -> list[str]:
    """Copy environment files into the worktree, refusing anything git can see.

    Missing entries are skipped silently; ``.env`` is a default, and not every
    repo has one. A *present but un-ignored* entry is a hard refusal.

    Ignore status is checked **in the worktree**, not in the source repo. The two
    can disagree: the worktree is checked out at ``head_sha``, so its
    ``.gitignore`` is whatever that commit contained, while the user's tree may
    have an uncommitted rule. Since the dangerous ``git add -A`` happens in the
    worktree, the worktree's view is the one that decides whether copying is safe.
    """
    repo = Path(repo)
    worktree_path = Path(worktree_path)
    copied: list[str] = []

    for entry in entries:
        source = repo / entry
        if not source.exists():
            continue
        if source.is_dir():
            raise CopyRefused(
                f"refusing to copy directory {entry!r}: [worktree] copy_files accepts "
                "files only. Use setup_command to install dependencies or prepare caches."
            )
        if not gitx.is_ignored(worktree_path, entry):
            raise CopyRefused(
                f"refusing to copy {entry!r} into the worktree: git is not ignoring it "
                f"there, so a `git add -A` could commit it and push it. "
                f"Add {entry!r} to .gitignore and commit that before running."
            )

        destination = worktree_path / entry
        destination.parent.mkdir(parents=True, exist_ok=True)
        _copy_owner_only(source, destination)
        try:
            fileperms.restrict_to_owner(destination)
        except fileperms.PermissionRestrictionError as exc:
            # The copy exists but is not owner-only, which is the state this
            # function promises never to leave behind. Remove it and refuse.
            destination.unlink(missing_ok=True)
            raise CopyRefused(
                f"refusing to copy {entry!r} into the worktree: the copy could not be "
                f"restricted to its owner ({exc.reason}), so it would be a second, "
                "less protected location for a secret."
            ) from exc
        copied.append(entry)

    return copied


def protect_in_place_files(
    repo: Path | str,
    entries: list[str] | tuple[str, ...],
) -> list[str]:
    """Validate and register local environment files without copying them.

    In-place validation already has access to the checkout's ignored files. We
    still apply the same preflight and commit-content invariants as isolated
    modes so their contents can be redacted and can never enter a repair commit.
    """
    repo = Path(repo)
    protected: list[str] = []
    for entry in entries:
        source = repo / entry
        if not source.exists():
            continue
        if source.is_dir():
            raise CopyRefused(
                f"refusing to protect directory {entry!r}: [worktree] copy_files "
                "accepts files only. Use setup_command to prepare directories."
            )
        if not gitx.is_ignored(repo, entry):
            raise CopyRefused(
                f"refusing to use {entry!r} during in-place validation: git is not "
                "ignoring it, so a `git add -A` could commit and push it. "
                f"Add {entry!r} to .gitignore and commit that before running."
            )
        protected.append(entry)
    return protected


def assert_commit_is_clean_of(
    worktree_path: Path | str,
    sha: str,
    entries: list[str] | tuple[str, ...],
) -> None:
    """Guard 2. Raise if ``sha`` touches any copied path.

    Checked against the commit's own changed-file set, deliberately without
    consulting ``.gitignore``; that independence is what makes this hold even
    if ignore rules change mid-run.
    """
    touched = set(gitx.commit_files(worktree_path, sha))
    offenders = sorted(touched & set(entries))
    if offenders:
        raise CopiedFileInCommit(
            f"commit {sha[:8]} touches copied file(s) {offenders}, which must never "
            f"enter a commit; these hold local environment data and are not part of "
            f"the change under review"
        )


def assert_diff_is_clean_of(
    worktree_path: Path | str,
    base_sha: str,
    head_sha: str,
    entries: list[str] | tuple[str, ...],
) -> None:
    """Raise when the cumulative resolved diff contains a copied path."""
    touched = set(gitx.changed_files(worktree_path, base_sha, head_sha))
    offenders = sorted(touched & set(entries))
    if offenders:
        raise CopiedFileInCommit(
            f"resolved diff {base_sha[:8]}..{head_sha[:8]} touches copied file(s) "
            f"{offenders}, which must never enter the reviewed or published change"
        )


def assert_paths_are_ignored(
    worktree_path: Path | str,
    entries: list[str] | tuple[str, ...],
) -> None:
    """Recheck the ignore invariant after a human changes the source tree."""
    offenders = sorted(entry for entry in entries if not gitx.is_ignored(worktree_path, entry))
    if offenders:
        raise CopyRefused(
            f"resolved source no longer ignores copied file(s) {offenders}; restore the "
            "committed ignore rules before adopting the human resolution"
        )


def run_setup(
    worktree_path: Path | str,
    command: str,
    *,
    timeout_seconds: int = 600,
    guarded_files: list[str] | tuple[str, ...] = (),
) -> shellstage.StageResult:
    """Run the configured setup command inside the worktree.

    Returns the result rather than raising: a failed ``uv sync`` is information
    for the caller to report, not an exception to unwind on. The command runs
    through the stage runner, so an unrunnable command is a failed result and a
    timeout kills the whole process group and reports exit 124 with the output
    captured so far. A write to any of ``guarded_files`` sets
    ``copied_files_changed`` on the result. A service that setup starts in the
    background keeps running, because the later stages may need it.
    """
    return shellstage.run_stage(
        worktree_path,
        command,
        timeout_seconds=timeout_seconds,
        guarded_files=guarded_files,
        keep_background=True,
    )

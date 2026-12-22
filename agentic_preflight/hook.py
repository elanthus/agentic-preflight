"""The pre-push hook predicate.

A pure function of Git notes and the push refs. It reads the attestation note
on each commit and no run state: no network and no mutation.
That is what keeps it inside its latency budget and what makes it safe to run on
every push. Each :class:`Decision` carries a machine-readable reason code and the
outcome of every update, so ``hook-check`` can log the decision outside the
repository (see :mod:`agentic_preflight.hooklog`) without parsing its prose.

The hook cannot call back up to the agent; it is a subprocess of the agent's
own ``git push``. So its only lever is to fail with a message written *for an
agent to read*, naming the Claude and Codex invocations so the block doubles as
a skill trigger that loops the agent back into the gate.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import gitx
from .attestation import NOTES_REF
from .evidence_transport import REF_PREFIX

#: Git's zero object ID, which names no object: 40 zeros in a SHA-1 repository and
#: 64 in a SHA-256 one. Git sends it for a remote ref that does not exist yet and
#: for the local side of a deletion.
ZERO_IDS = frozenset({"0" * 40, "0" * 64})

#: The length of a SHA-256 object ID in hexadecimal.
SHA256_ID_LENGTH = 64


def is_zero_id(value: str) -> bool:
    """Whether ``value`` is Git's zero object ID in either object format."""
    return value in ZERO_IDS


#: The environment variable through which the installed hook passes Git's first
#: pre-push argument, the remote name, to ``hook-check``. An environment variable
#: rather than an argument, so an older ``hook-check`` on PATH ignores it instead
#: of failing the push with a usage error.
REMOTE_ENV = "AGENTIC_PREFLIGHT_PUSH_REMOTE"

HOOK_SCRIPT = """#!/bin/sh
# Installed by agentic-preflight. Blocks pushes of commits with no green run.
# If agentic-preflight is not on PATH this allows the push and warns: a broken tool
# must never leave a repository you cannot push from.
if ! command -v agentic-preflight >/dev/null 2>&1; then
  echo "agentic-preflight: not found on PATH, skipping the quality gate (warn only)" >&2
  exit 0
fi
# The remote's name, for the local hook decision log. Older versions ignore it.
AGENTIC_PREFLIGHT_PUSH_REMOTE="$1"
export AGENTIC_PREFLIGHT_PUSH_REMOTE
exec agentic-preflight hook-check
"""

#: The installed hook's mode: executable by everyone who can run Git in the clone.
HOOK_MODE = 0o755

#: Hook scripts that earlier versions installed, byte for byte. ``install``
#: replaces one of these with :data:`HOOK_SCRIPT`; any other content is left alone.
PREVIOUS_HOOK_SCRIPTS: frozenset[bytes] = frozenset(
    {
        b"""#!/bin/sh
# Installed by agentic-preflight. Blocks pushes of commits with no green run.
# If agentic-preflight is not on PATH this allows the push and warns: a broken tool
# must never leave a repository you cannot push from.
if ! command -v agentic-preflight >/dev/null 2>&1; then
  echo "agentic-preflight: not found on PATH, skipping the quality gate (warn only)" >&2
  exit 0
fi
exec agentic-preflight hook-check
""",
    }
)

HOOK_MARKER = b"agentic-preflight hook-check"

# -- reason codes -------------------------------------------------------------
# Every decision has exactly one. They are a closed set: the hook decision log and
# the report count them, so a new code is a documented compatibility change.

#: Every update that needed an attestation had a valid one.
ATTESTED = "attested"
#: No update needed an attestation, and at least one moved a ref to a commit the
#: remote already has.
ALREADY_ON_REMOTE = "already_on_remote"
#: Every update deleted a ref.
DELETION = "deletion"
#: Every update was exempt (a tag, the attestation notes ref, an evidence ref, or a
#: deletion), and not every update was a deletion.
EXEMPT = "exempt"
#: Git sent no update to check.
NO_UPDATES = "no_updates"
#: ``hook-check`` could not read the repository or its configuration and allowed
#: the push without evaluating it. Set by ``hook-check``, never by :func:`evaluate`.
CONFIG_UNAVAILABLE = "config_unavailable"
#: An update would rewrite history the remote has, and force pushes are not allowed.
FORCE_PUSH_REFUSED = "force_push_refused"
#: An update's new tip has no valid attestation note for publication.
MISSING_ATTESTATION = "missing_attestation"
#: The configuration is present but not valid, and an update is unverified or rewrites
#: history.
CONFIG_INVALID = "config_invalid"

ALLOWED_REASONS = (ATTESTED, ALREADY_ON_REMOTE, DELETION, EXEMPT, NO_UPDATES, CONFIG_UNAVAILABLE)
BLOCKED_REASONS = (FORCE_PUSH_REFUSED, MISSING_ATTESTATION, CONFIG_INVALID)
REASONS = ALLOWED_REASONS + BLOCKED_REASONS

# Per-update outcomes beyond the reason codes above. None of them decides a push.
TAG = "tag"
ATTESTATION_NOTE = "attestation_note"
EVIDENCE_REF = "evidence_ref"
#: Not evaluated: an earlier update blocked the push, or the configuration was
#: unavailable.
NOT_EVALUATED = "not_evaluated"
UPDATE_OUTCOMES = (
    DELETION,
    ATTESTATION_NOTE,
    EVIDENCE_REF,
    TAG,
    ALREADY_ON_REMOTE,
    ATTESTED,
    FORCE_PUSH_REFUSED,
    MISSING_ATTESTATION,
    NOT_EVALUATED,
)


@dataclass
class RefUpdate:
    local_ref: str
    local_sha: str
    remote_ref: str
    remote_sha: str

    @property
    def is_deletion(self) -> bool:
        return is_zero_id(self.local_sha)

    @property
    def is_attestation_note(self) -> bool:
        return self.remote_ref == NOTES_REF

    @property
    def is_tag(self) -> bool:
        return self.remote_ref.startswith("refs/tags/")


def parse_stdin(text: str) -> list[RefUpdate]:
    """Parse git's pre-push stdin protocol: <local ref> <local sha> <remote ref> <remote sha>."""
    updates: list[RefUpdate] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        updates.append(RefUpdate(*parts))
    return updates


@dataclass(frozen=True)
class UpdateOutcome:
    """How the hook treated one pushed ref update."""

    update: RefUpdate
    #: One of :data:`UPDATE_OUTCOMES`.
    outcome: str
    #: Whether the update rewrites history the remote has. ``None`` when the hook
    #: did not evaluate it, because it was exempt or not reached.
    force: bool | None


@dataclass
class Decision:
    allowed: bool
    #: The machine-readable reason code, one of :data:`REASONS`.
    reason: str = ""
    #: The prose written to stderr for a blocked push. Empty when allowed.
    message: str = ""
    #: One outcome for each update, in the order Git sent them.
    updates: list[UpdateOutcome] = field(default_factory=list)


def _exemption(update: RefUpdate) -> str | None:
    """The kind of an update that needs no attestation, else ``None``."""
    if update.is_deletion:
        return DELETION
    if update.is_attestation_note:
        return ATTESTATION_NOTE
    if update.remote_ref.startswith(REF_PREFIX):
        return EVIDENCE_REF
    if update.is_tag:
        return TAG
    return None


def _allowed_reason(outcomes: Sequence[UpdateOutcome]) -> str:
    kinds = {item.outcome for item in outcomes}
    if not kinds:
        return NO_UPDATES
    if ATTESTED in kinds:
        return ATTESTED
    if ALREADY_ON_REMOTE in kinds:
        return ALREADY_ON_REMOTE
    if kinds == {DELETION}:
        return DELETION
    return EXEMPT


def unevaluated(updates: Sequence[RefUpdate], reason: str) -> Decision:
    """An allowed decision made without evaluating ``updates``, such as ``config_unavailable``."""
    return Decision(
        allowed=True,
        reason=reason,
        updates=[UpdateOutcome(update, NOT_EVALUATED, None) for update in updates],
    )


def _blocked(
    reason: str, message: str, outcomes: list[UpdateOutcome], rest: Sequence[RefUpdate]
) -> Decision:
    remaining = [UpdateOutcome(update, NOT_EVALUATED, None) for update in rest]
    return Decision(allowed=False, reason=reason, message=message, updates=outcomes + remaining)


def evaluate(
    updates: list[RefUpdate],
    *,
    is_ancestor,
    has_attestation,
    allow_force_push: bool = False,
) -> Decision:
    """Decide the push. ``is_ancestor(a, b)`` is injected so this stays pure.

    The first update that blocks decides the push, and later updates are not
    evaluated. The reason code comes from the branch that decides, never from
    the message.
    """
    outcomes: list[UpdateOutcome] = []
    for index, update in enumerate(updates):
        exemption = _exemption(update)
        if exemption is not None:
            outcomes.append(UpdateOutcome(update, exemption, None))
            continue

        forced = not is_zero_id(update.remote_sha) and not is_ancestor(
            update.remote_sha, update.local_sha
        )
        # The remote already has this commit, so the push publishes nothing new.
        already_on_remote = not is_zero_id(update.remote_sha) and is_ancestor(
            update.local_sha, update.remote_sha
        )
        # Run records and attestation notes hold only SHA-1 object IDs, so no
        # commit in a SHA-256 repository can have a valid note. Say so, rather
        # than send the agent to a run that cannot finish. Git writes every ID on
        # the pre-push stdin in the repository's object format, so a 64-character
        # local ID marks a SHA-256 repository.
        # This comes before the force-push check, whose fix cannot help here. A
        # push of a commit the remote already has still needs no attestation.
        if len(update.local_sha) == SHA256_ID_LENGTH and not already_on_remote:
            outcomes.append(UpdateOutcome(update, MISSING_ATTESTATION, forced))
            return _blocked(
                MISSING_ATTESTATION,
                _block_message(
                    update.local_sha,
                    headline="SHA-256 repositories are not supported",
                    reason=(
                        "attestation notes hold only SHA-1 object IDs, so no commit in a "
                        "SHA-256 repository can have a valid one"
                    ),
                    fix="none in this version; stop and tell the user (see COMPATIBILITY.md)",
                ),
                outcomes,
                updates[index + 1 :],
            )

        if forced and not allow_force_push:
            outcomes.append(UpdateOutcome(update, FORCE_PUSH_REFUSED, True))
            return _blocked(
                FORCE_PUSH_REFUSED,
                _block_message(
                    update.local_sha,
                    headline="force push",
                    reason=(
                        "the remote tip is not an ancestor of yours, so this rewrites "
                        "history the remote already has"
                    ),
                    fix="rebase onto the remote tip, or set [hook] allow_force_push = true",
                ),
                outcomes,
                updates[index + 1 :],
            )

        if already_on_remote:
            outcomes.append(UpdateOutcome(update, ALREADY_ON_REMOTE, forced))
            continue

        if not has_attestation(update.local_sha):
            outcomes.append(UpdateOutcome(update, MISSING_ATTESTATION, forced))
            return _blocked(
                MISSING_ATTESTATION,
                _block_message(
                    update.local_sha,
                    headline="no green run recorded for this exact SHA",
                    reason="no valid attestation note is attached to this exact SHA",
                    fix=(
                        "invoke the skill (/agentic-preflight in Claude Code, "
                        "$agentic-preflight in Codex)"
                    ),
                ),
                outcomes,
                updates[index + 1 :],
            )
        outcomes.append(UpdateOutcome(update, ATTESTED, forced))

    return Decision(allowed=True, reason=_allowed_reason(outcomes), updates=outcomes)


def evaluate_with_invalid_config(
    updates: list[RefUpdate], *, is_ancestor, has_attestation, problem: str
) -> Decision:
    """Decide the push when the configuration is present but not valid.

    A typo must not turn the check off, so an unverified commit still blocks. A
    verified one passes: verification takes its policy from the commits, not from the
    file on disk. Every rewrite blocks, because ``[hook] allow_force_push`` is unknown.
    The reason is then the configuration, because a run cannot start until it is
    valid. Correcting it cannot help a SHA-256 repository, which keeps its own message.
    """
    decision = evaluate(updates, is_ancestor=is_ancestor, has_attestation=has_attestation)
    if decision.allowed:
        return decision
    index = next(i for i, item in enumerate(decision.updates) if item.outcome in BLOCKED_REASONS)
    if decision.reason == MISSING_ATTESTATION and len(updates[index].local_sha) == SHA256_ID_LENGTH:
        return decision
    return _blocked(
        CONFIG_INVALID,
        _block_message(
            updates[index].local_sha,
            headline="not verified, and the configuration is not valid"
            if decision.reason == MISSING_ATTESTATION
            else "force push, and the configuration is not valid",
            reason=" ".join(problem.split()),
            fix=(
                "correct that configuration file, or upgrade agentic-preflight if a newer "
                "version added the key, then push again"
            ),
        ),
        decision.updates[:index],
        updates[index:],
    )


def _block_message(sha: str, *, headline: str, reason: str, fix: str) -> str:
    """Written for an agent to read and act on.

    The headline must state the *actual* cause. A force-push block that also
    claimed the commit was unverified would send the agent to re-run the gate
    when the real problem is the rewrite.
    """
    return "\n".join(
        [
            "agentic-preflight: push blocked.",
            f"  commit: {sha[:7]} ({headline})",
            f"  reason: {reason}",
            f"  fix:    {fix}",
            "  bypass: git push --no-verify   (documented escape hatch)",
        ]
    )


def contains_hook_check(path: Path) -> bool:
    """Recognize composition as well as the exact hook installed by this tool."""
    return path.is_file() and HOOK_MARKER in path.read_bytes()


def install(repo_root: Path | str, *, force: bool = False) -> tuple[Path, bool]:
    """Write the pre-push hook. Returns (path, newly_written).

    Refuses to clobber a hook we did not write: someone else's pre-push hook is
    important to their workflow, and replacing it silently would be an
    unreviewed change to it. A hook that is byte for byte one this tool
    installed earlier is replaced with the current script.

    A symlink at the hook path is replaced, never written through. Its target
    may be a tracked file, for example when ``core.hooksPath`` points into the
    repository, or a file outside the repository. A dangling link is not a hook
    Git can run, so it is replaced without ``force``. A link to exactly the
    current script is replaced with a regular file. Any other link to a file is
    judged by that file's content like any other existing hook, so a link to a
    composed or edited hook is left as it is.
    """
    path = gitx.hook_path(repo_root, "pre-push")
    hooks_dir = path.parent
    hooks_dir.mkdir(parents=True, exist_ok=True)

    if path.exists() and not force:
        # Read bytes, not text. The ownership marker is ASCII, while somebody
        # else's hook is arbitrary bytes that need not decode as UTF-8, and
        # failing to decode it must not turn "this hook is not ours, refuse to
        # touch it" into an unhandled error.
        existing = path.read_bytes()
        if HOOK_MARKER not in existing:
            raise FileExistsError(str(path))
        if existing not in PREVIOUS_HOOK_SCRIPTS and not (
            path.is_symlink() and existing == HOOK_SCRIPT.encode()
        ):
            return path, False
        # A link to exactly the current script is replaced too: a later change to
        # its target could otherwise change or disable the hook.
        # Exactly a script this tool wrote earlier, so replacing it loses nothing
        # anyone added. A composed or edited hook is never rewritten.

    if path.is_symlink():
        path.unlink()
    # O_NOFOLLOW refuses a symlink that appears after the unlink, where the
    # platform supports it. The file is created owner-only and given its final
    # mode through the open descriptor, so the mode never follows a path that was
    # swapped for a symlink after the write.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0), 0o700)
    # LF explicitly: this is a shell script executed by Git's own ``sh``, and a
    # CRLF shebang line makes the interpreter unfindable.
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(HOOK_SCRIPT)
        handle.flush()
        if hasattr(os, "fchmod"):
            os.fchmod(handle.fileno(), HOOK_MODE)
        else:  # pragma: no cover - Windows has no fchmod; chmod sets only read-only there
            path.chmod(HOOK_MODE)
    return path, True

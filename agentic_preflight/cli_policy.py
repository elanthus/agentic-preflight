"""Click adapters for attestations, approval policy, and the Git hook."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Literal

import click

from .cli_contract import ApprovalCheckData, VerifyData
from .cli_support import command, fail_usage, finish, finish_locked, read_json_file
from .envelope import Envelope, ExitCode
from .errors import AttestationFailed, NeedsHuman
from .gitx import GitError
from .models import Stage


@click.command()
@click.argument("sha", required=False)
@click.option("--purpose", type=click.Choice(["local", "publish"]), default="local")
@click.option(
    "--base",
    "base_sha",
    help="Protected base the change merges into. Defaults to the note's base branch.",
)
@click.option(
    "--signature",
    "check_signature",
    is_flag=True,
    help="With SHA, also ask the forge for the protected verifier's signature over the note.",
)
@command
def verify(
    sha: str | None,
    purpose: Literal["local", "publish"],
    base_sha: str | None,
    check_signature: bool,
) -> None:
    """Confirm an active review stage, or validate SHA's Git-note attestation."""
    if sha is None and check_signature:
        fail_usage(click.UsageError("--signature needs a SHA", ctx=click.get_current_context()))
    if sha is not None:
        from . import attestation as attestationmod
        from . import gitx

        repo_root = gitx.repo_root(Path.cwd())
        try:
            value, records, verified_base = attestationmod.verify_checked(
                repo_root, sha, purpose=purpose, base=base_sha
            )
        except (attestationmod.InvalidAttestation, GitError) as exc:
            raise _evidence_failure(
                exc, {"sha": sha, "notes_ref": attestationmod.NOTES_REF}
            ) from exc
        from . import signature as signaturemod

        signature = None
        # The statement is extra output. A failure to build it must not fail a
        # verify that passed, so it is reported as null.
        # The note is read once, so both describe the same bytes.
        payload = signaturemod.verified_blob(repo_root, value)
        try:
            statement = signaturemod.statement(repo_root, value, verified_base, payload)
        except (attestationmod.InvalidAttestation, GitError, OSError):
            statement = None
        try:
            checked = (
                signaturemod.check_verified(repo_root, value, verified_base, payload)
                if check_signature
                else None
            )
        except (attestationmod.InvalidAttestation, GitError) as exc:
            raise _evidence_failure(
                exc, {"sha": sha, "notes_ref": attestationmod.NOTES_REF}
            ) from exc
        if checked is not None:
            signature = checked._asdict()
            reason = signaturemod.failure_reason(checked)
            if reason is not None:
                key = (
                    "policy_unreadable"
                    if reason == "signature_required" and checked.required is None
                    else reason
                )
                raise AttestationFailed(
                    _SIGNATURE_FAILURES.get(key, "the signature check failed").format(
                        sha=value.sha
                    ),
                    data={
                        "sha": sha,
                        "notes_ref": attestationmod.NOTES_REF,
                        "reason": reason,
                        "signature": signature,
                    },
                    next_instruction=attestationmod.recovery(reason),
                )
        finish(
            Envelope(
                data=VerifyData(
                    verified=True,
                    purpose=purpose,
                    test_status=value.stages[Stage.TEST].status,
                    merge_requirements_satisfied=False,
                    sha=value.sha,
                    tree_sha=value.tree_sha,
                    notes_ref=attestationmod.NOTES_REF,
                    attestation=value.model_dump(mode="json"),
                    records=records,
                    signature=signature,
                    statement=statement,
                )
            )
        )
        return
    from . import runs

    finish_locked(runs.verify)


_SIGNATURE_FAILURES = {
    "signature_invalid": "the signature over the note on {sha} did not verify",
    "signature_required": (
        "the protected base requires a signature over the note on {sha}, and none could be "
        "confirmed"
    ),
    # A signature_required failure whose base policy could not be read again. The
    # forge was never asked, so nothing is known about a signature.
    "policy_unreadable": (
        "the signature over the note on {sha} could not be checked, because the "
        "protected base's policy could not be read again"
    ),
}


def _evidence_failure(exc: Exception, data: dict) -> AttestationFailed:
    from .attestation import InvalidAttestation, recovery

    reason = exc.reason if isinstance(exc, InvalidAttestation) else "git_failure"
    message = str(exc) if isinstance(exc, InvalidAttestation) else "Git evidence read failed"
    return AttestationFailed(
        message, data={**data, "reason": reason}, next_instruction=recovery(reason)
    )


@click.command("approval-check")
@click.argument("sha")
@click.option("--base", "base_sha", required=True, help="Protected pull-request base SHA.")
@click.option(
    "--reviews-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help="JSON returned by GitHub's pull-request reviews API.",
)
@click.option("--author", required=True, help="Pull-request author's GitHub login.")
@click.option(
    "--environment-approved",
    is_flag=True,
    help="Record that the configured GitHub Environment gate released this job.",
)
@click.option(
    "--report-only",
    is_flag=True,
    help="Report policy state without failing while a conditional approval job is pending.",
)
@command
def approval_check(
    sha: str,
    base_sha: str,
    reviews_file: Path,
    author: str,
    environment_approved: bool,
    report_only: bool,
) -> None:
    """Enforce configured merge handling when the attested change is high-risk."""
    from . import approval as approvalmod
    from . import attestation as attestationmod
    from . import gitx

    reviews = read_json_file(str(reviews_file), "reviews file")
    try:
        result = approvalmod.evaluate(
            gitx.repo_root(Path.cwd()),
            base_sha=base_sha,
            head_sha=sha,
            reviews=reviews,
            pull_request_author=author,
            environment_approved=environment_approved,
        )
    except (attestationmod.InvalidAttestation, GitError) as exc:
        raise _evidence_failure(exc, {"sha": sha, "base_sha": base_sha}) from exc
    except (ValueError, json.JSONDecodeError) as exc:
        raise AttestationFailed(
            f"cannot evaluate human approval: {exc}",
            data={"sha": sha, "base_sha": base_sha},
        ) from exc
    _finish_approval(result, report_only=report_only)


def _finish_approval(result: dict, *, report_only: bool) -> None:
    if result["requires_human_approval"] and not result["approved"] and not report_only:
        mode = result["approval_mode"]
        if mode == "environment":
            message = (
                "high-risk pull request requires approval through GitHub Environment "
                f"{result['approval_environment']!r}"
            )
            instruction = (
                "Approve the waiting environment deployment for the exact current head, "
                "then rerun this check with --environment-approved."
            )
        elif mode == "owner_review":
            message = (
                "high-risk pull request requires the configured owner review for its current "
                "content"
            )
            instruction = (
                "Ask the configured reviewer to approve the current head, or submit a "
                "pull-request review containing only approved on their own pull request. "
                "Then rerun this check."
            )
        else:
            message = (
                "high-risk pull request requires an eligible human approval for its current content"
            )
            instruction = (
                "Ask an eligible human other than the pull-request author to review and "
                "approve the current head, then rerun this check."
            )
        raise NeedsHuman(message, data=result, next_instruction=instruction)
    finish(Envelope(data=ApprovalCheckData.model_validate(result)))


@click.command("hook-check")
def hook_check() -> None:
    """Pre-push predicate over commit attestations. Reads stdin, writes prose to stderr.

    Deliberately not wrapped in the envelope contract: its consumer is git, not
    the agent, and git judges it by exit code alone.

    Every decision is also appended to the local hook decision log. That happens
    after the exit code and message are decided, and it cannot change either.
    """
    from . import gitx, hooklog
    from . import hook as hookmod
    from .config import Config, ConfigError, load_config

    raw = sys.stdin.read()
    updates = hookmod.parse_stdin(raw)
    remote = os.environ.get(hookmod.REMOTE_ENV)
    if not updates:
        settings = hooklog.load_settings()
        hooklog.record(
            hookmod.unevaluated([], hookmod.NO_UPDATES),
            repo_root=settings[0],
            config=settings[1],
            remote=remote,
        )
        sys.exit(int(ExitCode.OK))

    repo_root: Path | None = None
    config: Config | None = None
    problem = ""
    try:
        repo_root = gitx.repo_root(Path.cwd())
        try:
            config = load_config(repo_root)
        except ConfigError as exc:
            problem = str(exc)
    except Exception as exc:  # noqa: BLE001 - an internal failure must not block every push
        sys.stderr.write(f"agentic-preflight: hook check unavailable ({exc}); allowing push\n")
        hooklog.record(
            hookmod.unevaluated(updates, hookmod.CONFIG_UNAVAILABLE),
            repo_root=repo_root,
            config=None,
            remote=remote,
        )
        sys.exit(int(ExitCode.OK))

    # Resolving the repository identity for the log overlaps the evaluation.
    pending = hooklog.begin(repo_root=repo_root, config=config)
    root = repo_root

    def is_ancestor(a: str, b: str) -> bool:
        return gitx.is_ancestor(root, a, b)

    def has_attestation(sha: str) -> bool:
        return _has_valid_attestation(root, sha)

    if config is None:
        # Present but not valid: a typo must not turn the check off.
        decision = hookmod.evaluate_with_invalid_config(
            updates, is_ancestor=is_ancestor, has_attestation=has_attestation, problem=problem
        )
    else:
        decision = hookmod.evaluate(
            updates,
            is_ancestor=is_ancestor,
            has_attestation=has_attestation,
            allow_force_push=config.hook.allow_force_push,
        )
    if not decision.allowed:
        sys.stderr.write(decision.message + "\n")
    pending.finish(decision, remote=remote)
    sys.exit(int(ExitCode.OK if decision.allowed else ExitCode.HOOK_BLOCK))


def _has_valid_attestation(repo_root: Path, sha: str) -> bool:
    from . import attestation as attestationmod

    try:
        attestationmod.verify(repo_root, sha, purpose="publish")
    except (attestationmod.InvalidAttestation, GitError):
        return False
    return True


COMMANDS = (verify, approval_check, hook_check)


def register(group: click.Group) -> None:
    """Add the policy commands to a CLI group."""
    for cli_command in COMMANDS:
        group.add_command(cli_command)

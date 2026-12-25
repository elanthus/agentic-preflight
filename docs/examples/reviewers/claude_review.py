#!/usr/bin/env python3
"""Adapt `claude -p` output to Agentic Preflight's strict review submission."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from _reviewer_common import (
    ReviewerError,
    emit_review_output,
    read_context,
    report_error,
    reviewer_effort,
    reviewer_prompt,
    run_cli,
)

#: Claude Code ignores a long CLAUDE_CODE_TMPDIR, such as one under macOS's default temporary
#: directory, and its commands then share `/tmp/claude-<uid>` with every other session.
SHORT_TEMP = "/tmp"  # noqa: S108 - mkdtemp makes a private directory in it


def _git_directories(worktree: Path) -> list[Path]:
    """The Git directories of a linked worktree, which are outside the worktree itself."""
    try:
        marker = (worktree / ".git").read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return []  # A main checkout: `.git` is a directory inside the worktree.
    # Only the line ending is not part of the path, which can itself end in a space.
    own = (worktree / marker.removeprefix("gitdir: ").rstrip("\r\n")).resolve()
    try:
        shared = (own / "commondir").read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return [own]
    return [own, (own / shared.rstrip("\r\n")).resolve()]


def _sandbox_settings(context: dict[str, Any], scratch: Path) -> dict[str, Any]:
    """Claude Code settings that let a command write only to ``scratch``, with no network.

    ``ask`` and ``allow`` work together. Claude Code waives the ``ask`` rule for a command
    that it sandboxes, and then ``allow`` approves it. A command that would run outside the
    sandbox, because the user's own settings exclude it, still meets ``ask``, which
    ``dontAsk`` mode denies. If the CLI rejects these settings, ``allow`` goes with them, and
    ``dontAsk`` leaves only Claude Code's built-in read-only commands.
    """
    worktrees = {Path.cwd().resolve(), Path(context.get("worktree_path") or ".").resolve()}
    protected = worktrees.union(*(_git_directories(worktree) for worktree in worktrees))
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {
                "allowWrite": [str(scratch)],
                # The sandbox lets commands write to these unless they are denied.
                "denyWrite": [*sorted(map(str, protected)), "~/.npm/_logs"],
            },
            "network": {"strictAllowlist": True},
        },
        "permissions": {
            # Overrides any host that the user's own settings allow.
            "deny": ["WebFetch(domain:*)"],
            "ask": ["Bash"],
            "allow": ["Bash"],
        },
    }


@contextlib.contextmanager
def confined(context: dict[str, Any]) -> Iterator[tuple[list[str], dict[str, str]]]:
    """Yield the CLI options and environment that confine one review's commands.

    Plan mode is not a confinement: it lets Bash write. These options use the sandbox that
    Claude Code runs Bash in, which the operating system enforces. Claude Code has none on
    native Windows, so only its built-in read-only commands run there, and any command
    that the user's own settings allow.
    """
    environment = dict(os.environ)
    if sys.platform == "win32":
        yield ["--permission-mode", "dontAsk"], environment
    else:
        parent = SHORT_TEMP if os.path.isdir(SHORT_TEMP) else None
        try:
            # Unlike a plain `rmtree`, this also removes read-only directories that a command left.
            holder = tempfile.TemporaryDirectory(
                prefix="ap-", dir=parent, ignore_cleanup_errors=True
            )
        except OSError as exc:
            raise ReviewerError(f"cannot create a scratch directory: {exc}") from exc
        with holder as name:
            scratch = Path(name).resolve()
            # These tools write to the worktree by default, and fail when they cannot. Pytest
            # only warns, which fails a project that turns warnings into errors.
            ignored = "-W ignore::pytest.PytestCacheWarning"
            environment.update(
                CLAUDE_CODE_TMPDIR=str(scratch),
                RUFF_CACHE_DIR=str(scratch / "ruff"),
                MYPY_CACHE_DIR=str(scratch / "mypy"),
                COVERAGE_FILE=str(scratch / ".coverage"),
                PYTEST_ADDOPTS=f"{os.environ.get('PYTEST_ADDOPTS', '')} {ignored}".strip(),
            )
            settings = json.dumps(_sandbox_settings(context, scratch))
            yield ["--permission-mode", "dontAsk", "--settings", settings], environment


#: How a failed command's result starts when its sandbox did not: with a message from
#: bubblewrap, or from the helper that Claude Code runs inside bubblewrap. Ubuntu's AppArmor
#: restriction can let the first start and stop the second.
SANDBOX_FAILURES = ("Exit code 1\nbwrap: ", "Exit code 1\napply-seccomp: ")


def _result_text(content: object) -> str:
    """The text of a tool result, whose content is a string or a list of blocks."""
    if isinstance(content, str):
        return content
    blocks = content if isinstance(content, list) else []
    return "\n".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict))


def require_working_sandbox(output: str) -> None:
    """Raise if the CLI's event stream shows that the sandbox could not start.

    ``failIfUnavailable`` checks that bubblewrap is installed, not that the kernel or the
    container lets the sandbox run. If it cannot, every command fails, and a review that ran none
    can still report no findings.
    """
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            text = _result_text(block.get("content"))
            if block.get("is_error") and text.startswith(SANDBOX_FAILURES):
                detail = text.splitlines()[1]
                raise ReviewerError(f"Claude Code's sandbox could not start: {detail}")


def main() -> int:
    try:
        context = read_context()
        executable = os.environ.get("AP_CLAUDE_BIN", "claude")
        # These flags were verified against Claude Code 2.1.311. The CLI runs in the
        # worktree under review, so `--safe-mode` drops CLAUDE.md, skills, hooks, MCP
        # servers, and agents, and `--setting-sources user` ignores the project's
        # `.claude/settings*.json`. A branch cannot instruct or reconfigure its reviewer.
        # `--tools` leaves only what reading code needs. Claude Code's other built-in tools
        # can publish, write, or schedule, and a model that reports through ReportFindings
        # can answer in prose, while this adapter reads only the final message.
        model = os.environ.get("AP_REVIEWER_MODEL", "claude-sonnet-5")
        effort = reviewer_effort("high")
        with confined(context) as (confinement, environment):
            result = run_cli(
                [
                    executable,
                    "-p",
                    "--safe-mode",
                    "--setting-sources",
                    "user",
                    "--tools",
                    "Bash,Read",
                    "--output-format",
                    "stream-json",
                    "--verbose",
                    *confinement,
                    "--model",
                    model,
                    "--effort",
                    effort,
                ],
                reviewer_prompt(context),
                environment,
            )
        require_working_sandbox(result.stdout)
        emit_review_output(context, result.stdout)
    except ReviewerError as exc:
        return report_error(exc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

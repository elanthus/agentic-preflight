"""M3 shell stages: lint and test, resolved by config or detection."""

import contextlib
import json
import os
import random
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentic_preflight import worktree
from agentic_preflight.envelope import ExitCode
from agentic_preflight.stages import command as command_plan
from agentic_preflight.stages import shellstage
from tests.conftest import (
    commit_all,
    git,
    held_popen_prelude,
    requires_posix_permissions,
    requires_posix_signals,
    requires_windows,
    write,
)
from tests.driver import ScriptedAgent, findings_json
from tests.liveness import HeldFifo


def docs_findings_json(tmp_path, items):
    path = tmp_path / "docs-findings.json"
    path.write_text(json.dumps({"findings": items}))
    return str(path)


def config(repo, body):
    write(repo, ".agentic-preflight.toml", body)
    commit_all(repo, "configure agentic-preflight")


def complete_reopened_review(agent, tmp_path):
    context = agent.run("context")
    assert context["state"] == "REVIEW_AWAITING_FINDINGS"
    env = agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    assert env["state"] == "DOCS_GREEN"


@pytest.fixture
def docs_green(feature_repo, tmp_path):
    """A run that has cleared review and docs, ready for lint."""

    def build(config_body="[docs]\nenabled = false\n"):
        config(feature_repo, config_body)
        agent = ScriptedAgent(feature_repo)
        agent.run("start")
        agent.run("context")
        env = agent.run("submit-findings", "--file", findings_json(tmp_path, []))
        assert env["state"] == "DOCS_GREEN"
        return agent

    return build


# -- command resolution -----------------------------------------------------


def test_a_configured_command_is_used(docs_green):
    agent = docs_green(
        "[docs]\nenabled = false\n\n[commands]\nlint = 'true'\n\n[worktree]\nmode = 'reusable'\n"
    )
    env = agent.run("stage", "run", "lint")
    assert env["state"] == "LINT_GREEN"
    assert env["data"]["command"] == "true"


def test_an_explicit_command_flag_overrides_config(docs_green):
    agent = docs_green("[docs]\nenabled = false\n\n[commands]\nlint = 'false'\n")
    env = agent.run("stage", "run", "lint", "--command", "true", "--record")
    assert env["state"] == "LINT_GREEN"


def test_a_run_keeps_its_config_when_the_main_tree_config_changes(docs_green, feature_repo):
    agent = docs_green(
        "[docs]\nenabled = false\n\n[commands]\nlint = 'true'\n\n[worktree]\nmode = 'reusable'\n"
    )
    write(
        feature_repo,
        ".agentic-preflight.toml",
        "[docs]\nenabled = false\n\n[commands]\nlint = 'false'\n",
    )
    env = agent.run("stage", "run", "lint")
    assert env["state"] == "LINT_GREEN"
    assert env["data"]["command"] == "true"


def test_with_no_command_configured_detection_asks_the_agent_to_choose(docs_green):
    agent = docs_green()
    env = agent.run("stage", "run", "lint", expect=ExitCode.STAGE_FAILED)
    assert env["data"]["mode"] == "needs_command"
    assert "--command" in env["next"]["command"]


def test_detection_offers_candidates_from_the_repo(docs_green, feature_repo):
    write(feature_repo, "Makefile", "lint:\n\techo linting\n\ntest:\n\techo testing\n")
    commit_all(feature_repo, "add a makefile")
    agent = docs_green()
    env = agent.run("stage", "run", "lint", expect=ExitCode.STAGE_FAILED)
    candidates = json.dumps(env["data"]["candidates"])
    assert "make lint" in candidates


def test_detection_reads_package_json_scripts(docs_green, feature_repo):
    write(feature_repo, "package.json", json.dumps({"scripts": {"lint": "eslint ."}}))
    commit_all(feature_repo, "add package.json")
    agent = docs_green()
    env = agent.run("stage", "run", "lint", expect=ExitCode.STAGE_FAILED)
    assert "npm run lint" in json.dumps(env["data"]["candidates"])


# -- pass/fail is exit code only -------------------------------------------


def test_a_zero_exit_is_green_regardless_of_output(docs_green):
    """Never parse stdout: a tool that prints 'error' but exits 0 has passed."""
    agent = docs_green()
    env = agent.run(
        "stage", "run", "lint", "--command", "echo '3 errors found'; exit 0", "--record"
    )
    assert env["state"] == "LINT_GREEN"


def test_a_non_zero_exit_is_red_regardless_of_output(docs_green):
    agent = docs_green()
    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "echo 'all good!'; exit 1",
        "--record",
        expect=ExitCode.STAGE_FAILED,
    )
    assert env["state"] == "LINT_RED"
    assert env["data"]["exit_code"] == 1


# -- ordering ---------------------------------------------------------------


def test_docs_must_pass_before_lint_runs(feature_repo, tmp_path):
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    env = agent.run(
        "stage", "run", "lint", "--command", "true", "--record", expect=ExitCode.PRECONDITION
    )
    assert env["error"]["code"] == "wrong_state"


@pytest.mark.parametrize("path", ["docs/examples/reviewer.py", ".buildkite/deploy.py"])
def test_executable_in_documentation_or_ci_directory_cannot_skip_tests(tmp_repo, tmp_path, path):
    from tests.conftest import git

    git("switch", "-c", "feature/helper", cwd=tmp_repo)
    write(tmp_repo, path, "raise RuntimeError('broken helper')\n")
    commit_all(tmp_repo, "add executable helper")
    agent = ScriptedAgent(tmp_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("context", "--section", "docs")
    agent.run("submit-findings", "--file", docs_findings_json(tmp_path, []))
    result = agent.run("stage", "run", "lint", "--command", "true", "--record")
    assert result["state"] == "LINT_GREEN"
    assert result["next"]["command"] == "agentic-preflight stage run test"


def test_lint_runs_once_docs_are_green_and_points_to_tests(docs_green):
    agent = docs_green()
    env = agent.run("stage", "run", "lint", "--command", "true", "--record")
    assert env["state"] == "LINT_GREEN"
    assert env["next"]["command"] == "agentic-preflight stage run test"


def test_a_red_stage_can_be_retried_after_a_fix(docs_green):
    agent = docs_green()
    agent.run(
        "stage", "run", "lint", "--command", "exit 1", "--record", expect=ExitCode.STAGE_FAILED
    )
    env = agent.run("stage", "run", "lint", "--command", "true", "--record")
    assert env["state"] == "LINT_GREEN"


def test_a_committed_lint_repair_revalidates_before_the_first_test_run(docs_green, tmp_path):
    agent = docs_green()
    failed = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "exit 1",
        "--record",
        expect=ExitCode.STAGE_FAILED,
    )
    worktree = failed["data"].get("worktree_path") or agent.run("status")["data"]["worktree_path"]
    write(
        Path(worktree),
        "src/app.py",
        "def greet(name, loud=False):\n    return f'hi {name}'.strip()\n",
    )
    commit_all(Path(worktree), "repair lint failure")

    env = agent.run("stage", "run", "lint", "--command", "true", "--record")
    assert env["state"] == "REVIEW_AWAITING_FINDINGS"
    assert env["data"]["validation_restarted"] is True
    assert env["next"]["command"] == "agentic-preflight context"

    complete_reopened_review(agent, tmp_path)

    assert (
        agent.run("stage", "run", "lint", "--command", "true", "--record")["state"] == "LINT_GREEN"
    )
    assert (
        agent.run("stage", "run", "test", "--command", "true", "--record")["state"] == "TEST_GREEN"
    )


def test_a_committed_test_repair_revalidates_docs_and_lint_before_retry(docs_green, tmp_path):
    agent = docs_green()
    agent.run("stage", "run", "lint", "--command", "true", "--record")
    failed = agent.run(
        "stage",
        "run",
        "test",
        "--command",
        "exit 1",
        "--record",
        expect=ExitCode.STAGE_FAILED,
    )
    worktree = failed["data"].get("worktree_path") or agent.run("status")["data"]["worktree_path"]
    write(
        Path(worktree),
        "src/app.py",
        "def greet(name, loud=False):\n    return f'hi {name}'.strip()\n",
    )
    commit_all(Path(worktree), "repair test failure")

    env = agent.run("stage", "run", "test", "--command", "true", "--record")
    assert env["state"] == "REVIEW_AWAITING_FINDINGS"
    assert env["data"]["validation_restarted"] is True
    assert env["next"]["command"] == "agentic-preflight context"

    complete_reopened_review(agent, tmp_path)
    agent.run("stage", "run", "lint", "--command", "true", "--record")
    assert (
        agent.run("stage", "run", "test", "--command", "true", "--record")["state"] == "TEST_GREEN"
    )


# -- attempt limits ---------------------------------------------------------


def test_repeated_failures_stop_at_max_attempts(docs_green):
    """Stops an agent looping forever on a stage it cannot fix.

    max_attempts = 2 means two real attempts, then a refusal on the third call.
    """
    agent = docs_green("[docs]\nenabled = false\n\n[stage]\nmax_attempts = 2\n")
    for _ in range(2):
        agent.run(
            "stage", "run", "lint", "--command", "exit 1", "--record", expect=ExitCode.STAGE_FAILED
        )
    env = agent.run(
        "stage", "run", "lint", "--command", "exit 1", "--record", expect=ExitCode.NEEDS_HUMAN
    )
    assert env["error"]["code"] == "max_attempts"
    assert env["data"]["attempts"] == 2
    assert "logs" in env["next"]["command"]


def test_cross_stage_repairs_preserve_attempt_limits(docs_green, tmp_path):
    agent = docs_green("[docs]\nenabled = false\n\n[stage]\nmax_attempts = 2\n")
    failed = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "exit 1",
        "--record",
        expect=ExitCode.STAGE_FAILED,
    )
    worktree = Path(
        failed["data"].get("worktree_path") or agent.run("status")["data"]["worktree_path"]
    )
    write(worktree, "src/app.py", "def greet(name):\n    return f'hello {name}'\n")
    commit_all(worktree, "repair first lint failure")

    restarted = agent.run("stage", "run", "lint", "--command", "true", "--record")
    assert restarted["data"]["validation_restarted"] is True
    complete_reopened_review(agent, tmp_path)
    agent.run("stage", "run", "lint", "--command", "true", "--record")
    failed = agent.run(
        "stage",
        "run",
        "test",
        "--command",
        "exit 1",
        "--record",
        expect=ExitCode.STAGE_FAILED,
    )
    worktree = Path(
        failed["data"].get("worktree_path") or agent.run("status")["data"]["worktree_path"]
    )
    write(worktree, "src/app.py", "def greet(name):\n    return f'hello, {name}'\n")
    commit_all(worktree, "repair test failure")

    restarted = agent.run("stage", "run", "test", "--command", "true", "--record")
    assert restarted["data"]["validation_restarted"] is True
    complete_reopened_review(agent, tmp_path)
    assert agent.run("status")["data"]["stages"]["lint"] == {
        "attempts": 1,
        "command": None,
        "executor": None,
        "exit_code": None,
        "fingerprint": None,
        "finished_at": None,
        "head_sha": None,
        "log_path": None,
        "output_sha256": None,
        "reason": None,
        "started_at": None,
        "status": "pending",
    }

    failed = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "exit 1",
        "--record",
        expect=ExitCode.STAGE_FAILED,
    )
    worktree = Path(
        failed["data"].get("worktree_path") or agent.run("status")["data"]["worktree_path"]
    )
    write(worktree, "src/app.py", "def greet(name):\n    return f'hi {name}'\n")
    commit_all(worktree, "repair lint failure")

    restarted = agent.run("stage", "run", "lint", "--command", "true", "--record")
    assert restarted["data"]["validation_restarted"] is True
    complete_reopened_review(agent, tmp_path)
    assert agent.run("status")["data"]["stages"]["test"]["attempts"] == 1

    env = agent.run(
        "stage", "run", "lint", "--command", "true", "--record", expect=ExitCode.NEEDS_HUMAN
    )
    assert env["error"]["code"] == "max_attempts"
    assert env["data"]["attempts"] == 2


# -- log capture ------------------------------------------------------------


def test_full_output_is_written_to_a_log_file(docs_green):
    agent = docs_green()
    env = agent.run("stage", "run", "lint", "--command", "echo hello-from-lint", "--record")
    from pathlib import Path

    log = Path(env["data"]["log_path"])
    assert "hello-from-lint" in log.read_text(encoding="utf-8")


def test_the_envelope_truncates_long_output_and_says_so(docs_green):
    agent = docs_green()
    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "for i in $(seq 1 500); do echo line-$i; done; exit 1",
        "--record",
        expect=ExitCode.STAGE_FAILED,
    )
    assert env["data"]["truncated"] is True
    assert "line-1" in env["data"]["output_head"]
    assert "line-500" in env["data"]["output_tail"]


def test_short_output_is_not_marked_truncated(docs_green):
    agent = docs_green()
    env = agent.run("stage", "run", "lint", "--command", "echo brief", "--record")
    assert env["data"]["truncated"] is False


def test_logs_command_returns_a_stage_log(docs_green):
    agent = docs_green()
    agent.run("stage", "run", "lint", "--command", "echo findable", "--record")
    env = agent.run("logs", "--stage", "lint")
    assert "findable" in env["data"]["output"]


def _logged_lint(docs_green, content: bytes):
    """A run whose stored lint log holds exactly ``content``."""
    agent = docs_green()
    agent.run("stage", "run", "lint", "--command", "echo placeholder", "--record")
    log_path = Path(agent.run("logs", "--stage", "lint")["data"]["log_path"])
    log_path.write_bytes(content)
    return agent


def test_logs_bounds_a_large_log_by_default(docs_green):
    lines = [f"line {i:07d} {'x' * 40}" for i in range(110_000)]
    content = ("\n".join(lines) + "\n").encode()
    assert len(content) >= 5 * 1024 * 1024
    agent = _logged_lint(docs_green, content)

    data = agent.run("logs", "--stage", "lint")["data"]

    assert data["truncated"] is True
    assert data["total_bytes"] == len(content)
    assert data["total_lines"] == len(lines)
    assert len(data["output"].encode()) <= 64 * 1024
    assert data["output"].splitlines() == lines[-200:]


def test_logs_default_bound_caps_bytes_before_lines(docs_green):
    lines = [f"{i:05d} {'y' * 1000}" for i in range(300)]
    content = ("\n".join(lines) + "\n").encode()
    agent = _logged_lint(docs_green, content)

    data = agent.run("logs", "--stage", "lint")["data"]

    assert data["truncated"] is True
    assert len(data["output"].encode()) <= 64 * 1024
    assert data["output"].endswith(lines[-1] + "\n")
    assert content.endswith(data["output"].encode())


def test_logs_returns_a_small_log_whole(docs_green):
    agent = _logged_lint(docs_green, b"one\ntwo\n")

    data = agent.run("logs", "--stage", "lint")["data"]

    assert data["output"] == "one\ntwo\n"
    assert data["truncated"] is False
    assert data["total_bytes"] == 8
    assert data["total_lines"] == 2


def test_logs_tail_returns_the_last_lines(docs_green):
    agent = _logged_lint(docs_green, b"".join(b"l%d\n" % i for i in range(10)))

    data = agent.run("logs", "--stage", "lint", "--tail", "3")["data"]

    assert data["output"] == "l7\nl8\nl9\n"
    assert data["truncated"] is True
    assert data["total_lines"] == 10


def test_logs_head_returns_the_first_lines(docs_green):
    agent = _logged_lint(docs_green, b"".join(b"l%d\n" % i for i in range(10)))

    data = agent.run("logs", "--stage", "lint", "--head", "2")["data"]

    assert data["output"] == "l0\nl1\n"
    assert data["truncated"] is True

    whole = agent.run("logs", "--stage", "lint", "--head", "10")["data"]
    assert whole["truncated"] is False


def test_logs_all_returns_the_whole_log(docs_green):
    content = b"z" * (200 * 1024) + b"\nend\n"
    agent = _logged_lint(docs_green, content)

    data = agent.run("logs", "--stage", "lint", "--all")["data"]

    assert data["output"].encode() == content
    assert data["truncated"] is False
    assert data["total_bytes"] == len(content)


@pytest.mark.parametrize(
    "argv",
    [
        ("--all", "--tail", "5"),
        ("--head", "1", "--tail", "1"),
        ("--all", "--head", "1"),
        ("--tail", "0"),
    ],
)
def test_logs_rejects_conflicting_or_empty_windows(docs_green, argv):
    agent = _logged_lint(docs_green, b"a\n")

    env = agent.run("logs", "--stage", "lint", *argv, expect=ExitCode.USAGE_ERROR)

    assert env["error"]["code"] == "usage_error"


def test_logs_for_a_stage_that_never_ran_is_an_error(docs_green):
    agent = docs_green()
    env = agent.run("logs", "--stage", "lint", expect=ExitCode.PRECONDITION)
    assert env["error"]["code"] == "no_log"


# -- the worktree is where stages run --------------------------------------


def test_the_command_runs_inside_the_worktree(docs_green):
    """``git rev-parse``, not ``pwd``: the latter is a shell builtin that reports
    a POSIX path even on Windows, so it cannot be compared with the worktree
    path the envelope carries."""
    agent = docs_green()
    env = agent.run(
        "stage", "run", "lint", "--command", "git rev-parse --show-toplevel", "--record"
    )
    status = agent.run("status")

    log = Path(env["data"]["log_path"]).read_text(encoding="utf-8")

    assert Path(log.strip()) == Path(status["data"]["worktree_path"])


def test_a_login_profile_that_changes_directory_does_not_move_a_shell_stage(feature_repo):
    """Shell stages run through a login shell, which sources the profile first."""
    home = Path.home()
    for profile in (".bash_profile", ".profile"):
        (home / profile).write_text('cd "$HOME"\n', encoding="utf-8")
    command = "git rev-parse --show-toplevel && exit 0"
    assert command_plan.plan(command, cwd=feature_repo).uses_shell

    result = shellstage.run_stage(feature_repo, command)

    assert result.passed, result.output
    assert Path(result.output.strip()) == Path(feature_repo)


def test_a_login_profile_cd_function_cannot_move_a_shell_stage(feature_repo):
    """Version managers and directory hooks often redefine ``cd`` in the profile."""
    home = Path.home()
    profile = 'cd() { echo "PROFILE-CD $*"; builtin cd "$HOME"; }\n'
    for name in (".bash_profile", ".profile"):
        (home / name).write_text(profile, encoding="utf-8")

    result = shellstage.run_stage(feature_repo, "git rev-parse --show-toplevel && exit 0")

    assert result.passed, result.output
    assert "PROFILE-CD" not in result.output
    assert Path(result.output.strip()) == Path(feature_repo)


def test_a_shell_stage_starts_in_a_directory_whose_name_needs_quoting(tmp_path):
    directory = tmp_path / "it's a $dir"
    directory.mkdir()
    python = Path(sys.executable).as_posix()
    command = f"\"{python}\" -c 'import os; print(os.getcwd())' && exit 0"

    result = shellstage.run_stage(directory, command)

    assert result.passed, result.output
    assert Path(result.output.strip()).resolve() == directory.resolve()


def test_dotenv_values_are_parsed_including_quotes_multiline_and_short_values(tmp_path):
    write(
        tmp_path,
        ".env",
        (
            "export SECRET=\"hunter2\"\nPIN=123\nSINGLE='quoted value'\n"
            'APOSTROPHE="it\\\'s private"\n'
            'MULTILINE="first line\nsecond line"\n'
        ),
    )

    secrets = shellstage.read_secrets(tmp_path, [".env"])

    assert "hunter2" in secrets
    assert "123" in secrets
    assert "quoted value" in secrets
    assert "it's private" in secrets
    assert "first line\nsecond line" in secrets


_DOTENV_NAMES = st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,8}", fullmatch=True)
# Unquoted values end at a newline or an inline comment and lose surrounding blanks.
_UNQUOTED = st.text(
    st.characters(min_codepoint=0x21, max_codepoint=0x7E, exclude_characters="#'\"\\"),
    min_size=1,
).flatmap(lambda head: st.just(head) | st.just(head + " " + head))
# Quoted values may hold anything. Half are drawn only from characters the parser treats
# specially, so quotes, escapes, and line breaks inside a value are common, not rare.
_QUOTED = st.text(st.sampled_from("\"'\\\n\t #=$ab"), min_size=1, max_size=12) | st.text(
    min_size=1, max_size=20
)


def _quoted(value: str, quote: str) -> str:
    escaped = value.replace("\\", "\\\\").replace(quote, "\\" + quote)
    return f"{quote}{escaped}{quote}"


@st.composite
def _dotenv_file(draw):
    """A dotenv file in every supported form, with the values a program would load."""
    lines, values = [], []
    for name in draw(st.lists(_DOTENV_NAMES, min_size=1, max_size=5)):
        form = draw(st.sampled_from(["unquoted", "'", '"']))
        value = draw(_UNQUOTED if form == "unquoted" else _QUOTED)
        rendered = value if form == "unquoted" else _quoted(value, form)
        export = draw(st.sampled_from(["", "export "]))
        lines.append(f"{export}{name}={rendered}")
        values.append(value)
    return "\n".join(lines) + "\n", values


@settings(max_examples=500)
@given(_dotenv_file())
def test_every_generated_dotenv_value_is_extracted_for_redaction(file):
    """A value the parser misses would reach stage output unredacted."""
    content, values = file
    extracted = shellstage._dotenv_values(content)
    for value in values:
        assert value in extracted


@given(st.text())
def test_any_text_parses_as_dotenv_without_raising(content):
    assert all(value for value in shellstage._dotenv_values(content))


def test_exported_dotenv_values_never_reach_stage_stdout_or_stderr(feature_repo, tmp_path):
    """Parsed dotenv values are scrubbed from both captured output streams."""
    write(
        feature_repo,
        ".env",
        'export SECRET="hunter2"\nexport PIN=123\nexport MULTILINE="first line\nsecond line"\n',
    )
    config(feature_repo, "[docs]\nenabled = false\n")
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))

    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        ('. ./.env; printf "%s %s\\n" "$SECRET" "$PIN"; printf "%s\\n" "$MULTILINE" >&2'),
        "--record",
    )
    captured_output = env["data"]["output_head"] + env["data"]["output_tail"]
    log_output = Path(env["data"]["log_path"]).read_text(encoding="utf-8")

    for secret in ("hunter2", "123", "first line", "second line"):
        assert secret not in captured_output
        assert secret not in log_output
    assert log_output == "[redacted] [redacted]\n[redacted]\n"


@requires_posix_signals
def test_timeout_uses_the_known_process_group_when_lookup_is_denied(tmp_path, monkeypatch):
    # One signal, as on Linux: this is about which group it is sent to.
    monkeypatch.setattr(shellstage, "_GROUP_SIGNAL_CAN_MISS_A_FORK", False)
    killed_groups: list[tuple[int, signal.Signals]] = []
    direct_kills: list[bool] = []

    class TimedOutProcess:
        pid = 4242
        returncode = -signal.SIGKILL
        stdin = None
        calls = 0

        def wait(self, timeout=None):
            return self.returncode

        def communicate(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise subprocess.TimeoutExpired("review", 1)
            return "", None

        def kill(self):
            direct_kills.append(True)

    process = TimedOutProcess()
    monkeypatch.setattr(shellstage.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(
        shellstage.os,
        "getpgid",
        lambda _pid: (_ for _ in ()).throw(PermissionError("denied")),
    )
    monkeypatch.setattr(
        shellstage.os,
        "killpg",
        lambda pgid, sig: killed_groups.append((pgid, sig)),
    )

    result = shellstage.run_stage(tmp_path, "ignored", timeout_seconds=1)

    assert result.timed_out is True
    assert killed_groups == [(process.pid, signal.SIGKILL)]
    assert direct_kills == []


@requires_posix_signals
def test_timeout_uses_the_known_process_group_when_the_leader_is_gone(tmp_path, monkeypatch):
    # One signal, as on Linux: this is about which group it is sent to.
    monkeypatch.setattr(shellstage, "_GROUP_SIGNAL_CAN_MISS_A_FORK", False)
    killed_groups: list[tuple[int, signal.Signals]] = []
    direct_kills: list[bool] = []

    class TimedOutProcess:
        pid = 4242
        returncode = -signal.SIGKILL
        stdin = None
        calls = 0

        def wait(self, timeout=None):
            return self.returncode

        def communicate(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise subprocess.TimeoutExpired("review", 1)
            return "", None

        def kill(self):
            direct_kills.append(True)

    process = TimedOutProcess()
    monkeypatch.setattr(shellstage.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(
        shellstage.os,
        "getpgid",
        lambda _pid: (_ for _ in ()).throw(ProcessLookupError("leader exited")),
    )
    monkeypatch.setattr(
        shellstage.os,
        "killpg",
        lambda pgid, sig: killed_groups.append((pgid, sig)),
    )

    result = shellstage.run_stage(tmp_path, "ignored", timeout_seconds=1)

    assert result.timed_out is True
    assert killed_groups == [(process.pid, signal.SIGKILL)]
    assert direct_kills == []


class _Unreaped:
    """A started process, as far as ``kill_process_tree`` looks at one."""

    pid = 4242

    def __init__(self) -> None:
        self.direct_kills = 0

    def kill(self) -> None:
        self.direct_kills += 1


@requires_posix_signals
@pytest.mark.parametrize(
    "nobody_left",
    [
        # What macOS reports for a group with only unreaped members left.
        PermissionError("not permitted"),
        # What any platform reports once the group is gone.
        ProcessLookupError("no such group"),
    ],
    ids=["unreaped-members-left", "group-gone"],
)
def test_a_group_kill_is_repeated_until_nobody_in_the_group_is_left_to_signal(
    monkeypatch, nobody_left
):
    # macOS can miss a process that a member of the group was forking.
    monkeypatch.setattr(shellstage, "_GROUP_SIGNAL_CAN_MISS_A_FORK", True)
    monkeypatch.setattr(shellstage.os, "getpgid", lambda pid: pid)
    signalled: list[tuple[int, signal.Signals]] = []

    def killpg(pgid, sig):
        signalled.append((pgid, sig))
        if len(signalled) == 4:
            raise nobody_left

    monkeypatch.setattr(shellstage.os, "killpg", killpg)
    process = _Unreaped()

    shellstage.kill_process_tree(process)

    assert signalled == [(process.pid, signal.SIGKILL)] * 4
    # Only a first signal that is refused falls back to killing the process itself.
    assert process.direct_kills == 0


@requires_posix_signals
def test_a_group_kill_gives_up_on_a_group_that_never_empties(monkeypatch):
    monkeypatch.setattr(shellstage, "_GROUP_SIGNAL_CAN_MISS_A_FORK", True)
    monkeypatch.setattr(shellstage.os, "getpgid", lambda pid: pid)
    signalled: list[int] = []
    monkeypatch.setattr(shellstage.os, "killpg", lambda pgid, _sig: signalled.append(pgid))
    # A clock that only a pause moves, so the pauses add up to the time taken.
    pauses: list[float] = []

    class Clock:
        @staticmethod
        def monotonic() -> float:
            return sum(pauses)

        @staticmethod
        def sleep(seconds: float) -> None:
            pauses.append(seconds)

    monkeypatch.setattr(shellstage, "time", Clock)

    shellstage.kill_process_tree(_Unreaped())

    longest = shellstage._GROUP_KILL_LONGEST_PAUSE_SECONDS
    assert pauses[:6] == [0.001, 0.002, 0.004, 0.008, 0.016, longest]
    assert set(pauses[5:]) == {longest}
    assert shellstage._GROUP_KILL_SECONDS <= sum(pauses) < shellstage._GROUP_KILL_SECONDS + longest
    # The first signal, and one before each pause.
    assert len(signalled) == len(pauses) + 1


@requires_posix_signals
def test_a_group_kill_is_one_signal_where_a_fork_cannot_escape_it(monkeypatch):
    # Linux, where an unreaped leader would otherwise keep the kill going until it gave up.
    monkeypatch.setattr(shellstage, "_GROUP_SIGNAL_CAN_MISS_A_FORK", False)
    monkeypatch.setattr(shellstage.os, "getpgid", lambda pid: pid)
    signalled: list[int] = []
    monkeypatch.setattr(shellstage.os, "killpg", lambda pgid, _sig: signalled.append(pgid))

    shellstage.kill_process_tree(_Unreaped())

    assert signalled == [_Unreaped.pid]


@requires_posix_signals
def test_a_refused_first_group_signal_falls_back_to_the_process_itself(monkeypatch):
    monkeypatch.setattr(shellstage, "_GROUP_SIGNAL_CAN_MISS_A_FORK", True)
    monkeypatch.setattr(shellstage.os, "getpgid", lambda pid: pid)

    def refuse(_pgid, _sig):
        raise PermissionError("not permitted")

    monkeypatch.setattr(shellstage.os, "killpg", refuse)
    process = _Unreaped()

    shellstage.kill_process_tree(process)

    assert process.direct_kills == 1


def _timed_out_process(direct_kills: list[bool]):
    class TimedOutProcess:
        pid = 4242
        returncode = 1
        stdin = None
        calls = 0

        def wait(self, timeout=None):
            return self.returncode

        def communicate(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise subprocess.TimeoutExpired("review", 1)
            return "", None

        def kill(self):
            direct_kills.append(True)

    return TimedOutProcess()


@requires_windows
def test_timeout_kills_the_whole_tree_on_windows(tmp_path, monkeypatch):
    """Windows has no process group to signal, so the parent/child tree is walked.

    ``CREATE_NEW_PROCESS_GROUP`` only scopes console control events, which a
    non-console child never receives — killing the direct child alone would
    strand a test runner's workers exactly as it would on POSIX.
    """
    commands: list[list[str]] = []
    direct_kills: list[bool] = []
    process = _timed_out_process(direct_kills)
    monkeypatch.setattr(shellstage.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(
        shellstage.subprocess,
        "run",
        lambda argv, **_kwargs: (
            commands.append(argv) or subprocess.CompletedProcess(argv, 0, b"", b"")
        ),
    )

    result = shellstage.run_stage(tmp_path, "ignored", timeout_seconds=1)

    assert result.timed_out is True
    taskkill = command_plan.windows_system_tool("taskkill.exe")
    assert commands == [[taskkill, "/F", "/T", "/PID", "4242"]]
    assert direct_kills == []


@requires_windows
def test_ctrl_c_kills_the_windows_stage_tree_and_preserves_cancellation(tmp_path, monkeypatch):
    commands: list[list[str]] = []

    class InterruptedProcess:
        pid = 4242

        def communicate(self, **kwargs):
            raise KeyboardInterrupt("cancelled stage")

    monkeypatch.setattr(
        shellstage.subprocess, "Popen", lambda *_args, **_kwargs: InterruptedProcess()
    )
    monkeypatch.setattr(
        shellstage.subprocess,
        "run",
        lambda argv, **_kwargs: (
            commands.append(argv) or subprocess.CompletedProcess(argv, 0, b"", b"")
        ),
    )

    with pytest.raises(KeyboardInterrupt, match="cancelled stage"):
        shellstage.run_stage(tmp_path, "ignored", timeout_seconds=1)

    taskkill = command_plan.windows_system_tool("taskkill.exe")
    assert commands == [[taskkill, "/F", "/T", "/PID", "4242"]]


@requires_windows
@pytest.mark.parametrize(
    ("outcome", "label"),
    [
        (lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 1, b"", b"denied"), "refused"),
        (lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError(2, "not found")), "absent"),
        (
            lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("taskkill", 30)),
            "hung",
        ),
    ],
)
def test_a_failed_taskkill_falls_back_to_killing_the_child(tmp_path, monkeypatch, outcome, label):
    """Losing the tree is bad; leaving the child itself running is worse.

    Every way ``taskkill`` can fail has to reach the same fallback. Two of these
    reach it by raising rather than returning, which previously escaped
    ``run_stage`` and replaced the timed-out result with a crash.
    """
    direct_kills: list[bool] = []
    process = _timed_out_process(direct_kills)
    monkeypatch.setattr(shellstage.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(shellstage.subprocess, "run", outcome)

    result = shellstage.run_stage(tmp_path, "ignored", timeout_seconds=1)

    assert direct_kills == [True], label
    assert result.timed_out is True


@requires_windows
def test_the_taskkill_call_is_bounded_by_its_own_timeout(tmp_path, monkeypatch):
    """It runs on the timeout path, so an unbounded wait here bounds nothing."""
    seen: list[object] = []

    def record(argv, **kwargs):
        seen.append(kwargs.get("timeout"))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(
        shellstage.subprocess, "Popen", lambda *_args, **_kwargs: _timed_out_process([])
    )
    monkeypatch.setattr(shellstage.subprocess, "run", record)

    shellstage.run_stage(tmp_path, "ignored", timeout_seconds=1)

    assert seen
    assert all(isinstance(value, int | float) for value in seen)


@requires_posix_permissions
def test_unreadable_copied_file_fails_closed_before_a_stage_runs(feature_repo, tmp_path):
    (feature_repo / ".env").write_bytes(b"SECRET=\xff\n")
    config(feature_repo, "[docs]\nenabled = false\n")
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))

    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "true",
        "--record",
        expect=ExitCode.STAGE_FAILED,
    )

    assert env["state"] == "DOCS_GREEN"
    assert env["data"]["copied_file"].endswith("/.env")
    assert "redaction is unavailable" in env["error"]["message"]
    assert "lint" not in agent.run("status")["data"]["stages"]


@requires_posix_permissions
def test_stage_output_is_withheld_if_a_copied_file_becomes_unreadable(feature_repo, tmp_path):
    write(feature_repo, ".env", "SECRET=before-run-secret\n")
    config(feature_repo, "[docs]\nenabled = false\n")
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))

    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "printf '\\377' > .env; printf post-run-secret",
        "--record",
        expect=ExitCode.STAGE_FAILED,
    )

    displayed = env["data"]["output_head"] + env["data"]["output_tail"]
    logged = Path(env["data"]["log_path"]).read_text(encoding="utf-8")
    assert env["state"] == "LINT_RED"
    assert "post-run-secret" not in displayed
    assert "post-run-secret" not in logged
    assert displayed == shellstage.REDACTION_FAILURE_OUTPUT
    assert logged == shellstage.REDACTION_FAILURE_OUTPUT
    assert agent.run("status")["data"]["stages"]["lint"]["reason"] == (
        "copied-file redaction became unavailable"
    )


def test_stage_output_is_withheld_if_a_copied_file_is_mutated_then_restored(feature_repo, tmp_path):
    write(feature_repo, ".env", "SECRET=original-secret\n")
    config(feature_repo, "[docs]\nenabled = false\n")
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))

    command = (
        "printf 'SECRET=transient-secret\\n' > .env; "
        "printf transient-secret; "
        "printf 'SECRET=original-secret\\n' > .env"
    )
    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        command,
        "--record",
        expect=ExitCode.STAGE_FAILED,
    )

    displayed = env["data"]["output_head"] + env["data"]["output_tail"]
    logged = Path(env["data"]["log_path"]).read_text(encoding="utf-8")
    assert env["state"] == "LINT_RED"
    assert "transient-secret" not in displayed
    assert "transient-secret" not in logged
    assert displayed == shellstage.REDACTION_FAILURE_OUTPUT
    assert logged == displayed
    assert (feature_repo / ".env").read_text(encoding="utf-8") == "SECRET=original-secret\n"


# -- baseline check ---------------------------------------------------------


def test_a_red_baseline_is_reported_rather_than_blamed_on_the_diff(docs_green):
    """If the base commit is already failing, say so instead of blaming the change."""
    agent = docs_green()
    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "exit 1",
        "--record",
        "--baseline",
        expect=ExitCode.STAGE_FAILED,
    )
    assert env["data"]["baseline_red"] is True
    assert "base" in env["error"]["message"].lower()


def test_a_green_baseline_leaves_the_failure_attributed_to_the_diff(docs_green):
    """Base passes, head fails — so the diff really is responsible and we say so."""
    agent = docs_green()
    # Passes on the base commit (no `loud`), fails at head (the flag was added).
    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "! grep -q loud src/app.py",
        "--record",
        "--baseline",
        expect=ExitCode.STAGE_FAILED,
    )
    assert env["data"]["baseline_red"] is False
    assert "base commit" not in env["error"]["message"]


def test_a_failed_baseline_setup_is_not_reported_as_a_red_base(docs_green):
    agent = docs_green(
        "[docs]\nenabled = false\n\n"
        "[worktree]\n"
        "setup_command = 'case \"$PWD\" in *-baseline) exit 9;; *) exit 0;; esac'\n"
    )

    active_worktree = agent.run("status")["data"]["worktree_path"]
    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "exit 1",
        "--record",
        "--baseline",
        expect=ExitCode.STAGE_FAILED,
    )

    assert env["error"]["code"] == "setup_failed"
    assert env["state"] == "LINT_RED"
    assert env["data"]["scope"] == "baseline"
    assert env["data"]["worktree_path"] != active_worktree
    assert env["data"]["worktree_path"].endswith("-baseline")
    assert env["data"]["setup"]["exit_code"] == 9
    assert "baseline_red" not in env["data"]
    assert "--baseline" in env["next"]["command"]
    status = agent.run("status")
    assert status["data"]["stages"]["lint"]["reason"] == "baseline setup command failed"
    assert status["data"]["stages"]["lint"]["attempts"] == 1
    assert status["data"]["stages"]["lint"]["log_path"] is None
    assert status["data"]["setup_failure"]["scope"] == "baseline"
    assert status["data"]["setup_failure"]["stage"] == "lint"
    assert status["data"]["setup_failure"]["command"] == (
        'case "$PWD" in *-baseline) exit 9;; *) exit 0;; esac'
    )
    assert status["data"]["setup_failure"]["exit_code"] == 9
    assert status["data"]["setup_failure"]["worktree_path"] == env["data"]["worktree_path"]
    assert status["next"]["command"] == env["next"]["command"]
    assert "--baseline" in status["next"]["command"]


def test_an_in_place_baseline_worktree_is_not_created_beside_the_checkout(docs_green, feature_repo):
    agent = docs_green(
        "[docs]\nenabled = false\n\n"
        "[worktree]\n"
        "mode = 'in_place'\n"
        "setup_command = 'case \"$PWD\" in *-baseline) exit 9;; *) exit 0;; esac'\n"
    )

    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "exit 1",
        "--record",
        "--baseline",
        expect=ExitCode.STAGE_FAILED,
    )

    scratch = Path(env["data"]["worktree_path"])
    assert scratch.name.endswith("-baseline")
    assert scratch.parent != feature_repo.resolve().parent
    assert not scratch.exists()


def _record_baseline_pwd(target):
    """A command that fails everywhere and records where the baseline copy ran."""
    return f'case "$PWD" in *-baseline) pwd > {shlex.quote(str(target))};; esac; exit 1'


def test_an_in_place_baseline_runs_outside_the_git_directory(docs_green, feature_repo, tmp_path):
    """Runners that skip VCS directories must see the baseline as an ordinary checkout."""
    agent = docs_green("[docs]\nenabled = false\n\n[worktree]\nmode = 'in_place'\n")
    run_id = agent.run("status")["run_id"]
    marker = tmp_path / "baseline-pwd"

    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        _record_baseline_pwd(marker),
        "--record",
        "--baseline",
        expect=ExitCode.STAGE_FAILED,
    )

    assert env["data"]["baseline_red"] is True
    scratch = Path(marker.read_text(encoding="utf-8").strip()).resolve()
    common = (feature_repo / git("rev-parse", "--git-common-dir", cwd=feature_repo)).resolve()
    assert scratch.name == f"{run_id}-baseline"
    assert not scratch.is_relative_to(common)
    assert not scratch.is_relative_to(feature_repo.resolve())
    assert agent.run("status")["data"]["worktree_path"] == str(feature_repo.resolve())
    # The failing command still leaves neither the scratch checkout nor its branch.
    assert not scratch.exists()
    assert git("branch", "--list", f"ap/{run_id}-baseline", cwd=feature_repo) == ""
    assert str(scratch) not in git("worktree", "list", "--porcelain", cwd=feature_repo)


def test_a_locked_baseline_worktree_keeps_the_baseline_result_and_drops_its_branch(
    docs_green, feature_repo
):
    """A cleanup refusal is not allowed to replace the answer the baseline produced."""
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    command = 'case "$PWD" in *-baseline) git worktree lock "$PWD";; esac; exit 1'

    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        command,
        "--record",
        "--baseline",
        expect=ExitCode.STAGE_FAILED,
    )

    assert env["error"]["code"] == "stage_failed"
    assert env["data"]["baseline_red"] is True
    leftover = env["data"]["baseline_cleanup_failed"]
    assert leftover["worktree_path"].endswith(f"{run_id}-baseline")
    assert leftover["branch"] == f"ap/{run_id}-baseline"
    assert "locked" in leftover["detail"]
    assert leftover["worktree_path"] in env["next"]["instruction"]
    assert "do not unlock" in env["next"]["instruction"]
    assert Path(leftover["worktree_path"]).exists()
    assert git("branch", "--list", f"ap/{run_id}-baseline", cwd=feature_repo) == ""
    events = agent.run("events")["data"]["events"]
    cleanup = [event for event in events if event["event"] == "baseline_cleanup_failed"]
    assert len(cleanup) == 1
    assert cleanup[0]["worktree_path"] == leftover["worktree_path"]
    assert "locked" in cleanup[0]["detail"]


def test_a_passing_stage_still_warns_about_a_baseline_it_could_not_remove(docs_green, feature_repo):
    agent = docs_green()
    command = 'case "$PWD" in *-baseline) git worktree lock "$PWD";; esac; exit 0'

    env = agent.run("stage", "run", "lint", "--command", command, "--record", "--baseline")

    assert env["state"] == "LINT_GREEN"
    assert env["data"]["baseline_red"] is False
    leftover = env["data"]["baseline_cleanup_failed"]["worktree_path"]
    assert leftover in env["next"]["instruction"]
    assert "do not unlock" in env["next"]["instruction"]
    assert env["next"]["command"] == "agentic-preflight stage run test"


def test_a_locked_baseline_leftover_is_named_until_the_user_unlocks_it(docs_green, feature_repo):
    """The retry names the lock instead of a bare git error, and recovers after unlock."""
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    lock = 'case "$PWD" in *-baseline) git worktree lock --reason held "$PWD";; esac; exit 1'
    first = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        lock,
        "--record",
        "--baseline",
        expect=ExitCode.STAGE_FAILED,
    )
    scratch = first["data"]["baseline_cleanup_failed"]["worktree_path"]
    retry = ["stage", "run", "lint", "--command", "exit 1", "--record", "--baseline"]

    blocked = agent.run(*retry, expect=ExitCode.STAGE_FAILED)

    assert blocked["error"]["code"] == "setup_failed"
    assert blocked["data"]["setup"]["kind"] == "worktree"
    assert blocked["data"]["worktree_path"] == scratch
    assert "baseline_red" not in blocked["data"]
    assert "is locked (held)" in blocked["error"]["message"]
    assert "do not unlock it yourself" in blocked["next"]["instruction"]
    assert "Fix the setup environment" not in blocked["next"]["instruction"]
    assert "--baseline" in blocked["next"]["command"]
    assert Path(scratch).exists()

    git("worktree", "unlock", scratch, cwd=feature_repo)
    recovered = agent.run(*retry, expect=ExitCode.STAGE_FAILED)

    assert recovered["error"]["code"] == "stage_failed"
    assert recovered["data"]["baseline_red"] is True
    assert "baseline_cleanup_failed" not in recovered["data"]
    assert not Path(scratch).exists()
    assert git("branch", "--list", f"ap/{run_id}-baseline", cwd=feature_repo) == ""


def test_a_locked_baseline_does_not_replace_a_baseline_setup_failure(docs_green, feature_repo):
    agent = docs_green(
        "[docs]\nenabled = false\n\n"
        "[worktree]\n"
        'setup_command = \'case "$PWD" in *-baseline) git worktree lock "$PWD"; exit 9;; esac\'\n'
    )
    run_id = agent.run("status")["run_id"]

    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "exit 1",
        "--record",
        "--baseline",
        expect=ExitCode.STAGE_FAILED,
    )

    assert env["error"]["code"] == "setup_failed"
    assert env["data"]["setup"]["exit_code"] == 9
    assert env["data"]["baseline_cleanup_failed"]["worktree_path"] == env["data"]["worktree_path"]
    assert env["data"]["worktree_path"] in env["next"]["instruction"]
    assert git("branch", "--list", f"ap/{run_id}-baseline", cwd=feature_repo) == ""


def test_a_scratch_directory_left_after_removal_is_reported(docs_green, monkeypatch):
    """remove() can return with the directory still there; that is a cleanup failure too."""
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    real_remove = worktree.remove

    def leave_directory(repo, path, *, branch=None):
        if Path(path).name.endswith("-baseline") and Path(path).exists():
            return None
        return real_remove(repo, path, branch=branch)

    monkeypatch.setattr(worktree, "remove", leave_directory)

    env = _run_baseline(agent)

    assert env["error"]["code"] == "stage_failed"
    assert env["data"]["baseline_red"] is True
    leftover = env["data"]["baseline_cleanup_failed"]
    assert leftover["worktree_path"].endswith(f"{run_id}-baseline")
    assert "still exists after removal" in leftover["detail"]


def test_an_in_place_baseline_root_inside_the_repository_is_a_setup_failure(
    docs_green, feature_repo
):
    agent = docs_green(
        "[docs]\nenabled = false\n\n"
        f"[worktree]\nmode = 'in_place'\nroot = '{feature_repo.name}/scratch'\n"
    )
    run_id = agent.run("status")["run_id"]

    env = agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        "exit 1",
        "--record",
        "--baseline",
        expect=ExitCode.STAGE_FAILED,
    )

    assert env["error"]["code"] == "setup_failed"
    assert env["data"]["setup"]["kind"] == "worktree"
    assert "outside the repository" in env["error"]["message"]
    assert env["data"]["worktree_path"] == str(
        feature_repo.resolve() / "scratch" / f"{run_id}-baseline"
    )
    assert "baseline_red" not in env["data"]
    assert not (feature_repo / "scratch").exists()


def _baseline_scratch(repo, run_id):
    return worktree.resolve_root(repo) / f"{run_id}-baseline"


def _run_baseline(agent, command="exit 1"):
    return agent.run(
        "stage",
        "run",
        "lint",
        "--command",
        command,
        "--record",
        "--baseline",
        expect=ExitCode.STAGE_FAILED,
    )


def test_a_baseline_branch_with_other_commits_is_refused_by_name_and_kept(docs_green, feature_repo):
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    branch = f"ap/{run_id}-baseline"
    extra = git(
        "commit-tree", "main^{tree}", "-p", "main", "-m", "someone's work", cwd=feature_repo
    )
    git("branch", branch, extra, cwd=feature_repo)

    env = _run_baseline(agent)

    assert env["error"]["code"] == "setup_failed"
    assert env["state"] == "LINT_RED"
    assert "baseline_red" not in env["data"]
    assert env["data"]["scope"] == "baseline"
    assert env["data"]["setup"]["kind"] == "worktree"
    assert branch in env["error"]["message"]
    assert "commits beyond the base" in env["error"]["message"]
    assert branch in env["next"]["instruction"]
    assert "Fix the setup environment" not in env["next"]["instruction"]
    assert "do not delete" in env["next"]["instruction"]
    assert "--baseline" in env["next"]["command"]
    assert git("rev-parse", branch, cwd=feature_repo) == extra
    status = agent.run("status")
    assert status["data"]["stages"]["lint"]["reason"] == "baseline worktree could not be prepared"
    assert status["data"]["setup_failure"]["scope"] == "baseline"


def test_a_killed_baselines_leftover_worktree_and_branch_are_reclaimed(docs_green, feature_repo):
    """SIGTERM skips cleanup; the next check recognises this run's own leftovers."""
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    branch = f"ap/{run_id}-baseline"
    scratch = _baseline_scratch(feature_repo, run_id)
    base = git("merge-base", "main", "feature/x", cwd=feature_repo)
    git("worktree", "add", "-b", branch, str(scratch), base, cwd=feature_repo)

    env = _run_baseline(agent)

    assert env["error"]["code"] == "stage_failed"
    assert env["data"]["baseline_red"] is True
    assert not scratch.exists()
    assert git("branch", "--list", branch, cwd=feature_repo) == ""


def test_a_dirty_scratch_leftover_at_the_base_is_reclaimed(docs_green, feature_repo):
    """A killed check leaves its output behind; that alone does not keep the checkout."""
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    scratch = _baseline_scratch(feature_repo, run_id)
    base = git("merge-base", "main", "feature/x", cwd=feature_repo)
    git("worktree", "add", "-b", f"ap/{run_id}-baseline", str(scratch), base, cwd=feature_repo)
    (scratch / "test-output.txt").write_text("partial\n", encoding="utf-8")
    write(scratch, "src/app.py", "edited by the killed command\n")

    env = _run_baseline(agent)

    assert env["data"]["baseline_red"] is True
    assert not scratch.exists()
    assert git("branch", "--list", f"ap/{run_id}-baseline", cwd=feature_repo) == ""


def test_a_scratch_leftover_whose_head_moved_is_kept_and_named(docs_green, feature_repo):
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    branch = f"ap/{run_id}-baseline"
    scratch = _baseline_scratch(feature_repo, run_id)
    base = git("merge-base", "main", "feature/x", cwd=feature_repo)
    git("worktree", "add", "-b", branch, str(scratch), base, cwd=feature_repo)
    write(scratch, "notes.txt", "someone's work\n")
    commit_all(scratch, "work in the scratch checkout")
    moved = git("rev-parse", "HEAD", cwd=scratch)

    env = _run_baseline(agent)

    assert env["error"]["code"] == "setup_failed"
    assert env["data"]["setup"]["kind"] == "worktree"
    assert "baseline_red" not in env["data"]
    assert str(scratch) in env["error"]["message"]
    assert "not this run's base commit" in env["error"]["message"]
    assert str(scratch) in env["next"]["instruction"]
    assert "removes that worktree" in env["next"]["instruction"]
    assert "--baseline" in env["next"]["command"]
    assert git("rev-parse", "HEAD", cwd=scratch) == moved
    assert git("rev-parse", branch, cwd=feature_repo) == moved


def test_a_leftover_branch_at_the_base_alone_is_reclaimed(docs_green, feature_repo):
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    git("branch", f"ap/{run_id}-baseline", "main", cwd=feature_repo)

    env = _run_baseline(agent)

    assert env["data"]["baseline_red"] is True
    assert git("branch", "--list", f"ap/{run_id}-baseline", cwd=feature_repo) == ""


def test_a_registered_baseline_leftover_with_no_directory_is_reclaimed(docs_green, feature_repo):
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    branch = f"ap/{run_id}-baseline"
    scratch = _baseline_scratch(feature_repo, run_id)
    base = git("merge-base", "main", "feature/x", cwd=feature_repo)
    git("worktree", "add", "-b", branch, str(scratch), base, cwd=feature_repo)
    shutil.rmtree(scratch)

    env = _run_baseline(agent)

    assert env["data"]["baseline_red"] is True
    assert git("branch", "--list", branch, cwd=feature_repo) == ""
    assert str(scratch) not in git("worktree", "list", "--porcelain", cwd=feature_repo)


def test_an_unregistered_directory_at_the_baseline_path_is_never_deleted(docs_green, feature_repo):
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    scratch = _baseline_scratch(feature_repo, run_id)
    scratch.mkdir(parents=True)
    (scratch / "keep.txt").write_text("not ours\n", encoding="utf-8")

    env = _run_baseline(agent)

    assert env["error"]["code"] == "setup_failed"
    assert env["data"]["setup"]["kind"] == "worktree"
    assert (scratch / "keep.txt").read_text(encoding="utf-8") == "not ours\n"


def test_a_baseline_branch_checked_out_elsewhere_names_the_worktree_to_remove(
    docs_green, feature_repo, tmp_path
):
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    branch = f"ap/{run_id}-baseline"
    elsewhere = tmp_path / "elsewhere"
    git("worktree", "add", "-b", branch, str(elsewhere), "main", cwd=feature_repo)

    env = _run_baseline(agent)

    assert env["error"]["code"] == "setup_failed"
    assert branch in env["error"]["message"]
    assert "checked out" in env["error"]["message"]
    # Git reports a worktree's path with forward slashes on every platform.
    assert elsewhere.resolve().as_posix() in env["error"]["message"]
    assert elsewhere.resolve().as_posix() in env["next"]["instruction"]
    assert "removes that worktree" in env["next"]["instruction"]
    assert "--baseline" in env["next"]["command"]
    assert elsewhere.exists()
    assert git("branch", "--list", branch, cwd=feature_repo) != ""


def _old_baseline_checkout(repo, run_id):
    """The scratch checkout an earlier release left under the Git directory."""
    old = repo / ".git" / "agentic-preflight" / "worktrees" / f"{run_id}-baseline"
    base = git("merge-base", "main", "feature/x", cwd=repo)
    git("worktree", "add", "-b", f"ap/{run_id}-baseline", str(old), base, cwd=repo)
    return old


def test_an_earlier_releases_baseline_checkout_under_git_is_reclaimed(docs_green, feature_repo):
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    old = _old_baseline_checkout(feature_repo, run_id)

    env = _run_baseline(agent)

    assert env["error"]["code"] == "stage_failed"
    assert env["data"]["baseline_red"] is True
    assert not old.exists()
    assert git("branch", "--list", f"ap/{run_id}-baseline", cwd=feature_repo) == ""


@pytest.mark.parametrize("change", ["dirty", "locked"])
def test_an_earlier_baseline_checkout_with_changes_or_a_lock_is_kept(
    docs_green, feature_repo, change
):
    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    old = _old_baseline_checkout(feature_repo, run_id)
    if change == "dirty":
        (old / "notes.txt").write_text("work in progress\n", encoding="utf-8")
    else:
        git("worktree", "lock", str(old), cwd=feature_repo)

    env = _run_baseline(agent)

    assert env["error"]["code"] == "setup_failed"
    assert "checked out in the worktree" in env["error"]["message"]
    assert old.exists()
    assert git("branch", "--list", f"ap/{run_id}-baseline", cwd=feature_repo) != ""


def test_a_git_error_while_reclaiming_is_a_baseline_setup_failure(
    docs_green, feature_repo, monkeypatch
):
    from agentic_preflight import gitx

    agent = docs_green()
    run_id = agent.run("status")["run_id"]
    git("branch", f"ap/{run_id}-baseline", "main", cwd=feature_repo)
    real = gitx.rev_parse

    def failing(cwd, ref):
        if ref.startswith("refs/heads/ap/"):
            raise gitx.GitError(["rev-parse", ref], 128, "simulated failure")
        return real(cwd, ref)

    monkeypatch.setattr(gitx, "rev_parse", failing)

    env = _run_baseline(agent)

    assert env["error"]["code"] == "setup_failed"
    assert env["data"]["scope"] == "baseline"
    assert env["data"]["setup"]["kind"] == "worktree"
    assert "simulated failure" in env["error"]["message"]
    assert "--baseline" in env["next"]["command"]


def test_repeated_baseline_setup_failures_stop_without_a_nonexistent_log(docs_green):
    agent = docs_green(
        "[docs]\nenabled = false\n\n"
        "[stage]\nmax_attempts = 2\n\n"
        "[worktree]\n"
        "setup_command = 'case \"$PWD\" in *-baseline) exit 9;; *) exit 0;; esac'\n"
    )
    command = [
        "stage",
        "run",
        "lint",
        "--command",
        "exit 1",
        "--record",
        "--baseline",
    ]

    for _ in range(2):
        agent.run(*command, expect=ExitCode.STAGE_FAILED)

    status = agent.run("status")
    assert status["data"]["stages"]["lint"]["attempts"] == 2
    assert status["data"]["stages"]["lint"]["log_path"] is None

    env = agent.run(*command, expect=ExitCode.NEEDS_HUMAN)

    assert env["error"]["code"] == "max_attempts"
    assert env["data"]["attempts"] == 2
    assert env["data"]["setup_failure"]["scope"] == "baseline"
    assert env["next"]["command"] == "agentic-preflight abort --force"
    assert "no stage log" in env["next"]["instruction"]


# -- real process lifecycle -------------------------------------------------

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_for_group_exit(pgid: int, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        # In a container whose PID 1 collects nobody, killed members stay in the group.
        if not _group_alive(pgid) or shellstage._only_dead_members(pgid):
            return True
        time.sleep(0.05)
    return False


@posix_only
def test_a_timed_out_stage_returns_promptly_and_kills_its_process_group(tmp_path, monkeypatch):
    groups: list[int] = []
    real_popen = subprocess.Popen

    def recording_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        groups.append(process.pid)
        return process

    monkeypatch.setattr(shellstage.subprocess, "Popen", recording_popen)
    started = time.monotonic()
    result = shellstage.run_stage(tmp_path, "sh -c 'sleep 60 & sleep 60'", timeout_seconds=1)

    assert time.monotonic() - started < 3
    assert result.exit_code == 124
    assert result.timed_out
    assert "[timed out after 1s]" in result.output
    assert _wait_for_group_exit(groups[0])


def _record_groups(monkeypatch) -> list[int]:
    """Record the process group of each command that ``run_stage`` starts."""
    groups: list[int] = []
    real_popen = subprocess.Popen

    def recording_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        groups.append(process.pid)
        return process

    monkeypatch.setattr(shellstage.subprocess, "Popen", recording_popen)
    return groups


@posix_only
@pytest.mark.parametrize("exit_code", [0, 3])
def test_a_finished_stage_stops_the_processes_it_left_running(tmp_path, monkeypatch, exit_code):
    groups = _record_groups(monkeypatch)
    monkeypatch.setattr(shellstage, "_LEFTOVER_GRACE_SECONDS", 0.1)

    result = shellstage.run_stage(tmp_path, f"sh -c 'sleep 60 & echo done; exit {exit_code}'")

    assert (result.exit_code, result.timed_out) == (exit_code, False)
    assert result.output.startswith("done\n")
    assert result.output.endswith("[agentic-preflight] stopped processes the command left running")
    assert _wait_for_group_exit(groups[0])


@posix_only
def test_a_leftover_process_that_is_finishing_is_not_killed(tmp_path, monkeypatch):
    # Long enough that a loaded machine cannot reach it. The wait ends with the process.
    monkeypatch.setattr(shellstage, "_LEFTOVER_GRACE_SECONDS", 30)
    result = shellstage.run_stage(tmp_path, "sh -c '(sleep 0.2; echo late > late.txt) & echo done'")

    assert result.output == "done\n"
    assert (tmp_path / "late.txt").read_text(encoding="utf-8") == "late\n"


@posix_only
@pytest.mark.parametrize(
    ("stats", "dead"),
    [
        ({"11": "11 (sh) Z 1 77 77 0", "12": "12 (a) b) X 1 77 77 0"}, True),
        ({"11": "11 (sh) Z 1 77 77 0", "12": "12 (sleep) S 1 77 77 0"}, False),
        ({"11": "11 (sleep) S 1 78 78 0"}, False),
        ({"11": ""}, False),
        ({}, False),
    ],
    ids=["all-exited", "one-alive", "another-group", "unreadable", "no-proc"],
)
def test_exited_members_of_a_group_are_told_from_live_ones(tmp_path, stats, dead):
    for pid, text in stats.items():
        write(tmp_path, f"{pid}/stat", text)
    assert shellstage._only_dead_members(77, tmp_path) is dead


@posix_only
def test_a_group_of_exited_processes_is_not_reported_as_stopped(tmp_path, monkeypatch):
    """In a container whose PID 1 collects nobody, ``killpg`` still finds them."""
    signals = []
    monkeypatch.setattr(shellstage.os, "killpg", lambda group, number: signals.append(number))
    monkeypatch.setattr(shellstage, "_only_dead_members", lambda group: True)

    result = shellstage.run_stage(tmp_path, "echo done")

    assert (result.output, signals) == ("done\n", [0])


@posix_only
def test_setup_may_leave_a_service_running(tmp_path, monkeypatch):
    groups = _record_groups(monkeypatch)
    try:
        result = worktree.run_setup(tmp_path, "sh -c 'sleep 60 & echo ready'")
        assert result.output == "ready\n"
        assert _group_alive(groups[0])
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(groups[0], signal.SIGKILL)


@posix_only
def test_a_timed_out_stage_does_not_wait_on_a_descendant_holding_stdout(tmp_path):
    escaped = tmp_path / "escaped.pid"
    script = tmp_path / "escape.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen(['sleep', '60'], start_new_session=True)\n"
        f"open({str(escaped)!r}, 'w').write(str(child.pid))\n"
        "print('before timeout', flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    started = time.monotonic()
    try:
        result = shellstage.run_stage(
            tmp_path, f"{sys.executable} {script.name}", timeout_seconds=1
        )
        elapsed = time.monotonic() - started
    finally:
        if escaped.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(escaped.read_text(encoding="utf-8")), signal.SIGKILL)

    assert elapsed < shellstage._POST_KILL_WAIT_SECONDS + 4
    assert result.exit_code == 124
    assert "before timeout" in result.output
    assert result.output.endswith("[timed out after 1s]")


def test_captured_output_keeps_only_the_head_and_tail_beyond_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(shellstage, "MAX_CAPTURED_BYTES", 1000)
    script = tmp_path / "loud.py"
    script.write_text(
        "import sys\n"
        # Bytes, so the count below is the same where text mode would write CRLF.
        "sys.stdout.buffer.write(b'HEAD\\n' + b'x' * 100_000 + b'\\nTAIL\\n')\n"
        "sys.stderr.write('ERR' * 1000)\n",
        encoding="utf-8",
    )

    result = shellstage.run_stage(tmp_path, f"{sys.executable} {script.name}", separate_stderr=True)

    assert result.exit_code == 0
    assert result.stdout is not None
    assert result.stderr is not None
    assert result.stdout.startswith("HEAD\n")
    assert result.stdout.endswith("\nTAIL\n")
    assert "[output truncated: 99011 bytes omitted]" in result.stdout
    assert len(result.stdout) < 1100
    assert "[output truncated: 2000 bytes omitted]" in result.stderr


@posix_only
def test_terminating_the_cli_kills_the_running_stage_process_group(tmp_path):
    pid_file = tmp_path / "stage.pid"
    driver = tmp_path / "driver.py"
    # The stage writes its pid within a millisecond of starting, so the signal can
    # reach the runner at any point from then on.
    driver.write_text(
        "from agentic_preflight.stages import shellstage\n"
        f"shellstage.run_stage({str(tmp_path)!r}, "
        f"\"sh -c 'echo $$ > {pid_file}; sleep 60 & sleep 60'\", timeout_seconds=60)\n",
        encoding="utf-8",
    )
    cli = subprocess.Popen([sys.executable, str(driver)], cwd=Path(__file__).parent.parent)
    try:
        deadline = time.monotonic() + 10
        while not (pid_file.exists() and pid_file.read_text().strip()):
            assert time.monotonic() < deadline, "stage never started"
            time.sleep(0.05)
        pgid = int(pid_file.read_text().strip())
        cli.send_signal(signal.SIGTERM)
        cli.wait(timeout=5)
        assert _wait_for_group_exit(pgid)
    finally:
        with contextlib.suppress(ProcessLookupError):
            cli.kill()
        if pid_file.exists() and pid_file.read_text().strip():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(int(pid_file.read_text().strip()), signal.SIGKILL)


@posix_only
def test_a_signal_that_arrives_while_a_stage_is_starting_still_kills_its_process_group(tmp_path):
    pid_file = tmp_path / "stage.pid"
    release = tmp_path / "release"
    driver = tmp_path / "driver.py"
    driver.write_text(
        held_popen_prelude(release) + "from agentic_preflight.stages import shellstage\n"
        f"shellstage.run_stage({str(tmp_path)!r}, "
        f"\"sh -c 'echo $$ > {pid_file}; sleep 60 & sleep 60'\", timeout_seconds=60)\n",
        encoding="utf-8",
    )
    cli = subprocess.Popen([sys.executable, str(driver)], cwd=Path(__file__).parent.parent)
    try:
        deadline = time.monotonic() + 10
        while not (pid_file.exists() and pid_file.read_text().strip()):
            assert time.monotonic() < deadline, "stage never started"
            time.sleep(0.05)
        pgid = int(pid_file.read_text().strip())
        cli.send_signal(signal.SIGTERM)
        release.touch()
        cli.wait(timeout=10)
        assert cli.returncode == -signal.SIGTERM
        assert _wait_for_group_exit(pgid)
    finally:
        with contextlib.suppress(ProcessLookupError):
            cli.kill()
        if pid_file.exists() and pid_file.read_text().strip():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(int(pid_file.read_text().strip()), signal.SIGKILL)


@posix_only
def test_a_signal_that_arrives_before_a_stage_fails_to_start_still_ends_the_cli(tmp_path):
    starting = tmp_path / "starting"
    release = tmp_path / "release"
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import subprocess, time\n"
        "from pathlib import Path\n"
        "def failing_popen(*args, **kwargs):\n"
        f"    Path({str(starting)!r}).touch()\n"
        "    deadline = time.monotonic() + 30\n"
        f"    while not Path({str(release)!r}).exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.01)\n"
        "    raise FileNotFoundError(2, 'removed since it was planned')\n"
        "subprocess.Popen = failing_popen\n"
        "from agentic_preflight.stages import shellstage\n"
        f"shellstage.run_stage({str(tmp_path)!r}, 'true')\n"
        # Reached only if the signal was dropped.
        f"Path({str(tmp_path / 'survived')!r}).touch()\n",
        encoding="utf-8",
    )
    cli = subprocess.Popen([sys.executable, str(driver)], cwd=Path(__file__).parent.parent)
    try:
        deadline = time.monotonic() + 10
        while not starting.exists():
            assert time.monotonic() < deadline, "stage never started"
            time.sleep(0.05)
        cli.send_signal(signal.SIGTERM)
        release.touch()
        cli.wait(timeout=10)
    finally:
        with contextlib.suppress(ProcessLookupError):
            cli.kill()
    assert cli.returncode == -signal.SIGTERM
    assert not (tmp_path / "survived").exists()


@pytest.fixture
def events() -> Iterator[list[object]]:
    """Record SIGTERM and SIGHUP, in the order they arrive, in place of their default action.

    A test passes ``events.append`` as the guard's ``stop``, so the list also shows
    when the process was stopped relative to the signal reaching the earlier handler.
    """
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signal handlers can only be installed from the main thread")
    recorded: list[object] = []
    previous = {
        number: signal.signal(number, lambda signum, _frame: recorded.append(signum))
        for number in (signal.SIGTERM, signal.SIGHUP)
    }
    try:
        yield recorded
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


@posix_only
def test_a_signal_before_the_process_is_bound_waits_for_it_and_then_stops_it(events):
    process = object()
    earlier_handler = signal.getsignal(signal.SIGTERM)
    with shellstage.kill_on_termination(stop=events.append) as termination:
        signal.raise_signal(signal.SIGTERM)
        assert events == []

        termination.bind(process)

        assert events == [process, signal.SIGTERM]
        assert signal.getsignal(signal.SIGTERM) is earlier_handler
    assert events == [process, signal.SIGTERM]


@posix_only
def test_a_signal_after_the_process_is_bound_stops_it_at_once(events):
    process = object()
    with shellstage.kill_on_termination(stop=events.append) as termination:
        termination.bind(process)
        signal.raise_signal(signal.SIGHUP)
        assert events == [process, signal.SIGHUP]


@posix_only
def test_a_signal_for_a_process_that_never_started_is_raised_again_on_the_way_out(events):
    earlier_handler = signal.getsignal(signal.SIGTERM)

    def never_starts() -> None:
        with shellstage.kill_on_termination(stop=events.append):
            signal.raise_signal(signal.SIGTERM)
            assert events == []
            raise OSError("cannot start")

    with pytest.raises(OSError, match="cannot start"):
        never_starts()

    assert events == [signal.SIGTERM]
    assert signal.getsignal(signal.SIGTERM) is earlier_handler


@posix_only
def test_an_ignored_signal_stays_ignored_while_a_process_is_starting(events):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    with shellstage.kill_on_termination(stop=events.append) as termination:
        signal.raise_signal(signal.SIGHUP)
        termination.bind(object())
        signal.raise_signal(signal.SIGHUP)
    assert events == []
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN


@posix_only
def test_a_parent_that_is_killed_outright_takes_the_bound_process_group_with_it(tmp_path):
    pid_file = tmp_path / "child.pid"
    held = HeldFifo(tmp_path / "child.alive")
    driver = tmp_path / "driver.py"
    # The child inherits the FIFO open, and so does the ``sleep`` it leaves in the
    # background. The pid is written only once the watcher has been told the group.
    driver.write_text(
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "from agentic_preflight.stages import shellstage\n"
        "alive = os.open(sys.argv[1], os.O_WRONLY)\n"
        "with shellstage.kill_when_parent_dies() as orphaned:\n"
        "    child = subprocess.Popen(\n"
        "        ['sh', '-c', 'sleep 60 & sleep 60'],\n"
        "        pass_fds=[alive],\n"
        "        **shellstage.process_group_kwargs(),\n"
        "    )\n"
        "    orphaned.bind(child)\n"
        "    Path(sys.argv[2]).write_text(str(child.pid))\n"
        "    time.sleep(60)\n",
        encoding="utf-8",
    )
    parent = subprocess.Popen(
        [sys.executable, str(driver), str(held.path), str(pid_file)],
        cwd=Path(__file__).parent.parent,
    )
    try:
        deadline = time.monotonic() + 10
        while not (pid_file.exists() and pid_file.read_text().strip()):
            assert time.monotonic() < deadline, "child never started"
            assert parent.poll() is None, "the parent exited before it started the child"
            time.sleep(0.05)
        # SIGKILL runs no handler and no ``finally`` in the parent.
        parent.kill()
        parent.wait(timeout=5)
        assert held.closed_by_all(), "the child's process group is still running"
    finally:
        with contextlib.suppress(ProcessLookupError):
            parent.kill()
        if pid_file.exists() and pid_file.read_text().strip():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(int(pid_file.read_text().strip()), signal.SIGKILL)
        held.close()


@posix_only
def test_killing_a_process_tree_leaves_nothing_that_was_being_forked(tmp_path):
    # On macOS one ``killpg`` misses the ``sleep`` about once in fifty of these: the
    # delays, from none to 12 ms, put the kill around the moment the shell forks it.
    held = HeldFifo(tmp_path / "group.alive")
    alive = os.open(held.path, os.O_WRONLY)
    groups: list[int] = []
    try:
        for attempt in range(150):
            child = subprocess.Popen(
                ["sh", "-c", "sleep 60 & sleep 60"],
                pass_fds=[alive],
                **shellstage.process_group_kwargs(),
            )
            groups.append(child.pid)
            time.sleep((attempt % 25) * 0.0005)
            shellstage.kill_process_tree(child)
            child.wait(timeout=30)
        os.close(alive)
        alive = -1
        assert held.closed_by_all(), "a process outlived the kill of its group"
    finally:
        if alive != -1:
            os.close(alive)
        for group in groups:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(group, signal.SIGKILL)
        held.close()


def _watcher_signals_and_pauses(
    stdin: bytes, *, killpg_refuses_call: int = 0, refusal: str = "PermissionError"
) -> dict:
    """Run the watcher's script in an interpreter whose ``killpg`` and clock are stand-ins.

    Only a pause moves the clock, so the pauses add up to the time the script took.
    ``killpg`` signals nothing, and raises ``refusal`` on the call numbered
    ``killpg_refuses_call``.
    """
    stand_ins = (
        "import json, os, time\n"
        "signals, pauses = [], []\n"
        "def killpg(group, sig):\n"
        "    signals.append([group, int(sig)])\n"
        f"    if len(signals) == {killpg_refuses_call}:\n"
        f"        raise {refusal}('not permitted')\n"
        "os.killpg = killpg\n"
        "time.monotonic = lambda: sum(pauses)\n"
        "time.sleep = pauses.append\n"
    )
    report = "print(json.dumps({'signals': signals, 'pauses': pauses}))\n"
    finished = subprocess.run(
        [sys.executable, "-I", "-S", "-c", stand_ins + shellstage._PARENT_DEATH_WATCHER + report],
        input=stdin,
        capture_output=True,
        check=True,
        # A script that never paused would never reach its deadline.
        timeout=60,
    )
    return json.loads(finished.stdout)


@posix_only
def test_the_watcher_signals_a_group_that_never_empties_until_its_deadline():
    ran = _watcher_signals_and_pauses(b"4242\n")

    longest = shellstage._GROUP_KILL_LONGEST_PAUSE_SECONDS
    assert ran["pauses"][:6] == [0.001, 0.002, 0.004, 0.008, 0.016, longest]
    assert set(ran["pauses"][5:]) == {longest}
    total = sum(ran["pauses"])
    assert shellstage._GROUP_KILL_SECONDS <= total < shellstage._GROUP_KILL_SECONDS + longest
    # One signal before each pause.
    assert ran["signals"] == [[4242, signal.SIGKILL]] * len(ran["pauses"])


@posix_only
@pytest.mark.parametrize("refusal", ["PermissionError", "ProcessLookupError"])
def test_the_watcher_stops_signalling_once_nobody_in_the_group_is_left(refusal):
    ran = _watcher_signals_and_pauses(b"4242\n", killpg_refuses_call=3, refusal=refusal)

    assert ran["signals"] == [[4242, signal.SIGKILL]] * 3
    assert ran["pauses"] == [0.001, 0.002]


@pytest.fixture
def started_processes(monkeypatch):
    """Every process started through ``subprocess.Popen``, in order."""
    started: list[subprocess.Popen] = []

    # A subclass, so that a test can still replace a method on ``subprocess.Popen``.
    class RecordingPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)

    monkeypatch.setattr(shellstage.subprocess, "Popen", RecordingPopen)
    return started


@pytest.fixture
def sleeper():
    """Start processes that sleep in their own process group; stop them afterwards."""
    sleepers: list[subprocess.Popen] = []

    def start() -> subprocess.Popen:
        sleepers.append(subprocess.Popen(["sleep", "60"], **shellstage.process_group_kwargs()))
        return sleepers[-1]

    yield start
    for process in sleepers:
        # Not ``Popen.kill``, which a test may have replaced.
        with contextlib.suppress(ProcessLookupError):
            os.kill(process.pid, signal.SIGKILL)
        process.wait()


@posix_only
def test_leaving_the_parent_death_block_stops_the_watcher_and_not_the_bound_process(
    started_processes, sleeper
):
    with shellstage.kill_when_parent_dies() as orphaned:
        child = sleeper()
        orphaned.bind(child)
    watcher, bound = started_processes
    assert bound is child
    # It exited on its own, was reaped, and did not act on its closed pipe.
    assert watcher.returncode == 0
    assert child.poll() is None


@posix_only
def test_a_watcher_that_cannot_be_killed_does_not_keep_the_parent_death_block_open(
    started_processes, sleeper, monkeypatch
):
    def refuse(self):
        raise PermissionError("not permitted")

    monkeypatch.setattr(subprocess.Popen, "kill", refuse)
    began = time.monotonic()
    with shellstage.kill_when_parent_dies() as orphaned:
        child = sleeper()
        orphaned.bind(child)
    # The watcher is told to stand down, so nothing depends on killing it.
    assert time.monotonic() - began < shellstage._WATCHER_EXIT_WAIT_SECONDS
    assert started_processes[0].returncode == 0
    assert child.poll() is None


@posix_only
def test_a_watcher_that_never_exits_holds_the_parent_death_block_only_for_a_bounded_time(
    started_processes, sleeper, monkeypatch
):
    # A watcher that ignores its stand-down message and the end of its input.
    monkeypatch.setattr(shellstage, "_PARENT_DEATH_WATCHER", "import time\ntime.sleep(60)\n")
    monkeypatch.setattr(shellstage, "_WATCHER_EXIT_WAIT_SECONDS", 0.2)
    began = time.monotonic()
    with shellstage.kill_when_parent_dies() as orphaned:
        child = sleeper()
        orphaned.bind(child)
    assert time.monotonic() - began < 30
    assert started_processes[0].returncode == -signal.SIGKILL
    assert child.poll() is None


@posix_only
def test_a_parent_death_watcher_that_cannot_start_does_not_stop_the_block(
    monkeypatch, tmp_path, sleeper
):
    monkeypatch.setattr(sys, "executable", str(tmp_path / "no-such-python"))
    with shellstage.kill_when_parent_dies() as orphaned:
        child = sleeper()
        orphaned.bind(child)
    assert child.poll() is None


@posix_only
def test_a_parent_death_watcher_that_exited_before_bind_does_not_stop_the_block(
    started_processes, sleeper
):
    with shellstage.kill_when_parent_dies() as orphaned:
        watcher = started_processes[0]
        watcher.kill()
        watcher.wait()
        child = sleeper()
        # Both this and the stand-down message on the way out meet a broken pipe.
        orphaned.bind(child)
    assert child.poll() is None


def test_termination_handling_off_the_main_thread_does_not_raise(tmp_path):
    results: list[object] = []

    def run() -> None:
        try:
            results.append(shellstage.run_stage(tmp_path, f"{sys.executable} -c pass"))
        except ValueError as exc:
            results.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=30)
    assert isinstance(results[0], shellstage.StageResult)
    assert results[0].exit_code == 0


def _replace_one_at_a_time(text: str, secrets: list[str]) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    return text


def test_redaction_replaces_overlapping_and_suffix_secrets_longest_first():
    secrets = shellstage.combine_secrets(["abc", "abcdef", "def"])
    text = "one abcdef two abc three def four"

    redacted = shellstage.redact(text, secrets)

    assert redacted == "one [redacted] two [redacted] three [redacted] four"
    assert redacted == _replace_one_at_a_time(text, secrets)


def test_redaction_of_secrets_overlapping_in_the_output_leaves_no_secret_intact():
    secrets = shellstage.combine_secrets(["cdefgh", "abcd"])

    redacted = shellstage.redact("xabcdefghx", secrets)

    # One pass replaces the secret that starts first; one-at-a-time replacement
    # would have replaced the longer one. Neither leaves a whole secret behind.
    assert redacted == "x[redacted]efghx"
    assert _replace_one_at_a_time("xabcdefghx", secrets) == "xab[redacted]x"
    assert not any(secret in redacted for secret in secrets)


def test_redaction_of_many_secrets_in_large_output_is_exact():
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    rng = random.Random(195)  # noqa: S311 - deterministic test data, not a secret
    secrets = sorted({"".join(rng.choices(alphabet, k=rng.randint(4, 40))) for _ in range(2000)})
    filler = "- . : / -- ok\n" * 180
    pieces, expected = [], []
    while sum(map(len, pieces)) < 5_000_000:
        secret = rng.choice(secrets)
        pieces.extend((filler, secret))
        expected.extend((filler, "[redacted]"))

    redacted = shellstage.redact("".join(pieces), shellstage.combine_secrets(secrets))

    assert redacted == "".join(expected)


def test_redaction_falls_back_for_deeply_nested_secret_prefixes(monkeypatch):
    secrets = shellstage.combine_secrets(["a" * length for length in range(1, 1500)])
    text = "x" + "a" * 20 + "y"
    fallbacks = []
    sequential = shellstage._redact_sequentially

    def recorded(*args):
        fallbacks.append(args)
        return sequential(*args)

    monkeypatch.setattr(shellstage, "_redact_sequentially", recorded)

    # Too deep for one pattern, so each secret is replaced in turn, as before.
    assert shellstage.redact(text, secrets) == _replace_one_at_a_time(text, secrets)
    assert len(fallbacks) == 1


def test_a_scratch_directory_still_in_use_is_removed_once_it_is_released(monkeypatch):
    """Windows keeps a stopped child's directory locked for a moment after the child is killed."""
    real_rmtree = shutil.rmtree
    attempts = []

    def in_use_twice(path):
        attempts.append(path)
        if len(attempts) < 3:
            raise PermissionError(13, "The process cannot access the file", str(path))
        real_rmtree(path)

    monkeypatch.setattr(shellstage.shutil, "rmtree", in_use_twice)

    with shellstage.scratch_directory("agentic-preflight-test-") as path:
        (Path(path) / "output.txt").write_text("kept until exit\n", encoding="utf-8")

    assert len(attempts) == 3
    assert not Path(path).exists()


def test_a_scratch_directory_is_removed_when_its_block_raises():
    with (
        pytest.raises(RuntimeError, match="child failed"),
        shellstage.scratch_directory("agentic-preflight-test-") as path,
    ):
        raise RuntimeError("child failed")

    assert not Path(path).exists()

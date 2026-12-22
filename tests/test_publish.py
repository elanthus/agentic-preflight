"""Quality gate, atomic push, finish, and garbage collection."""

import json
import subprocess
from pathlib import Path

import pytest

from agentic_preflight.envelope import ExitCode
from tests.conftest import commit_all, configure_base, git, write
from tests.driver import ScriptedAgent, findings_json


@pytest.fixture
def verified(feature_repo, bare_remote, tmp_path):
    """A run driven all the way to VERIFIED with a real remote configured."""
    configure_base(
        feature_repo,
        "[docs]\nenabled = false\n\n[commands]\nlint = 'true'\ntest = 'true'\n"
        "\n[worktree]\nmode = 'reusable'\n"
        "\n[pr]\nautomated_cleanup = true\n",
    )
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    env = agent.run("mergeback")
    assert env["state"] == "VERIFIED"
    return agent


@pytest.fixture
def verified_with_cherry_picked_fix(feature_repo, bare_remote, tmp_path, monkeypatch):
    """A verified fix whose cherry-picked SHA deliberately differs."""
    configure_base(
        feature_repo,
        "[docs]\nenabled = false\n\n[commands]\nlint = 'true'\ntest = 'true'\n"
        "\n[worktree]\nmode = 'reusable'\n",
    )
    agent = ScriptedAgent(feature_repo)
    start = agent.run("start")
    run_id = start["run_id"]
    wt = Path(start["data"]["worktree_path"])
    agent.run("context")
    agent.run(
        "submit-findings",
        "--file",
        findings_json(
            tmp_path,
            [
                {
                    "path": "src/app.py",
                    "line": 1,
                    "severity": "high",
                    "action": "auto_fix",
                    "title": "use the loud flag",
                }
            ],
        ),
    )

    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00+00:00")
    write(
        wt,
        "src/app.py",
        "def greet(name, loud=False):\n    return 'HI' if loud else f'hi {name}'\n",
    )
    original = commit_all(wt, "use the loud flag")
    agent.run("respond", "--id", "F001", "--action", "fixed", "--commit", original)
    agent.run("verify")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")

    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-02T00:00:00+00:00")
    agent.run("mergeback")
    picked = git("rev-parse", "HEAD", cwd=feature_repo)
    assert original != picked
    return agent, run_id, wt, original, picked


def test_gate_mints_a_token_and_summarises_the_verified_push(verified):
    env = verified.run("gate")
    token = env["data"]["token"]

    assert env["state"] == "AWAITING_PUSH_CONFIRM"
    assert token
    assert env["data"]["remote"] == "origin"
    assert env["data"]["refspec"]
    assert env["data"]["commits"]
    assert env["data"]["branch"] == "feature/x"
    assert "add loud flag" in json.dumps(env["data"]["commits"])
    assert env["data"]["pr_mode"] == "auto"
    assert env["data"]["automated_cleanup"] is True
    assert env["data"]["approval_mode"] == "manual_merge"
    assert (
        "https://github.com/elanthus/agentic-preflight/blob/main/skill/SKILL.md#escalation-etiquette"
        in env["next"]["instruction"]
    )
    assert "only after authorization" in env["next"]["instruction"]
    assert env["next"]["command"] == "agentic-preflight push --confirm <token>"
    assert token not in env["next"]["command"]
    assert verified.run("status")["data"]["gate_token"] == token


def test_push_rejects_missing_and_wrong_tokens_without_changing_state(verified):
    token = verified.run("gate")["data"]["token"]
    env = verified.run("push", expect=ExitCode.NEEDS_CONFIRM)
    assert env["error"]["code"] == "needs_confirm"
    status = verified.run("status")
    assert status["state"] == "AWAITING_PUSH_CONFIRM"
    assert status["data"]["gate_token"] == token

    env = verified.run("push", "--confirm", "not-the-token", expect=ExitCode.NEEDS_CONFIRM)
    assert env["error"]["code"] == "needs_confirm"
    status = verified.run("status")
    assert status["state"] == "AWAITING_PUSH_CONFIRM"
    assert status["data"]["gate_token"] == token


@pytest.mark.parametrize("supplied", ["ab\u2019cd", "\udcff"], ids=["smart-quote", "undecodable"])
def test_a_token_that_is_not_ascii_is_a_wrong_token(verified, bare_remote, supplied):
    token = verified.run("gate")["data"]["token"]
    remote_refs = git("show-ref", cwd=bare_remote)

    env = verified.run("push", "--confirm", supplied, expect=ExitCode.NEEDS_CONFIRM)

    assert env["error"]["code"] == "needs_confirm"
    assert git("show-ref", cwd=bare_remote) == remote_refs
    assert verified.run("status")["data"]["gate_token"] == token


@pytest.mark.parametrize("entry", ["gate", "status", "missing_token", "wrong_token"])
def test_standing_authorization_guidance_survives_gate_and_recovery(
    verified, feature_repo, bare_remote, entry
):
    gate = verified.run("gate")
    token = gate["data"]["token"]
    remote_refs = git("show-ref", cwd=bare_remote)

    if entry == "gate":
        env = gate
    elif entry == "status":
        env = verified.run("status")
    else:
        args = ("--confirm", "wrong-token") if entry == "wrong_token" else ()
        env = verified.run("push", *args, expect=ExitCode.NEEDS_CONFIRM)
        assert env["next"]["command"] == "agentic-preflight gate"

    instruction = env["next"]["instruction"]
    if entry == "gate":
        assert (
            "https://github.com/elanthus/agentic-preflight/blob/main/skill/SKILL.md#escalation-etiquette"
            in instruction
        )
        assert "only after authorization" in instruction
    else:
        assert "applicable standing instructions" in instruction
        assert "summary matches" in instruction
        assert "proceed without asking again" in instruction
        assert "authorization is missing or the scope materially differs" in instruction

    # Guidance never publishes on its own or bypasses the confirmation token.
    assert git("show-ref", cwd=bare_remote) == remote_refs
    assert verified.run("status")["data"]["gate_token"] == token
    pushed = verified.run("push", "--confirm", token)
    assert pushed["state"] == "PUSHED"
    assert git("rev-parse", "feature/x", cwd=bare_remote) == git(
        "rev-parse", "HEAD", cwd=feature_repo
    )


def test_push_with_the_right_token_succeeds(verified, feature_repo, bare_remote):
    token = verified.run("gate")["data"]["token"]
    env = verified.run("push", "--confirm", token)
    assert env["state"] == "PUSHED"
    assert env["next"]["command"] == "agentic-preflight finish"
    assert env["data"]["pr_mode"] == "auto"
    assert env["data"]["automated_cleanup"] is True
    remote_sha = git("rev-parse", "feature/x", cwd=bare_remote)
    assert remote_sha == git("rev-parse", "HEAD", cwd=feature_repo)


def test_push_updates_the_branch_when_a_tag_shares_its_name(feature_repo, bare_remote, tmp_path):
    git("tag", "feature/x", cwd=feature_repo)
    configure_base(
        feature_repo,
        "[docs]\nenabled = false\n\n[commands]\nlint = 'true'\ntest = 'true'\n"
        "\n[worktree]\nmode = 'reusable'\n",
    )
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    assert agent.run("mergeback")["state"] == "VERIFIED"

    gate = agent.run("gate")["data"]
    assert gate["branch"] == "feature/x"
    token = gate["token"]
    assert agent.run("push", "--confirm", token)["state"] == "PUSHED"
    remote_branches = git("for-each-ref", "--format=%(refname)", "refs/heads", cwd=bare_remote)
    assert remote_branches.split() == ["refs/heads/feature/x", "refs/heads/main"]
    assert git("rev-parse", "refs/heads/feature/x", cwd=bare_remote) == git(
        "rev-parse", "HEAD", cwd=feature_repo
    )


def test_push_retry_after_remote_success_before_local_state_write(
    verified, feature_repo, bare_remote, monkeypatch
):
    from agentic_preflight import store as storemod

    token = verified.run("gate")["data"]["token"]
    original = storemod.atomic_write

    def interrupted(path, payload):
        if path.name == "run.json" and json.loads(payload)["state"] == "PUSHED":
            raise OSError("remote succeeded but local persistence failed")
        original(path, payload)

    with monkeypatch.context() as fault:
        fault.setattr(storemod, "atomic_write", interrupted)
        verified.run("push", "--confirm", token, expect=1)
    remote_sha = git("rev-parse", "feature/x", cwd=bare_remote)
    assert remote_sha == git("rev-parse", "HEAD", cwd=feature_repo)
    assert verified.run("status")["state"] == "AWAITING_PUSH_CONFIRM"
    assert verified.run("push", "--confirm", token)["state"] == "PUSHED"
    assert git("rev-parse", "feature/x", cwd=bare_remote) == remote_sha


def test_finish_closes_a_pushed_run(verified):
    token = verified.run("gate")["data"]["token"]
    verified.run("push", "--confirm", token)
    env = verified.run("finish")
    assert env["state"] == "DONE"
    assert env["next"]["command"] == "agentic-preflight gc"
    assert env["data"]["pr_mode"] == "auto"
    assert env["data"]["automated_cleanup"] is True
    assert "open or reuse the pull request" in env["next"]["instruction"]
    assert "auto PR mode is standing authorization" in env["next"]["instruction"]
    assert "follow the disclosed automatic cleanup lifecycle" in env["next"]["instruction"]
    assert "gate approval" not in env["next"]["instruction"]
    assert "do not ask again" in env["next"]["instruction"]
    assert verified.run("status")["data"]["has_run"] is False


def test_finish_is_illegal_before_push(verified):
    env = verified.run("finish", expect=ExitCode.PRECONDITION)
    assert env["error"]["code"] == "wrong_state"


def test_gate_is_illegal_before_everything_is_verified(feature_repo):
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    env = agent.run("gate", expect=ExitCode.PRECONDITION)
    assert env["error"]["code"] == "wrong_state"


def test_manual_gate_mode_refuses_to_proceed_at_all(feature_repo, bare_remote, tmp_path):
    configure_base(
        feature_repo,
        "[docs]\nenabled = false\n\n[commands]\nlint = 'true'\ntest = 'true'\n"
        "\n[gate]\nmode = 'manual'\n",
    )
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    agent.run("mergeback")

    env = agent.run("gate", expect=ExitCode.NEEDS_HUMAN)
    assert env["error"]["code"] == "manual_gate"
    assert "git push" in json.dumps(env["data"])
    assert env["next"]["command"] == "agentic-preflight status"
    assert "git push" not in env["next"]["command"]
    assert env["data"]["manual_command"].startswith("git push --atomic origin ")
    assert "data.manual_command" in env["next"]["instruction"]
    assert "stop" in env["next"]["instruction"]
    assert agent.run("status")["state"] == "VERIFIED"


def test_manual_pr_mode_pushes_but_hands_pr_creation_to_the_user(
    feature_repo, bare_remote, tmp_path
):
    configure_base(
        feature_repo,
        "[docs]\nenabled = false\n\n[commands]\nlint = 'true'\ntest = 'true'\n"
        "\n[pr]\nmode = 'manual'\n",
    )
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    agent.run("mergeback")

    env = agent.run("gate")
    assert env["data"]["pr_mode"] == "manual"
    assert (
        "https://github.com/elanthus/agentic-preflight/blob/main/skill/SKILL.md#escalation-etiquette"
        in env["next"]["instruction"]
    )
    assert "compare URL" in env["next"]["instruction"]
    assert "push and open" not in env["next"]["instruction"]

    status = agent.run("status")
    assert status["data"]["pr_mode"] == "manual"

    token = env["data"]["token"]
    agent.run("push", "--confirm", token)
    finished = agent.run("finish")
    assert "give the user the compare URL" in finished["next"]["instruction"]
    assert "do not open the pull request" in finished["next"]["instruction"]


def test_automatic_cleanup_is_disabled_by_default_without_disabling_automatic_pr_creation(
    feature_repo, bare_remote, tmp_path
):
    configure_base(
        feature_repo,
        "[docs]\nenabled = false\n\n[commands]\nlint = 'true'\ntest = 'true'\n"
        "\n[pr]\nmode = 'auto'\n",
    )
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    agent.run("mergeback")

    env = agent.run("gate")
    assert env["data"]["pr_mode"] == "auto"
    assert env["data"]["automated_cleanup"] is False
    assert "automatically open or reuse" in env["next"]["instruction"]
    assert "Automated cleanup is disabled" in env["next"]["instruction"]
    assert "do not enter the merge-state polling" in env["next"]["instruction"]

    status = agent.run("status")
    assert status["data"]["automated_cleanup"] is False

    agent.run("push", "--confirm", env["data"]["token"])
    finished = agent.run("finish")
    assert finished["data"]["automated_cleanup"] is False
    assert "Automated cleanup is disabled" in finished["next"]["instruction"]
    assert "stop after hosted checks" in finished["next"]["instruction"]


def test_human_review_path_allows_push_gate_and_marks_merge_review_requirement(
    feature_repo, bare_remote, tmp_path
):
    configure_base(
        feature_repo,
        "[docs]\nenabled = false\n\n[commands]\nlint = 'true'\ntest = 'true'\n"
        "\n[policy]\nhuman_review_paths = ['src/app.py']\n",
    )
    agent = ScriptedAgent(feature_repo)
    start = agent.run("start")
    assert start["data"]["risk"]["verdict"] == "needs_human"
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    agent.run("mergeback")

    env = agent.run("gate")
    assert env["state"] == "AWAITING_PUSH_CONFIRM"
    assert env["data"]["token"]
    assert env["data"]["risk"]["verdict"] == "needs_human"
    assert env["data"]["risk"]["requires_human_review"] is True
    assert env["data"]["risk"]["reasons"][0]["path"] == "src/app.py"
    assert env["data"]["approval_mode"] == "manual_merge"
    assert "must be merged manually by the user" in env["next"]["instruction"]
    assert "must not merge it or enable auto-merge" in env["next"]["instruction"]


def test_dry_run_push_changes_nothing(verified, bare_remote):
    token = verified.run("gate")["data"]["token"]
    env = verified.run("push", "--confirm", token, "--dry-run")
    assert env["data"]["dry_run"] is True
    assert env["data"]["pr_mode"] == "auto"
    assert env["next"]["command"] == "agentic-preflight push --confirm <token>"
    assert token not in env["next"]["command"]
    result = subprocess.run(
        ["git", "rev-parse", "feature/x"], cwd=bare_remote, capture_output=True, text=True
    )
    assert result.returncode != 0


def test_gc_reclaims_a_finished_run_whose_fixes_were_cherry_picked(
    verified_with_cherry_picked_fix, feature_repo
):
    from agentic_preflight import gitx

    agent, run_id, wt, original, picked = verified_with_cherry_picked_fix
    assert gitx.commit_patch_id(feature_repo, original) == gitx.commit_patch_id(
        feature_repo, picked
    )

    token = agent.run("gate")["data"]["token"]
    agent.run("push", "--confirm", token)
    agent.run("finish")
    env = agent.run("gc")

    assert run_id in env["data"]["removed"]
    assert env["data"]["retained"] == []
    assert wt.exists()
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt) == "HEAD"
    assert git("branch", "--list", f"ap/{run_id}", cwd=feature_repo) == ""

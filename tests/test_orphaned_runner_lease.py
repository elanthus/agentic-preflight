"""An orphaned run must not strand the repository's one reusable runner.

Merge-back rebases the source branch separately from the runner, so the reviewed
head and the runner's ``HEAD`` become different commits with one tree. Orphaning
such a run has to release the runner, every hold has to leave an event, and a
start that cannot lease the runner has to say who holds it without leaving a
run record behind.
"""

from __future__ import annotations

import json
from pathlib import Path

from agentic_preflight.envelope import ExitCode
from tests.conftest import commit_all, configure_base, git, write
from tests.driver import ScriptedAgent, findings_json

REUSABLE = (
    "[docs]\nenabled = false\n\n[worktree]\nmode = 'reusable'\n\n"
    "[commands]\nlint = 'true'\ntest = 'true'\n"
)


def _runs_dir(repo: Path) -> Path:
    root = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=repo))
    return root / "agentic-preflight" / "runs"


def _record(repo: Path, run_id: str) -> dict:
    return json.loads((_runs_dir(repo) / run_id / "run.json").read_text(encoding="utf-8"))


def _events(repo: Path, run_id: str) -> list[dict]:
    lines = (_runs_dir(repo) / run_id / "events.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line]


def _advance_origin_main(repo: Path) -> None:
    branch = git("branch", "--show-current", cwd=repo)
    git("switch", "main", cwd=repo)
    write(repo, "other.txt", "unrelated\n")
    commit_all(repo, "unrelated base change")
    git("push", "origin", "main", cwd=repo)
    git("switch", branch, cwd=repo)


def _verified_after_rebase(repo: Path, tmp_path: Path, monkeypatch) -> tuple[ScriptedAgent, dict]:
    """Drive a run through a merge-back that rebases the source branch on its own."""
    configure_base(repo, REUSABLE)
    _advance_origin_main(repo)
    agent = ScriptedAgent(repo)
    started = agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    # Merge-back runs later than synchronization, so its rebase makes new commits.
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:05:00+00:00")
    agent.run("mergeback")
    return agent, started


def test_orphaning_after_a_rebasing_mergeback_releases_the_runner(
    feature_repo, bare_remote, tmp_path, monkeypatch
):
    agent, started = _verified_after_rebase(feature_repo, tmp_path, monkeypatch)
    runner = Path(started["data"]["worktree_path"])
    # The premise: one tree, two commits.
    assert git("rev-parse", "HEAD", cwd=runner) != git("rev-parse", "HEAD", cwd=feature_repo)
    assert git("rev-parse", "HEAD^{tree}", cwd=runner) == git(
        "rev-parse", "HEAD^{tree}", cwd=feature_repo
    )
    write(feature_repo, "src/extra.py", "v = 1\n")
    commit_all(feature_repo, "move the source head")

    fresh = agent.run("start")

    old = _record(feature_repo, started["run_id"])
    assert old["state"] == "ORPHANED"
    assert old["worktree_released"] is True
    assert fresh["run_id"] != started["run_id"]
    assert fresh["data"]["worktree_path"] == str(runner)


def test_a_held_runner_records_why_and_the_refusal_names_gc(feature_repo):
    configure_base(feature_repo, REUSABLE)
    agent = ScriptedAgent(feature_repo)
    started = agent.run("start")
    runner = Path(started["data"]["worktree_path"])
    write(runner, "src/app.py", "uncommitted repair\n")
    write(feature_repo, "src/extra.py", "v = 1\n")
    commit_all(feature_repo, "move the source head")

    refused = agent.run("start", expect=ExitCode.NEEDS_HUMAN)

    held = [e for e in _events(feature_repo, started["run_id"]) if e.get("event") == "runner_held"]
    assert [e["reason"] for e in held] == ["runner has uncommitted changes"]
    message = refused["error"]["message"]
    assert f"still leased on branch 'ap/{started['run_id']}'" in message
    assert f"by run {started['run_id']}, which ended as ORPHANED" in message
    assert "agentic-preflight gc" in message
    assert refused["next"]["command"] == "agentic-preflight gc"
    assert refused["data"]["conflicting_run_id"] == started["run_id"]


def test_a_refused_start_leaves_no_run_record(feature_repo):
    configure_base(feature_repo, REUSABLE)
    agent = ScriptedAgent(feature_repo)
    started = agent.run("start")
    write(Path(started["data"]["worktree_path"]), "src/app.py", "uncommitted repair\n")
    write(feature_repo, "src/extra.py", "v = 1\n")
    commit_all(feature_repo, "move the source head")

    for _ in range(3):
        agent.run("start", expect=ExitCode.NEEDS_HUMAN)

    assert [path.name for path in _runs_dir(feature_repo).iterdir()] == [started["run_id"]]


def test_a_runner_in_use_by_another_worktree_says_to_wait(feature_repo, tmp_path):
    configure_base(feature_repo, REUSABLE)
    first = ScriptedAgent(feature_repo).run("start")
    other = tmp_path / "other"
    git("worktree", "add", "-b", "feature/y", str(other), "main", cwd=feature_repo)
    write(other, "src/second.py", "v = 2\n")
    commit_all(other, "second change")

    refused = ScriptedAgent(other).run("start", expect=ExitCode.NEEDS_HUMAN)

    message = refused["error"]["message"]
    assert f"by run {first['run_id']} (" in message
    assert "wait for that run to finish" in message
    assert "agentic-preflight gc" not in message
    assert refused["next"]["command"] == "agentic-preflight status --all"
    assert [path.name for path in _runs_dir(feature_repo).iterdir()] == [first["run_id"]]
    assert _record(feature_repo, first["run_id"])["state"] not in ("ORPHANED", "ABORTED")


def test_start_warns_when_its_rebase_leaves_a_published_branch_behind(feature_repo, bare_remote):
    configure_base(feature_repo, REUSABLE)
    git("push", "-u", "origin", "feature/x", cwd=feature_repo)
    published = git("rev-parse", "HEAD", cwd=feature_repo)
    _advance_origin_main(feature_repo)

    started = ScriptedAgent(feature_repo).run("start")

    assert started["data"]["published_rewrite"] == {"ref": "origin/feature/x", "sha": published}
    assert "a plain push will be rejected" in started["next"]["instruction"]
    names = [e.get("event") for e in _events(feature_repo, started["run_id"])]
    assert "published_branch_rewritten" in names


def test_start_does_not_warn_when_it_does_not_rebase(feature_repo, bare_remote):
    configure_base(feature_repo, REUSABLE)
    git("push", "-u", "origin", "feature/x", cwd=feature_repo)

    started = ScriptedAgent(feature_repo).run("start")

    assert started["data"].get("published_rewrite") is None
    assert "Warning" not in started["next"]["instruction"]


def test_start_does_not_blame_its_rebase_for_a_branch_that_had_already_diverged(
    feature_repo, bare_remote
):
    configure_base(feature_repo, REUSABLE)
    git("push", "-u", "origin", "feature/x", cwd=feature_repo)
    git("commit", "--amend", "-m", "reworded locally after publishing", cwd=feature_repo)
    _advance_origin_main(feature_repo)

    started = ScriptedAgent(feature_repo).run("start")

    assert started["data"]["sync"]["rebased"] is True
    assert started["data"].get("published_rewrite") is None


def test_an_abandoned_holder_in_another_worktree_gets_gc_advice(feature_repo, tmp_path):
    configure_base(feature_repo, REUSABLE)
    first = ScriptedAgent(feature_repo).run("start")
    other = tmp_path / "other"
    git("worktree", "add", "-b", "feature/y", str(other), "main", cwd=feature_repo)
    write(other, "src/second.py", "v = 2\n")
    commit_all(other, "second change")
    # The first worktree moves on without running `start` again: its run never finishes.
    write(feature_repo, "src/extra.py", "v = 1\n")
    commit_all(feature_repo, "move the source head")

    refused = ScriptedAgent(other).run("start", expect=ExitCode.NEEDS_HUMAN)

    message = refused["error"]["message"]
    assert f"by run {first['run_id']} (" in message
    assert "abandoned (source worktree moved)" in message
    assert refused["next"]["command"] == "agentic-preflight gc"
    assert [path.name for path in _runs_dir(feature_repo).iterdir()] == [first["run_id"]]


def test_a_detached_runner_with_uncommitted_changes_is_leased_again(feature_repo):
    """A detached runner counts as released, so a held one must go back on its branch."""
    configure_base(feature_repo, REUSABLE)
    agent = ScriptedAgent(feature_repo)
    started = agent.run("start")
    runner = Path(started["data"]["worktree_path"])
    git("checkout", "-q", "--detach", cwd=runner)
    write(runner, "src/app.py", "uncommitted repair\n")
    write(feature_repo, "src/extra.py", "v = 1\n")
    commit_all(feature_repo, "move the source head")

    agent.run("start", expect=ExitCode.NEEDS_HUMAN)

    assert (runner / "src/app.py").read_text() == "uncommitted repair\n"
    assert git("symbolic-ref", "--short", "HEAD", cwd=runner) == f"ap/{started['run_id']}"
    held = [e for e in _events(feature_repo, started["run_id"]) if e.get("event") == "runner_held"]
    assert [(e["reason"], e["leased"]) for e in held] == [("runner has uncommitted changes", True)]

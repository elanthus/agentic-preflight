"""A run closed after merge-back holds no unmerged fixes.

Merge-back cherry-picks a run's fix commits onto the source branch and keeps the
list on the record. A run orphaned or aborted after that must not keep its
validation checkout as if the fixes existed nowhere else, and a run closed
before merge-back must still keep it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentic_preflight import gitx
from agentic_preflight.envelope import ExitCode
from tests.conftest import commit_all, configure_base, git, write
from tests.driver import ScriptedAgent, findings_json

FINDING = [
    {
        "path": "src/app.py",
        "line": 1,
        "severity": "high",
        "action": "auto_fix",
        "title": "use the loud flag",
    }
]


def _configure(repo: Path, mode: str) -> None:
    configure_base(
        repo,
        f"[docs]\nenabled = false\n\n[worktree]\nmode = '{mode}'\n\n"
        "[commands]\nlint = 'true'\ntest = 'true'\n",
    )


def _runs_dir(repo: Path) -> Path:
    root = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=repo))
    return root / "agentic-preflight" / "runs"


def _record(repo: Path, run_id: str) -> dict:
    return json.loads((_runs_dir(repo) / run_id / "run.json").read_text(encoding="utf-8"))


def _fixed(repo: Path, tmp_path: Path, mode: str) -> tuple[ScriptedAgent, str, Path, str]:
    """Start a run, record one fix commit for a finding, and stop before the stages."""
    _configure(repo, mode)
    agent = ScriptedAgent(repo)
    started = agent.run("start")
    checkout = Path(started["data"]["worktree_path"])
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, FINDING))
    write(
        checkout,
        "src/app.py",
        "def greet(name, loud=False):\n    return 'HI' if loud else f'hi {name}'\n",
    )
    fix = commit_all(checkout, "use the loud flag")
    agent.run("respond", "--id", "F001", "--action", "fixed", "--commit", fix)
    return agent, started["run_id"], checkout, fix


def _merged_back(
    repo: Path, tmp_path: Path, monkeypatch, mode: str
) -> tuple[ScriptedAgent, str, Path, str]:
    """Drive a run with one fix through merge-back, so the cherry-pick is a new commit."""
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00+00:00")
    agent, run_id, checkout, fix = _fixed(repo, tmp_path, mode)
    agent.run("verify")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-02T00:00:00+00:00")
    assert agent.run("mergeback")["state"] == "VERIFIED"
    assert git("rev-parse", "HEAD", cwd=repo) != fix
    assert _record(repo, run_id)["fix_commits"] == [fix]
    return agent, run_id, checkout, fix


def _move_source_head(repo: Path) -> None:
    write(repo, "src/extra.py", "v = 1\n")
    commit_all(repo, "move the source head")


def _retained(env: dict, run_id: str) -> list[dict]:
    return [item for item in env["data"]["retained"] if item.get("run_id") == run_id]


def _drop_events(repo: Path, run_id: str, name: str) -> None:
    events = _runs_dir(repo) / run_id / "events.jsonl"
    kept = [
        line
        for line in events.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("event") != name
    ]
    events.write_text("\n".join(kept) + "\n", encoding="utf-8")


def test_start_releases_the_runner_of_a_run_orphaned_after_mergeback(
    feature_repo, bare_remote, tmp_path, monkeypatch
):
    agent, run_id, runner, _ = _merged_back(feature_repo, tmp_path, monkeypatch, "reusable")
    _move_source_head(feature_repo)

    fresh = agent.run("start")

    old = _record(feature_repo, run_id)
    assert old["state"] == "ORPHANED"
    assert old["worktree_released"] is True
    assert fresh["run_id"] != run_id
    assert fresh["data"]["worktree_path"] == str(runner)
    assert git("branch", "--list", f"ap/{run_id}", cwd=feature_repo) == ""


@pytest.mark.parametrize("mode", ["strict", "reusable"])
def test_gc_reclaims_a_run_orphaned_after_mergeback(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    agent, run_id, _, _ = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    _move_source_head(feature_repo)

    env = agent.run("gc")

    assert _record(feature_repo, run_id)["state"] == "ORPHANED"
    assert run_id in env["data"]["removed"]
    assert _retained(env, run_id) == []
    assert git("branch", "--list", f"ap/{run_id}", cwd=feature_repo) == ""


@pytest.mark.parametrize("mode", ["strict", "reusable"])
def test_gc_retains_a_run_orphaned_before_mergeback(feature_repo, bare_remote, tmp_path, mode):
    agent, run_id, checkout, fix = _fixed(feature_repo, tmp_path, mode)
    _move_source_head(feature_repo)

    env = agent.run("gc")

    assert _record(feature_repo, run_id)["state"] == "ORPHANED"
    assert run_id not in env["data"]["removed"]
    assert _retained(env, run_id) == [
        {"run_id": run_id, "reason": "unmerged fix commits", "fix_commits": [fix]}
    ]
    assert git("rev-parse", "HEAD", cwd=checkout) == fix


def test_start_keeps_the_runner_of_a_run_orphaned_before_mergeback(
    feature_repo, bare_remote, tmp_path
):
    agent, run_id, runner, fix = _fixed(feature_repo, tmp_path, "reusable")
    _move_source_head(feature_repo)

    agent.run("start", expect=ExitCode.NEEDS_HUMAN)

    old = _record(feature_repo, run_id)
    assert old["state"] == "ORPHANED"
    assert old["worktree_released"] is False
    assert git("rev-parse", "HEAD", cwd=runner) == fix


@pytest.mark.parametrize("mode", ["strict", "reusable"])
def test_gc_retains_the_fixes_when_the_log_records_no_mergeback(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    """The history alone is not enough: the event log has to name the merged head."""
    agent, run_id, _, fix = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    _drop_events(feature_repo, run_id, "mergeback_ok")
    _move_source_head(feature_repo)

    env = agent.run("gc")

    assert _retained(env, run_id) == [
        {"run_id": run_id, "reason": "unmerged fix commits", "fix_commits": [fix]}
    ]


def test_gc_retains_the_fixes_when_the_merged_history_cannot_be_read(
    feature_repo, bare_remote, tmp_path, monkeypatch
):
    agent, run_id, _, fix = _merged_back(feature_repo, tmp_path, monkeypatch, "strict")
    _move_source_head(feature_repo)
    record = _runs_dir(feature_repo) / run_id / "run.json"
    doc = json.loads(record.read_text(encoding="utf-8"))
    missing = "0" * len(doc["merge_base_sha"])
    doc["merge_base_sha"] = missing
    record.write_text(json.dumps(doc), encoding="utf-8")

    env = agent.run("gc")

    assert _retained(env, run_id) == [
        {"run_id": run_id, "reason": "unmerged fix commits", "fix_commits": [fix]}
    ]
    assert agent.run("gc", "--force")["data"]["removed"] == [run_id]


def test_gc_retains_a_fix_recorded_after_the_merged_head(
    feature_repo, bare_remote, tmp_path, monkeypatch
):
    """Only the fixes with a patch-equivalent commit in the merged history landed."""
    agent, run_id, checkout, fix = _merged_back(feature_repo, tmp_path, monkeypatch, "strict")
    write(checkout, "src/later.py", "v = 2\n")
    later = commit_all(checkout, "a fix merge-back never saw")
    assert gitx.commit_patch_id(feature_repo, later) is not None
    record = _runs_dir(feature_repo) / run_id / "run.json"
    doc = json.loads(record.read_text(encoding="utf-8"))
    doc["fix_commits"] = [fix, later]
    record.write_text(json.dumps(doc), encoding="utf-8")
    _move_source_head(feature_repo)

    env = agent.run("gc")

    assert _retained(env, run_id) == [
        {"run_id": run_id, "reason": "unmerged fix commits", "fix_commits": [later]}
    ]


@pytest.mark.parametrize("mode", ["strict", "reusable"])
def test_gc_reclaims_a_run_aborted_after_mergeback_without_a_forced_marker(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    """An abort the log does not record as forced gets the same check as an orphan.

    ``abort`` refuses without ``--force`` while fix commits are recorded, so the
    unforced state is reached by dropping the ``aborted`` event. The same edit on a
    run aborted before merge-back keeps the fixes retained; see
    ``test_gc_keeps_an_aborted_runs_fix_commits_without_a_forced_abort_marker``.
    """
    agent, run_id, _, _ = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    agent.run("abort", "--force")
    _drop_events(feature_repo, run_id, "aborted")

    env = agent.run("gc")

    assert _record(feature_repo, run_id)["state"] == "ABORTED"
    assert run_id in env["data"]["removed"]
    assert _retained(env, run_id) == []


def test_an_unreadable_event_log_leaves_every_fix_unlanded(tmp_path):
    from types import SimpleNamespace

    from agentic_preflight.runs.fix_commits import unlanded_after_mergeback

    class UnreadableLog:
        def load_events(self, run_id: str) -> list[dict]:
            raise PermissionError(run_id)

    session = SimpleNamespace(store=UnreadableLog(), repo_root=tmp_path)
    run = SimpleNamespace(run_id="r_1", fix_commits=["a" * 40], head_sha="b" * 40)

    assert unlanded_after_mergeback(session, run) == ["a" * 40]  # type: ignore[arg-type]


def test_start_keeps_the_runner_when_the_log_records_no_mergeback(
    feature_repo, bare_remote, tmp_path, monkeypatch
):
    agent, run_id, runner, fix = _merged_back(feature_repo, tmp_path, monkeypatch, "reusable")
    _drop_events(feature_repo, run_id, "mergeback_ok")
    _move_source_head(feature_repo)

    agent.run("start", expect=ExitCode.NEEDS_HUMAN)

    assert _record(feature_repo, run_id)["worktree_released"] is False
    assert git("rev-parse", "HEAD", cwd=runner) == fix


@pytest.mark.parametrize("work", ["unrecorded_commit", "untracked_file"])
def test_start_keeps_a_runner_that_holds_work_made_after_mergeback(
    feature_repo, bare_remote, tmp_path, monkeypatch, work
):
    """Landed fixes do not make the rest of the runner disposable."""
    agent, run_id, runner, _ = _merged_back(feature_repo, tmp_path, monkeypatch, "reusable")
    write(runner, "src/later.py", "v = 2\n")
    if work == "unrecorded_commit":
        commit_all(runner, "work nothing recorded")
    held = git("rev-parse", "HEAD", cwd=runner)
    _move_source_head(feature_repo)

    agent.run("start", expect=ExitCode.NEEDS_HUMAN)

    assert _record(feature_repo, run_id)["worktree_released"] is False
    assert git("rev-parse", "HEAD", cwd=runner) == held
    assert (runner / "src" / "later.py").read_text(encoding="utf-8") == "v = 2\n"


def test_start_releases_a_runner_whose_head_only_has_the_reviewed_tree(feature_repo, bare_remote):
    """Without fix commits, a runner HEAD with the reviewed head's tree holds no work."""
    _configure(feature_repo, "reusable")
    agent = ScriptedAgent(feature_repo)
    started = agent.run("start")
    runner = Path(started["data"]["worktree_path"])
    git("commit", "--allow-empty", "-m", "changes nothing", cwd=runner)
    _move_source_head(feature_repo)

    fresh = agent.run("start")

    assert _record(feature_repo, started["run_id"])["worktree_released"] is True
    assert fresh["data"]["worktree_path"] == str(runner)

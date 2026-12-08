"""A plain ``abort`` after merge-back does not report landed fixes as unmerged.

Merge-back cherry-picks a run's fix commits onto the source branch and keeps the
list on the record. ``abort`` must not refuse because of that list alone, and it
must still refuse for everything releasing the validation checkout would lose.
"""

from __future__ import annotations

import json

import pytest

from agentic_preflight.envelope import ExitCode
from tests.conftest import commit_all, git, write
from tests.test_gc_landed_orphan_fixes import (
    _drop_events,
    _fixed,
    _merged_back,
    _record,
    _retained,
    _runs_dir,
)

MODES = pytest.mark.parametrize("mode", ["strict", "reusable"])


@MODES
def test_abort_after_mergeback_needs_no_force(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    agent, run_id, _, fix = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    landed = git("rev-parse", "HEAD", cwd=feature_repo)

    aborted = agent.run("abort")

    assert aborted["state"] == "ABORTED"
    assert aborted["data"]["discarded_fix_commits"] == []
    record = _record(feature_repo, run_id)
    assert record["worktree_released"] is True
    assert record["fix_commits"] == [fix]
    # The cherry-pick stays on the source branch.
    assert git("rev-parse", "HEAD", cwd=feature_repo) == landed
    assert "loud" in (feature_repo / "src" / "app.py").read_text(encoding="utf-8")


@MODES
def test_abort_before_mergeback_still_refuses(feature_repo, bare_remote, tmp_path, mode):
    agent, run_id, checkout, fix = _fixed(feature_repo, tmp_path, mode)

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["error"]["code"] == "unmerged_work"
    assert refused["data"]["fix_commits"] == [fix]
    assert "1 fix commit(s) that were never merged back" in refused["error"]["message"]
    assert _record(feature_repo, run_id)["worktree_released"] is False
    assert git("rev-parse", "HEAD", cwd=checkout) == fix


@MODES
def test_abort_refuses_when_the_log_records_no_mergeback(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    agent, run_id, _, fix = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    _drop_events(feature_repo, run_id, "mergeback_ok")

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["error"]["code"] == "unmerged_work"
    assert refused["data"]["fix_commits"] == [fix]


def test_abort_refuses_when_the_merged_history_cannot_be_read(
    feature_repo, bare_remote, tmp_path, monkeypatch
):
    agent, run_id, _, fix = _merged_back(feature_repo, tmp_path, monkeypatch, "strict")
    record = _runs_dir(feature_repo) / run_id / "run.json"
    doc = json.loads(record.read_text(encoding="utf-8"))
    doc["merge_base_sha"] = "0" * len(doc["merge_base_sha"])
    record.write_text(json.dumps(doc), encoding="utf-8")

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["error"]["code"] == "unmerged_work"
    assert refused["data"]["fix_commits"] == [fix]


@MODES
def test_abort_after_mergeback_refuses_for_a_commit_made_since(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    """Landed fixes do not make a later commit on the validation branch disposable."""
    agent, _, checkout, _ = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    write(checkout, "src/later.py", "v = 2\n")
    later = commit_all(checkout, "work nothing recorded")

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["error"]["code"] == "unmerged_work"
    assert refused["data"]["fix_commits"] == [later]
    assert "1 fix commit(s) that were never merged back" in refused["error"]["message"]
    assert git("rev-parse", "HEAD", cwd=checkout) == later


@MODES
def test_abort_after_mergeback_refuses_for_uncommitted_changes(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    agent, _, checkout, _ = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    write(checkout, "notes/draft.txt", "half-finished\n")

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["error"]["code"] == "unmerged_work"
    assert refused["data"]["fix_commits"] == []
    assert refused["data"]["uncommitted_paths"] == ["notes/draft.txt"]
    assert (checkout / "notes" / "draft.txt").exists()


@MODES
def test_gc_does_not_call_a_live_runs_landed_fixes_unmerged(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    agent, run_id, _, fix = _merged_back(feature_repo, tmp_path, monkeypatch, mode)

    env = agent.run("gc")

    assert _record(feature_repo, run_id)["state"] == "VERIFIED"
    assert _retained(env, run_id) == [
        {
            "run_id": run_id,
            "reason": "run still active; merge-back landed its fix commits",
            "fix_commits": [fix],
        }
    ]


@MODES
def test_gc_calls_a_live_runs_fixes_unmerged_before_mergeback(
    feature_repo, bare_remote, tmp_path, mode
):
    agent, run_id, _, fix = _fixed(feature_repo, tmp_path, mode)

    env = agent.run("gc")

    assert _retained(env, run_id) == [
        {
            "run_id": run_id,
            "reason": "run still active with unmerged fix commits",
            "fix_commits": [fix],
        }
    ]


@MODES
def test_abort_refuses_when_the_source_branch_dropped_the_landed_fixes(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    """A source branch reset past the cherry-pick leaves the fix on the validation branch only."""
    agent, run_id, checkout, fix = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    git("reset", "--hard", "HEAD~1", cwd=feature_repo)

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["error"]["code"] == "unmerged_work"
    assert refused["data"]["fix_commits"] == [fix]
    assert _record(feature_repo, run_id)["worktree_released"] is False
    assert git("rev-parse", "HEAD", cwd=checkout) == fix


@MODES
def test_abort_after_mergeback_allows_a_source_branch_that_moved_ahead(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    agent, _, _, _ = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    write(feature_repo, "src/extra.py", "v = 1\n")
    commit_all(feature_repo, "move the source head")

    assert agent.run("abort")["state"] == "ABORTED"


@MODES
def test_a_refusal_for_dropped_fixes_also_names_a_commit_made_since(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    agent, _, checkout, fix = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    write(checkout, "src/later.py", "v = 2\n")
    later = commit_all(checkout, "work nothing recorded")
    git("reset", "--hard", "HEAD~1", cwd=feature_repo)

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["error"]["code"] == "unmerged_work"
    assert refused["data"]["fix_commits"] == [fix, later]

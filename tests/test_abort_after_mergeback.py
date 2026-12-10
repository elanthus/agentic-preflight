"""A plain ``abort`` after merge-back does not report landed fixes as unmerged.

Merge-back cherry-picks a run's fix commits onto the source branch and keeps the
list on the record. ``abort`` must not refuse because of that list alone, and it
must still refuse for everything releasing the validation checkout would lose.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agentic_preflight.envelope import ExitCode
from tests import test_gc_landed_orphan_fixes as landed_tests
from tests.conftest import commit_all, configure_base, git, write
from tests.driver import ScriptedAgent, findings_json
from tests.test_gc_landed_orphan_fixes import (
    FINDING,
    _configure,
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
    assert "cannot be read" in refused["error"]["message"]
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
def test_abort_after_mergeback_refuses_for_a_revert_an_older_revert_repeats(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    """A commit made since is not a copy because an older commit has the same patch.

    The feature history makes the change the fix makes again and reverts it. After
    merge-back a new commit reverts the fix, which repeats the older revert's
    patch. The source branch still holds the fix, so that revert exists nowhere
    else and releasing the validation branch would lose it.
    """
    greeting = "def greet(name, loud=False):\n    return 'HI' if loud else f'hi {name}'\n"
    app = feature_repo / "src" / "app.py"
    original = app.read_text()
    write(feature_repo, "src/app.py", greeting)
    earlier = commit_all(feature_repo, "make the change")
    git("revert", "--no-edit", earlier, cwd=feature_repo)
    assert app.read_text() == original
    agent, run_id, checkout, fix = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    git("revert", "--no-edit", fix, cwd=checkout)
    revert = git("rev-parse", "HEAD", cwd=checkout)

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["error"]["code"] == "unmerged_work"
    assert refused["data"]["fix_commits"] == [revert]
    assert _record(feature_repo, run_id)["worktree_released"] is False
    assert git("rev-parse", "HEAD", cwd=checkout) == revert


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
def test_abort_after_mergeback_allows_a_source_branch_that_moved_ahead(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    agent, _, _, _ = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    write(feature_repo, "src/extra.py", "v = 1\n")
    commit_all(feature_repo, "move the source head")

    assert agent.run("abort")["state"] == "ABORTED"


@MODES
def test_abort_after_a_source_reset_leaves_the_fix_on_an_evidence_ref(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    """The landed check reads the recorded head, and merge-back retained the fix.

    A source branch reset past the cherry-pick does not make the validation branch
    the only ref to the fix: the stage evidence ref still reaches it.
    """
    agent, _, _, fix = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    git("reset", "--hard", "HEAD~1", cwd=feature_repo)

    assert agent.run("abort")["state"] == "ABORTED"

    holders = git(
        "for-each-ref", "--contains", fix, "refs/agentic-preflight/evidence", cwd=feature_repo
    )
    assert holders != ""


@MODES
def test_a_refusal_for_unlanded_fixes_also_names_a_commit_made_since(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    agent, run_id, checkout, fix = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    write(checkout, "src/later.py", "v = 2\n")
    later = commit_all(checkout, "work nothing recorded")
    _drop_events(feature_repo, run_id, "mergeback_ok")

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["error"]["code"] == "unmerged_work"
    assert refused["data"]["fix_commits"] == [fix, later]
    assert "2 fix commit(s) that were never merged back" in refused["error"]["message"]


def test_abort_names_only_the_fix_that_did_not_land(
    feature_repo, bare_remote, tmp_path, monkeypatch
):
    agent, run_id, checkout, fix = _merged_back(feature_repo, tmp_path, monkeypatch, "strict")
    write(checkout, "src/later.py", "v = 2\n")
    later = commit_all(checkout, "a fix merge-back never saw")
    record = _runs_dir(feature_repo) / run_id / "run.json"
    doc = json.loads(record.read_text(encoding="utf-8"))
    doc["fix_commits"] = [fix, later]
    record.write_text(json.dumps(doc), encoding="utf-8")

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["data"]["fix_commits"] == [later]


@MODES
@pytest.mark.parametrize("state", ["AWAITING_PUSH_CONFIRM", "PUSHED"])
def test_abort_needs_no_force_after_the_gate_or_the_push(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode, state
):
    agent, run_id, _, _ = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    gate = agent.run("gate")
    if state == "PUSHED":
        agent.run("push", "--confirm", gate["data"]["token"])
    assert _record(feature_repo, run_id)["state"] == state

    assert agent.run("abort")["state"] == "ABORTED"


def _verified_without_fixes(repo, tmp_path, mode):
    """Drive a run that records no fix commit through merge-back."""
    _configure(repo, mode)
    agent = ScriptedAgent(repo)
    started = agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    assert agent.run("mergeback")["state"] == "VERIFIED"
    assert _record(repo, started["run_id"])["fix_commits"] == []
    return agent, started["run_id"], Path(started["data"]["worktree_path"])


@MODES
def test_abort_of_a_run_without_fixes_refuses_for_a_commit_made_after_mergeback(
    feature_repo, bare_remote, tmp_path, mode
):
    agent, run_id, checkout = _verified_without_fixes(feature_repo, tmp_path, mode)
    write(checkout, "src/later.py", "v = 2\n")
    later = commit_all(checkout, "work nothing recorded")

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["error"]["code"] == "unmerged_work"
    assert refused["data"]["fix_commits"] == [later]
    assert _record(feature_repo, run_id)["worktree_released"] is False
    assert git("rev-parse", "HEAD", cwd=checkout) == later


@MODES
def test_abort_of_a_run_without_fixes_needs_no_force_after_a_moved_base(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode
):
    """Without a recorded fix merge-back leaves no rebase copy beyond the recorded head.

    Only a commit below a recorded fix is exempt as a copy, so this pins that a run
    without fixes does not need that exemption after a moved base.
    """
    _configure(feature_repo, mode)
    git("switch", "main", cwd=feature_repo)
    write(feature_repo, "docs/base.md", "the base moved\n")
    commit_all(feature_repo, "move the base")
    git("push", "origin", "main", cwd=feature_repo)
    git("switch", "feature/x", cwd=feature_repo)
    monkeypatch.setattr(sys.modules[__name__], "_configure", lambda repo, mode: None)
    agent, run_id, checkout = _verified_without_fixes(feature_repo, tmp_path, mode)
    head = _record(feature_repo, run_id)["head_sha"]
    assert git("rev-list", f"{head}..HEAD", cwd=checkout) == ""

    assert agent.run("abort")["state"] == "ABORTED"


@MODES
def test_abort_of_a_run_without_fixes_needs_no_force_after_mergeback(
    feature_repo, bare_remote, tmp_path, mode
):
    agent, _, _ = _verified_without_fixes(feature_repo, tmp_path, mode)

    assert agent.run("abort")["state"] == "ABORTED"


@MODES
@pytest.mark.parametrize("landed", [True, False])
def test_abort_after_mergeback_ignores_commits_the_two_rebases_duplicated(
    feature_repo, bare_remote, tmp_path, monkeypatch, mode, landed
):
    """A base that moved before ``start`` gives each branch its own rebased commits.

    The base synchronization rebases the validation branch and merge-back rebases
    the source branch, so the validation branch holds a copy of each feature
    commit that the source branch does not reach. The copies are not work.
    """
    _configure(feature_repo, mode)
    git("switch", "main", cwd=feature_repo)
    write(feature_repo, "docs/base.md", "the base moved\n")
    commit_all(feature_repo, "move the base")
    git("push", "origin", "main", cwd=feature_repo)
    git("switch", "feature/x", cwd=feature_repo)
    # The helper configures the repository itself; it is configured already.
    monkeypatch.setattr(landed_tests, "_configure", lambda repo, mode: None)
    agent, run_id, checkout, fix = _merged_back(feature_repo, tmp_path, monkeypatch, mode)
    # Beyond the recorded head the validation branch holds the fix and its own
    # copy of the feature commit.
    head = _record(feature_repo, run_id)["head_sha"]
    beyond = git("rev-list", f"{head}..HEAD", cwd=checkout).split()
    assert fix in beyond
    assert len(beyond) == 2
    if not landed:
        _drop_events(feature_repo, run_id, "mergeback_ok")
        refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)
        assert refused["data"]["fix_commits"] == [fix]
        return

    assert agent.run("abort")["state"] == "ABORTED"


def test_abort_refuses_when_the_branch_cannot_be_listed_after_mergeback(
    feature_repo, bare_remote, tmp_path, monkeypatch
):
    from agentic_preflight import gitx
    from agentic_preflight.runs import lifecycle

    agent, _, _, fix = _merged_back(feature_repo, tmp_path, monkeypatch, "strict")
    real = lifecycle.listed_branch_commits

    def failing(session, run, *, best_effort=False):
        if not best_effort:
            raise gitx.GitError(["rev-list"], 128, "cannot read the branch")
        return real(session, run, best_effort=True)

    monkeypatch.setattr(lifecycle, "listed_branch_commits", failing)

    refused = agent.run("abort", expect=ExitCode.NEEDS_CONFIRM)

    assert refused["error"]["code"] == "unmerged_work"
    assert "cannot be read" in refused["error"]["message"]
    assert refused["data"]["fix_commits"] == [fix]


def test_gc_keeps_the_unmerged_reason_for_a_live_in_place_run(feature_repo, bare_remote, tmp_path):
    configure_base(
        feature_repo, "[docs]\nenabled = false\n\n[commands]\nlint = 'true'\ntest = 'true'\n"
    )
    agent = ScriptedAgent(feature_repo)
    started = agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, FINDING))
    write(
        feature_repo,
        "src/app.py",
        "def greet(name, loud=False):\n    return 'HI' if loud else f'hi {name}'\n",
    )
    fix = commit_all(feature_repo, "use the loud flag")
    agent.run("respond", "--id", "F001", "--action", "fixed", "--commit", fix)

    env = agent.run("gc")

    assert _retained(env, started["run_id"]) == [
        {
            "run_id": started["run_id"],
            "reason": "run still active with unmerged fix commits",
            "fix_commits": [fix],
        }
    ]

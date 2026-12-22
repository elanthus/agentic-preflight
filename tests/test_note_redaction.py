"""Copied-file values and user-level configuration stay out of the published note."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_preflight import attestation
from agentic_preflight.config import load_config_layers
from agentic_preflight.digests import json_digest
from agentic_preflight.errors import NeedsHuman
from agentic_preflight.findings import redact_submissions
from agentic_preflight.fingerprints import docs_relevant_config, review_relevant_config
from agentic_preflight.machine import State
from agentic_preflight.models import EventsAnchor, Finding, FindingSubmission, Stage
from agentic_preflight.public_config import REDACTED_COMMAND
from agentic_preflight.runs import evidence
from agentic_preflight.runs._session import (
    envelope_for,
    open_session,
    require_known_provenance,
    require_publishable,
    unpublishable,
)
from agentic_preflight.store import Store
from tests.conftest import commit_all, git, make_run, write
from tests.driver import ScriptedAgent, findings_json

# Inert fixture values. Each is unique, so its absence from a note is meaningful.
COPIED_VALUE = "fixture-value-7f3a"
USER_VALUE = "user-level-value-91c2"

# A reviewer manipulated into quoting a copied file in every free-text field.
QUOTING_REVIEWER = """\
import json
import pathlib
import sys

data = json.loads(sys.stdin.read())
value = pathlib.Path(".env").read_text(encoding="utf-8").strip().split("=", 1)[1]
unit = data["review_coverage"]["units"][0]
json.dump({
    "coverage": {"manifest": data["review_coverage"]["manifest"], "examined": "all"},
    "findings": [{
        "path": unit["path"],
        "unit": unit["id"],
        "severity": "high",
        "action": "auto_fix",
        "title": f"Value {value} is exposed",
        "detail": f"The copied file sets SAMPLE_SETTING={value}.",
        "suggestion": f"Replace {value}.",
    }],
}, sys.stdout)
"""

CLEAN_REVIEWER = """\
import json
import sys

data = json.loads(sys.stdin.read())
json.dump({
    "coverage": {"manifest": data["review_coverage"]["manifest"], "examined": "all"},
    "findings": [],
}, sys.stdout)
"""

PROTECTED = "[docs]\nenabled = false\n\n[commands]\nlint = 'true'\ntest = 'true'\n"


def _reviewer_command() -> str:
    return shlex.join([sys.executable, "reviewer.py"])


def _protect(repo: Path, reviewer: str, config: str) -> None:
    """Commit the reviewer and policy on ``main`` and rebase the feature branch onto it."""
    git("switch", "main", cwd=repo)
    write(repo, "reviewer.py", reviewer)
    write(repo, ".agentic-preflight.toml", config)
    commit_all(repo, "configure the protected policy")
    git("switch", "feature/x", cwd=repo)
    git("rebase", "main", cwd=repo)


def _user_config(body: str) -> None:
    path = Path.home() / ".config" / "agentic-preflight" / "config.toml"
    write(path.parent, path.name, body)


def _note(repo: Path) -> tuple[str, str]:
    """Return the noted commit and the raw note body."""
    head = git("rev-parse", "feature/x", cwd=repo)
    body = git("notes", f"--ref={attestation.NOTES_REF}", "show", head, cwd=repo)
    return head, body


def test_a_copied_value_quoted_by_a_reviewer_is_redacted_in_findings_and_the_note(feature_repo):
    write(feature_repo, ".env", f"SAMPLE_SETTING={COPIED_VALUE}\n")
    _protect(
        feature_repo,
        QUOTING_REVIEWER,
        "[review]\n"
        "executor = 'command'\n"
        f"command = {_reviewer_command()!r}\n"
        "\n[docs]\nenabled = false\n"
        "\n[commands]\nlint = 'true'\ntest = 'true'\n",
    )
    agent = ScriptedAgent(feature_repo)
    run_id = agent.run("start")["run_id"]

    reviewed = agent.run("review", "run")
    assert reviewed["state"] == "REVIEW_BLOCKED"
    agent.run(
        "respond",
        "--id",
        "F001",
        "--action",
        "dismissed",
        "--reason",
        "other",
        "--note",
        f"{COPIED_VALUE} is a fixture",
    )
    agent.run("verify")
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    agent.run("mergeback")

    assert COPIED_VALUE not in json.dumps(reviewed)
    session = open_session(feature_repo, run_id=run_id)
    findings = (session.store.run_dir(run_id) / "findings.json").read_text(encoding="utf-8")
    assert COPIED_VALUE not in findings
    stored = session.store.load_findings(run_id)[0]
    assert stored.title == "Value [redacted] is exposed"
    # The whole `SAMPLE_SETTING=...` line is a copied value too, as in stage logs.
    assert stored.detail == "The copied file sets [redacted]."
    assert stored.suggestion == "Replace [redacted]."
    assert stored.response_note == "[redacted] is a fixture"
    head, note = _note(feature_repo)
    assert COPIED_VALUE not in note
    assert "Value [redacted] is exposed" in note
    assert attestation.verify(feature_repo, head, base="main").sha == head


def test_a_user_level_review_command_stays_out_of_the_note(feature_repo):
    _protect(feature_repo, CLEAN_REVIEWER, PROTECTED)
    # Forward slashes, so the path needs no quoting on Windows. The whole script is
    # quoted as one argument, so an interpreter path with a space still nests.
    reviewer = shlex.join([Path(sys.executable).as_posix(), "reviewer.py"])
    user_command = shlex.join(["sh", "-c", f"SAMPLE_SETTING={USER_VALUE} {reviewer}"])
    _user_config(
        "[review]\n"
        "executor = 'command'\n"
        f"command = {json.dumps(user_command)}\n"
        "\n[worktree]\n"
        f"setup_command = 'echo {USER_VALUE}'\n"
    )
    agent = ScriptedAgent(feature_repo)
    run_id = agent.run("start")["run_id"]
    agent.run("review", "run")
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    agent.run("mergeback")

    head, body = _note(feature_repo)
    assert USER_VALUE not in body
    note = json.loads(body)
    assert "review" not in note["config_snapshot"]
    assert "worktree" not in note["config_snapshot"]
    assert note["config_snapshot"]["commands"] == {"lint": "true", "test": "true"}
    assert note["stages"]["review"]["command"] == REDACTED_COMMAND
    assert note["stages"]["test"]["command"] == "true"
    for item in note["evidence"].values():
        assert "review" not in item["origin"]["config_snapshot"]
    assert attestation.verify(feature_repo, head, base="main").sha == head
    # The run itself still executes the user's configuration.
    run = open_session(feature_repo, run_id=run_id).store.load_run(run_id)
    assert run.config_snapshot["review"]["command"] == user_command
    assert run.user_config_sections == ["review", "worktree"]


def test_a_user_level_test_command_is_published_as_a_marker(feature_repo, tmp_path):
    _protect(feature_repo, CLEAN_REVIEWER, "[docs]\nenabled = false\n")
    _user_config(f"[commands]\nlint = 'true'\ntest = 'SAMPLE_SETTING={USER_VALUE} true'\n")
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    agent.run("mergeback")

    head, body = _note(feature_repo)
    assert USER_VALUE not in body
    note = json.loads(body)
    assert note["stages"]["lint"]["command"] == REDACTED_COMMAND
    assert note["stages"]["test"]["command"] == REDACTED_COMMAND
    assert attestation.verify(feature_repo, head, base="main").sha == head


def _as_earlier_release(store: Store, run_id: str) -> None:
    """Rewrite a finished run record the way a release without this fix wrote it."""
    path = store.run_dir(run_id) / "run.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    full = payload["config_snapshot"]
    payload.pop("user_config_sections")
    for item in payload["evidence"].values():
        origin = item["origin"]
        origin["config_snapshot"] = full
        origin["config_sha256"] = json_digest(full)
        relevant = review_relevant_config if origin["stage"] == "review" else docs_relevant_config
        if origin["stage"] in {"review", "docs"}:
            origin["fingerprint"]["config_sha256"] = json_digest(relevant(full))
            item["fingerprint"] = origin["fingerprint"]
        item["origin_sha256"] = json_digest(origin)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_evidence_from_an_earlier_release_record_does_not_carry_user_config(feature_repo, tmp_path):
    _protect(feature_repo, CLEAN_REVIEWER, PROTECTED)
    _user_config(f"[review]\ncommand = 'SAMPLE_SETTING={USER_VALUE} true'\n")
    agent = ScriptedAgent(feature_repo)
    first = agent.run("start")["run_id"]
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    agent.run("mergeback")
    agent.run("abort", "--force")
    store = Store(feature_repo / ".git" / "agentic-preflight")
    _as_earlier_release(store, first)
    legacy = store.load_run(first).evidence[Stage.DOCS]
    assert USER_VALUE in json.dumps(legacy.model_dump(mode="json"))

    started = agent.run("start")
    assert started["data"]["applicability"]["docs"]["disposition"] != "reusable"
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    agent.run("mergeback")

    head, body = _note(feature_repo)
    assert USER_VALUE not in body
    assert {item["origin"]["run_id"] for item in json.loads(body)["evidence"].values()} == {
        started["run_id"]
    }
    assert attestation.verify(feature_repo, head, base="main").sha == head


def test_reuse_refuses_evidence_that_would_publish_withheld_or_unredacted_text():
    finding = Finding(
        id="F001", stage=Stage.REVIEW, path="a.py", severity="low", action="no_op", title="x"
    )
    run = make_run().model_copy(update={"user_config_sections": ["review", "diff"]})

    def item(snapshot: dict, title: str) -> SimpleNamespace:
        found = finding.model_copy(update={"title": title})
        return SimpleNamespace(origin=SimpleNamespace(config_snapshot=snapshot, findings=[found]))

    assert evidence._publishable(item({"diff": {}}, "plain"), run, [COPIED_VALUE])
    assert not evidence._publishable(item({"review": {}}, "plain"), run, [COPIED_VALUE])
    assert not evidence._publishable(item({}, f"has {COPIED_VALUE}"), run, [COPIED_VALUE])
    # Unreadable copied files fail closed.
    assert not evidence._publishable(item({}, "plain"), run, None)


def test_user_level_sections_are_those_the_repository_does_not_set(tmp_path):
    user_dir = tmp_path / "user"
    write(user_dir, "config.toml", "[review]\nmax_findings = 5\n\n[docs]\nenabled = false\n")
    repo = tmp_path / "repo"
    write(repo, ".agentic-preflight.toml", "[docs]\nenabled = true\n")

    cfg, sections = load_config_layers(repo, user_config_dir=user_dir)

    assert sections == ["review"]
    assert cfg.review.max_findings == 5
    assert cfg.docs.enabled is True


def test_run_records_mark_unknown_provenance_by_omitting_the_field():
    # A record that an earlier release wrote has no field, and stays without one.
    assert "user_config_sections" not in make_run().model_dump(mode="json")
    run = make_run().model_copy(update={"user_config_sections": []})
    assert run.model_dump(mode="json")["user_config_sections"] == []


def test_a_redacted_review_command_still_protects_the_reviewer_paths_it_names():
    # GHSA-3372-q2xp-jr7q: the note-building policy compares the redacted command,
    # but risk must come from the real one, so its reviewer stays a human-review path.
    from agentic_preflight.public_config import local_policy
    from agentic_preflight.risk import assess

    snapshot = {"review": {"executor": "command", "command": "python3 reviewer/rev.py"}}
    run = make_run().model_copy(
        update={"config_snapshot": snapshot, "user_config_sections": ["review"]}
    )

    policy = local_policy(run)

    assert policy.review.command == REDACTED_COMMAND
    result = assess(
        ["reviewer/rev.py"],
        [],
        policy=policy.policy,
        review=policy.review,
        docs_blocking_severities=policy.docs.blocking_severities,
    )
    assert result.requires_human_review
    assert [reason.pattern for reason in result.reasons] == ["reviewer/**"]


def _to_test_green(agent: ScriptedAgent, tmp_path: Path) -> str:
    run_id = agent.run("start")["run_id"]
    agent.run("context")
    agent.run("submit-findings", "--file", findings_json(tmp_path, []))
    agent.run("stage", "run", "lint")
    agent.run("stage", "run", "test")
    return run_id


def test_a_run_started_by_an_earlier_release_cannot_merge_back(feature_repo, tmp_path):
    # An earlier release computed fingerprints over the full snapshot, which is
    # what a run of unknown provenance still uses, so only the guard stops it.
    # Without user config the record cannot be told from one that has it.
    _protect(feature_repo, CLEAN_REVIEWER, PROTECTED)
    agent = ScriptedAgent(feature_repo)
    run_id = _to_test_green(agent, tmp_path)
    store = Store(feature_repo / ".git" / "agentic-preflight")
    path = store.run_dir(run_id) / "run.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["user_config_sections"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    head = git("rev-parse", "feature/x", cwd=feature_repo)

    refused = agent.run("mergeback", expect=4)

    assert refused["error"]["code"] == "needs_human"
    assert refused["data"]["reason"] == "unknown_config_provenance"
    assert refused["next"]["command"] == "agentic-preflight abort"
    assert git("rev-parse", "feature/x", cwd=feature_repo) == head
    assert git("notes", f"--ref={attestation.NOTES_REF}", "list", cwd=feature_repo) == ""
    run = store.load_run(run_id)
    assert run.user_config_sections is None
    assert run.state.value == "TEST_GREEN"
    assert run.mergeback_attempt is None
    # The attestation builder refuses it too, independently of mergeback.
    with pytest.raises(attestation.InvalidAttestation, match="earlier release"):
        attestation.build(
            run,
            sha=head,
            tree_sha=git("rev-parse", "HEAD^{tree}", cwd=feature_repo),
            docs_enabled=False,
            findings_summary={},
            events=EventsAnchor(head_sha256=None, lines=0, chained_lines=0, prefix_sha256=None),
            transcripts={},
        )


def test_a_note_from_an_earlier_release_run_is_not_pushed(feature_repo, tmp_path):
    _protect(feature_repo, CLEAN_REVIEWER, PROTECTED)
    agent = ScriptedAgent(feature_repo)
    run_id = _to_test_green(agent, tmp_path)
    agent.run("mergeback")
    store = Store(feature_repo / ".git" / "agentic-preflight")
    path = store.run_dir(run_id) / "run.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["user_config_sections"]
    path.write_text(json.dumps(payload), encoding="utf-8")

    refused = agent.run("gate", expect=4)

    assert refused["data"]["reason"] == "unknown_config_provenance"
    assert "git notes --ref=refs/notes/agentic-preflight remove" in refused["error"]["message"]
    assert store.load_run(run_id).state.value == "VERIFIED"


def _forget_provenance(repo: Path, run_id: str) -> Store:
    """Rewrite the run record as an earlier release left it, without ``user_config_sections``."""
    store = Store(repo / ".git" / "agentic-preflight")
    path = store.run_dir(run_id) / "run.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["user_config_sections"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    return store


def test_status_sends_an_earlier_release_run_to_abort_around_a_refused_mergeback(
    feature_repo, tmp_path
):
    # Status used to keep naming `mergeback`, the command that always refuses.
    _protect(feature_repo, CLEAN_REVIEWER, PROTECTED)
    agent = ScriptedAgent(feature_repo)
    run_id = _to_test_green(agent, tmp_path)
    store = _forget_provenance(feature_repo, run_id)

    before = agent.run("status")

    assert before["state"] == "TEST_GREEN"
    assert before["next"]["command"] == "agentic-preflight abort"
    assert "earlier release" in before["next"]["instruction"]
    assert "cannot merge it back, gate it, or push it" in before["next"]["instruction"]
    assert "start a fresh one" in before["next"]["instruction"]

    refused = agent.run("mergeback", expect=4)
    after = agent.run("status")

    assert refused["data"]["reason"] == "unknown_config_provenance"
    assert after["state"] == "TEST_GREEN"
    assert after["next"] == before["next"]
    assert store.load_run(run_id).user_config_sections is None


def test_an_earlier_release_run_spends_no_review_or_stage_before_its_abort(feature_repo, tmp_path):
    # Following status must not buy a review and two shell stages for a run that
    # merge-back will refuse, so each command that moves the run refuses first.
    _protect(feature_repo, CLEAN_REVIEWER, PROTECTED)
    agent = ScriptedAgent(feature_repo)
    run_id = agent.run("start")["run_id"]
    store = _forget_provenance(feature_repo, run_id)
    events_before = len(store.load_events(run_id))
    plan = tmp_path / "plan.json"
    plan.write_text("{}", encoding="utf-8")

    status = agent.run("status")

    # Status neither advances the run nor points at the review it cannot use.
    assert status["state"] == "REVIEW_AWAITING_FINDINGS"
    assert status["next"]["command"] == "agentic-preflight abort"
    for command, *args in (
        ("context",),
        ("review contracts", "--file", str(plan)),
        ("review run",),
        ("submit-findings", "--file", findings_json(tmp_path, [])),
        ("verify",),
        ("respond", "--id", "F001", "--action", "fixed", "--commit", "HEAD"),
        ("stage run lint",),
        ("stage run test",),
    ):
        refused = agent.run(*command.split(), *args, expect=4)
        assert refused["error"]["code"] == "needs_human", command
        assert f"`{command}` would spend work" in refused["error"]["message"]
        assert refused["data"]["reason"] == "unknown_config_provenance", command
        assert refused["next"]["command"] == "agentic-preflight abort", command
    run = store.load_run(run_id)
    assert run.state.value == "REVIEW_AWAITING_FINDINGS"
    assert run.stages.keys() <= {Stage.REVIEW}
    assert len(store.load_events(run_id)) == events_before

    # Inspection and the way out keep working, and a fresh run records provenance.
    history = agent.run("events")
    assert history["next"]["command"] == "agentic-preflight abort"
    assert agent.run("abort")["state"] == "ABORTED"
    fresh = agent.run("start")["run_id"]
    assert store.load_run(fresh).user_config_sections == []


def test_an_earlier_release_run_at_the_restart_limit_gets_the_human_stop(feature_repo, tmp_path):
    # The commands that check the restart limit report it first, as they do for any run.
    _protect(feature_repo, CLEAN_REVIEWER, PROTECTED)
    agent = ScriptedAgent(feature_repo)
    run_id = agent.run("start")["run_id"]
    with Store(feature_repo / ".git" / "agentic-preflight").transaction(run_id) as run:
        run.validation_restarts = 5
    _forget_provenance(feature_repo, run_id)
    plan = tmp_path / "plan.json"
    plan.write_text("{}", encoding="utf-8")

    status = agent.run("status")
    assert status["next"]["command"] is None
    assert status["data"]["needs_human"] is True
    for command, *args in (
        ("context",),
        ("review contracts", "--file", str(plan)),
        ("review run",),
        ("submit-findings", "--file", findings_json(tmp_path, [])),
    ):
        refused = agent.run(*command.split(), *args, expect=4)
        assert refused["error"]["code"] == "max_restarts", command
        # The limit's own refusal points at `status`, which advertises nothing.
        assert refused["next"]["command"] == "agentic-preflight status", command
    # A command without that check still refuses the run, and offers no abort either.
    for command in ("verify", "stage run lint"):
        refused = agent.run(*command.split(), expect=4)
        assert refused["data"]["reason"] == "unknown_config_provenance", command
        assert refused["next"]["command"] is None, command
        assert "Only the user" in refused["next"]["instruction"], command


def test_the_abort_hint_follows_what_an_earlier_release_already_did():
    legacy = make_run()
    assert legacy.user_config_sections is None

    def at(state: State, **update: object):
        return legacy.model_copy(update={"state": state, **update})

    # Before merge-back there is no note, and in-place fixes are already on the branch.
    green = at(State.DOCS_GREEN, fix_commits=["d" * 40])
    assert unpublishable(green)
    hint = envelope_for(green)
    assert hint.next_command == "agentic-preflight abort"
    assert "git notes" not in hint.next_instruction
    assert "cherry-picking" not in hint.next_instruction

    # An isolated abort can discard recorded fixes, so the hint says to keep them.
    isolated = at(
        State.TEST_GREEN,
        fix_commits=["d" * 40],
        config_snapshot={"worktree": {"mode": "strict"}},
    )
    assert "cherry-picking" in envelope_for(isolated).next_instruction

    # A note that an earlier release wrote must be removed, not pushed.
    verified = envelope_for(at(State.VERIFIED))
    assert verified.next_command == "agentic-preflight abort"
    assert f"git notes --ref={attestation.NOTES_REF} remove {legacy.head_sha}" in (
        verified.next_instruction
    )

    # Finishing publishes nothing, so a run an earlier release pushed can still finish.
    pushed = at(State.PUSHED)
    assert not unpublishable(pushed)
    assert envelope_for(pushed).next_command == "agentic-preflight finish"

    # The restart limit still leaves every move, the abort included, to a person.
    at_limit = at(State.REVIEW_AWAITING_FINDINGS, validation_restarts=5)
    stopped = envelope_for(at_limit)
    assert stopped.next_command is None
    assert stopped.data.needs_human is True


@pytest.mark.parametrize("restarts", [0, 5])
def test_a_refused_earlier_release_run_is_offered_abort_only_below_the_restart_limit(restarts):
    """A refusal must not advertise an abort that `status` leaves to a person."""
    legacy = make_run().model_copy(
        update={"state": State.REVIEW_AWAITING_FINDINGS, "validation_restarts": restarts}
    )
    refusals = []
    for refuse, command in (
        (require_publishable, "context"),
        (require_publishable, "stage run lint"),
        (require_known_provenance, "mergeback"),
        (require_known_provenance, "push"),
    ):
        with pytest.raises(NeedsHuman) as caught:
            refuse(legacy, command=command)
        refusals.append(caught.value)

    for refusal in refusals:
        assert refusal.data["reason"] == "unknown_config_provenance"
        assert refusal.next_command == envelope_for(legacy).next_command
        if restarts:
            assert refusal.next_command is None
            assert "Only the user" in refusal.next_instruction
        else:
            assert refusal.next_command == "agentic-preflight abort"


def test_a_new_run_without_user_config_records_an_empty_list_and_publishes(feature_repo, tmp_path):
    _protect(feature_repo, CLEAN_REVIEWER, PROTECTED)
    agent = ScriptedAgent(feature_repo)
    run_id = _to_test_green(agent, tmp_path)
    store = Store(feature_repo / ".git" / "agentic-preflight")
    raw = json.loads((store.run_dir(run_id) / "run.json").read_text(encoding="utf-8"))
    assert raw["user_config_sections"] == []

    agent.run("mergeback")

    head, body = _note(feature_repo)
    note = json.loads(body)
    assert note["config_snapshot"] == store.load_run(run_id).config_snapshot
    assert attestation.verify(feature_repo, head, base="main").sha == head


def test_finding_redaction_keeps_the_length_caps():
    submission = FindingSubmission(
        path="a.py", severity="low", action="no_op", title="ab " * 66, detail="ab"
    )

    (redacted,) = redact_submissions([submission], ["ab"])

    assert len(redacted.title) <= 200
    assert redacted.title.rstrip().endswith("[redacted]")
    assert "ab" not in redacted.title.replace("[redacted]", "")
    assert redacted.detail == "[redacted]"
    assert redacted.suggestion is None


def test_in_harness_findings_are_redacted(feature_repo, tmp_path):
    write(feature_repo, ".env", f"SAMPLE_SETTING={COPIED_VALUE}\n")
    agent = ScriptedAgent(feature_repo)
    run_id = agent.run("start")["run_id"]
    agent.run("context")
    path = findings_json(
        tmp_path,
        [
            {
                "path": "src/app.py",
                "severity": "low",
                "action": "no_op",
                "title": f"Mentions {COPIED_VALUE}",
            }
        ],
    )

    env = agent.run("submit-findings", "--file", path)

    assert env["data"]["accepted"][0]["title"] == "Mentions [redacted]"
    findings = open_session(feature_repo, run_id=run_id).store.load_findings(run_id)
    assert findings[0].title == "Mentions [redacted]"


def test_review_compare_redacts_the_second_submission(feature_repo, tmp_path):
    write(feature_repo, ".env", f"SAMPLE_SETTING={COPIED_VALUE}\n")
    write(
        feature_repo,
        ".agentic-preflight.toml",
        "[review]\nexecutor = 'in_harness'\n\n[docs]\nenabled = false\n",
    )
    commit_all(feature_repo, "configure in-harness review")
    agent = ScriptedAgent(feature_repo)
    run_id = agent.run("start")["run_id"]
    context = agent.run("context")
    manifest = context["data"]["review_coverage"]["manifest"]
    unit = context["data"]["review_coverage"]["units"][0]
    first = tmp_path / "first.json"
    first.write_text(
        json.dumps({"coverage": {"manifest": manifest, "examined": "all"}, "findings": []})
    )
    agent.run("submit-findings", "--file", str(first))
    finding = {
        "unit": unit["id"],
        "path": unit["path"],
        "severity": "low",
        "action": "no_op",
        "title": f"Quotes {COPIED_VALUE}",
    }
    second = tmp_path / "second.json"
    second.write_text(
        json.dumps({"coverage": {"manifest": manifest, "examined": "all"}, "findings": [finding]})
    )

    compared = agent.run("review", "compare", "--file", str(second))

    assert COPIED_VALUE not in json.dumps(compared)
    run_dir = open_session(feature_repo, run_id=run_id).store.run_dir(run_id)
    assert COPIED_VALUE not in (run_dir / "review-compare.json").read_text(encoding="utf-8")
    assert COPIED_VALUE not in (run_dir / "events.jsonl").read_text(encoding="utf-8")


def test_review_compare_refusal_does_not_echo_a_copied_value(feature_repo, tmp_path):
    write(feature_repo, ".env", f"SAMPLE_SETTING={COPIED_VALUE}\n")
    write(
        feature_repo,
        ".agentic-preflight.toml",
        "[review]\nexecutor = 'in_harness'\n\n[docs]\nenabled = false\n",
    )
    commit_all(feature_repo, "configure in-harness review")
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    context = agent.run("context")
    coverage = context["data"]["review_coverage"]
    first = tmp_path / "first.json"
    first.write_text(
        json.dumps(
            {"coverage": {"manifest": coverage["manifest"], "examined": "all"}, "findings": []}
        )
    )
    agent.run("submit-findings", "--file", str(first))
    unit = coverage["units"][0]
    persisted = {
        "manifest": coverage["manifest"],
        "head_sha": git("rev-parse", "HEAD", cwd=feature_repo),
        "executor": "command",
        "findings": [
            {
                "unit": unit["id"],
                "path": unit["path"],
                "severity": "low",
                "action": "no_op",
                # Over the 200-character cap, so validation rejects it.
                "title": COPIED_VALUE * 20,
            }
        ],
    }
    second = tmp_path / "second.json"
    second.write_text(json.dumps(persisted))

    refused = agent.run("review", "compare", "--file", str(second), expect=3)

    assert refused["error"]["code"] == "invalid_findings"
    assert "title" in refused["error"]["message"]
    assert COPIED_VALUE not in json.dumps(refused)


@pytest.mark.parametrize(
    ("command", "path", "expected"),
    [
        ("python3 review.py", "review.py", ["review.py"]),
        ("python3 review.py", "docs/review.py", []),
        ("python3 -m reviewer", "reviewer.py", ["reviewer.py"]),
        ("python3 -m reviewer", "reviewer.py/x", []),
        ("python3 tools/review.py", "tools/lib.py", ["tools/**"]),
        ("python3 tools/review.py", "docs/tools/lib.py", []),
    ],
)
def test_a_redacted_reviewer_protects_exactly_what_the_real_one_does(command, path, expected):
    from agentic_preflight.config import Config
    from agentic_preflight.public_config import local_policy
    from agentic_preflight.risk import assess

    cfg = Config.model_validate({"review": {"command": command}})
    run = make_run().model_copy(
        update={
            "config_snapshot": cfg.model_dump(mode="json"),
            "user_config_sections": ["review"],
        }
    )

    def patterns(config):
        result = assess(
            [path],
            [],
            policy=config.policy,
            review=config.review,
            docs_blocking_severities=[],
        )
        return [reason.pattern for reason in result.reasons]

    assert patterns(cfg) == patterns(local_policy(run)) == expected

"""Worked independent-review examples execute as documented."""

from __future__ import annotations

import ast
import json
import re
import runpy
import shlex
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from agentic_preflight.config import Config, load_config
from agentic_preflight.envelope import ExitCode
from agentic_preflight.models import FindingAction, Severity
from agentic_preflight.runs._session import open_session
from tests.conftest import commit_all, write
from tests.driver import ScriptedAgent

ROOT = Path(__file__).parent.parent
EXAMPLES = ROOT / "docs" / "examples"
PLATFORM = sys.platform

FAKE_REVIEWER = """\
#!{python}
import json
import os
import sys
import time

prompt = sys.stdin.read()
if os.environ.get("FAKE_SLEEP"):
    time.sleep(2)
if os.environ.get("FAKE_CAPTURE"):
    open(os.environ["FAKE_CAPTURE"], "w", encoding="utf-8").write(prompt)
if os.environ.get("FAKE_ARGUMENTS"):
    open(os.environ["FAKE_ARGUMENTS"], "w", encoding="utf-8").write(json.dumps(sys.argv[1:]))
if os.environ.get("FAKE_NO_JSON"):
    print("review completed without a structured response")
elif os.environ.get("FAKE_CONTRACT_PLAN"):
    print(os.environ["FAKE_CONTRACT_PLAN"])
else:
    findings = []
    if os.environ.get("FAKE_FINDING"):
        findings.append({{
            "unit": "U0002",
            "path": "src/app.py",
            "line": 1,
            "severity": "high",
            "action": "auto_fix",
            "title": "Synthetic independent finding"
        }})
    print("review preface")
    print(json.dumps({{"findings": findings}}))
    print("review suffix")
"""


def install_fake(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fake = path.parent / "fake_reviewer.py" if PLATFORM == "win32" else path
    fake.write_text(FAKE_REVIEWER.format(python=sys.executable), encoding="utf-8")
    if PLATFORM == "win32":
        shim = path.with_suffix(".cmd")
        shim.write_text(f'@"{sys.executable}" "{fake}" %*\n', encoding="utf-8")
        return shim
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return fake


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_install_fake_writes_windows_command_shim(tmp_path, monkeypatch, reviewer):
    monkeypatch.setattr(sys.modules[__name__], "PLATFORM", "win32")

    shim = install_fake(tmp_path / "bin with spaces" / reviewer)

    fake = shim.parent / "fake_reviewer.py"
    assert shim == fake.with_name(f"{reviewer}.cmd")
    assert shim.read_text(encoding="utf-8") == f'@"{sys.executable}" "{fake}" %*\n'


def toml_command_line(command: str) -> str:
    value = f"'{command}'" if "'" not in command else json.dumps(command)
    return f"command = {value}"


def configure_example(repo: Path, reviewer: str) -> None:
    config = (EXAMPLES / f"{reviewer}-reviewer.toml").read_text(encoding="utf-8")
    wrapper = EXAMPLES / "reviewers" / f"{reviewer}_review.py"
    # Match the examples: no site processing, so nothing on sys.path runs first.
    configured_command = shlex.join([sys.executable, "-S", "-B", str(wrapper)])
    config = re.sub(
        r'^command = ".*"$',
        lambda _match: toml_command_line(configured_command),
        config,
        flags=re.M,
    )
    write(repo, ".agentic-preflight.toml", config)
    commit_all(repo, f"configure {reviewer} reviewer example")


def test_toml_command_line_round_trips_windows_paths():
    command = (
        "'C:\\Users\\me\\python.exe' -B 'C:\\repo\\docs\\examples\\reviewers\\codex_review.py'"
    )

    parsed = tomllib.loads(f"[review]\n{toml_command_line(command)}\n")

    assert parsed["review"]["command"] == command


def test_shared_reviewer_contract_values_match_the_product_protocol():
    contract = runpy.run_path(EXAMPLES / "reviewers" / "_reviewer_common.py")

    assert contract["SEVERITIES"] == tuple(member.value for member in Severity)
    assert contract["ACTIONS"] == tuple(member.value for member in FindingAction)


def test_findings_are_extracted_before_trailing_stream_events():
    # Claude Code 2.1.292 emits system events after the `result` event in stream-json.
    common = runpy.run_path(EXAMPLES / "reviewers" / "_reviewer_common.py")
    stream = "\n".join(
        json.dumps(event)
        for event in [
            {"type": "system", "subtype": "init"},
            {"type": "result", "subtype": "success", "result": '{"findings":[{"title":"x"}]}'},
            {"type": "system", "subtype": "post_turn_summary"},
            {"type": "system", "subtype": "task_summary", "detail": None},
        ]
    )

    assert common["extract_findings"](stream) == [{"title": "x"}]
    with pytest.raises(common["ReviewerError"]):
        common["extract_findings"](json.dumps({"type": "system", "subtype": "task_summary"}))


@pytest.mark.parametrize(
    "result",
    [
        {"type": "result", "subtype": "error_max_turns", "is_error": True, "result": ""},
        {"type": "result", "subtype": "success", "result": "no structured answer"},
    ],
)
def test_a_failed_result_envelope_never_falls_back_to_an_earlier_findings_object(result):
    common = runpy.run_path(EXAMPLES / "reviewers" / "_reviewer_common.py")
    stream = "\n".join(
        json.dumps(event)
        for event in [
            {"type": "user", "echo": {"findings": []}},
            result,
            {"type": "system", "subtype": "task_summary", "detail": None},
        ]
    )

    with pytest.raises(common["ReviewerError"]):
        common["extract_findings"](stream)


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_native_wrapper_returns_a_code_bound_contract_plan(tmp_path, monkeypatch, reviewer):
    fake = install_fake(tmp_path / "bin" / reviewer)
    capture = tmp_path / "prompt.txt"
    monkeypatch.setenv(f"AP_{reviewer.upper()}_BIN", str(fake))
    monkeypatch.setenv("FAKE_CAPTURE", str(capture))
    plan = {
        "units": [
            {
                "unit": "U0001",
                "disposition": "unverified",
                "checks": [],
                "reason": "Consumer is unavailable.",
            }
        ],
        "checks": [],
    }
    monkeypatch.setenv("FAKE_CONTRACT_PLAN", json.dumps(plan))
    context = {
        "section": "contracts",
        "diff": "diff --git a/count.py b/count.py",
        "review_coverage": {"manifest": "a" * 64, "units": [{"id": "U0001"}]},
        "contract_checks": {
            "max_checks": 8,
            "execution": {
                "installed_packages": {
                    "status": "available",
                    "packages": [{"name": "python-dotenv", "version": "1.0.1"}],
                }
            },
        },
    }
    result = subprocess.run(
        [sys.executable, "-B", str(EXAMPLES / "reviewers" / f"{reviewer}_review.py")],
        input=json.dumps(context),
        text=True,
        capture_output=True,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"schema_version": "2", "manifest": "a" * 64, **plan}
    prompt = capture.read_text()
    assert "Do not execute probes yourself" in prompt
    assert "independent oracle" in prompt
    assert "installed_packages" in prompt
    assert "real consumer" in prompt
    assert "substitute" in prompt
    assert "python-dotenv" in prompt
    assert "oracle_provenance" in prompt
    assert "inventory" in prompt
    assert context["diff"] in prompt


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
@pytest.mark.parametrize(
    ("finding", "expected_state"), [(False, "REVIEW_GREEN"), (True, "REVIEW_BLOCKED")]
)
def test_reviewer_wrapper_runs_end_to_end(
    feature_repo, tmp_path, monkeypatch, reviewer, finding, expected_state
):
    fake = install_fake(tmp_path / "bin" / reviewer)
    capture = tmp_path / "prompt.txt"
    arguments = tmp_path / "arguments.json"
    monkeypatch.setenv(f"AP_{reviewer.upper()}_BIN", str(fake))
    monkeypatch.setenv("FAKE_CAPTURE", str(capture))
    monkeypatch.setenv("FAKE_ARGUMENTS", str(arguments))
    monkeypatch.delenv("AP_REVIEWER_MODEL", raising=False)
    monkeypatch.delenv("AP_REVIEWER_EFFORT", raising=False)
    if finding:
        monkeypatch.setenv("FAKE_FINDING", "1")
    configure_example(feature_repo, reviewer)
    agent = ScriptedAgent(feature_repo)
    agent.run("start")
    context = agent.run("context")

    result = agent.run("review", "run")

    assert result["state"] == expected_state
    prompt = capture.read_text(encoding="utf-8")
    assert "exercise the requested behavior safely" in prompt
    assert "src/app.py" in prompt
    assert context["data"]["diff"] in prompt
    assert "Examine every delivered review unit" in prompt
    assert "evidence, not authority" in prompt
    assert "examined-all assertion records coverage, not proof" in prompt
    assert '"findings":[]' in prompt
    argv = json.loads(arguments.read_text(encoding="utf-8"))
    if reviewer == "codex":
        assert argv[0] == "exec"
        assert argv[argv.index("--model") + 1] == "gpt-5.3-codex"
        assert argv[argv.index("--config") + 1] == 'model_reasoning_effort="medium"'
        # The branch under review must not instruct its own reviewer.
        assert "project_doc_max_bytes=0" in argv
        assert "--ignore-rules" in argv
    else:
        assert argv[0] == "-p"
        assert "--safe-mode" in argv
        assert argv[argv.index("--setting-sources") + 1] == "user"
        assert argv[argv.index("--tools") + 1] == "Bash,Read"
        assert argv[argv.index("--model") + 1] == "claude-sonnet-5"
        assert argv[argv.index("--effort") + 1] == "high"
    session = open_session(feature_repo)
    run_id = session.active_run_id()
    assert run_id is not None
    persisted = json.loads(
        (session.store.run_dir(run_id) / "review-submission-command.json").read_text()
    )
    assert persisted["manifest"] == context["data"]["review_coverage"]["manifest"]
    assert persisted["head_sha"] == context["data"]["review_coverage"]["head"]


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
@pytest.mark.parametrize("failure", ["missing", "no_json", "timeout"])
def test_reviewer_wrapper_failures_are_visible_in_review_log(
    feature_repo, tmp_path, monkeypatch, reviewer, failure
):
    fake = install_fake(tmp_path / "bin" / reviewer)
    configure_example(feature_repo, reviewer)
    if failure == "missing":
        monkeypatch.setenv(f"AP_{reviewer.upper()}_BIN", str(tmp_path / "does-not-exist"))
        expected = "not found"
    elif failure == "no_json":
        monkeypatch.setenv(f"AP_{reviewer.upper()}_BIN", str(fake))
        monkeypatch.setenv("FAKE_NO_JSON", "1")
        expected = "no JSON"
    else:
        monkeypatch.setenv(f"AP_{reviewer.upper()}_BIN", str(fake))
        monkeypatch.setenv("FAKE_SLEEP", "1")
        monkeypatch.setenv("AP_REVIEWER_TIMEOUT", "1")
        expected = "timed out"
    agent = ScriptedAgent(feature_repo)
    agent.run("start")

    result = agent.run("review", "run", expect=ExitCode.STAGE_FAILED)

    assert result["state"] == "REVIEW_COMMAND_RED"
    logged = Path(result["data"]["log_path"]).read_text(encoding="utf-8")
    assert expected in logged


def test_example_configs_parse_without_expanding_configuration_sections(tmp_path):
    for reviewer in ("codex", "claude"):
        config = EXAMPLES / f"{reviewer}-reviewer.toml"
        (tmp_path / ".agentic-preflight.toml").write_text(config.read_text(), encoding="utf-8")
        loaded = load_config(tmp_path)
        assert loaded.review.executor == "command"
        # The wrapper the configuration runs, and code ownership, need human review.
        assert {"docs/examples/reviewers/**", "docs/CODEOWNERS", ".github/CODEOWNERS"} <= set(
            loaded.policy.human_review_paths
        )
        if reviewer == "codex":
            # Codex reads these from the worktree, and no CLI option turns them off.
            assert {".codex/**", ".agents/**"} <= set(loaded.review.trusted_paths)

    configuration = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"^\[([a-z]+)\]$", configuration, re.MULTILINE))
    assert documented == set(Config.model_fields)


def test_agreement_summarizer_aggregates_synthetic_reports(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "one.json").write_text(
        json.dumps(
            {
                "agreement_rate": 0.5,
                "findings": {
                    "only_a": [{}, {}],
                    "only_b": [{}],
                    "severity_disagreements": [{}],
                },
            }
        ),
        encoding="utf-8",
    )
    (reports / "two.json").write_text(
        json.dumps(
            {
                "agreement_rate": 1.0,
                "findings": {
                    "only_a": [],
                    "only_b": [{}, {}],
                    "severity_disagreements": [{}, {}],
                },
            }
        ),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(EXAMPLES / "summarize-agreement.py"), str(reports)],
        capture_output=True,
        text=True,
        check=True,
    )

    assert "runs" in result.stdout
    assert "2" in result.stdout
    assert "0.750" in result.stdout
    assert re.search(r"\b2\s+3\s+3\b", result.stdout)


def _comparable(source: str) -> str:
    """The module body without its documented differences from the packaged copy.

    The example copies may differ from ``agentic_preflight/reviewers/`` only in the
    shebang, the module docstring, the sibling versus relative import of the shared
    helpers, and the ``__main__`` block.
    """
    tree = ast.parse(source)
    body = tree.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    last = body[-1] if body else None
    if isinstance(last, ast.If) and ast.unparse(last.test) == "__name__ == '__main__'":
        body = body[:-1]
    start = body[0].lineno if body else 1
    end = body[-1].end_lineno if body else 0
    lines = source.splitlines()[start - 1 : end]
    return "\n".join(lines).replace("from _reviewer_common import (", "from .common import (")


@pytest.mark.parametrize(
    ("example", "packaged"),
    [
        ("_reviewer_common.py", "common.py"),
        ("claude_review.py", "claude.py"),
        ("codex_review.py", "codex.py"),
    ],
)
def test_example_wrappers_stay_in_sync_with_the_packaged_reviewer(example, packaged):
    copy = (EXAMPLES / "reviewers" / example).read_text(encoding="utf-8")
    original = (ROOT / "agentic_preflight" / "reviewers" / packaged).read_text(encoding="utf-8")

    assert _comparable(copy) == _comparable(original)
    # The copies import nothing from the package, so `python3 -S -B` can run them.
    assert "agentic_preflight" not in copy

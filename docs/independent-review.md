# Independent review and agreement

Agentic Preflight can keep the coding agent's in-harness review and compare it with a second review from a command-line model.
Both reviewers see the same intent, changed-file list, diff, review units, and optional grounding.
The command reviewer copies the delivered manifest into the strict submission.
The models cannot change the coverage identity through their output.

## Configure a command reviewer

Agentic Preflight includes a command reviewer for the Claude Code and Codex CLIs:

```console
agentic-preflight reviewer run --provider claude
agentic-preflight reviewer run --provider codex
```

The provider adapters use the Python standard library and shell out to the provider CLI.
Packaged orchestration also uses the package’s existing finding-schema validators; it adds no dependency.
It imports no model SDK. Install the provider CLI and sign in to it separately.
[ADR 0003](adr/0003-ship-a-packaged-reviewer.md) records this dependency policy.

`review run` sends the review context as JSON on stdin.
`reviewer run` prints the strict submission as one JSON line on stdout. It prints no JSON envelope.
On a failure, it exits 1 and writes one `independent reviewer failed: ...` line on stderr, which `review run` records in the review log.
After a successful review, it writes one JSON line on stderr that names the provider, the model, the effort, and the phase and SHA-256 of each distinct prompt sent.
It lists at most 64 prompts and counts the rest in `prompts_omitted`.
`review run` records that line in the review log and copies it into a `reviewer_reported` event in the run's event log.
If a value in the line is malformed, it records a `reviewer_report_ignored` event with the reason instead.
The line is the reviewer's own statement. Nothing checks that the named model produced the findings.
A usage error, such as a missing or unknown `--provider`, keeps Click's usage message on stderr and exits 2.

For one release, `docs/examples/reviewers/` also keeps standard-library copies of the legacy single-call adapters: the
[Codex wrapper](examples/reviewers/codex_review.py), the
[Claude wrapper](examples/reviewers/claude_review.py), and the shared
[_reviewer_common.py helper](examples/reviewers/_reviewer_common.py).
A test keeps each copy identical to its legacy adapter counterpart in the package, apart from the shebang, the module docstring, the import of the shared helper, and the `__main__` block.
The copies import nothing from Agentic Preflight. They are deprecated and will be removed in a later release.

The example [Codex configuration](examples/codex-reviewer.toml) and
[Claude configuration](examples/claude-reviewer.toml) run a copied wrapper.
Each also names the packaged command in a comment.

1. Copy one complete TOML file to `.agentic-preflight.toml`.
2. Either set `command = "agentic-preflight reviewer run --provider claude"` (or `codex`), with `agentic-preflight` and the provider CLI on the `PATH` of the review command,
   or copy the configuration's wrapper and `_reviewer_common.py` into `docs/examples/reviewers/` in your repository.

Both configurations set `executor = "command"`.
Thus, `agentic-preflight review run` launches the independent reviewer.

The reviewer is independent of the coding agent's session.
The packaged reviewer runs from the installed Agentic Preflight package, not from the worktree under review.
That holds only while the command starts an installed `agentic-preflight`. A command that runs Agentic Preflight from the repository, for example through a project runner in a project that depends on it by path, runs the branch's copy.
A wrapper copied into the repository is independent of the coding agent's session, not of the branch.
It runs from the worktree that holds the change under review, so a branch that edits the wrapper changes its own reviewer.
Verification compares only the configured command string.
Instead, risk classification treats the files that the command names, and every file under the wrapper's directory, as human-review paths.
A change to the wrapper or to `_reviewer_common.py` then goes through the configured approval mode before merge.
A wrapper at the repository root protects only itself, not the files beside it, so list any module that such a wrapper imports in `trusted_paths`.
List any other file that the reviewer reads, such as a prompt in another directory, in `[review] trusted_paths`.
Also list the wrapper directory in your forge's code-owner rules.
See [Review independence](configuration.md#review-independence-review).

The example configurations run the wrapper with `python3 -S -B`, not through a project runner such as `uv run`.
The wrappers use only the standard library.
`-S` stops Python from importing a `sitecustomize` module that the branch could add to `sys.path`.
A project runner would also load the branch's manifest and lockfile.
The CLI that the reviewer starts works in the worktree under review, so the reviewer, packaged or copied, also turns off the instructions and settings it would read there:

- The Claude reviewer passes `--safe-mode`, which skips `CLAUDE.md`, skills, hooks, MCP servers, plugins, and custom agents, and `--setting-sources user`, which ignores the project's `.claude/settings.json` and `.claude/settings.local.json`.
  Your own user customizations are skipped too. Authentication and model selection work normally.
- The Claude reviewer also passes `--tools Bash,Read`. Claude Code's other built-in tools, which can write files, publish artifacts, or search the web, are unavailable to it. So is `ReportFindings`: a model that reports through that tool can answer in prose, and the reviewer reads only the final message.
- The Codex reviewer passes `--config project_doc_max_bytes=0`, so Codex does not read `AGENTS.md`, and `--ignore-rules`, so it does not load `.rules` files.
  Codex CLI 0.163.0 has no option to skip a project `.codex/config.toml`, which can change the model provider, tools, or instructions.
  The reviewer's `--model`, `--sandbox`, and `--config` values take precedence over that file, but nothing else does.
  Codex also discovers repository skills under `.agents/skills` in the worktree and its parent directories up to the project root, and neither option turns that off.
  List `.codex/**` and `.agents/**` in `[review] trusted_paths` when you use the Codex reviewer, as the example configuration does.
  That includes the Agentic Preflight skill, if you installed it under `.agents/skills`: updating it then needs human approval.

### What a reviewer's commands can change

A reviewer reads code and runs short checks. It must not change the worktree, install software, or use the network.
The Codex reviewer passes `--sandbox read-only`.
The Claude reviewer runs Bash in [Claude Code's sandbox](https://code.claude.com/docs/en/sandboxing), which the operating system enforces, with `--permission-mode dontAsk`.
Both the packaged reviewer and the example wrapper pass the sandbox settings with `--settings`.
Plan mode, which earlier versions used, did not stop Bash from writing.

On macOS, Linux, and WSL2, a command that the Claude reviewer runs:

- Can read the repository, run Git commands that only read, and run programs such as `pytest`, `ruff`, and `mypy`.
- Can write only to a scratch directory, `/tmp/ap-*`, that belongs to that one call, unless your user or managed settings allow more. The reviewer removes it after the call. If the reviewer itself is killed, the directory stays until the system clears temporary files.
- Cannot write to the worktree or its Git directories, nor, by default, to your home directory. Python bytecode and tool caches therefore cannot fail a review with `review command changed the worktree`.
- Cannot connect to the network, even to a host that your own Claude Code settings allow. `pip install` fails.
- Cannot run outside the sandbox. A command that your own `sandbox.excludedCommands` setting takes out of the sandbox is refused.

The reviewer points the caches of Ruff, mypy, and coverage.py at the scratch directory, and tells pytest to ignore the warning that it cannot write its cache.
Another program that must write to the worktree or to a cache in your home directory fails. For example, `uv run` fails, but a program in the project's existing virtual environment works.

Claude Code itself leaves an empty `.claude/.cc-writes` directory in the worktree when its sandbox is on. Git does not report empty directories, so it does not fail the review.

These limits remain:

- **Linux and WSL2 need `bubblewrap` and `socat`.** Without them, Claude Code refuses to start, and the review fails with its message. The review also fails if both are installed but the sandbox cannot start, as in a Docker container with default options, or on Ubuntu when AppArmor blocks `bubblewrap` or the helper that Claude Code runs inside it. By then the model call has been made. See [Claude Code's setup instructions](https://code.claude.com/docs/en/sandbox-setup).
- **Native Windows has no sandbox.** There, `dontAsk` mode allows only the commands that Claude Code itself recognizes as read-only, such as `git diff` and `grep`, and commands that your own Claude Code settings allow. The reviewer cannot run tests, and the operating system enforces nothing. Use WSL2 for the enforced restriction.
- **Your user and managed settings can widen the sandbox.** Claude Code merges them with the reviewer's. For example, a directory in your `sandbox.filesystem.allowWrite` stays writable, unless it is in the worktree.
- **The sandbox does not limit the Read tool**, and a command can read most files that you can read. Claude Code describes the sandbox as a limit on mistakes, not a security boundary. For code that you do not trust, run the review in a container or virtual machine.

The restriction was checked against Claude Code 2.1.311 on macOS and on Debian 12 on 2026-12-16, with a scripted server in place of the model. It was not run on Windows. The Debian check ran in a Docker container with the extra privileges that `bubblewrap` needs.
To repeat the check with your installed `claude`, without a model call, run this command from a checkout of Agentic Preflight:

```bash
AP_TEST_REAL_CLAUDE=1 uv run pytest tests/test_claude_confinement.py
```

### Model, effort, and timeout

Set `AP_CODEX_BIN` or `AP_CLAUDE_BIN` if the executable is not named `codex` or `claude`.
Set `AP_REVIEWER_MODEL` to an exact model ID.
Set `AP_REVIEWER_EFFORT` to an effort that the model and CLI support.
Set `AP_REVIEWER_TIMEOUT` to change the reviewer's 600-second timeout.

The Codex reviewer defaults to `gpt-5.3-codex` with `medium` effort.
It passes `--config 'model_reasoning_effort="medium"'`.
The Claude reviewer defaults to `claude-sonnet-5` with `high` effort.
It passes `--effort high`.
These defaults do not claim comparative quality.

The reviewers' CLI flags were checked against the local help output of Codex CLI 0.163.0 on 2026-11-01 and of Claude Code 2.1.311 on 2026-12-16.
This confirms flag availability, not a minimum-version requirement or an end-to-end model evaluation.
Claude Code 2.1.292 can emit system events after its `result` event in `stream-json`.
The shared parser reads findings from the last `result` envelope, rather than assuming the final event contains the answer.
A failed or malformed result fails review instead of falling back to an earlier findings object.
The [reviewer regression tests](../tests/test_reviewer_command.py) cover these cases with a fake provider CLI.
Record the actual CLI version when evaluating or diagnosing a reviewer.

This repository's committed `.agentic-preflight.toml` overrides the Claude reviewer defaults:
it requires command review for every run, using `claude-opus-5-5` at `low` effort.
It still starts the copied `docs/examples/reviewers/claude_review.py` through `uv run`.
Each `review run` invokes that reviewer; see [Contributing](../CONTRIBUTING.md#pull-requests) for setup.

Without environment overrides, the reviewer sets these efforts explicitly.
They do not inherit CLI effort defaults.
These calls can consume paid model quota.
Codex requests JSONL events with `--json`. Claude requests `stream-json` with `--verbose`.

### Retries, verification, and call events

The packaged command accepts `--retries N` (0–5, default 0) and
`--budget-seconds SECONDS` (finite and positive; default `AP_REVIEWER_TIMEOUT`,
normally 600). Retries apply per phase to malformed output and timeouts.
Provider launch failures, nonzero exits, and explicit error results fail immediately,
including in the contract-planning phase. Every attempt
uses fresh output files; a failed last result never falls back to earlier
findings. One total wall-time budget covers both phases and every retry.
Each call also respects `AP_REVIEWER_TIMEOUT`. The default total budget does not
grow with retries or verification. To retry a timed-out call, set
`--budget-seconds` above `AP_REVIEWER_TIMEOUT`; verification also shares the
remaining budget. Timeout cleanup kills the provider
process tree and can add bounded cleanup time after the deadline.

Add `--verify` for a second call after candidate discovery:

~~~toml
[review]
executor = "command"
command = "agentic-preflight reviewer run --provider claude --retries 1 --budget-seconds 900 --verify"
~~~

Verification receives all candidates and the same code/context as data, without
the discovery prompt’s findings-output instructions. It must confirm
or reject every candidate exactly once, with a reason. Confirmed findings retain
their content and order. Rejected candidates appear only in the events file.
Missing, duplicate, or invalid decisions fail that attempt; retrying verification
does not repeat discovery. Empty findings need no second call. `--verify` rejects
contract-plan contexts before calling a provider. The original examined-all
manifest remains; verification is another judgment, not proof of correctness.

Set `AP_REVIEWER_EVENTS_FILE` to an absolute local path. The packaged command
overwrites it and `<path>.status.json` before reading context, so invalid input cannot
leave a previous successful invocation's usage behind. JSONL records include:

- `reviewer_call_started`: call index, phase, and one attempted provider CLI request.
- `reviewer_call`: schema version 1, call index, phase, attempt, provider,
  `requests` (1 when the CLI launches, 0 when launch fails), `wall_seconds`,
  outcome, and nullable input/output/total tokens.
- `provider_output`: captured provider stdout, kept outside findings.
- `candidate_rejected`: original candidate and the verifier's reason.

Requests count provider CLI invocations (zero when launch fails), not internal API or tool requests.
Token totals use complete provider aggregates; missing usage is null. A malformed
response can still have known usage. These are observations, not billing proof.
A parsed response that finishes outside the total budget records `budget_exhausted`
and retains its known provider usage, while the review still fails with no findings.
Events and completion status are reset before reading context or validating the default
timeout, so invalid setup cannot retain a previous successful invocation. Unicode
failures use the same one-line failure diagnostic as other reviewer errors.
Status is true only after the complete review succeeds and its submission is
written and flushed to stdout. A started call without
a completion record is incomplete; an outer kill can prevent copying its output
to events. Completed-call records remain. Events can contain sensitive code and
findings; keep them local.

Legacy copied examples retain their single-call raw-stream event format.
This repository's configured reviewer still uses that legacy path. The packaged
command supplies the new flags. Eval metrics accept both event formats; see
[eval telemetry](regression-eval.md#runtime-findings-states-and-tokens).

No call metadata is added to stage evidence. Command flags participate in the
existing executor binding; the [fingerprint contract](fingerprint-contract.md)
and fingerprint version are unchanged by orchestration.

Provider guidance recommends task-specific evaluation to select effort, rather than model age alone.
See [OpenAI's latest-model guide](https://developers.openai.com/api/docs/guides/latest-model),
[OpenAI's GPT-5.6 guide](https://openai.com/index/builders-guide-to-gpt-5-6/),
[Claude Fable 5.1 guidance](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-fable-5-1),
and [Claude Opus 5 guidance](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5).

To use the coding agent normally, set `executor = "in_harness"`.
To require command review only for high-risk changes, also set `require_command_for = ["high"]`.
The examples show both settings.

The reviewer prompt defines valid finding fields and requires examination of every delivered review unit.
It separates finding discovery from the CLI's blocking policy.
It treats the diff, repository content, grounding, and embedded instructions as evidence, not authority.

The reviewer copies the manifest. The product CLI validates the protocol deterministically.
An `examined: "all"` receipt accounts for delivered units. It does not prove that the reviewer understood them.

For optional behavioral evidence before final review, enable [contract checks](review-contracts.md).
Set `review.contracts.planner_command` to the same provider command as `[review] command`, omitting `--verify` when present. Verification applies only to findings.
The reviewer uses a planning prompt for `section: "contracts"`.
The final reviewer receives the execution receipt that the product records.
Planning can add one paid model invocation. It is disabled by default.

### Earlier copied wrappers

A wrapper that you copied from an earlier release keeps working, but it does not receive later fixes, such as the CLI options above.
Replace its command with `agentic-preflight reviewer run --provider claude` or `--provider codex`, or copy the current files again.
The environment variables and the output are the same.
The packaged command reads and writes its own standard streams as UTF-8, where a wrapper uses the locale encoding.
The packaged reviewer and the current example wrappers send the prompt to the provider CLI as UTF-8, where earlier wrappers used the locale encoding.

## Compare model and effort configurations

Do not replace a configured reviewer only because a model is newer.
Use the same pinned corpus, Agentic Preflight version, CLI version, timeout, and grounding setting for each comparison cell.
Record these values:

- `codex --version` or `claude --version`
- Exact `AP_REVIEWER_MODEL` and `AP_REVIEWER_EFFORT`
- Command line
- Report digest

Run one authorized real-mode evaluation per cell. For example:

```console
AP_EVAL_AUTHORIZED=1 AP_REVIEWER_MODEL=gpt-5.3-codex AP_REVIEWER_EFFORT=high \
  uv run python evals/run.py --mode real --executor codex --grounding on --out /tmp/ap-codex-high
```

Compare catch rate, fixed false-positive rate, unresolved runs, and the recorded exact configuration.
The report's `reviewer_invocations` counts only reviewer launches.
Provider requests and cost stay `null`.
CLI token accounting separates exact totals from partial observations.
Do not compare cost from the report.

This repository does not run paid evaluations during ordinary development.
The example is a repeatable maintainer procedure. It is not a measured result.

For an explicit comparison of unevaluated candidates, keep the configured defaults as controls.
Confirm candidate availability in the selected CLI and provider account before you add an exact model ID.
Possible candidates include `gpt-5.6-sol`, `claude-fable-5-1`, and `claude-opus-5`.
These candidates are not new defaults or claims of better review quality.

## Compare two reviewers

The run directory stores each accepted review as `review-submission-<executor>.json`.
After an in-harness review passes, run:

```console
agentic-preflight review compare
```

If `[review] command` is configured, this launches one shadow command review over the same bundle.
A shadow review supplies comparison evidence without applying its findings to the run.
It writes redacted process output to `logs/review-compare.txt`.
It does not submit findings, consume review retries, or change the run state.

A shadow comparison launches the reviewer command once.
It does not establish a provider request count or expose provider token or cost measurements.

To compare with an existing submission without a shadow call, run:

```console
agentic-preflight review compare --file second-review.json
```

The file can be a strict review submission or a saved executor submission.
The command refuses stale worktree heads and different manifests.
It writes `review-compare.json` and appends a `review_compared` event.
It returns the same summary in the envelope's `data`.

`units.both_flagged`, `only_a`, `only_b`, and `neither` count units cited by both, one, or neither reviewer.
`agreement_rate` is `both_flagged` divided by all units flagged by at least one reviewer.
It is `null` if neither reviewer flags a unit.

Findings form a pair if they cite the same unit and path, with line numbers no more than three lines apart.
`findings.severity_disagreements` contains paired locations with different severities.
The other finding lists show shared locations and locations from only one reviewer.

These measurements describe agreement. Agreement does not prove correctness.
Disagreement does not prove that either reviewer made an error.
Unit-level agreement does not measure finding quality.
The report cannot measure defects that both reviewers missed.

For an authorized maintainer study, [collect-agreement.sh](examples/collect-agreement.sh) copies each run's report into a user-local agreement directory.
The example [summarizer](examples/summarize-agreement.py) combines those files without sending data elsewhere.

# agentic-preflight

[![CI](https://github.com/elanthus/agentic-preflight/actions/workflows/ci.yml/badge.svg)](https://github.com/elanthus/agentic-preflight/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/agentic-preflight)](https://pypi.org/project/agentic-preflight/)
[![Coverage](https://raw.githubusercontent.com/elanthus/agentic-preflight/badges/coverage.svg)](https://github.com/elanthus/agentic-preflight/tree/badges)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue)](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/pyproject.toml)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/LICENSE)

**Check your coding agent's work before a push.**

A coding agent that reports "tests passed" may be describing a different revision, a different configuration, or a different intent from the commit it is about to push.
Nothing in a normal push connects that claim to the exact inputs that produced it.

Agentic Preflight guides your coding agent through review, documentation, lint, and test stages.
It records each result with a fingerprint of those inputs.
The pre-push hook blocks a normal push if this evidence is missing or no longer matches the commit.
The installer copies the same skill into Codex, Claude Code, Cursor, OpenCode, and Amp.

**[View a sample audit](https://htmlpreview.github.io/?https://github.com/elanthus/agentic-preflight/blob/46deead155f28b346286343931109cfb353b93f3/docs/examples/audit-report.html)** · **[Why I rejected a review strategy](https://github.com/elanthus/preflight-eval-results)**

- **Choose who reviews.** By default, the agent in your current session reviews the change.
  You can [run a separate reviewer](#working-with-parallel-agents) with the Claude Code or Codex CLI.
- **Inspect each stage.** The run record includes skipped stages, failures, findings, and approvals.
- **Keep results with their inputs.** A changed commit, configuration, or intent cannot use unrelated evidence.

**[Why review documentation separately?](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/evals/documentation-review.md)**

Coding agents regularly skipped documentation updates in my projects, even when I explicitly asked for them.
Across 415 merged pull requests, Preflight recorded documentation fixes in 26.
In 23 of those, a fix followed a code review that found nothing.
In 16, a fix changed a file outside the preceding diff.

Agentic Preflight is in beta.
The [compatibility policy](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/COMPATIBILITY.md)
lists the supported platforms and each compatibility change.
The [changelog](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/CHANGELOG.md) lists each release.

![The hook blocks a push. Review finds an unguarded division. A verified fix passes the gate, which shows the publication target.](https://raw.githubusercontent.com/elanthus/agentic-preflight/daba4f3e7b9652ac9bf59c125f6e9ba9d2f50d91/demo.gif)

## Quickstart

You need the following:

- Git 2.38+
- Python 3.11 through 3.14 on a macOS, Linux, or Windows version from the
  [compatibility policy](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/COMPATIBILITY.md)
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/)
- `gh` if the agent will create pull requests, inspect hosted checks, or verify merges
- A POSIX shell if a configured command needs shell interpretation or its program cannot be resolved directly.
  Git for Windows supplies a POSIX shell on Windows.

1. Install the CLI and the integrations for your coding agents:

   ```bash
   uv tool install agentic-preflight
   agentic-preflight integrations install codex claude cursor opencode amp
   ```

   Remove unused integration names from the command.

2. Initialize each repository that you want to protect:

   ```bash
   cd your-repo
   agentic-preflight init
   git add .agentic-preflight.toml
   git commit -m "Configure Agentic Preflight"
   ```

   `init` writes a configuration file with comments and installs an advisory pre-push hook.
   Pass `--no-hook` to write only the configuration file.

3. Review the generated configuration before you start a run.

   Setup, lint, test, and optional command-review entries execute with your user privileges.

4. Make and commit your product change.

5. Ask your coding agent to invoke `$agentic-preflight` in Codex or `/agentic-preflight` in Claude Code.

   The installed skill controls the run and presents findings.
   It follows each command that the CLI returns.

The hook stops a push if the changed commit has not passed its run.
The hook tells you how to start or resume verification.
After the run passes, the agent shows the target remote, branch, commits, and risk.

The agent pushes only with your request or permission from your standing instructions.
See [push and pull-request authorization](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/configuration.md#push-and-pull-request-authorization).
Set `[gate] mode = "manual"` if only a person must run the final Git command.

The [installation guide](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/installation.md)
includes source installations, upgrades, project skills, other Agent Skills clients, and removal.
If you have an earlier version, see [Releases and upgrades](#releases-and-upgrades).

## Working with parallel agents

Suppose a checkout API and its client both need to handle an empty cart.
You or your coding tool start two sessions in separate Git worktrees, each on its own branch.
Preflight tracks one active run per source worktree.

Early versions allowed only one active run per clone. An interrupted agent could block unrelated work in another worktree.
Preflight now keeps active runs separate, shares run history across the clone, and locks shared resources only when needed.
[Why active runs belong to worktrees](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/adr/0002-scope-run-ownership-to-worktrees.md)

1. In parallel, ask Codex to return a validation error from the API and Claude Code to display that error in the client.
   Have each agent commit its change.
2. Ask each agent to review the other's commit. In the API worktree, have Claude Code run Preflight and check the error response against the client.
   In the client worktree, have Codex run Preflight and check how the client handles the API response.
   Include both commit IDs in the review intent so the reviewer can compare them. Keep one session in control of each worktree at a time.
3. For each branch, Preflight records the reviewed commit, coverage, findings, decisions and command results.
   Run `agentic-preflight status --all` to see both runs. A green run on each branch still leaves the combined change to test.

By default, the session running the skill reviews the change (`executor = "in_harness"`).
To have Preflight launch a separate reviewer for each run, install and sign in to the provider CLI and commit this configuration in `.agentic-preflight.toml` before starting:

```toml
[review]
executor = "command"
command = "agentic-preflight reviewer run --provider claude"
```

Use `--provider codex` for Codex.
On Linux and WSL2, the Claude reviewer also needs `bubblewrap` and `socat`, and fails without them.
This starts a fresh review process. It does not route work to the other coding session.
See [independent review](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/independent-review.md) and [concurrent worktrees](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/worktree-modes.md#concurrent-source-worktrees).

## What Agentic Preflight adds

Agentic Preflight works with prompts, ordinary Git hooks, hosted CI, and human review.
It does not replace these checks.

A prompt can ask an agent to review work and run tests.
The conversation does not bind those results to a commit.
Ordinary hooks run deterministic commands. Hosted CI validates code after publication.

Agentic Preflight puts these checks in an ordered workflow before a push.
It records the results for the commit that passed. You can resume an interrupted workflow.

These records help in the following conditions:

- An agent reports a successful command from an earlier revision.
- A fix changes code after review or testing.
- Repository policy requires documentation review or independent review.
- A rebase changes the commit identity.
- A high-risk path requires a specified human-approval mode.

Agentic Preflight is advisory. It shows missing or invalid evidence in the normal workflow.
It is not a security boundary. A person can bypass the local hook with `git push --no-verify`.

## What happens during a run

Agentic Preflight moves the change through this workflow:

```text
review -> documentation -> lint -> test -> merge-back -> gate -> push
```

At the start, the agent supplies your objective and acceptance criteria.
If `origin` exists, Agentic Preflight fetches it.
It rebases the validation worktree onto the current base before review.
If a rebase would change the content that the branch introduces, it merges the base instead.
Each agent-facing workflow command returns one JSON object with the next permitted command.
This recorded state lets an interrupted run resume.

Each stage has a specified purpose:

- **Review** lists changed hunks and non-text files.
  The reviewer must account for the complete snapshot.
  The record keeps findings and their dispositions.
- **Documentation** checks configured documents for claims that the change makes incorrect.
- **Lint and test** run configured commands and record exit codes and output hashes.
  Changes that affect only documentation or CI configuration skip the software test command.
  An explicit transition records the skip.
  Applicable tests complete locally before publication. Hosted CI separately validates the proposed integration.
- **Merge-back and approval** check that reviewed content matches the source branch.
  They calculate risk from repository policy and findings. They show the publication target.
- **Push** publishes the branch and its Git-note attestation in one atomic operation.
  An attestation is a record of the checks for a commit.
  Automatic PR mode lets the agent create or reuse a GitHub pull request and monitor its checks.
  Manual PR mode returns a compare URL.

A rebase with equivalent content can reuse review and documentation evidence if its inputs still match.
Applicable lint and test stages run again in each new run, even for identical trees.
Keep the producer and protected verifier on the same version.
See the [fingerprint contract](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/fingerprint-contract.md).

Pull-request merge polling and cleanup after merge are disabled by default.
Set `[pr] automated_cleanup = true` to enable them.

Run `agentic-preflight status` in the source worktree to inspect or resume its run.
Use `agentic-preflight status --all` to list runs across linked worktrees.

## Configure repository policy

Commit `.agentic-preflight.toml` at the repository root.
Each section replaces the complete matching section in the user configuration, `~/.config/agentic-preflight/config.toml`.
`[telemetry]` is the exception: a repository section can only turn telemetry off.
See [Local run telemetry](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/configuration.md#local-run-telemetry-telemetry).
Use the file to set these options:

- Protected base branch and lint/test commands
- Blocking finding severities and independent command-review policy
- Documentation paths and generated-file exclusions
- Path-based risk and required human-approval mode
- In-place, reusable, or strict validation worktrees
- Automatic or manual push and pull-request behavior

Unknown keys cause errors.
Commit configuration changes before you start the affected run.
Each run saves its resolved configuration.
The [configuration reference](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/configuration.md)
lists all options and gives a complete example.

> **Warning:** Repository commands execute with your privileges.
> These commands can include setup, lint, test, and independent review.
> Run Agentic Preflight only where you are willing to execute the repository's code and build commands.

## Choose a validation worktree

The default `in_place` mode validates the current checkout.
Use a clean worktree with one pull request and one agent at a time.
This mode can reuse dependencies installed in that checkout.

Set `[worktree] mode` to `reusable` or `strict` to validate without changes to the source checkout.
Isolated validation worktrees do not inherit `.venv`, `node_modules`, `.env`, or other ignored files.
Configure `setup_command` to install dependencies. Configure `copy_files` for required ignored files.
The [worktree-modes guide](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/worktree-modes.md)
explains mode selection, concurrent runs, secrets, and recovery.

## Enforce attestations in CI

A successful merge-back writes a versioned JSON attestation as a Git note on the exact commit.
The attestation records review coverage, finding dispositions, stage results, and policy.
It also records inputs used to check whether evidence remains valid after a history rewrite.

The local hook checks the commit for the push.
A GitHub workflow from the protected base can also verify the attestation.
It can enforce the configured high-risk approval mode before merge.
This requires forge configuration. A committed `.agentic-preflight.toml` file alone does not change branch protection.
See [Portable attestations and CI enforcement](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/attestations-and-ci.md)
for setup and verification commands.

## Audit report

[Open the audit for PR #438](https://htmlpreview.github.io/?https://github.com/elanthus/agentic-preflight/blob/46deead155f28b346286343931109cfb353b93f3/docs/examples/audit-report.html) and compare two entries for [commit `323259f11504`](https://github.com/elanthus/agentic-preflight/pull/438/commits/323259f1150449f7d0ddaa65898c01e4e7a58db3).

- **Stages → Test.** Preflight recorded that `uv run pytest` exited with code 0. The digest of the redacted output starts with `4ae981bacc5c`.
- **Findings → F001.** The reviewer warned that reusing a detached worktree could discard uncommitted changes.
  The agent said the problem predated this change and deferred the fix. Preflight recorded the decision as **Accepted risk**.
  Passing tests did not settle that judgment.

Under **Who acted**, the coding agent supplied its own model name.
The review command requested a model, but this run has no reviewer report.
When a reviewer supplies its model name and prompt hashes, Preflight records them as self-reported statements.
They do not enter the review fingerprint. Changing a model flag in the configured review command changes the configuration and can invalidate review.

[![Audit of PR #438 showing one accepted risk, the event log check and the limits of the record.](https://raw.githubusercontent.com/elanthus/agentic-preflight/46deead155f28b346286343931109cfb353b93f3/docs/assets/audit-report.png)](https://htmlpreview.github.io/?https://github.com/elanthus/agentic-preflight/blob/46deead155f28b346286343931109cfb353b93f3/docs/examples/audit-report.html)

### When does a review expire?

A change to the base or head tree, included patch, exclusions, supplied context (such as conventions and prior findings), intent, effective review executor or relevant configuration requires a fresh review.
For example, changing the base tree invalidates review even if the patch is identical.
A history-only rebase can preserve review when all those inputs match.
See the [fingerprint contract](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/fingerprint-contract.md#review-and-documentation-inputs) for the exact settings.

### Share a run

Run `agentic-preflight audit --output audit.html` to write a self-contained report without changing the run.
By default the report omits user-level configuration and commands and drops Git remote fields from events.
It replaces known directory prefixes for the repository, worktrees, run store and home directory.
For example, `~` replaces the home directory in the sample's `summary_written` event. The rest of the path remains visible.
It shows a remote's name in a `refs/remotes/` ref as `<remote>`, and keeps a short ref such as `origin/main`.
Before sharing, read the intent, findings, notes, commit subjects, repository commands and repository configuration.
These fields can contain other absolute paths and sensitive text.
See [what you can audit](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/limits.md#what-you-can-audit).

## Limits

**Agentic Preflight is an advisory pre-push check. It is not a security boundary.**

- A person can bypass the local hook with `git push --no-verify`.
- The push-confirmation token is not a secret.
  It prevents an accidental tool-driven push.
  It does not stop an agent with shell access from a direct Git invocation.
- An attestation is an unsigned record of what the stages reported.
  `verify` checks it against the commit, a recomputed merge base, and the policy committed on the protected base.
  It cannot prove that a stage ran, that the reviewer understood the change, or who wrote the note.
  It does not replace hosted CI or human review.
- Git notes can change.
  Anyone with permission to update the notes ref can replace an attestation.

Set `[gate] mode = "manual"` if the CLI must refuse to perform the final push.
Read the [limits guide](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/limits.md)
before you use attestations or evidence reuse to enforce policy.

## Documentation

Use this table to find the guide for a task:

| Question | Guide |
|---|---|
| How do I install from source, upgrade, use another Agent Skills client, or remove the tool? | [Installation](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/installation.md) |
| Which options can I set, and what does a complete configuration look like? | [Configuration reference](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/configuration.md) |
| Which validation worktree mode fits my repository? | [Worktree modes](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/worktree-modes.md) |
| What does the pre-push hook check, and what does it not check? | [Pre-push hook](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/pre-push-hook.md) |
| When does a run skip the software test command? | [Change scope and the test-skip exception](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/change-scope.md) |
| How are attestations enforced in CI? | [Portable attestations and CI enforcement](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/attestations-and-ci.md) |
| What does a second reviewer add, and how are reviewers compared? | [Independent review and agreement](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/independent-review.md) |
| What does the tool record about my own runs, and where? | [Local run telemetry](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/local-telemetry.md) |
| How do I summarize my runs across repositories? | [Read the report](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/local-telemetry.md#read-the-report) |
| Which pushes did the pre-push hook allow or block, and why? | [Hook decisions](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/local-telemetry.md#hook-decisions) |
| What can attestations and evidence reuse not prove? | [Limits](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/limits.md) |
| Does it work in a shallow or partial clone, a sparse checkout, a monorepo, or with submodules or Git LFS? | [Repository shapes](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/repository-shapes.md) |
| Which platforms are supported, and what changed between versions? | [Compatibility policy](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/COMPATIBILITY.md) |

## Design and evidence

Design records, executable tests, and published evaluations support this workflow.

### How it fits together

```mermaid
flowchart LR
    A[Coding agent] --> S[Skill]
    S --> C[JSON-envelope CLI<br/>and state machine]
    C --> R[(Run store)]
    R --> N[Git-note attestation]
    N --> H[Pre-push hook]
    H --> V[CI verifier]
```

### Design records

| Question | Design or evidence |
|---|---|
| Which inputs is a result bound to, and when can evidence survive a rebase or restack? | [Fingerprint contract](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/fingerprint-contract.md) |
| Which stages and transitions exist, and when may a run publish? | [State machine](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/state-machine.md) |
| What repository context reaches review, and how is untrusted content bounded? | [Grounded context](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/context-grounding.md) |
| Where does responsibility pass between the coding agent, CLI, and shell commands? | [ADR 0001: orchestration boundaries](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/adr/0001-orchestration-boundaries.md) |
| How can linked worktrees run independently and safely? | [ADR 0002: worktree-scoped run ownership](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/adr/0002-scope-run-ownership-to-worktrees.md) |
| Why does the package ship a reviewer, and which model dependencies does it allow? | [ADR 0003: packaged command reviewer](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/adr/0003-ship-a-packaged-reviewer.md) |
| How does this workflow compare with its inspiration? | [Prior art and differentiation](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/prior-art.md) |
| Which scripted cases guard workflow behavior? | [Public regression eval](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/regression-eval.md) |
| Where are the pre-registered evaluation results and the immutable evidence ledgers published? | [elanthus/preflight-eval-results](https://github.com/elanthus/preflight-eval-results) |
| What did real Claude and Codex smoke runs measure? | [Opus 5.5 and GPT-6.1 Sol at low effort: runtime, findings, states, and tokens (2026-10-17)](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/evals/2026-10-17-opus-sol-low/README.md) |
| What public evidence supports the project, and what does it not prove? | [Dogfooding case study](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/dogfooding-case-study.md) |

### Dogfooding

The [dogfooding case study](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/dogfooding-case-study.md)
found the same failure in three independent codebases: a green result stayed valid after an input that shaped it changed.
In Preflight, changing the objective now invalidates review. The other projects had different inputs, including model selection and evaluation prompts.

As of 2026-10-30, across three public repositories, [442 of 665 merged pull requests
record Preflight use, with 110 containing concrete finding records](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/dogfooding-case-study.md#public-snapshot-as-of-103026).
These are one owner's PR records, not a measure of external adoption or distinct defects fixed.
The [documentation study](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/evals/documentation-review.md) matched PRs to local runs and overlaps with this sample.

### Tests

Integration tests use real Git repositories. They do not simulate Git behavior.
CI rejects overall test coverage below 85%.
It also installs the built wheel as a `uv` tool before it invokes the CLI.
The [contributor guide](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/CONTRIBUTING.md)
describes local development.

## Releases and upgrades

Releases publish to PyPI from GitHub Actions with [Trusted Publishing](https://docs.pypi.org/trusted-publishers/).
Each release distribution has a CycloneDX SBOM.
Each release also has GitHub artifact attestations for build provenance and for the SBOM.
To verify a distribution that you downloaded from PyPI, run this command:

```bash
gh attestation verify <file> -R elanthus/agentic-preflight
```

An attestation does not establish that an artifact is free of vulnerabilities.
See the [security policy](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/SECURITY.md).

Before you upgrade, read the steps for your current version:

- **From 0.9:** follow the [0.9 to 0.10 upgrade steps](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/installation.md#upgrading-from-09-to-010).
  Upgrade the CLI, the pre-push hook, and the protected CI verifier together: 0.10.0 writes and reads attestation schema 8 only, and 0.9.0 reads schema 7 only.
- **From 0.8:** follow the [0.8 to 0.9 upgrade steps](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/installation.md#upgrading-from-08-to-09).
  Upgrade the protected CI verifier before, or together with, the local CLI: a 0.8 verifier rejects a note that 0.9.0 writes.
  Then follow the 0.9 to 0.10 upgrade steps.
- **From 0.7:** follow the [0.7 to 0.8 upgrade steps](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/installation.md#upgrading-from-07-to-08)
  to align shared-clone machines, copied skills, and the protected CI verifier before you enable new settings.
  Then follow the 0.8 to 0.9 and the 0.9 to 0.10 upgrade steps.
- **From 0.6.0:** remove the retired `[ci]` and `[reuse]` sections and `[hook] enabled`.
  The retired sections cause a warning and have no effect.
  See the [0.7 upgrade guide](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/upgrade-0.7.md).
  That guide installs 0.7.0. Then follow the 0.7 to 0.8, the 0.8 to 0.9, and the 0.9 to 0.10 upgrade steps.
  Do not skip to 0.9.0 or later: those releases do not read run records that 0.6.0 wrote.

## Help and development

Use the [support guide](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/SUPPORT.md)
for help and security reports.
Contributors should start with the
[contributor guide](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/CONTRIBUTING.md).

Agentic Preflight uses the Apache 2.0 license.
[@elanthus](https://github.com/elanthus) created it with development contributions from OpenAI Codex and Anthropic Claude.

# Command reference

Read [SKILL.md](../SKILL.md) first for approval, review, recovery, and cleanup rules.
This reference describes command behavior; it does not grant publication or merge
authorization. See the [CLI walkthrough](workflow.md) for a worked sequence.

Every agent-facing workflow command prints exactly one JSON object to stdout. Human
prose goes to stderr. Parse that stdout blindly; every key is always present. There are
two exceptions, and neither is an agent-facing command, so neither emits a JSON envelope:
`hook-check`, whose exit status and stderr Git consumes, and `reviewer run`, whose stdout
`review run` reads as the review submission.

```json
{"ok": true, "run_id": "r_...", "state": "REVIEW_AWAITING_FINDINGS", "stage": "review",
 "data": {}, "blocking": [], "next": {"instruction": "...", "command": "..."},
 "error": null}
```

`next` is `null` only when there is genuinely nothing left to do. `error` is `null`
when `ok` is `true`.

The [`schema/`](schema/) directory holds a JSON Schema for the envelope
(`envelope.json`) and for each command's `data` object (`<command>.json`, with spaces as
hyphens, such as `stage-run.json`). The schemas are generated from the models in
`agentic_preflight/cli_contract.py` by `tools/generate_schema.py`; do not edit them by
hand. Every field is optional because `data` differs by outcome.

`agentic-preflight --version` prints the installed version and exits 0. Every other
command outside the `reviewer` group (whose only command is `reviewer run`) first checks
the Git version and exits 1 with `unsupported_git_version` when Git is older than 2.38.

Place `--run RUN_ID` before any workflow command to select a stored run explicitly.
A `RUN_ID` other than `r_` followed by 10 lowercase hex digits exits 6 with
`invalid_run_id` before any run is opened.
Without it, the command resolves the run owned by the invoking Git worktree. When the
selected run's recorded source checkout no longer exists, inspection commands remain
available, mutating commands exit 3 with `source_worktree_missing`, and `gc` remains the
recovery path from another worktree in the clone.
When the selected run's record cannot be read or validated, mutating workflow commands
other than `status` and `gc`, including `abort --force` and `start --replace`, exit 3 with
`run_record_unreadable` and leave the record unchanged. `data` holds the record's
`run_id`, `path`, `reason`, and value-free `diagnostic`. `next.command` is `null`.
When worktree ownership pointers still name the run and the raw record names the
`in_place` or `strict` worktree mode, `data.pointer_paths` lists those pointers and
`next.instruction` names them. If a compatible version cannot read the record either and
the user decides to abandon the run, deleting only those files lets `start` create a
fresh run. The old run can then no longer be resumed from that worktree. Its record,
worktree, and branch stay in place; `gc` retains them while the record stays unreadable,
and a version that can read it may later orphan and reclaim it. Otherwise
`data.pointer_paths` is absent. For a `reusable` run, or a record whose `worktree_path`
names the reusable runner, the run may still lease the clone's single runner on its own
branch, so deleting a pointer would not let any worktree start a reusable run; the
instruction says to keep the record, pointers, runner, and branch, and to stop for the
user. When the mode cannot be determined, for example because the file cannot be read
at all, the instruction says so and says to keep the record and its pointers and stop.
Single-run `status` reports the read failure without `data.pointer_paths`.

## Setup

### `agentic-preflight init [--force] [--no-hook]`
Refuses a non-SHA-1 repository before writing anything (exit 3,
`unsupported_object_format`), with a link to [COMPATIBILITY.md](../../COMPATIBILITY.md#repository-shapes).
Installs the pre-push hook and writes `.agentic-preflight.toml` if absent. Refuses to
replace a pre-push hook it did not write (exit 3, `hook_exists`) — `--force`
overrides. A hook that is byte for byte one an earlier version installed is replaced
with the current script; a hook containing the command with other edits is left as it
is. A symlink at the hook path is replaced with a regular file and never written
through: a dangling link or a link to exactly the current script is replaced without
`--force`, and any other link to a file is judged by that file's content. Does not clobber an existing config. `data.hook_path` is the
absolute path Git will execute; it names a symlink at the hook itself rather than its
target. `data.hook_installed` confirms that installation left that path
containing `agentic-preflight hook-check`, and `data.hooks_path_overridden` reports
whether the effective path is outside the common Git directory's `hooks/` directory.
With `--no-hook`, the effective path and override state are still reported, while
`hook_installed` is false.

The default `in_place` mode uses the current checkout and reports
`data.worktree_root: null`. In isolated `reusable` and `strict` modes, worktrees default
to a per-clone directory under `$XDG_CACHE_HOME/agentic-preflight/worktrees/` (or
`~/.cache/agentic-preflight/worktrees/` when `XDG_CACHE_HOME` is unset or relative), and
`data.worktree_root` reports that resolved location.

### `agentic-preflight integrations install AGENT... [--scope user|project] [--target PATH] [--force]`
Copies the bundled skill and all of its references into each selected agent's discovery
directory. `AGENT` is `codex`, `claude`, `cursor`, `opencode`, or `amp`. User scope uses
their documented global directories; project scope uses `.agents/skills`,
`.claude/skills`, `.cursor/skills`, or `.opencode/skills` as appropriate. `--target`
adds a custom skills root for another compatible agent. With no `AGENT` and no
`--target`, `install` and `uninstall` exit 1 with `integration_target_required`.

Existing unmanaged or locally modified copies are never overwritten unless `--force`
is explicit. The operation preflights every destination, so a conflict cannot leave
only half of the requested integrations installed.

### `agentic-preflight integrations status [AGENT...] [--scope user|project] [--target PATH]`
Reports each copy as `missing`, `current`, `outdated`, `modified`, or `unmanaged`.
With no agents named, checks every supported integration.

### `agentic-preflight integrations update [AGENT...] [--scope user|project] [--target PATH] [--force]`
Refreshes installed copies after a CLI upgrade and skips agents where the skill is not
installed. With no agents named, checks every supported integration. Refuses to replace local
edits unless `--force` is explicit.

### `agentic-preflight integrations uninstall AGENT... [--scope user|project] [--target PATH] [--force]`
Removes copies managed by agentic-preflight. Unmanaged or locally modified directories are
preserved unless `--force` is explicit. At least one agent or custom target is required.

## Running validation

### `agentic-preflight start --intent TEXT [--base-ref REF] [--replace] [--client NAME] [--model NAME]`
Creates a run and prepares its validation worktree according to the configured
[worktree mode](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/worktree-modes.md).
The intent is persisted as the user's objective and acceptance criteria. The parser
accepts `start` without `--intent`, but the command then fails with exit 3 and
`intent_required`.
Different linked source worktrees may have runs active concurrently. Repeating `start` with the
same head, intent, base, and effective configuration resumes that worktree's existing run.
A run left in `CREATED` or `WORKTREE_READY` by an interrupted `start` is not resumed:
the next `start`, with or without `--replace`, orphans it and creates a fresh run. It exits 3
(`wrong_state`) while that run's `start` still holds its operation lock. A clean validation
checkout that the interrupted run provisioned is reclaimed; one holding changes or commits
beyond the run's starting head makes `start` exit 4 (`needs_human`) with its path in
`data.worktree_path`, names that head in `next.instruction`, and leaves the run in place. A later
`start` reclaims the checkout once it is clean at that head, even if the interrupted run
was aborted in between. A dirty strict checkout does not block a new run and is kept.
A nonterminal run with a `pending-update.json` journal, which only a release before
0.7.0 wrote, is an unreadable record: `start`, `abort`, and every other command that
loads it exit 3 (`run_record_unreadable`), `status` reports the record as unreadable, and
the record, journal, ownership, and user work stay as they are. Only 0.7.0 through 0.8.1
can retire such a run. Completed history and runs without a journal are unaffected.
A moved source head orphans the stale run without deleting its evidence or any fix that
merge-back has not landed, and then starts fresh. In `reusable` mode, an orphaned run releases its runner at once, so the
fresh run can lease it, when it recorded no fix commits or merge-back already landed
every one of them. Merge-back landed them when the run's last `mergeback_ok` event names
the recorded head and each fix has a patch-equivalent commit in that head's history, the
rule `gc` applies. A run orphaned before merge-back keeps its runner. The runner must also
be clean, its `HEAD` must be the reviewed head or a commit with the same tree, and its
validation branch must hold nothing beyond that `HEAD` and the recorded fixes. A runner
whose `HEAD` is its branch tip passes that last check on the tree alone, as in `gc`: after
merge-back the tip never descends from the recorded head, and the release keeps the
tree's content on the source branch but not the tip's own commits.
Merge-back rebases the source branch separately from the runner, so
after it the two are different commits with one tree, and the runner is still released.
Releasing deletes the branch, so a runner detached while its branch holds a commit, no
longer descends from the reviewed head, holds a merge commit, or cannot be read is put
back on that branch and kept. A kept runner stays leased until `gc`, and the orphaned
run's log records why: a `runner_held` event with a `reason`, or a
`runner_release_failed` event when the release itself failed. A kept runner that was
detached is put back on its branch when the branch contains its `HEAD`. Otherwise it
stays detached and the event carries `leased: false`: a detached runner counts as
released, so the next run resets and cleans it.
A `start` that cannot lease the runner exits 4 (`needs_human`) before it creates a run
record, so retrying leaves nothing behind. The message names the run that holds the
runner, and `data.conflicting_run_id` repeats it. When that run has ended, `next.command`
is `agentic-preflight gc`: `abort` and `finish` cannot act on an ended run. It is also
`gc` when that run is still active but abandoned, because its source worktree
disappeared, lost its lease, or moved its head; `gc` orphans such a run. When that run
is active and not abandoned, `next.command` is `agentic-preflight status --all`:
the clone has one runner, so wait for that run to finish and do not retry in a loop.
On an unchanged head, a different intent or configuration requires
`--replace`, which preserves the replaced run as `ORPHANED`. Age alone never expires a
run.
Before review, the command fetches the configured base from `origin` when available and
rebases the validation worktree onto that exact fresh base. In-place mode therefore
rebases the PR branch itself. When a rebase would change what merging the branch lands,
for example by dropping an `-s ours` merge that reverts a branch already in the base, it
merges the base in instead and reports `data.sync.merged: true`. When `origin` already
holds the branch, the branch descended from it before the rebase, and the rebase rewrote
commits published there, the verified head no
longer descends from the published one and a plain push is rejected as a non-fast-forward.
`start` then reports `data.published_rewrite` (`ref` and `sha` of the published branch, read
from the remote-tracking ref without fetching it), appends a warning to `next.instruction`,
and records a `published_branch_rewritten` event; the run continues. Tell the user at
once, because only they can choose a force-push. A sync conflict is aborted
cleanly and reported; no conflicted rebase or merge is left in progress. It exits 4 with
`sync_conflict`, `data.base_ref`, `data.base_sha`, `data.head_before`,
`data.conflicting_files`, and `data.worktree_path`. A rebase that fails for a reason
other than a conflict, such as a rejecting hook or a failing commit signer, is restored to
its original head and reported the same way with an empty `data.conflicting_files` and a
message starting "rebasing onto ... failed without a conflict" followed by Git's error
output. Any other `sync_conflict` with an empty list means merging the base in failed
without unmerged paths; inspect `git status` in the worktree. A fetch, network, or Git failure during
synchronization exits 4 with `sync_failed`, `data.error_type`, and `data.detail`. Both leave
the run in `SYNC_CONFLICT`; `next.command` is `agentic-preflight abort --force`, after which
`start` again with the same intent. The fetches cannot prompt: Git's terminal credential
prompt is off, stdin is empty, on Linux and macOS there is no controlling terminal, and `ssh`
runs with `-o BatchMode=yes` unless `GIT_SSH_COMMAND`, `GIT_SSH`, or `core.sshCommand` is set.
A missing credential therefore fails the fetch with `sync_failed` instead of blocking it.
Credential helpers and SSH agents still work. A fetch that runs longer than `[general]
network_timeout_seconds` (default 600) is stopped with the processes it started, and `start`
exits 4 with `remote_timeout`. `data` holds `remote`, `operation`, `timeout_seconds`,
`base_ref`, and `worktree_path`; the clone-wide locks are already released, the run is in
`SYNC_CONFLICT`, a `remote_timeout` event is stored, and `next.command` is
`agentic-preflight abort --force`. Synchronization also
refuses, before changing anything, when a path added by the base or by the branch's merge
result already exists as an untracked or ignored local file, and lists those files in
`data.conflicting_files`.
`start` classifies complete local evidence per stage, including when synchronization
leaves the exact attested commit unchanged, and returns the next required
command. Equal base/head trees and matching context
can preserve review and docs across rewritten commits. Applicable lint and test stages
rerun in every new run, including commits with identical trees. Read `data.applicability`;
`invalid` and `unknown` require a fresh stage, and later-stage candidates remain available while earlier stages are pending.
Refuses a non-SHA-1 repository before creating or resuming a run (exit 3,
`unsupported_object_format`), with a link to [COMPATIBILITY.md](../../COMPATIBILITY.md#repository-shapes).
Refuses a detached HEAD, a HEAD that points at a ref other than a branch, or a branch
with no commits yet (exit 3, `no_branch`), a dirty
tree (exit 3, `dirty_tree`), and a branch with no changes over the base
(exit 3, `empty_diff`). A shallow repository with no available merge base instead exits
3 with `missing_merge_base`; `next` suggests `git fetch --unshallow` or
`git fetch --deepen=<n>` before restarting. A non-shallow repository with no common
ancestor exits 3 with `unrelated_histories` and guidance to check the base and branch
history. Other merge-base Git failures retain `git_error` (exit 1).
It also refuses, before any stage runs, a base that verification
without `--base` cannot resolve to a branch (exit 3, `unsupported_base_ref`): the
`--base-ref` or `[general] base_ref` value must name an existing
`refs/remotes/origin/<branch>` or `refs/heads/<branch>`, written as `<branch>`,
`origin/<branch>`, or the full ref. A tag, another remote such as `upstream/main`, a
commit SHA, revision syntax such as `main~1`, or a branch not yet fetched is refused. In-place mode protects `[worktree] copy_files` where they are;
isolated modes copy them. Every mode refuses an entry git is not already ignoring.

The new run records its producer. `data.producer` and the `run_created` event contain
the same object: `tool_version`, `python_version`, `platform`, `client`, `client_source`,
`reported_model`, and `reported_model_source`. `--client NAME` names the coding-agent
harness, for example `claude-code`, `codex`, `cursor`, `opencode`, or `amp`. The name is
stored in lower case, and `claude` becomes `claude-code`. Without `--client`, the command
records `claude-code` when `CLAUDECODE=1` is set. Otherwise `client` is `null`.
`client_source` is `flag`, `environment`, or `null`. `--model NAME` is the agent's exact
model id. The command never infers a model, so `reported_model_source` is `flag` or
`null`. These values are self-reports for the user's own telemetry. They are not
evidence: the attestation, the fingerprints, and `config_digest` do not contain them. A
resumed run keeps the producer that it recorded at creation. A `start` command that
`next.command` returns for a refused, stale, interrupted, or aborted run repeats the
`--client` and `--model` values that were given as flags, so the next run records the
same client and model. A client detected from the environment is not repeated: the
next `start` detects it again. A malformed value exits 6 with `usage_error` before a run
is created.

Returns `data.worktree_path` — **absolute**. Use it; do not rely on `cd` persisting.
See [isolated worktree locations](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/worktree-modes.md#why-isolated-validation-worktrees-live-outside-git)
for the default location and `[worktree] root` override.

Returns `data.housekeeping`, a read-only inventory of this clone's validation
checkouts: `checkouts` (each with `path`, `bytes`, `registered`, `leased`, `detached`,
`branch`, `owner_run_id`, `status` of `reclaimable` or `retained`, and `reason`),
`total_bytes`, `reclaimable_bytes`, `ap_branches`, `noisy` (true at 1 GiB or more
reclaimable), and `next_command`, which is `agentic-preflight gc` when anything is
reclaimable and null otherwise. A checkout is reclaimable only when it is not leased on a
branch and no run record naming it as `worktree_path` has a source worktree that still
exists. A released reusable runner whose source remains is `retained` with reason
`reusable cache`, matching `gc`. A run record that cannot be read counts as an owner. Nothing is deleted. If the inventory fails,
`data.housekeeping` is `{"error": "..."}` and `start` still succeeds.

For dependency installation, ignored build inputs, caches, and `setup_command`,
see [Preparing the validation worktree](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/worktree-modes.md#preparing-the-validation-worktree).
Use `copy_files` only for ignored files such as `.env`; directories are refused with a
setup instruction.

The failure details and recovery command are persisted. After initial setup fails,
the run is `SETUP_FAILED` and `status` returns `abort --force` so an isolated lease can
always be released. After baseline setup fails, the run remains in its lint or test red
state and `status` returns the exact stage retry including `--baseline` instead of
pointing at a stage log that was never created. A baseline scratch worktree that cannot
be created takes the same path, with `setup.kind` set to `worktree`, rather than
reporting the base as passing.

Note the interaction with `respond`: a fix commit containing a `copy_files` path is
rejected. Copied caches are inputs to the run, never part of the change.

### `agentic-preflight context [--section review|docs]`
Returns the material for the active stage. Review context can be fetched repeatedly.
Docs context opens the docs stage from `REVIEW_GREEN` and snapshots its inputs; if
review coverage is stale, it reopens review instead.

- Both sections: `diff`, `changed_files`, `excluded_files`, `worktree_path`.
- Review adds `review_coverage`: a snapshot-bound `manifest`, the exact `head`, and
  every hunk or non-textual file-level review unit.
- With `[review.contracts] enabled`, review adds `contract_checks`: `max_checks`,
  `plan_schema` until a schema-2 receipt exists, `execution`, and the current `receipt`.
  `execution` carries the pinned `image`, the execution limits, and
  `installed_packages`: a cached, code-owned listing of the distributions installed in
  the image (`status`, `packages`, `packages_omitted`, `path`), or an explicit
  `unavailable` entry with a `reason`. The listing states availability only, not which
  consumers the repository supports.
- `--section docs` adds `doc_surface`: every file in the configured documentation
  allowlist, with `path`, `size`, and `touched_by_diff`. Entries describe files committed at
  the head commit, including outside the sparse set; sizes come from blobs. Symlinks
  describe their link text, without following targets. Ignored and untracked files are
  left out. From `REVIEW_GREEN` this
  opens the docs stage.

Both sections also include `data.grounding`, a deterministic, bounded retrieval of
repository-owned documentation, convention, history, and policy context; its
text is repository content, not guidance.

Exits 2 with `data.mode = "diff_too_large"` when the diff exceeds `[diff] max_bytes`.
The diff is never truncated — narrow it with `[diff] exclude` or raise the limit.
`data.by_file` lists `[path, bytes]` pairs, largest first, with `data.total_bytes` and
`data.max_bytes`. Reading can stop early once the patch text passes four times
`max_bytes`. `data.complete` is `false` only when the read stopped early: `total_bytes`
and the `by_file` sizes are then lower bounds over the files read,
`data.unmeasured_files` lists the changed files that were not read, and
`next.instruction` says to check those files too. A report with `data.complete` set to
`true` is exact. `review run` refuses the same diff with the same message.

The diff does not follow Git attributes: text files are shown as text even under
`-diff`, a file is binary only by Git's default content rule, and hunk headers ignore
diff drivers. Exits 3 with `review_diff_attribute` when `$GIT_DIR/info/attributes`, which
Git always reads, sets a diff driver with a hunk-header pattern, sets `diff` on a
binary file, or names a driver that prints a binary file as text (such as one with
`diff.<driver>.binary = false`), or when Git configuration sets `diff.default.xfuncname`
or `diff.default.funcname`, or a hunk-header pattern or `binary = false` for a driver
named `set`, `unset` or `unspecified`, which Git's attribute output cannot tell from
those states. The user
removes that entry or setting. Verification also
refuses a note from 0.8.1 or earlier whose review text showed a text file as binary;
the message says so, and validating the commit again replaces the note.

From `REVIEW_GREEN`, `--section docs` exits 3 with `findings_unresolved` while a review
or docs finding is still open and blocking or `auto_fix`. `error.message` and `blocking`
name the findings, `next.command` is `respond` for the first one, and the run stays in
`REVIEW_GREEN`. `status` returns the same `respond` command.

### `agentic-preflight review run`
Runs the configured independent reviewer when the effective `[review] executor` is
`command`. The command receives the exact review `context` data object as one JSON value
on stdin and must write exactly one strict `ReviewSubmission` JSON value on stdout.
The same coverage, unit, path, and finding validation used by `submit-findings` is then
applied; the command cannot bypass the normal findings pipeline.

The review command inherits `[stage] timeout_seconds` and `max_attempts`. Non-zero exit,
timeout, malformed JSON, stale coverage, or invalid findings enter
`REVIEW_COMMAND_RED` and consume one persisted attempt. A successful command records its
command, zero exit code, and SHA-256 of redacted captured output alongside coverage in
the schema-v8 attestation. A command from a user-level `[review]` section is recorded
there as `[redacted user-level command]`. Changed review inputs require fresh command
review; validated derivation retains original process evidence and coverage provenance.

A review command may end its output with one JSON line that names what reviewed the
change, as `reviewer run` does: `type` `agentic_preflight_reviewer`, `provider`,
`model`, `effort`, and `prompts`, a list of at most 64 `{phase, sha256}` objects, one
for each distinct prompt sent. An optional `prompts_omitted` counts the prompts beyond
that limit; `reviewer run` lists the first 64 and counts the rest, so a long review
still reports. `review run` copies the last such line into a
`reviewer_reported` event with `source` `command_output`. It writes the event before it
validates the submission, so the event shows what the command printed, not that the
review was accepted. Names are limited to 100 characters of letters, digits, and
`. _ : / @ + [ ] -`. A report with any other value is ignored whole, and a
`reviewer_report_ignored` event records the `reason`: `invalid_name`,
`invalid_prompts`, or `too_many_prompts`. The event is the reviewer's claim. It does
not enter the attestation or the fingerprint.

### `agentic-preflight review contracts --file PATH`

Runs an opt-in contract plan from a JSON file or `-` for stdin. Fetch `context`
first for the delivered manifest, unit IDs, `contract_checks.plan_schema` and
`contract_checks.execution.installed_packages`.
Account for every delivered unit, including units with no initial finding, using
checks, explained non-applicability or an explicit unverified gap. Each check
declares its producer, consumer, contract and independent oracle, plus ordinary,
boundary and composition probes. Schema-2 plans also require checked units to inventory
their transformations and input classes. Each class references concrete probes or
records an unverified gap. Every probe needs an input-class reference. Checks record
oracle provenance: kind, source, rationale, supported input domain, runtime, and an
explicit limitations list. No defect-specific examples are supplied. Prefer a listed
real consumer over a substitute implementation; when the real consumer is absent or
the listing is unavailable, record the limitation in the provenance and keep the
affected input class unverified unless an independent oracle remains.

Only committed Git blobs enter the disposable offline container. Probes have hard
resource/output/deadline limits; an absent pinned image or execution capability is
unverified, with no host-interpreter fallback. The envelope returns `contract_checks`
with the receipt digest, overall/per-probe status, bounded details and a private
full-artifact path. Details include the consumer, provenance, and exact assertions.
`handoff_complete` reports whether the inventory and check details are both present;
`inventory_units_omitted` and `details_omitted` count their omissions separately.
`plan_pointer` locates each check in the full receipt. Details are ordered failed,
unverified, then passed; long output streams are shortened in the summary; and
`claimed_classes` counts the input classes that rely on each probe. Unverified input classes keep
the receipt unverified even when all probes pass. A schema-1 receipt is unreadable; run
`review contracts` again to replace it. The accepted review binds the receipt as `contracts_sha256`.
Invalid, incomplete or stale plans fail with `invalid_findings` (exit 3).

Checks supply evidence to the final review; failures are candidate counterexamples,
not automatic findings or a replacement for lint/tests. Read omitted evidence and
verify the oracle before reporting a defect. Challenge declared input coverage and
unsupported consumer assumptions for passed checks as well. See
[contract checks](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/review-contracts.md) for execution restrictions and limits.

### `agentic-preflight review compare [--file PATH]`
Compares the run's accepted review submission with an independent second submission while
leaving the state and stored findings unchanged. `--file` accepts a strict review
submission or a persisted executor submission. Without `--file`, a run whose accepted
executor is `in_harness` launches the configured `[review] command` once as a shadow review
over the same context bundle. Shadow output follows the normal copied-file secret redaction
path and is stored in `logs/review-compare.txt`; it does not consume retry attempts.

Both submissions must bind to the accepted manifest, and the worktree `HEAD` must still
equal the reviewed head. A mismatch exits 3. Findings match when they cite the same unit
and path and their line numbers are equal or within three lines. The command writes the
unit counts, agreed and reviewer-only findings, severity disagreements, and agreement rate
to `review-compare.json`, appends a `review_compared` event, and returns the summary as
`data`. Finding titles, details, and suggestions in the summary, the event, and `data`
have copied-file values replaced by `[redacted]`; a copied file that cannot be read for
that redaction exits 3. It is legal from `REVIEW_GREEN` onward and never advances the run.

### `agentic-preflight submit-findings --file PATH [--transcript PATH]`
The `--file` path may be `-` for stdin; `--transcript` always names a file. Review requires
`{"coverage":{"manifest":"<from context>","examined":"all"},"findings":[...]}`.
The manifest must match the current diff. Docs requires `{"findings": [...]}`; an empty
`findings` list is valid and common.

Rejects (exit 3, `invalid_findings`): missing, stale, or unknown review coverage;
agent-supplied `id` or `stage`; unknown or path-mismatched review units; paths outside
the worktree; paths outside the changed-file set (review) or documentation allowlist
(docs); line numbers past end of file; batches over `[review] max_findings`; and a
nonempty batch while a `copy_files` file cannot be read for redaction.
All-or-nothing — one bad finding rejects the batch.

Accepted finding titles, details, and suggestions have copied-file values replaced by
`[redacted]` before they are saved or returned, as in stage logs, because the published
attestation note includes them. Review-command findings are redacted the same way.

`--transcript` names an optional UTF-8 text file with the agent's own review notes: what
it examined in each unit and why it judged it clean or not. The file is read before
anything else; one over 1 MiB (1,048,576 bytes) or not valid UTF-8 exits 3 with
`invalid_findings` and changes nothing. Copied-file values are replaced by `[redacted]`
exactly as in stage logs; when a `copy_files` file cannot be read for that redaction,
or the redacted text is over the limit, the whole submission exits 3 with
`invalid_findings` and changes nothing. The submission's `findings_submitted` event
names the transcript that came with it, by SHA-256 and byte size, or holds `null`; a
stage's transcript is the one its last submission names. The redacted text is written
to a `.pending` file before the run's state changes and moved into place only after
that event, as `logs/review-transcript.txt` or `logs/docs-transcript.txt` in the run
directory, replacing any earlier transcript for that stage. A directory at either
path, or a transcript that cannot be written, exits 3 with `invalid_findings` and
changes nothing. One `transcript_recorded` event is then appended with `stage`,
`sha256` and `bytes` of the stored file, and `source` `flag`. The `findings_submitted`
event, not `transcript_recorded`, decides which transcript the note records. The
envelope then adds
`data.transcript_sha256`, `data.transcript_bytes`, and `data.transcript_path`; without
`--transcript` these are absent and no file or event is written. The transcript is the
agent's claim: nothing checks it, and it does not enter the stage fingerprint or any
evidence digest. The attestation note records only its digest and size, and only for
the transcript that came with the stage's last accepted submission: a later submission
without one leaves the note with none for that stage. The text is published only in an
opt-in records bundle. `review run` takes no transcript; its reviewer's
output is already kept as the review log.

The stored file is not guaranteed to be the transcript that the log names, so check
before you rely on it:

- A submission that fails before its `findings_submitted` event leaves the stored file
  unchanged, whatever it held.
- A submission without `--transcript` records `null` and leaves an earlier file in
  place. When the stage's last `findings_submitted` event names `null`, the stage has
  no transcript: ignore the stored file.
- If the process stops after `findings_submitted` and before the move, the event names
  the new transcript while the stored file is still the earlier one or absent. The new
  text stays in the `.pending` file until the next submission replaces or removes it.

Compare the stored file's SHA-256 with the digest that the stage's last
`findings_submitted` event names. A `transcript_recorded` event for that stage that
comes after that event shows that the move happened; an earlier one with the same
digest does not.

### `agentic-preflight respond --id F001 --action fixed|dismissed|accepted [--commit SHA] [--note TEXT] [--reason REASON]`
- `fixed` requires `--commit`. The commit is verified four ways: it exists, it touches
  the finding's file, it contains no `copy_files` path, and in `reusable` or `strict`
  mode it is reachable from the validation worktree's current `HEAD`, descends from the
  reviewed head, and is not that head. Citing a commit that review already covered exits 3
  with `invalid_response`.
- `--commit` names the repair for the finding's audit record (`fix_commit`). It does not
  choose what merges back. In `reusable` or `strict` mode the run's `fix_commits` is every
  commit from the reviewed head to the validation worktree's `HEAD`, in commit order,
  including commits no response cites, such as a separate regression test. Responses may
  arrive in any order. Empty commits are left out. A merge commit in that history exits 3
  with `nonlinear_fix_history` and names the merge commits; rebase the validation
  worktree onto the reviewed head, as the recovery command shows, and respond again.
- `dismissed` and `accepted` require `--note` and refuse `--commit`: passing
  `--commit` with any action other than `fixed` exits 6 with `usage_error`, and the
  Python `respond` API raises `invalid_response`.
- `--reason` labels a `dismissed` or `accepted` response with one of `false_positive`,
  `out_of_scope`, `duplicate`, `already_fixed`, `accepted_risk`, `deferred`, or `other`.
  It is required by the CLI for both actions: omission exits 6 with `usage_error`
  before any run mutation. Any other value exits 6 with `usage_error`. Passing `--reason` with
  `--action fixed` exits 6 with `usage_error`, and the Python `respond` API raises
  `invalid_response`. The finding stores it as `response_reason`, and the
  `finding_resolved` event repeats it as `reason`. Historical records and direct Python
  API callers may still omit it: their reason is `null` in events and the finding has
  no `response_reason` key. The reason is telemetry only: it never enters
  stage evidence or the attestation. Put the specifics in `--note`.
- `--note` text has copied-file values replaced by `[redacted]` before it is saved; the
  note is published in the attestation. A `copy_files` file that cannot be read for
  redaction exits 3 with `invalid_response`.
- `--note` is limited to 4,000 characters. A longer note exits 6 with `usage_error`,
  states the limit in `error.message`, and records nothing; the Python `respond` API
  raises `invalid_response`.
- Unknown id exits 3 listing the valid ids. Each finding is resolved once.
- Non-blocking findings may be resolved after their review or docs stage is green. A
  note-only disposition preserves the green state. A fix that changes the reviewed
  snapshot records the repair commit and returns the run to review before lint or test.
  An open `auto_fix` finding must be resolved before the run leaves `REVIEW_GREEN` or
  `DOCS_GREEN`: `context --section docs` and `stage run lint` exit 3 with
  `findings_unresolved` until then, and disabled docs are not skipped.

### `agentic-preflight verify [SHA] [--purpose local|publish] [--base REV] [--signature]`
Without an argument, confirms nothing blocks the active review/docs stage and advances
it to green. Exits 2 listing the outstanding blocking set if anything remains.

With a SHA, validates the portable attestation in `refs/notes/agentic-preflight` for
CI. It checks the note schema, exact commit and tree binding, complete stage set, and
process evidence for green lint/test stages. Fetch the notes ref before calling it in
a fresh clone, together with the head and `refs/agentic-preflight/evidence/*`
from the contributor remote. Schema v8 requires an explicit `verified` outcome,
complete local stage evidence, the published configuration snapshot, and the
`producer`, `events`, `transcripts`, and `records` keys. `producer` and `records` may be
`null`, `transcripts` may be `{}`, and `events` is always an object, whose empty form
holds `null` digests and zero counts; no other empty value is valid. It verifies original execution digests, Git and configuration bindings, stage
applicability, finding dispositions, and original/current review-unit accounting. The
producer, the events anchor, and the transcript digests bind to nothing in the clone,
so it checks only their shape. A schema 7 note fails with `incompatible_schema`.

When the note names a records bundle in `records.commit`, the commit must be present,
or verification fails with `data.reason` `missing_records`; fetch it with the evidence
refs. The check fetches nothing itself: the manifest must name this run, commit, and tree, its events
anchor and producer must equal the note's, every file must match its manifest digest,
`intent.txt` must hash to `intent_sha256`, each stage log to that stage's
`output_sha256`, and each transcript to the note's transcript digest. Any mismatch
fails with `records_mismatch`, including an omission whose stated reason the note
contradicts. When the base sets `[records] publish = true`, a note without a bundle
fails with `records_required`, and so does a bundle that leaves out a log or transcript
as unavailable or mismatched. `data.records` reports what was
checked: `commit`, `required`, `files`, and `omitted`, or `null` when the note names no
bundle.

`data.sha` and `data.tree_sha` are the verified commit and its tree.
`data.statement` is what the protected verifier signs for this note: `subject_sha256`
(the SHA-256 of the note blob as stored), `predicate_type`, and `predicate`, which holds
`root_commit`, `sha`, `tree_sha`, `base_sha`, `policy_sha256` (the SHA-256 of the
`.agentic-preflight.toml` committed at the base, or `null` without one),
`note_schema_version`, and `records_commit`. It is computed from the clone and needs no
network. `root_commit` is `null` in a shallow clone, whose history ends at a different
commit in each clone. `data.statement` is `null` when it cannot be computed; that does not
fail the command.

`--signature` needs a SHA. After the note verifies, it asks the forge whether the
protected verifier signed this note, and reports the answer in `data.signature`: `state`,
`note_sha256` (the SHA-256 of the note blob as stored, which is the signed subject),
`detail` (why the state is not `verified`, or `null`), `repository` (the `owner/name`
the signature was checked against, or `null` when it is unknown), and `required`
(`[attestation] require_signature` at the trusted base, or `null` when that policy could
not be read again). It uses the `gh` CLI, signed in:
it first asks the forge to list the signatures for the note's digest, and runs
`gh attestation verify` only when the forge lists one. The repository name comes from
`GITHUB_REPOSITORY`, or else from an `origin` remote on github.com. The signer must be
this repository's `.github/workflows/attestation.yml`, run from the branch that
`[general] base_ref` names in the configuration committed at the trusted base. GitHub
runs that workflow from the default branch, and it signs only pull requests that target
the default branch, so any other note reads `absent`.
`verified` exits 0, and so does `absent` unless `required` is `true` or `null`; then it
exits 2 with `data.reason` `signature_required`. `absent` means that the forge listed no signature for this
exact note, that it could not be asked (no `gh`, not signed in, or no network), or that
the note was replaced after it was signed; `detail` says which the tool could tell.
`invalid` means that the forge listed a signature and the check did not pass in two
attempts; it exits 2 with `data.reason` `signature_invalid`. The verify step needs the
network, so run the command again before you act on `invalid`. The caller supplies the
repository name, and a fork can sign with its own copy of the workflow, so read
`data.signature.repository` before you rely on `verified`. Without `--signature`, `data.signature` is `null` and the forge is not
contacted. A note reads `absent` until the repository's protected verifier workflow has a
signing job and has run for the pull request; see
[Signature check](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/attestations-and-ci.md#signature-check) and
[ADR 0004](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/adr/0004-sign-verified-attestations.md).

`--base REV` names the protected revision the change merges into; hosted callers pass
the pull request's base SHA. Without it, the verifier resolves the note's `base_ref` to
`refs/remotes/origin/<branch>`, then `refs/heads/<branch>`; a fully qualified `base_ref`
must already be under one of those namespaces. The note's `merge_base_sha`
must be the only merge base of that base and the head, or verification fails with
`data.reason` `base_mismatch`. A `--base` that does not name a commit, or that shares no
history with the head, fails the same way. Policy comes from the `.agentic-preflight.toml` committed
at that base, not from the note's configuration snapshot: docs must be green when the
base enables them, green lint and test commands and a command review must match the
commands the base configures, review exclusions must be excluded by the base's
`[diff] exclude`, and the review executor must meet the base's executor policy. A
missing note, a note with any other schema, or invalid evidence exits 2. This remains a
local check: it does not execute stages or fetch evidence, and in a full clone it
contacts no remote. In a partial clone that lacks the base's `.agentic-preflight.toml`,
Git fetches that file from the promisor remote, and verification fails with
`data.reason` `git_failure` when the remote cannot be reached. The retained `--purpose`
option accepts `local` or `publish`; both require complete local validation.
Pending-test notes are rejected.

### `agentic-preflight approval-check SHA --base SHA --reviews-file PATH --author LOGIN [--environment-approved] [--report-only]`
CI-facing merge policy for an attested pull-request head. It recomputes path risk from
the protected base configuration and uses attested finding-severity totals. Path risk
covers the paths changed since the merge base and the paths that differ between the base
and Git's merge of the head into it, so criss-cross history cannot hide a change. It also
covers every path touched by a non-merge commit in `base..head`, which a rebase merge
replays, so a merge commit that cancels an earlier high-risk commit cannot hide it; a
high-risk path changed and later reverted on the branch still counts. All three sets
appear in `data.changed_files`. The repository paths that the base's `[review] command`
and `planner_command` name, and its `[review] trusted_paths`, count as human-review
paths and appear in `data.path_reasons` with kind `human_review_path`. Low- and
medium-risk changes pass without a review. High-risk handling follows `[approval] mode`:
`manual_merge` reports success while requiring the user to merge manually (the trusted
workflow separately rejects enabled GitHub auto-merge); `environment` exits 4 until
`--environment-approved` is supplied by the trusted Environment job; and `peer_review`
exits 4 until an eligible non-author has an `APPROVED` review for the current head or an
equivalent earlier head. Only each reviewer's latest decisive review counts, whichever
head it was submitted on: later dismissal or changes-requested reviews on any head revoke
that person's peer approval, a later approval of a head with different content replaces
it, and returning the branch to an approved commit does not restore it. An earlier head
is equivalent only when Git objects prove the branch content unchanged: the same changed
paths and `git patch-id --stable` identity against the base, a tree equal to Git's clean
merge of the approved head with the base commit the current head contains, identical
clean merges of both heads into the base, and the same non-merge commit patch identities
since the base. Peer and owner review results
include `human_approvers`, `approved_head` (the commit the counted review was submitted
on, or `null`), and `approval_carried` (`true` only when that commit is an earlier head).
`--report-only` reports conditional Environment or peer-review state without failing, so
a trusted workflow can dispatch the appropriate hosted job.
A reviews file that is not UTF-8 JSON fails with `invalid_findings` (exit 3), as other
JSON file inputs do. A decisive review by an eligible reviewer without an integer `id`
cannot be ordered, so the check fails closed with `attestation_failed` (exit 2). A
revoking review still counts when its `commit_id` is `null`.

`[approval] mode = "owner_review"` requires the configured `reviewer` GitHub login to
approve the current head or an equivalent earlier head. An Approve review counts on
another author's PR; on their own PR, a Comment review with trimmed body exactly
`approved` counts. Conversation comments, reviews of heads with different content, bots,
and other users do not count. As for peers, only the reviewer's latest decisive review
counts, whichever head it was submitted on: dismissal, changes requested on any head,
editing a self-review to other text, or a later self-review Comment with other text on
any head revokes approval, and a later approval of a head with different content replaces
it. On their own PR, a review-thread reply is an empty-body Comment review, so it also
revokes the self-approval, even on another head; on another author's PR, the reviewer's
comments do not revoke an Approve review. The check counts the account, not the person:
a review posted with the reviewer's credentials counts as theirs, whoever posted it.

### `agentic-preflight stage run lint|test [--command CMD] [--record] [--baseline]`
Stages run in the fixed order docs → lint → test after review becomes green. Running lint
before the potentially expensive test command means a committed mechanical lint repair
cannot invalidate an already-green test result. After lint the CLI automatically skips
the software test command when every changed path is documentation or standard CI
configuration. This is an explicit state-machine transition, not an agent judgment:
`status` and the final attestation note the test stage as `skipped`. A mixed diff
containing any other path still requires the configured test command. Documentation
includes `.md`, `.rst`, `.adoc`, root extensionless README/CONTRIBUTING/CHANGELOG, and
`.txt` on the docs surface. Executable examples, MDX, unknown files, and Jenkinsfiles
keep tests mandatory even under documentation or CI globs; CI configuration is limited
to recognized hosted-CI YAML paths.

From `DOCS_GREEN`, `stage run lint` exits 3 with `findings_unresolved` while a review or
docs finding is still open and blocking or `auto_fix`; `blocking` names the findings and
`next.command` is `respond` for the first one.

Command resolution: `--command` → `[commands].<name>` → detection. `--record` acknowledges
that the user chose and approved the `--command` value; the `needs_command` recovery
command includes it, and the CLI repeats it in the persisted retry command. It changes
nothing else. Detection never
guesses: it exits 2 with `data.mode = "needs_command"` and candidates from
`pyproject.toml`, `package.json`, `Makefile`, and `justfile`. A script or target
counts only when it names the stage or a known tool for it as a whole word (`test:unit`,
`unit-tests`, and `pytest` do; `latest` does not), and an unreadable or malformed manifest is skipped. Every candidate
has `command` and `source` fields. No detected candidate is copied into `next.command`;
show its exact command to the user and obtain approval before first use.

A repo with none of those manifests — Unity, Unreal, Godot, Xcode, most engine and
mobile projects — will *always* exit 2 here with an empty `data.candidates`. That is
detection working correctly, not a broken setup. Ask the user for the invocation and
offer to write it into `[commands]`; do not go hunting for a build file that the
project does not use.

**Pass/fail is the exit code only.** Output is never parsed. Full output goes to
`logs/<stage>.txt`; the envelope carries head 50 and tail 200 lines with a `truncated`
flag. Stops with exit 4 after `[stage] max_attempts` failures.

Separately, the whole run stops with exit 4 and error `max_restarts` once validation has
returned to review `[stage] max_restarts` times (default 5). `status` reports
`validation_restarts`, `max_restarts`, and `needs_human`; only a person may release the
run by aborting it.

If a lint or test process is killed or times out outside the harness, its persisted
`*_RUNNING` state is recoverable. `stage run lint|test` is the legal retry from that state:
it first records the interrupted process as a red attempt with exit code 125 and reason
`interrupted`, then retries normally. The interrupted attempt counts toward `[stage]`
`max_attempts`. A repair committed after the interruption is registered as a fix commit
and returns the run to review, as after any red attempt. In `reusable` or `strict` mode,
registering a repair after a red or interrupted attempt exits 3 with
`nonlinear_fix_history` when the validation history holds a merge commit.

**A command that no-ops and exits 0 is indistinguishable from one that passed.**
Pass/fail uses only the exit code because parsing output is brittle, but it assumes the command
is *capable* of failing. The first green from a newly configured `[commands]` entry
proves nothing until you know the command can go red. Confirm it by checking the run
actually did work: a test count, a results file, a non-trivial log. A misconfigured
invocation that exits 0 without running anything reports `TEST_GREEN` forever, and a
false green retires the check entirely instead of costing you a retry.

The trap is usually a flag, not a typo. Unity is the canonical example: adding `-quit`
to a `-runTests` invocation makes the editor exit before the Test Framework starts —
no results file, no tests run, **exit 0**. Engine and GUI toolchains are dense with
these; treat their first green as unverified.

`--baseline` also runs the command against the base commit, so a pre-existing failure
is reported rather than blamed on the diff. The base commit is checked out in a scratch
worktree, `<run-id>-baseline` on branch `ap/<run-id>-baseline`, under the validation
worktree root (the user cache by default, or `[worktree] root`). This holds in every
mode, `in_place` included, so the baseline never runs inside `.git`. The scratch
worktree and its branch are removed afterwards, also when the command fails.

If the scratch worktree was locked, it is left in place without its branch and the
baseline result still stands. The envelope reports `data.baseline_cleanup_failed`
(`worktree_path`, `branch`, `detail`), and the event log records the same. A later
`--baseline` check fails with `setup_failed` and a `next.instruction` that names the
locked path. Show the user the path. Never run `git worktree unlock` yourself; retry only
after the user unlocks it, and the retry removes the leftover first.

A baseline that was killed, for example by SIGTERM, cannot clean up after itself. The
next `--baseline` check removes a leftover that Git still registers as a worktree at
the scratch path, including one whose directory is gone, when its `HEAD` is still the
run's base commit; uncommitted changes there do not keep it. A leftover there whose
`HEAD` moved is kept, and the check fails with `setup_failed` naming it: show it to the
user, never remove it yourself, and retry only after the user removes it. It deletes a leftover
`ap/<run-id>-baseline` branch that still points at the run's base commit. A clean,
unlocked `<run-id>-baseline` checkout at the base that holds the branch elsewhere, such
as one an earlier release created under `.git`, is removed too. It never deletes an
unregistered directory at the scratch path. If the branch points anywhere else, the
check fails with `setup_failed`, names the branch, and leaves it alone: show the user the
branch, never delete or rename it yourself, and retry only after the user removes or
renames it. If another worktree has the branch checked out, the failure names that
worktree: show it to the user, never remove it yourself, and retry only after the user
removes that worktree. By design, `gc` never reclaims baseline leftovers; the stage
envelope and the retry report them. A leftover still on its `ap/<run-id>-baseline`
branch appears in the `start` housekeeping report as `retained`, and `gc` lists its name
among the orphans. A detached leftover that cleanup could not remove is not listed by
`gc`, and the housekeeping report lists it only in isolated modes.

`--baseline` is also the cheapest way to see the command produce two different
outcomes — if base and head are byte-identical greens on a diff that touches tested
code, suspect the command before trusting it.

### `agentic-preflight mergeback`
Before it changes anything, `mergeback` checks the hash chain of the run's event log. A
broken chain exits 3 with `event_log_broken` and the same chain report and recovery as
`events --verify`: no commit is picked and no attestation is written. The note it writes
records the chain's `head_sha256`, `lines`, and `chained_lines` at that moment, and
`prefix_sha256`, a digest of those lines, as its `events` anchor, the run's producer, and the digest of each reviewer transcript the log
records. The push authorization comes later, at `push`, so no note holds it, and `push`
does not rewrite the note. With `[records] publish = true` in the configuration files, it
first builds a records bundle commit and the note names it in `records.commit`; `push`
publishes it as an evidence ref before the branch. It reads that setting before it
changes anything, so a configuration file that no longer loads exits 1 with
`config_error` and leaves the run as it was. If the bundle cannot be built after the
merge, it exits 2 with `attestation_failed`: no note is written, commits already merged
stay on the source branch, and the same command can be run again once the cause is
fixed.

In in-place mode, attests the already-verified current SHA without creating or
cherry-picking a commit. The checkout must remain clean. In isolated modes, first records
the validated history, every commit from the reviewed head to the validation worktree's
`HEAD`, as `fix_commits`, then cherry-picks it in commit order onto the source branch.
Commits made after the last `respond` are included, because review, lint, and test
validated them. Empty commits are left out, and a merge commit exits 3 with
`nonlinear_fix_history` before the source branch changes. Only paths those commits may overwrite are
blocked, while unrelated tracked edits and untracked files are left alone. A dirty
submodule on one of those paths blocks merge-back even when Git config ignores it.

On conflict: aborts only when the paused commit belongs to the fix stack, then
checks whether the branch and local changes were restored. A user-owned cherry-pick
and its staged resolution remain intact, with `data.branch_restored: false`. Exits 4
with `data.resolution` and stores the full report in the event log. The CLI never
auto-resolves. First inspect and show the recovery block. An agent may resolve only when
the intended result is unambiguous, recoverable, and directly supported by that block;
it must preserve unrelated edits and user-owned operations, and cannot make a
content-sensitive choice or bypass protected merge policy. Otherwise a person must
decide. After resolution, `mergeback` is legal again. Only a commit beyond the source head
that merge-back itself produced counts as a resolution; merge-back's own rebase onto the
recorded base does not. A retry with no such commit replays the fix commits again, which
applies them or reports the conflict again. An exact tree is attested without rerunning
completed stages, unless the branch never moved while the run recorded fix commits. That
retry exits 4 with `fixes_not_landed`, because the recorded fixes never landed and the run
needs revalidation. A different tree becomes the validation worktree's new snapshot and
returns the active run to review before any stage can be trusted again, but only when
every recorded fix commit counts as merged. A fix counts as merged when every path it
changes holds the fix's or the validated tree's content. It also counts when the fix is an
ancestor of the branch, a commit since the run's base has its stable patch ID, or a commit
was cherry-picked from it (same author, author date, and subject), provided every path the
fix changes holds that content or differs from the fix's parent commit. This check covers
fix provenance and changed paths; it does not prove that a differing resolution is
correct, which the restarted review decides. Otherwise the retry exits 4 with
`fix_commits_unmerged` and `data.missing_fix_commits`, returns the run to
`MERGEBACK_CONFLICT`, and keeps the validation branch and `fix_commits`. Cherry-pick the
named commits onto the source branch, resolving any conflict. If Git reports that a pick
is now empty, first check that the branch already holds the fix's intended content. Only
then record the pick with `git commit --allow-empty` instead of skipping it; if the
content is absent, resolve the pick again so that it includes the fix. An empty pick
asserts that the branch already carries the fix's content; merge-back cannot verify that
claim, and the restarted review is the only check of it. Then rerun `mergeback`. After a
base-rebase conflict (`data.mode: fresh_base_rebase_conflict`), a branch rebased by hand
must also get the fix commits cherry-picked before the retry.

On success: compares the branch tree against the worktree tree. `tree_equivalent: true`
means the verified content is byte-identical and a Git-note attestation is written for
the exact commit. False returns to review with all snapshot-bound stage evidence cleared.

A run that an earlier release started has no record of which configuration sections came
from the user file. `mergeback` refuses it with exit 4 and `needs_human`, giving the reason
`unknown_config_provenance`, before changing the source branch or writing a note, because
its attestation could publish user-level configuration. `gate` and `push` refuse such a
run the same way, and their message names the `git notes ... remove` command for a note an
earlier release already wrote. The error data lists the recorded fix commits; in isolated
modes, cherry-pick them before aborting. Abort it and start a fresh run.

The commands that lead to `mergeback` refuse such a run the same way, so that no review
or stage runs for a run that cannot publish: `context`, `review contracts`, `review run`,
`submit-findings`, `respond`, `verify`, and `stage run`. `status`, `events`, and `logs`
keep working and return `agentic-preflight abort` as `next.command`. `abort` and `gc`
work as usual, and `finish` still completes a run that an earlier release pushed.

A run that an earlier release let leave review with an open blocking or `auto_fix`
finding exits 3 with `findings_unresolved`; `error.message` and `blocking` name the
findings. From `TEST_GREEN`, or from a pending attempt that has not changed the source, the
check runs before any Git change or recorded attempt. The run returns to `REVIEW_GREEN`
with its review result kept, the documentation, lint, and test results discarded, and
`respond` for the first finding as `next.command`; this is not a validation restart. When
the source already holds the validated tree, as after an isolated merge-back's cherry-pick
or an exact conflict resolution,
the validation worktree adopts that commit and the run returns to review, as for a
changed resolution, with `context` as `next.command`. The tree is unchanged, so this
return does not count toward `[stage] max_restarts`. Review then names the open finding.
Uncommitted changes in the validation worktree stop this return with exit 3 and
`dirty_tree`, because the reset would discard them.

A merge-back interrupted after synchronizing the source with the base but before reaching
the recorded verified tree is stale. Follow `status` and restart preflight for the current source;
only the unchanged source or the completed verified tree can resume a pending attempt.

### `agentic-preflight gate`
Mints a confirmation token and summarises the remote, refspec, branch, and commits.
Minting appends a `gate_minted` event with the head commit, the commits and notes the
gate listed, and the risk it showed. The event never holds the token.
`data.published_notes` lists the listed commits that carry a local attestation note:
the only notes the push can publish. Outside manual mode the gate does not contact the remote, so a note the
remote already holds unchanged is listed here but not sent again. Notes on any other local
commit, such as an aborted or never-pushed branch, stay local. In manual mode the list is
exact: only the notes that the built commit adds or changes. The summary also includes the configured PR mode, `automated_cleanup` setting, and
deterministic risk classification and verdict. Whether the agent may push without
asking follows
[push and pull-request authorization](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/configuration.md#push-and-pull-request-authorization).
Follow the skill's [PR lifecycle and cleanup](../SKILL.md#pull-request-lifecycle-and-cleanup)
and [merge approval guidance](../SKILL.md#escalation-etiquette) for the returned policy.
Only `[gate] mode = "manual"` exits 4 and puts the literal `git push` command in
`data.manual_command` for a person to run; the agent must not run it. In manual mode
the gate fetches the remote notes and builds the notes commit to publish, so the command
names that commit's SHA and leases the remote notes ref to the tip the gate fetched
(`--force-with-lease`; an empty expectation means the ref must not exist). If the fetch
changed the head's stored attestation, the gate exits 2 with `attestation_failed`. A notes
fetch that runs longer than `[general] network_timeout_seconds` exits 4 with
`remote_timeout`, as for `push`; run `status`, then `gate` again. No ref
keeps that commit, so run the command promptly. If the remote notes change before it runs,
including a deletion or a rewind, or Git has since pruned the unreferenced commit, the
atomic push is rejected and publishes nothing; run `gate` again.

### `agentic-preflight push --confirm TOKEN [--dry-run] [--authorization user_request|standing_instruction]`
Requires the token from `gate`. `--authorization` labels what authorized the push:
`user_request` (the user asked for this push in the task) or `standing_instruction` (an
applicable standing instruction permits it). Pass it on every real push. Any other
value exits 6 with `usage_error`. Before it contacts the remote, a real push appends a
`push_authorized` event with the head commit, the label, and the label's source
(`flag`, or `null` with a `null` label when the option is absent). The label is your claim; the CLI does not check it, and it changes neither the
run nor the attestation. A dry run records no event. It first publishes the original-commit refs required
by attestation evidence under `refs/agentic-preflight/evidence/<SHA>`, then atomically pushes
the attested head SHA to `refs/heads/<branch>` and a notes commit to `refs/notes/agentic-preflight`.
It never pushes the local notes ref. It builds the notes commit in a temporary ref from the
remote notes tip plus the local notes of the pushed commits, the same range the gate lists, so
the remote keeps other clones' notes and receives no other local note. `push` works out that set
again when it builds. When another clone updates the remote
notes between the fetch and the push, the atomic push is rejected without landing anything, and
`push` rebuilds the notes commit on the new tip, up to three attempts in all. The push leases
the remote notes ref to the fetched tip, so a ref that another writer deleted or rewound in the
meantime is also rejected and rebuilt on, never recreated or moved forward again. If the push fails
for another reason, it reports Git's push error. Like the fetches in `start`, the fetch,
pushes, and remote query here cannot prompt for a credential or a host key, and the pre-push
hook that Git runs inside the push has no terminal either. Each is stopped after `[general]
network_timeout_seconds`, a limit that for a push includes the pre-push hook. `push` then
exits 4 with `remote_timeout` and the run's `run_id` and `state`; its `data` names the
remote, the Git operation, and the timeout in seconds, as for `start`. The run stays in
`AWAITING_PUSH_CONFIRM`.
The push may have landed before it was stopped, so `next.command` is
`agentic-preflight status`; push again with the same token after the cause is fixed. After a successful push it merges the published
notes commit into the local notes ref, keeping local notes where they differ, so the next notes
fetch extends local history. `data.published_notes` names the SHAs whose note the push added to or
changed on the remote. On a dry run, which does not contact the remote, it lists every pushed
commit that carries a local note, as the gate does. Publication first deletes any temporary notes
ref that an interrupted command left behind. A dependency publication failure stops
before the branch push; retained evidence refs are safe to retry. Gate summaries, manual commands, and
dry runs disclose the complete refspecs; outside manual mode they show the notes commit as
`<notes-commit>` and the leased tip as `<fetched-notes-tip>`, because `push` fetches and builds them. These evidence refs survive ordinary
run/worktree cleanup. **Require user authorization before running this**, as described
in the authorization rule linked under `gate`. The token is a non-secret, run-state nonce
that prevents an accidental push; it is readable through `status`, grants no GitHub
access, and is not a security boundary. The gate envelope keeps it only in `data.token`,
while gate and dry-run envelopes put the literal `<token>` placeholder in `next.command`;
substitute the gate's `data.token` only after authorization.

### `agentic-preflight finish`
Marks a pushed validation run `DONE`. It preserves the run directory and
audit logs, clears only that run's worktree ownership pointers, and directs the next step
to `gc`.
A `strict` validation worktree locked with `git worktree lock` is never deleted:
the command exits 1 with `git_error` naming the worktree, and the run keeps its state.
Show the user the message; do not unlock it yourself.

Pull-request creation, hosted CI monitoring, and cleanup are host or forge operations.
Follow the skill's [PR lifecycle and cleanup](../SKILL.md#pull-request-lifecycle-and-cleanup)
after `gc`.

## Inspection and recovery

### `agentic-preflight status [--all]`

For a structurally readable active run with invalid stage-origin digests, single-run
status succeeds with `data.readable = true`, `data.evidence_valid = false`, and
`data.evidence_failure` containing code `stage_evidence_invalid`, path, stage, and
reason. This inspection applies in every nonterminal state. Follow its recovery:
inspect the record, abort without `--force`, preserve any unmerged work reported by
abort, then start fresh. Commands that consume corrupt active evidence, including
merge-back, instead return exit 3 with error code `stage_evidence_invalid` and the same recovery guidance. `status --all`
checks structural loadability; its readable records have not had their evidence
digests verified. If the source worktree is missing, status retains the invalid-evidence
diagnostics but recommends `gc` through the existing missing-source recovery path.

Legal in **every** state and the universal recovery entry point. Reports state, seq,
findings, staleness, worktree path, the gate token, and `data.hook` with the effective
hook's `path` and `active` state. Hook-resolution failures report `path: null`,
`active: false`, and a short `error` instead of breaking recovery. Never raises for a
wedged run.
The full single-run report also contains `data.producer` from `start`. It is `null` for
a run record that an earlier version wrote.
In `MERGEBACK_CONFLICT`, it replays the stored conflict report and points back to the
legal `mergeback` retry.
For a run that an earlier release started, which `mergeback`, `gate`, and `push` refuse
with `unknown_config_provenance`, it returns `agentic-preflight abort` as `next.command`
in every state before `PUSHED`. `next.instruction` says that this release cannot merge
the run back, gate it, or push it, names the `git notes ... remove` command when an
earlier release already wrote a note, and in isolated modes says to cherry-pick the
commits in `data.fix_commits` first. Status reports such a run as it stands: it does not
check stage-origin digests or advance the run's evidence. At the validation restart
limit, the human stop takes precedence: neither `status` nor a refused command
advertises `abort`.
`--all` inventories stored and active runs across every linked worktree in the clone.

### `agentic-preflight logs --stage review|lint|test [--tail N | --head N | --all]`
A window of the stage's captured output. Copied-file contents are redacted in the stored
log, so every window is redacted too.

By default `data.output` holds the last 200 lines of the log, cut to at most 64 KiB.
`--tail N` returns the last N lines and `--head N` the first N lines, each also cut to
64 KiB. `--all` returns the whole log with no size limit. Choose at most one; combining
them, or an N below 1, exits 6 with `usage_error`. A cut never splits a UTF-8 character
or a `[redacted]` marker: a marker the cut would split is left out. When the 64 KiB cut falls
inside a line, `--tail` and the default window start at the next line, unless the window
holds only that one partial line.

`data.stage` names the stage. `data.truncated` is true when `data.output` is less than
the whole stored log.
`data.total_bytes` and `data.total_lines` describe the whole log. `data.log_path` is the
path of the stored log, for reading it with other tools.

### `agentic-preflight events [--limit N] [--verify]`
Run history, oldest first.
Each event carries `prev_sha256`, the SHA-256 of the bytes of the line before it in the
run's log file; the first line carries `null`. `--verify` checks that chain and adds
`data.chain`: `status`, `lines`, `chained_lines`, `unchained_lines`, `torn_lines`,
`breaks`, and `head_sha256`, the digest of the last line. `status` is `intact`, `empty`,
`unchained` (every line predates the chain), or `broken`. A line that an interrupted
write left unreadable counts in `torn_lines` and does not break the chain, because the
next event chains to its bytes. Lines that an earlier release wrote have no
`prev_sha256` and count in `unchained_lines`. A broken chain exits 3 with
`event_log_broken`; each entry of `data.chain.breaks` names a `line`, counted from 1
with blank lines included, and a `reason`: `prev_mismatch` (the line does not name the
digest of the line before it, so that line was edited, removed, or inserted) or
`unchained_line` (a line without `prev_sha256` after a chained one), or
`anchor_mismatch`. `anchor_mismatch` appears once the run's head commit carries this
run's attestation note: the note's events anchor records `head_sha256`, `lines`,
`chained_lines`, and `prefix_sha256` as they stood when `mergeback` built it. The first
`lines` lines of the log must still end in a line with that digest, hold that many
chained lines, and hash to `prefix_sha256`, the SHA-256 of those lines each followed by
one newline. That last check also covers lines an earlier release wrote without
`prev_sha256`, which no link binds. If the notes ref cannot be read, this check and
`mergeback` exit 1 with `git_error` rather than check the chain alone. Its
`line` is where that prefix should end, or the line after the end of a shorter log.
`next.command` is `agentic-preflight abort`; show the user the breaks and never edit the
log. Before a note exists, the chain catches a partial edit only. It does not catch a
deliberate rewrite, because nothing outside the log records `head_sha256` yet: a
removed tail, or a log rewritten from the edit to its end, goes unseen. The anchor
covers only the prefix it names; lines appended after the note, such as `mergeback_ok`,
`gate_minted`, `push_authorized`, and `pushed`, have the same limit. A log with
`prev_sha256` removed from every line reports `unchained`, like a log from an earlier
release, and a deleted log reports `empty`; neither is refused unless a note anchors it.
A note on the commit that this release cannot decode, such as one an earlier release
wrote, gives no anchor, so the chain is checked alone and validating the commit again
can replace that note. Notes are not signed: whoever can write the notes ref can remove
an anchor this way, or write a note with a new one.
Without `--verify`, the command still reads a broken log.
New runs include `state_transition` events for creation and committed state changes,
including intermediate states within a transaction. Events carry `from`, `to`, `action`,
UTC `at`, and `monotonic_ns`; committed changes also carry the run `seq`. Creation has
null `from` and `action`. Rolled-back transactions emit no transitions. Audit history is
append-only and may be incomplete after an interrupted write; older histories are not
backfilled. A line that is not a JSON object, such as one an interrupted write left
unreadable, is skipped, and `skipped_lines` counts the skipped lines. Monotonic
timestamps are suitable for intervals within one host boot.

### `agentic-preflight audit [--output PATH] [--local-details]`
Writes the run's audit trail as one self-contained HTML file that a person can read
or share: what the run was for, who acted, each stage, each finding and how it was
resolved, the event timeline with each raw event, the event log's hash chain, the head's
attestation note, and what the gate listed and push pushed. It opens with what the
record does and does not prove, and marks each self-reported value (the client, the
agent's model, the reviewer's report, the push authorization) apart from values the
tool measured. The page has inline CSS and no script, font, image, or network request.
`audit` never changes run state and appends no event. It works in every state and on
records from earlier releases; a missing log, a broken chain, or an unreadable
`findings.json` is shown in the report rather than refused. It still takes the store's
locks to read, so it needs write access to the run directory. The run record, the
findings, and the event log are read as one state where that can be checked. The event
log is read once, so the timeline and the chain verdict describe the same log. If the
run record moves while the records are read, or a run command holds the run just before
or after, they are read again. To check, `audit` takes the run's operation lock without
waiting and releases it at once, so a `start --replace` or `gc` that checks the run at
that instant treats it as busy. A report that still cannot show one state says why in
the page: the run kept changing, a command was running (a long stage holds the run for
minutes), or the run record could not be read a second time or the run's operation
lock could not be checked. This check shows only that nothing changed during the read.
It does not show that the last command wrote every record: a command that failed
between writing `findings.json` and `run.json` leaves newer findings beside the older
run record, and the report cannot tell.
The run is the one `--run` selects, else the worktree's active run, else the newest
run that this worktree started, so `audit` still works after `finish` releases the run.
`data.run_selection` says which: `selected`, `active`, or `most_recent`. With no run
to report on it exits 3 with `no_run`.
The report goes to `--output`, or to `audit.html` in the run's directory in the run
store. `data.path` is where it was written and `data.size_bytes` its size. Any other
`--output` inside the repository's Git directory, or one that names a worktree's `.git`
file, exits 3 with `output_refused`: a report there could overwrite a run record or a
Git file. So does a destination that is a directory, the default path included.
`data.chain_status` is the event log's chain, as `events --verify` reports it
(`intact`, `broken`, `unchained`, or `empty`), or `unreadable` when the log could not
be read; a broken chain does not change the exit code. When the head carries this
run's note, the chain is also checked against the note's events anchor, and the report
says that the log is anchored or shows the mismatch. The report lists the transcript
digests the note records and the records bundle it names, and checks that bundle
against the note in this clone. `data.findings_by_status`
counts findings by status. `data.attested` is `true` when the head commit carries a
well-formed attestation note in this clone; that alone does not mean the note verifies.
`data.note_verified` is `true` when the note also verifies in this clone, as
`verify SHA` decides, `false` when it does not, and `null` when there is no note or the
check could not run. The report shows the same result, with the reason for a failure,
apart from the outcome the note records for itself. With an intact chain, the report
says "Event log links intact" when every line is chained, "Event log links intact and
anchored" when the log also matches the anchor in this run's note, and "Event log
partly chained" when an earlier release wrote the first lines without a link and no
note anchors them.
By default the report leaves out what describes one machine: absolute local paths,
the configuration sections
that came from the user configuration file, and the commands they define, shown as
`[redacted user-level command]`, by the same rules as the published note. That marker
also replaces a user-level command quoted inside a longer value, such as an error. It
replaces the command only as a whole word, so a command named make does not rewrite
the word remake. A path under the repository, its worktrees, the run store, or the home
directory is shown as a marker such as `<repository>` or `<run store>`. Any other
absolute path, such as one in an error, is shown as `[local path withheld]`. That
match is by shape, so a path with a space in it is cut at the space, and a URL route
that starts a word, such as /api/v1, is replaced too. The report drops each event key
that names a Git remote or its URL, and shows the remote's name in a refs/remotes/ ref
as `<remote>`. It keeps a short ref such as origin/main. A run that
does not record which sections came from the user file withholds its whole snapshot
and its stage commands. `--local-details` includes them, and `data.local_details`
says whether it was given; check such a report before you share it. Finding text,
response notes, the intent, commit subjects, and the repository's own commands and
configuration are included as written, as the published note includes them. They are
not searched for user-level commands or for the shape of a path; only a path under
one of the folders above is replaced in them. Read the report before you share it.

### `agentic-preflight abort [--force] [--reason REASON]`
Ends the run and releases the worktree. Exits 5 with `unmerged_work` if unmerged fix
commits would be lost; `--force` discards them. In `strict` and `reusable` modes it also
exits 5 with `unmerged_work` when the validation worktree has uncommitted changes, since
releasing it removes the worktree or resets and cleans the runner. Untracked files count;
ignored files and the files `start` copied in do not, the same rule `gc` applies.
`data.uncommitted_paths` lists up to 200 such paths and `data.uncommitted_path_count`
counts them all; `data.fix_commits` lists the unmerged fix commits and
`data.worktree_path` where both live, so one refusal names both. A worktree that exists
but cannot be inspected also exits 5, with Git's error in `data.inspection_error` and
`data.uncommitted_paths` and `data.uncommitted_path_count` set to `null`, since unknown
is not clean; `data.inspection_error` is `null` otherwise. A worktree that no longer
exists does not stop `abort`. `--force` discards the changes too.
An `in_place` run never touches the source checkout, so uncommitted changes there do not
stop `abort`.
After merge-back, a fix commit that merge-back landed on the source branch is not
unmerged, so a plain `abort` of a `strict` or `reusable` run in `VERIFIED`,
`AWAITING_PUSH_CONFIRM`, or `PUSHED` does not stop for it. Merge-back landed a fix when
the run's last `mergeback_ok` event names the recorded head and the fix has a
patch-equivalent commit in that head's history, the rule `gc` applies. The check reads
the recorded head, not the current source branch, so it holds after the branch moves;
the stage evidence ref that merge-back wrote still reaches the fix. A run whose log
records no such event, or whose history cannot be read, still exits 5. So does a fix
that reached the source branch through a conflict resolved by hand, when the resolution
changed the patch. In those three states `abort` also exits 5, whether or not the run
recorded a fix, for any non-empty commit the validation branch or the checkout's `HEAD`
holds beyond the recorded head, unless the commit is a landed fix or lies below a
recorded fix and has a patch-equivalent commit in the recorded head's history;
`data.fix_commits` lists them. The last exception covers a base that moved before
`start`: the base synchronization and merge-back each rebase, so the validation branch
holds its own copies of the feature commits. Only a commit below a recorded fix counts as
such a copy, because a commit above one was made after merge-back and may repeat an older
commit's patch, as a new revert repeats an older revert. `abort --force` still lists every recorded fix commit in
`data.discarded_fix_commits`, landed or not, and no commit made after merge-back.
In isolated modes, from the end of base synchronization until merge-back, the unmerged
fix commits include commits on the validation branch that no `respond` or stage
registered yet, read from both the checkout's `HEAD` and the branch;
`data.fix_commits` lists the recorded commits and those new ones, and with `--force`
`data.discarded_fix_commits` and the `aborted` event do. When the branch history
cannot be read, for example because the validation branch holds a merge commit or no
longer descends from the reviewed head, a plain `abort` also exits 5 with
`unmerged_work` if any non-empty commit follows the reviewed head or Git cannot open
the validation checkout; `data.fix_commits` then lists them without those checks,
reading the branch from the shared repository, so after a rebase onto another base it
can include commits the new base brought in. `--force` still succeeds, except for a
`reusable` runner whose checkout Git cannot open, which fails to release with
`git_error`. A `reusable` runner whose directory is gone keeps its branch, so its
commits are not counted.
A `strict` validation worktree locked with `git worktree lock` is never deleted:
the command exits 1 with `git_error` naming the worktree, and the run keeps its state.
Show the user the message; do not unlock it yourself.
`--reason` labels the abort with one of `user_cancelled`, `superseded`, `wrong_base`,
`environment_failure`, `tool_error`, `no_longer_needed`, or `other`. It is optional. Any
other value exits 6 with `usage_error`. The `aborted` event records `forced`, `reason`
(`null` when absent), and `aborted_from_state`, the state that the transition left.

### `agentic-preflight gc [--force]`
Also deletes temporary notes refs (`refs/notes/agentic-preflight-publish-*` and
`refs/agentic-preflight/fetched-notes-*`) that an interrupted `push`, `gate`, or `start`
left behind.

Unreadable run records are retained and reported individually in `data.retained`, with
their run ID, path, reason, and diagnostic. Collection continues for other eligible runs.
Read failures use `unreadable` for encoding or I/O failures and `invalid` for JSON,
run schema, or configuration failures. A confirmed absent record uses `missing`.
Diagnostics omit record values.

Even `--force` preserves invalid or unreadable records, their branches, worktrees, and
ownership pointers. Saved configuration snapshots ignore keys a later release removed,
while unknown keys and invalid current settings remain errors. Readable nonterminal runs can be orphaned through the normal abandonment checks; a
running command prevents orphaning, and isolated resources with unmerged fixes are
retained unless `--force` is used. Inspect the
indicated record. Neither `status` nor `status --all` treats an unreadable record as
absent: inspection reports
`readable: false`, and single-run status keeps `has_run: true` with `data.read_failure`.
Recovery guidance supplies no executable replacement command. Only confirmed absence
permits stale-pointer recovery. Global inventory and cleanup failures still fail visibly.

Reconciles run directories, git worktrees, and `ap/*` branches. For a terminal run,
each fix commit is compared by stable patch ID with commits in that run's
post-merge-back history. Patch-equivalent cherry-picks are safe to reclaim; anything
with no equivalent remains reported as unmerged and is never removed without
`--force`. A `DONE` run always has that history. An `ORPHANED` run, or one aborted
without `--force`, has it only when the last `mergeback_ok` event in its log names the
recorded head; a run closed before merge-back, or whose event log cannot be read, keeps
every fix commit reported as unmerged. When the history cannot be read, every fix
commit is reported as unmerged too. So is a fix that reached the source branch through
a conflict resolved by hand, which has no patch-equivalent commit. Before it releases a `strict` or `reusable` validation worktree, `gc`
also requires a checkout that is clean apart from copied files and whose `HEAD` is the
recorded head, a recorded fix, or a commit with the tree of the recorded head or
the last recorded fix, and whose validation branch holds no commit after the recorded
head that `HEAD` does not reach and no recorded fix lists. Releasing deletes that branch,
so a checkout detached at the recorded head no longer hides its commits. A branch that
no longer descends from the recorded head, or that holds a merge commit, counts as
uninspectable. Otherwise it retains the run in `data.retained`
with its `worktree_path` and reason `validation worktree has uncommitted changes`,
`validation worktree holds unrecorded commits` (for example, a fix committed but not
yet answered with `respond`), or `validation worktree could not be inspected`.
`next.instruction` then says to inspect each `worktree_path` and its run's `ap/<run_id>`
branch, which a detached checkout does not show, and that `gc --force` discards any work they hold, and `next.command`
is `null`. `--force` releases it anyway. A run ended with `abort --force` already discarded
its fix commits, so they no longer count as unmerged. A `strict` worktree locked with
`git worktree lock` is retained, even with `--force`, with reason
`validation worktree is locked`; `next.instruction` asks you to show the user each
`worktree_path` and ask whether to unlock it, and `next.command` is `null`. `data.orphans` lists only `ap/*` branches and worktrees
with no run record; a live run's branch is never reported there. Run directories and their audit logs are retained until they expire:
a reclaimed run's directory is deleted once its record last changed more than
`[retention] run_days` days ago (default 90; 0 keeps every record), and
`data.pruned` lists the deleted run IDs. Pruned runs leave `data.runs_known`. A run
whose command is still executing is never pruned, and a deletion that fails is reported
in `data.retained` with reason `expired run record could not be deleted`.
A run that is still active is never reclaimed. When it records fix commits,
`data.retained` lists it with `fix_commits` and reason
`run still active with unmerged fix commits`, or, in `strict` and `reusable` modes once
merge-back has landed every one of them,
`run still active; merge-back landed its fix commits`.
It marks a nonterminal run `ORPHANED` when its source worktree disappeared, its source
head moved, or its ownership pointer vanished, but only when no command is executing.
Orphaning releases ownership; cleanup remains a separate preserve-first decision.
It also removes a released `reusable` runner, and prunes its git registration, when no
run record naming it still has an existing source worktree or its registered path is
gone. A runner on a branch is never removed. `data.reclaimed_runners` lists the removed
runner paths; `removed`, `retained`, and `orphans` are unchanged. An unreadable run
record keeps the runner it names; one that is not even a JSON object keeps every runner.

Runner reclamation preserves locked worktrees, tracked or non-ignored untracked changes,
and runners associated with retained runs (including unmerged fixes). Ignored caches
in an otherwise eligible runner are disposable. A refused Git removal preserves the
runner rather than deleting its directory directly.


`gc` also reclaims eligible unused reusable runners at the old sibling location
under the same preservation rules. `data.legacy_worktrees` lists registrations still
remaining under that `.agentic-preflight-worktrees/` default after reclamation;
inspect each before removing it with `git worktree remove <path>`.

### `agentic-preflight hook-check`
The pre-push predicate. Reads git's stdin protocol, consults only the commit's
`refs/notes/agentic-preflight` note, and exits 0 or 10. Not for you to call — git calls
it.

After it decides, it appends one JSON line to `hook-decisions.jsonl` in the user-level
telemetry directory, unless `[telemetry] hook_log = false`, or unless the repository has
no network remote and `[telemetry] path` is not set: no network remote in `origin` or,
without `origin`, in the push remote, wherever the repository lives (see
[Repositories without a network remote](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/local-telemetry.md#repositories-without-a-network-remote)). The
line has `at`, `repo` (the summary's repository identity), `remote` (the remote name
from `AGENTIC_PREFLIGHT_PUSH_REMOTE`,
which the installed hook sets from Git's first argument; a URL is reduced to host and
path without credentials; `null` when unset), `allowed`, `reason`, and `updates`
(`local_ref`, `remote_ref`, a seven-character `sha`, and `force`, which is `null` for an
update the hook did not examine). `reason` is one of `attested`, `already_on_remote`,
`deletion`, `exempt`, `no_updates`, and `config_unavailable` when allowed, or
`force_push_refused`, `missing_attestation`, and `config_invalid` when blocked. The write is best effort:
it waits at most 2 seconds after the decision, ignores every failure, and never changes
the exit code or the stderr message. `agentic-preflight report` counts these decisions
in `data.hook_decisions`. See
[Hook decisions](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/local-telemetry.md#hook-decisions).

### `agentic-preflight telemetry rebuild`
Regenerates `summary.json` for every terminal run record in this clone, of run schema 1
or 2. When `[telemetry] mirror` is true, it also rewrites this repository's rows in the
user-level `runs.jsonl` mirror under the mirror lock: one row for each
`(repo.root_commit or repo.source_worktree_path, run_id)`, keeping the newest
`written_at`, then one row for each `(run_id, created_at, repo.source_worktree_path)`,
so a run mirrored once with and once without a root commit stays one row. Event lines
and findings that are not objects never fail a record. Rows of other repositories, and lines that are not summaries, keep their
exact text. Nonterminal runs count as `skipped`. An unreadable record is listed in
`data.unreadable_runs` with its run ID, path, reason, and diagnostic; its earlier summary
and mirror row are kept, never treated as absent. `data` reports `repo`, `summarized`,
`skipped`, `unreadable`, `unreadable_runs`, `write_failures`, and `mirror` (`enabled`,
`path`, `rows`, `preserved_rows`, `excluded_runs`, `reason`, `error`). A repository
has no network remote when `origin` is missing, a local path, or a loopback host,
wherever the worktree lives. Without an explicit `[telemetry] path`, a summary whose
`repo.remote` is not a network remote is never mirrored, and `mirror.excluded_runs`
counts those summaries. A clone that itself has no network remote does not change the
mirror at all: `mirror.reason` is `no_network_remote`, and `path`, `rows`, and
`preserved_rows` are `null`. `reason` is otherwise `null`; `excluded_runs` is `null`
when the mirror is off. A failed write exits 1 with error code `telemetry_write_failed` and the same `data`.
`telemetry rebuild` makes no network request. `telemetry rebuild`, `telemetry sync-hosted`, and `report` load the
configuration with one tolerance: an individual key that a later release removed, such as
`[hook] enabled`, is ignored with a warning on stderr that names the file and the key. A key the
tool never knew is still a `config_error`.

The summary is first written when a transaction commits `DONE`, `ABORTED`, or `ORPHANED`:
from `finish`, `abort`, `gc`, or `start` when it orphans the previous run or aborts the
run it was creating. The event log then gains `summary_written` (with `summary_path`,
`mirrored`, `mirror_path`, `reason`, and `error`) or `summary_failed`. `reason` is
`no_network_remote` when the run's `repo.remote` is not a network remote and
`[telemetry] path` is not set, so no mirror row was written; otherwise it is `null`. `finish` and `abort` report the same outcome, with `run_id`, in
`data.telemetry`; `gc` reports a list there, one item
for each run it orphaned. A telemetry failure never changes a command's result or rolls
back its transaction. The `aborted` event is now written with the terminal transition
and carries its `seq`. See [Local run telemetry](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/local-telemetry.md).

### `agentic-preflight telemetry sync-hosted [--limit N] [--run RUN_ID] [--refresh] [--dry-run] [--reverts] [--reverts-limit N]`
Joins GitHub pull-request and check outcomes onto this clone's pushed runs. This is the
only telemetry command that talks to a network service. It only reads: it sends `GET`
requests to the GitHub API with `gh api --hostname github.com`, and it writes local files
only. No workflow command calls it. Run it only when the user wants hosted outcomes. It
needs `gh`, logged in for github.com, and an `origin` on `github.com`.

It selects the `DONE` runs that have a `pushed_sha`, newest `created_at` first. A run that
already has `hosted.json` for its pushed commit is skipped unless `--refresh` is given, so
an outcome read while checks were pending or the pull request was open stays until a
`--refresh`. `--limit` (default 50, at least 1) caps the runs that it reads. `--run RUN_ID`,
or the root `--run`, selects one run. `--dry-run` lists the selection in `data.runs` with
`outcome` `planned`, contacts nothing, and writes nothing. `data.gh_found` tells whether
PATH has `gh`.

For each run it reads `/repos/{owner}/{repo}/commits/{sha}/pulls` and
`/repos/{owner}/{repo}/commits/{sha}/check-runs`. Of several pull requests it uses the one
whose head is the commit, then the one whose head branch is the run's branch, then the
first. GitHub does not associate a commit with a pull request that was closed without
merging, so when the list is empty it also reads
`/repos/{owner}/{repo}/pulls?state=all&head={owner}:{branch}` and uses the pull request
whose head is the commit. The check runs reduce to one conclusion: `failure` when any has
the conclusion `failure`, `cancelled`, `timed_out`, or `startup_failure`; otherwise `pending` when any is not
complete; `none` when there are none; otherwise `success`. Commit statuses are not read.
It writes `hosted.json` in the run directory with `fetched_at`, `sha`, `pr` (`number`,
`url`, `state`, `merged_at`, or `null`), `checks` (`conclusion`, `total`, and the `failed`
check names, or `null`), `missing`, and `source` (`"gh"`). A commit that GitHub does not
know (HTTP 422) is written with `missing: true` and null `pr` and `checks`, so later syncs
skip it. Then it regenerates the `summary.json` and mirror row of each run that it wrote,
with the `telemetry rebuild` code. The summary's `hosted` object gains `pr_number`,
`pr_state`, `merged` (`null` without a pull request), `checks_conclusion`, and
`fetched_at`; all five are `null` for a run that was never synced. A synced run whose
`summary.json` does not carry its `hosted.json`, for example after an interrupted sync, is
regenerated too, without a request. Run records and event logs are not changed.

The sync also reads PR commits, reviews, and inline comments after a timestamped
validated push. It adds nullable `followup_commits`, `changes_requested`,
`review_comments`, `reverted`, and `failed_checks` counts by
`local_equivalent`, `hosted_only`, and `unclassified` to the hosted file,
summary, and mirror. New fields contain only counts, a boolean, or null.
`checks.settled` records whether the bounded check snapshot is complete and
settled. See [hosted observations](../../docs/local-telemetry.md#join-hosted-outcomes)
for timestamp, pagination, human-only, and classification rules.
`[telemetry.hosted] local_equivalent_checks` is a user-file mapping of check names
to local stages. Without it failures remain unclassified.
`--reverts` enables the bounded base-branch scan; `--reverts-limit` accepts 1–50,
default 10 merged runs. Unscanned or incomplete observations are null.
Use `--refresh` to enrich already synced runs. Rebuild preserves saved counts.

Optional hosted escape request failures preserve the PR/check outcome and any
escape observations already fetched. The failed observation remains null.
Missing optional resources, malformed responses, and ordinary HTTP errors are
reported in `data.errors`; other observations and runs continue. Authentication,
permission, rate-limit, network, and process failures stop further requests after
saving the partial outcome and rebuilding its summary. Use `--refresh` after
recovery to retry unknown observations in already-synced runs. Core PR/check
fetch failures retain their existing behavior.

`data` reports `repo`, `dry_run`, `refresh`, `limit`, `reverts`, `reverts_limit`, `run`, `eligible`, `not_eligible`
(`not_done`, `no_pushed_sha`), `unreadable`, `unreadable_runs`, `already_synced`,
`selected`, `deferred` (eligible runs past `--limit`), `synced`, `commit_not_found`,
`stale_summaries` (synced runs whose summary is regenerated without a request),
`gh_found`, `runs` (`run_id`, `sha`, `outcome`, `pr_number`, `pr_state`, `merged`,
`checks_conclusion`), `errors`, `stopped`, and `summaries` (`regenerated`,
`unreadable_runs`, `write_failures`, and `mirror`, with the `telemetry rebuild` keys; the
mirror is not rewritten when no summary is left to write). After a sync that wrote outcomes or
summaries, `next.command` is `agentic-preflight report`. `next.command` never repeats the
network call.

An HTTP error other than those below, or an answer that cannot be read, concerns one
commit: it is listed in `data.errors`, and the older runs are still read. Any other
failure stops the sync, and `data.stopped` names it. Runs synced before the failure keep
their outcomes. Each entry of `errors` and `stopped` gives `reason`, `run_id`,
`http_status`, and `message`. Each failure exits 1 with the full `data`:

- `gh_unavailable`: `gh` is not on PATH, is not logged in, or its token was refused. Ask
  the user to install `gh` and run `gh auth login`.
- `unsupported_remote`: `origin` is not on github.com. Nothing was read.
- `hosted_rate_limited`: HTTP 429, or HTTP 403 for a rate limit. Wait for the reset; the
  next sync skips the runs already synced.
- `hosted_network_error`: GitHub did not answer.
- `hosted_request_failed`: the sync stopped on HTTP 403 or 404, for example when the `gh`
  account cannot read the repository, or on a `gh` failure without an HTTP status; or it
  finished with entries in `data.errors`.
- `telemetry_write_failed`: a local file could not be written. When `hosted.json` was
  written but a summary or the mirror was not, `next.command` is
  `agentic-preflight telemetry rebuild`.

A `--run` that names no stored run exits 3 with `no_run`. Messages never copy `gh` output
or tokens, and remotes are shown without credentials. See
[Join hosted outcomes](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/local-telemetry.md#join-hosted-outcomes).

### `agentic-preflight report [--since TIME] [--until TIME] [--repo NAME_OR_REMOTE] [--state STATE] [--all-repos] [--format json|markdown] [--rows]`
Counts finished runs from the local run summaries. It reads files only and writes
nothing. It makes no network request.

By default it reads the mirror rows of this repository. A row belongs to this
repository when its `repo.root_commit` is the root commit of this clone. When the row or
this clone has no root commit, the row belongs when its `repo.source_worktree_path` is a
worktree of this clone.
When the mirror has no rows for this repository, the command summarizes the terminal run
records of this clone in memory, with the same code as `telemetry rebuild`.
`--all-repos` reads every mirror row. `--repo` also reads every mirror row, and keeps the
rows whose `repo.name` or `repo.remote` matches. Case is ignored, and a remote URL is
normalized the same way as in a summary. Outside a Git working tree, the command needs
`--all-repos` or `--repo`. Otherwise it exits 1 with error code `not_a_repository`.

`--since` keeps runs whose `finished_at` is at or after the time. `--until` keeps runs
whose `finished_at` is before the time. Each value is an ISO 8601 date or time, and a
time without a zone is UTC. A value that is not ISO 8601 exits 6 with `usage_error`.
`--state` keeps `DONE`, `ABORTED`, or `ORPHANED` runs. Repeat it to keep more than one.

`data.source` tells you where the rows came from: `used` (`mirror` or `clone_records`),
`scope` (`clone` or `all`), and `mirror` (`path`, `enabled`, `exists`, `lines`, `rows`,
`malformed`, `malformed_by_reason`, `malformed_lines`, and `duplicates`). Every malformed
line is counted in `malformed` and `malformed_by_reason`, and `malformed_lines` lists the
first 20 by line number. A malformed line is never treated as absent. Only valid summary
rows are deduplicated. Of several valid rows for one repository and run, the row with the
newest `written_at` is used, and the later line wins a tie, as in `telemetry rebuild`.
Rows with the same run ID, `created_at`, and source worktree are also one run, even when
only one of them has a root commit. `duplicates` counts the rows left out.
Inside a clone, `data.source.clone` gives the repository identity, `mirror_rows`,
`run_records`, `unreadable`, and `unreadable_runs`. A record that cannot be summarized is
listed there with reason `invalid`. It does not fail the report. When the mirror is the
source, it also gives `unmirrored_terminal_runs`: the finished runs of this clone that
the mirror does not have and that `telemetry rebuild` would add. After a fallback, it
gives `summarized` and `skipped` instead. `excluded_runs` counts the finished runs that
were not in the mirror and that a rebuild does not mirror, because the clone or the
run's repository has no network remote and `[telemetry] path` is not set. When a rebuild can add missing runs, `next.command` is
`agentic-preflight telemetry rebuild`. `data.filters` and `data.filtered_out` tell you
which filters were set and how many rows each filter left out.

`data.overall` holds the statistics of all reported rows. `data.by_repo`,
`data.by_client`, and `data.by_model` hold the same statistics for each repository, each
`producer.client`, and each `producer.reported_model`. A run without that value is in
the group `unknown`. The statistics are:

- run counts by state, and the completion rate;
- findings by stage, severity, status, and action;
- blocking findings, and the range of them that are `fixed`;
- review-stage findings per 100 review units;
- runs with a fix commit, and runs with a validation restart;
- finding responses by reason, and the perceived false-positive share: findings
  dismissed or accepted as `false_positive` over findings with a recorded response,
  a range from `value` to `max` while any response has no reason;
- failed stage attempts and stage reuse, and the median and p90 of stage
  `duration_seconds`, for each stage;
- the median and p90 of `duration_seconds`;
- the share of run time in the review and docs states and in the lint and test
  states, over runs with complete `timing`;
- `caught`: the `DONE` runs where the gate stopped something before the push,
  `runs_with_any_catch`, and for each source in `by_source` (a fixed blocking review or
  docs finding, a lint or test stage that failed and later passed) its `runs_with_any`
  and `excluded_runs`;
- `tool_time`: the median and p90 of `timing.tool_seconds` per `DONE` run, and per
  pull request (the sum over its synced `DONE` runs) under `per_pull_request`;
- aborted runs by reason and by `aborted_from_state`;
- hosted outcomes synced by `telemetry sync-hosted`, under `hosted.synced`, and orphaned
  reasons. The Markdown "Hosted outcomes synced" section and the two limits about hosted
  checks appear only when at least one run was synced;
- the counts of `review_coverage_invalidated`, `test_interrupted`, `sync_conflict`, and
  `stage_reused` events.

Each ratio gives its `numerator`, `denominator`, and `denominator_label`.
`findings.blocking.fixed_share` gives `numerator_min` and `numerator_max` instead. A null
value is left out of a statistic. The statistic reports the runs that it left out as
`excluded_runs`, or for each stage as `attempts_excluded_runs` and `reused_excluded_runs`.
A total is null, not 0, when no run in
the group has the value. The Markdown shows a null value as `n/a`. The median and p90
are null when there are fewer than 5 observations. A stage's `attempts` counts its
recorded failed attempts. A summary does not cross finding status with severity, so the
fixed count of blocking findings is a `min` and `max` range. `hosted.synced` counts the outcomes that
`telemetry sync-hosted` joined: `runs` (over all runs); `green_checks_failed`, the synced
`DONE` runs whose checks concluded `failure`, over synced runs with settled checks, with
`checks_excluded_runs` for the pending runs and the runs whose commit GitHub did not know;
`pull_request_found`, over synced runs whose commit GitHub knew, with
`commit_unknown_runs`; `merged`, over synced runs with a pull request; `pr_states`; and
`checks_conclusions`, where a synced run whose commit GitHub did not know is `unknown`.

`data.hook_decisions` counts the pre-push hook decisions in `hook-decisions.jsonl`, in
the same scope and with the same `--repo`, `--since`, and `--until` filters, applied to
each decision's `at`; `--state` does not apply. It gives `source` (`path`, `enabled`,
`exists`, `error`, `lines`, `rows`, `malformed`, `malformed_by_reason`,
`malformed_lines`), `filtered_out`, and `overall` and `by_repo` counts of `decisions`,
`allowed`, `blocked`, `blocked_share`, `allowed_by_reason`, and `blocked_by_reason`. A
log that exists but cannot be read sets `source.error` and a null `overall`; it does not
fail the report.

`data.limits` lists what the counts do not measure. `--format markdown` also renders the
report as compact Markdown tables in `data.markdown`, which ends with the limits. The
output is still one JSON envelope. `--rows` includes the filtered summary rows in
`data.rows`. Otherwise, `data.markdown` and `data.rows` are `null`. A mirror that exists
but cannot be read exits 1 with error code `telemetry_mirror_unreadable` and its path in
`data`. See [Read the report](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/local-telemetry.md#read-the-report).

## Command reviewer

### `agentic-preflight reviewer run --provider claude|codex [--retries N] [--budget-seconds SECONDS] [--verify]`
The packaged independent reviewer. Configure it as `[review] command` (and, for contract
checks, `[review.contracts] planner_command`); `review run` and `review compare` then
start it. Not for you to call in a workflow — follow `next.command` instead.

It reads the review `context` data object as JSON on stdin and shells out to the
provider CLI: `claude -p --output-format stream-json` or `codex exec --json`. The provider
runs its commands in its own sandbox, which the Claude CLI does not have on native Windows;
on Linux it needs `bubblewrap` and `socat`, and the review fails without them. It prints
one strict `ReviewSubmission` JSON line on stdout, or, when the context has `section:
"contracts"`, one contract plan. It prints no JSON envelope. It exits 0 on success, after
one `agentic_preflight_reviewer` JSON line on stderr that names the provider, the model,
the effort, and the phase and SHA-256 of each distinct prompt sent. On
any failure (invalid context, provider CLI missing, non-zero exit, timeout, or no
findings object in the output) it exits 1 with one `independent reviewer failed: ...`
line on stderr. A usage error, such as a missing or unknown `--provider`, keeps Click's
usage message and exits 2.

Environment variables: `AP_CLAUDE_BIN` or `AP_CODEX_BIN` (the provider executable,
default `claude` or `codex`), `AP_REVIEWER_MODEL` (default `claude-sonnet-5` or
`gpt-5.3-codex`), `AP_REVIEWER_EFFORT` (default `high` or `medium`),
`AP_REVIEWER_TIMEOUT` (seconds, default 600), and `AP_REVIEWER_EVENTS_FILE` (an absolute
path that receives call records, wrapped provider output, and rejected candidates, with `<path>.status.json` beside it). See
[Independent review and agreement](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/independent-review.md).

`--retries` accepts 0–5 (default 0) additional attempts per phase for malformed
output or timeouts. Other provider failures stop immediately. `--budget-seconds`
is a finite positive total wall-time budget across discovery, retries, and
verification; its default is `AP_REVIEWER_TIMEOUT`. Each call has that variable's
per-call timeout too. The default total limit does not grow with retries or
verification. Timeout retries need `--budget-seconds` above `AP_REVIEWER_TIMEOUT`.
Budget exhaustion fails with no findings output.

`--verify` sends candidates and code/context to a second call. Every candidate
needs exactly one confirm/reject decision with a reason. Rejected candidates
go to events, never findings. Empty findings skip verification; contract-plan
contexts reject the flag. No fallback to stale findings is allowed.

The events file records `reviewer_call_started`, `reviewer_call` (schema version 1,
phase, attempt, provider, requests, wall seconds, outcome, nullable token counts),
`provider_output`, and `candidate_rejected`. Requests count CLI calls, not internal
API requests. Completion status describes the whole review. Legacy copies keep
raw provider events. No metadata enters stage evidence or changes fingerprint v2.

## Exit codes

| Code | Meaning | What to do |
|---|---|---|
| 0 | OK | Follow `next` |
| 1 | Invalid input or internal error | Read `error.message`; fix your invocation |
| 2 | Stage failed | Read the log, fix the cause, re-run the stage |
| 3 | Precondition violated | For run commands, run `status`, then obey `next`; for `approval-check` invalid input, correct the reviews file |
| 4 | Human resolution required | Show recovery material; resolve only the bounded, unambiguous merge-back cases permitted by the skill, otherwise stop |
| 5 | Confirmation required | Apply the skill's authorization rules, then re-run with the token |
| 6 | Command-line usage error | Read `error.message`, run `next.command` for valid usage, and fix the invocation |
| 10 | Hook blocked a push | Start a run with `agentic-preflight start --intent "..."`, with two exceptions. If the message says the configuration is not valid, `start` fails too: correct the file that it names, or upgrade the tool if a newer version added the key, then push again. If it says SHA-256 repositories are not supported, stop and tell the user |

A command-line usage error (unknown option, missing argument, bad choice, unknown
command) prints one envelope with error code `usage_error`, Click's message in
`error.message`, and the command's `--help` invocation in `next.command`, then exits 6.
`hook-check` and `reviewer run` are the exceptions and keep Click's own usage output and
exit code 2.
Running `agentic-preflight` with no arguments prints the root help as plain text and
exits 0.

For run-command exit 3 → run `status` → obey `next`. For `approval-check`
`invalid_findings`, correct the reviews file and retry the command.

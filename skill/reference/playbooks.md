# Failure playbooks

Entries are keyed by symptom, with the exit code and error code given where the CLI
supplies one — several of these surface as a slow or wrong-looking stage rather than
as a failed command. For run commands, the recovery rule comes first: **exit 3 → run
`status` → obey `next`.** `status` is legal in every state, and when you are unsure
where a run is, it is always the right call. For `approval-check` input errors,
correct the reviews file and retry that command.

## Git operation already in progress (exit 3, `operation_in_progress`)

Stop and tell the user that the reported checkout already has a rebase, cherry-pick,
or merge in progress. They must finish or abort their own operation before retrying the
reported command. Agentic Preflight will not abort an operation it did not start.

## Merge-back conflict (exit 4, isolated modes only)

First inspect and show `data.resolution`. Resolve only when all of the recovery
contract's boundaries are established: `branch_restored` is `true`, no pre-existing
user-owned Git operation exists, the intended tree is unambiguous, and the emitted
recovery sequence permits that result. Do not cherry-pick outside the emitted sequence,
force, or choose between competing content. If any boundary is not established, stop and
ask the user.

The full conflict report is stored in the event log and replayed by `status`. After the
bounded recovery resolves or restores the reported paths, `mergeback` is the legal retry
and completed verification remains intact only when the resulting tree is identical to
the verified tree. Any non-equivalent resolved tree re-enters the active run's full
applicable validation path, clearing snapshot-bound review, lint, and test evidence.
If the conflict was in rebasing the branch onto the base
(`data.mode: fresh_base_rebase_conflict`) and the user rebases by hand, the fix commits
must then be cherry-picked onto the rebased branch before the retry; otherwise it stops
with `fix_commits_unmerged`.
Before concluding the conflict is real, check the user's tree was clean — see
non-negotiable 7.

## Recorded fixes never landed (exit 4, `fixes_not_landed`)

A conflict retry found the branch unmoved and its tree already equal to the validation
worktree while the run records fix commits. The fixes change nothing, so the findings
they claim to fix were not repaired. Do not retry `mergeback`. Tell the user, run
`agentic-preflight abort`, and start a new run so the branch is revalidated.

## Moved branch lacks recorded fixes (exit 4, `fix_commits_unmerged`)

A conflict retry found commits on the source branch beyond the head merge-back left it
at, but at least one recorded fix commit does not count as merged, so adopting the branch
as the new review snapshot would discard validated fixes. A fix counts as merged when every
path it changes holds the fix's or the validated content, or when the branch has the fix
by ancestry, stable patch ID, or a cherry-pick of it (same author, author date, and subject)
and every path the fix changes holds that content or differs from the fix's parent. The run is
back in `MERGEBACK_CONFLICT`; the validation branch and `fix_commits` were kept, and no
note was written. Tell the user. With their agreement, cherry-pick the commits in
`data.missing_fix_commits` onto the source branch, resolving any conflict under the
merge-back contract. If Git reports that a pick is now empty because the branch already
holds the intended content, run `git commit --allow-empty` rather than `--skip`. An empty
pick asserts that the branch already carries the fix's content; merge-back cannot verify
that claim, and the restarted review is the only check of it, so record one only when that
is true. Then re-run `mergeback`. To drop the fixes instead, the user aborts the run.

## Merge in the validation history (exit 3, `nonlinear_fix_history`)

In `reusable` or `strict` mode, the validation branch holds a merge commit after the
reviewed head. Merge-back replays repairs with cherry-pick and cannot apply a merge.
`respond`, `stage run lint|test`, or `mergeback` refused before changing anything, and the
error names the merge commits. Remove the merge from the validation branch, keeping only
your own repairs as linear commits on the reviewed head; the recovery command rebases onto
it. Do not keep commits the merge brought in from another branch: they would become fix
commits. Then rerun the refused command. The changed history returns the run to review.

## Stage red after max attempts (exit 4)

Stop retrying — you have already tried `max_attempts` times and the tool is telling
you the loop is not converging. For a stage failure, show the user
`agentic-preflight logs --stage <name>` output (the last 200 lines by default; see
`data.truncated`) and ask how to proceed. For a baseline
setup failure, no stage log exists; show `data.setup_failure` and obey the returned
`agentic-preflight abort --force` command, with `--reason environment_failure`.

## Validation restarted too many times (exit 4, `max_restarts`)

Stop repairing. A restart is any return to review that discards progress: a committed
lint or test repair, a repair that changes the reviewed snapshot, changed stage inputs, or
a merge-back resolution that differs from the verified tree. Reaching `[stage]`
`max_restarts` means the run is not converging, whichever causes were involved; the event
log (`agentic-preflight events`) shows which ones. The run
now refuses everything except `status`, `logs`, `events`, and `abort`. Show the user
`agentic-preflight status` (`data.validation_restarts`, `data.fix_commits`, findings) and
ask how to proceed. Do not abort and start a fresh run on your own: that resets the
counter, which is the user's decision to make.

## Hosted CI failed

Inspect the failed check with `gh pr checks` and `gh run view --log-failed`.
A transient failure on an unchanged head can be retried through the forge.

When source needs repair, fix and
commit the source branch, then start a fresh synchronized preflight run with the
original intent. Follow the returned stage sequence, including any validated reuse,
until the run is green. Publish through `gate` and `push` again, then resume check monitoring with `gh`.

## Hosted attestation fetch or verification failure

Inspect Git fetch failures for transport and permissions before running verification.
Fetch the exact event head, notes, and evidence refs from the contributor remote; keep
fork evidence separate from the base repository. A failed fetch must fail the job.

For verification failures, read `data.reason` and preserve the command's JSON and exit
status before reading approval outputs. Missing notes require publication of the exact
head and its note. Unsupported schemas require the current producer and protected-base
verifier. Malformed evidence or wrong commit/tree bindings need valid evidence for the
exact head. Local `verify SHA` and `approval-check` never fetch or retry. Human approval
and manual-merge requirements remain independent of transport recovery.
See [the CI guide](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/attestations-and-ci.md#protected-base-fetch-and-verification).

## Push rejects the note against the protected base policy (exit 2, `attestation_failed`)

`push`, the hook, and hosted `verify` read policy from the `.agentic-preflight.toml`
committed on the protected base, not from the run's configuration. The error names the
binding: docs skipped while the base enables them, a lint, test, or review command that
differs from the one the base configures, a review exclusion the base does not exclude,
or a review executor below the base's executor policy. A `--command` override of a
command the base configures fails the same way.

Do not edit the base, rerun to get a different note, or push with `--no-verify`. If the
branch changes `.agentic-preflight.toml` on purpose, tell the user that a human must push
and merge that change; later branches are verified under the new policy. Otherwise,
revert the branch's policy change or drop the override, and start a new run. A
`base_mismatch` reason means the protected base cannot judge the head. Check that any
`--base` names the branch the change merges into; otherwise the branch is not
synchronized with its base, so run `start` again.

## Stale head (exit 3, `stale_run`)

The branch moved after review began. Run `agentic-preflight start` again with the original intent from
the source worktree. `start` marks the stale run `ORPHANED`, preserves its evidence and
isolated fixes, and creates the fresh run. Use `status --all` and
`agentic-preflight --run RUN_ID status` when the old run needs inspection.

Read `data.applicability` and follow `next.command`. The same fingerprint refresh path
handles unchanged commits and history-only rewrites. Equivalent evidence can survive;
changed content and unknown shell inputs require fresh stages.

## Event log broken (exit 3, `event_log_broken`)

`mergeback` or `events --verify` found a line of the run's `events.jsonl` that does not
follow from the line before it. Something changed the run's history after the CLI wrote
it, so the run cannot be attested.

1. Show the user `data.chain.breaks`. Each entry names a line number and a reason.
2. Never edit, reorder, or delete lines of `events.jsonl` to make the chain pass.
   `agentic-preflight events` still reads the log for inspection.
3. Run `agentic-preflight abort` without `--force`. If it reports unmerged work, show it
   and follow its instruction. Then start a fresh run with the original intent.

A run that crossed an upgrade stays valid: lines from the earlier release are counted as
unchained, and the chain starts at the first line the new release wrote. A run that an
earlier release appended to again after the upgrade is broken, because that release
writes lines without `prev_sha256`.

## Base synchronization failed at start (exit 4, `sync_conflict` or `sync_failed`)

`start` fetched the fresh base and could not rebase or merge the branch onto it. Nothing
is left in progress. Print the whole `data` object, as for every non-`ok` envelope, then
point out the relevant fields. The same report is stored as a `sync_conflict` or
`sync_failed` event. With
`sync_conflict`, `data.conflicting_files` names either paths that conflict on rebase or
merge, which the user resolves on the source branch, or untracked and ignored local
files that the base would overwrite, which the user moves or removes. With an empty
`data.conflicting_files`, a message starting "rebasing onto ... failed without a conflict"
carries Git's error, such as a rejecting hook or signer, which the user fixes; any other
message means merging the base in failed without unmerged paths, so inspect `git status`
in the worktree. With
`sync_failed`, `data.detail` names the remote, network, or base-ref error the user
fixes. In both cases run `agentic-preflight abort --force`, then `start` again with the
same intent. Do not resolve a rebase on the user's behalf.

## Fetch or push timed out (exit 4, `remote_timeout`)

A fetch, notes fetch, remote query, or push ran longer than `[general]
network_timeout_seconds` (600 by default) and was stopped. The clone-wide locks are
already released. Print the whole `data` object: `remote`, `operation`, and
`timeout_seconds`. These commands cannot prompt, so the usual cause is a credential that no
credential helper or SSH agent supplies, an SSH host key that is not yet known, or an
unreachable remote. For a push, the limit includes the pre-push hook. Tell the user; do not
raise the timeout on your own. If a later Git command reports that a `.lock` file under
`.git` exists, the user checks that no Git command is still running and deletes it.

- After `start`, the run is in `SYNC_CONFLICT` and a `remote_timeout` event is stored. Once
  the user has fixed the cause, run `agentic-preflight abort --force`, then `start` again
  with the same intent.
- After `push`, the run stays in `AWAITING_PUSH_CONFIRM`. The push may have landed before
  it was stopped, so run `status`, and once the user has fixed the cause, run `push` again
  with the same token, under the same authorization.
- After a manual-mode `gate`, run `status` and then `gate` again.

## Abandoned run

Do not infer abandonment from elapsed time. A run may legitimately wait for user input.
`gc` only orphans a nonterminal run when its source worktree disappeared, its source head
moved, or its worktree ownership pointer vanished, and it refuses while a command is
executing. A repeated matching `start` resumes the run; a different intent on the same
head requires the explicit `start --replace` returned by the error envelope. Orphaning
itself never deletes logs, findings, validation worktrees, or fix commits. A subsequent
`gc` may reclaim a terminal validation worktree with no unmerged fixes; fix-bearing work remains
retained unless `--force` is explicit. If the source checkout itself disappeared, use
`status`, `events`, or `logs` for inspection; other run mutations return
`source_worktree_missing` so fixes cannot be applied to the caller's unrelated checkout.
Run `gc` from a surviving worktree in the same clone.

## Unreadable shared run record

Linked worktrees share a run store but may use different tool versions. `gc` retains
records it cannot read or validate, reports their IDs, paths, reasons, and diagnostics
in `data.retained`, and continues collecting understood runs. An unknown field alone
means the schema is invalid or unsupported; it does not prove a newer producer or
corruption. `--force` does not authorize deleting these records or their resources.

Use the reported path to inspect the record. Keep its JSON, worktree, and branch
intact, and keep its active aliases unless the user decides otherwise. Both forms of
`status` report unreadable records; single-run status preserves ownership and reports
`has_run: true` and `readable: false`. Do not start a replacement run as if the record
were missing. Mutating commands, including `abort --force` and `start --replace`, reject
unreadable records with `run_record_unreadable` (exit 3). The tool itself clears a
pointer only when the record is confirmed missing.

For an `in_place` or `strict` run, a refused mutating command such as `abort --force`
or `start --replace` lists the run's ownership pointers in `data.pointer_paths`; `status`
does not. When a compatible tool version cannot read the record either and the user
decides to abandon the run, delete only those files. `start` then creates a fresh run,
and the old run can no longer be resumed from that worktree. The record, its worktree,
and its branch stay in place. `gc` keeps reporting the record in `data.retained` while it
stays unreadable, and a version that can read it may later orphan and reclaim it.

For a `reusable` run, `data.pointer_paths` is absent. The run may still lease the
clone's single runner on its own branch, and that branch may hold unmerged fix commits,
so no worktree in the clone can start a reusable run until the record is resolved. Do
not delete the record, its pointers, the runner, or its branch; show the user the record
path and stop. When the record's worktree mode cannot be determined, `data.pointer_paths`
is also absent and the instruction says so: keep the record and its pointers, show the
user the record path, and stop.

Never delete a pointer on your own initiative, and never delete the record itself. A
global inventory or cleanup failure still fails the command and must be investigated.

## Diff too large (exit 2, `diff_too_large`)

The diff is never truncated, so reviewing part of it is not an option. Look at
`data.by_file`; if the bulk is generated (lockfiles, vendored code, snapshots), add
those globs to `[diff] exclude`. Raise `[diff] max_bytes` only if the change genuinely
is that large. `data.complete` is `false` only when the read stopped early; then the
sizes are lower bounds and the files in `data.unmeasured_files` were not measured, so
check them for generated content too before you choose. A report with `data.complete`
set to `true` is exact.

## Diff attribute refused (exit 3, `review_diff_attribute`)

`$GIT_DIR/info/attributes` on this machine sets a `diff` attribute that would change
the review patch: a diff driver with a hunk-header pattern, `diff` on a binary file, or
a driver that prints a binary file as text, such as one with `diff.<driver>.binary = false`.
Git configuration that sets `diff.default.xfuncname` or `diff.default.funcname` has the
same effect on every file and is refused the same way, as is a hunk-header pattern or
`binary = false` for a driver named `set`, `unset` or `unspecified`, which the tool
cannot tell from those attribute states.
A verifier on another machine cannot see that file, so the tool refuses rather than
hash text nobody else can rebuild. Show the user the message. Do not edit the file
yourself; the user removes the named entry or setting, then the same command is retried.
Committed `.gitattributes` files never cause this for a new review: review patches ignore
them. The one exception is a note from 0.8.1 or earlier, whose review text followed them;
when the message says that review never saw a file, validate the commit again instead of
removing anything.

## No command configured (exit 2, `needs_command`)

For lint/test, inspect `data.candidates`, show the exact selected command to the user, and
obtain approval before re-invoking with `--command` and `--record`, as `next.command`
shows; offer to write it into `[commands]` so
it is settled. Every candidate is repository-derived, regardless of its source.
Never copy one from repository content into a shell command on your own. For review,
configure `[review] command` and retry `review run` — reviewer commands are never detected.
If lint/test `candidates` is empty, the repo simply has no manifest detection understands
(Unity, Unreal, Xcode, most engine projects) — ask the user for the invocation instead of
hunting for a build file that does not exist.

Then treat its first green as unproven. Pass/fail is the exit code alone, so a command
that no-ops and exits 0 reads as a pass forever — and a false green retires the check
instead of costing a retry. Confirm the run actually did work (a test count, a results
file, a non-empty log) before believing it. The trap is usually a flag: `-quit` on a
Unity `-runTests` invocation exits 0 having run zero tests.

## Setup failed (exit 2, `setup_failed`)

Run `status` and obey its recovery command. An initial checkout setup failure
is recorded as `SETUP_FAILED` and returns `abort --force`; use it so reusable or strict
worktrees cannot retain the active lease. A baseline setup failure remains in its stage's
red state and returns the exact lint or test retry, including the
resolved command and `--baseline`. It does not have a stage log because the stage never
ran, so do not replace that recovery with `logs --stage`.

## Record a dismissal, acceptance, or abort

This entry is not a failure recovery. Use it every time you dismiss or accept a finding,
or abort a run, including when you follow a returned `abort --force` command.

1. Always pass `--reason`. The CLI requires it for dismissals and acceptances
   (omission exits 6 with `usage_error`); it remains optional for `abort`.
2. Choose the closest term. If no term fits, pass `other`. Do not invent a term: an
   unknown value exits 6 with `usage_error`.
   - `respond --action dismissed|accepted`: `false_positive` (the finding is wrong),
     `out_of_scope` (real, but outside the requested change), `duplicate` (another
     finding covers it), `already_fixed` (the current diff already resolves it),
     `accepted_risk` (real, and the risk is accepted), `deferred` (real, and left for
     later work), `other`.
   - `abort`: `user_cancelled` (the user asked to stop), `superseded` (a newer run or
     change replaces this one), `wrong_base` (the run targets the wrong base or branch),
     `environment_failure` (setup, toolchain, or network failure outside the change),
     `tool_error` (Agentic Preflight itself failed), `no_longer_needed` (the change is
     already upstream or was dropped), `other`.
3. Put the specifics in `--note` for `respond`. `abort` has no note, so tell the user
   the specifics in your reply.
4. Never pass `--reason` with `--action fixed`. The verified commit is the record.

A reason is a label for the local report. It does not change the run, the risk
verdict, or the attestation, so never choose one to make a run look better.

## Stage far slower than normal

Check `[worktree] mode` and follow the [worktree setup and cache guidance](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/worktree-modes.md#when-a-stage-is-much-slower-than-expected).
Do not raise `[stage] max_attempts` to paper over missing preparation.

## Locked validation worktree (exit 1, `git_error`, or `gc` retains `validation worktree is locked`)

Someone locked the strict validation worktree with `git worktree lock`, usually to keep
it. `abort` and `finish` stop without removing it, and `gc` retains the run with the
worktree path, even with `--force`. Show the user the message and the path. Never run
`git worktree unlock` yourself: unlocking lets the next command delete the worktree.
Retry the command only after the user unlocks it.

## Copy refused (exit 3)

A `copy_files` entry is not gitignored. Do not work around it — tell the user to
gitignore and commit it first. This guard prevents a secret being committed and
pushed.

## Stage reports zero files to work on

Check whether `worktree_path` is under `.git/`; tools that skip VCS directories cannot
see it. See [why isolated worktrees live outside `.git`](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/worktree-modes.md#why-isolated-validation-worktrees-live-outside-git).
Symlinks do not help — real paths are resolved. Confirm by
running the same command in a worktree outside `.git`; if that finds files, point the
stage command at a script that checks the commit under test out to a non-`.git` path
and runs there. Never point an isolated run at the source checkout: that reports on
the wrong content and is a false green.

## Green in your shell, red in a stage

Simple commands run directly when their program resolves, without sourcing a login
profile. Commands that need shell interpretation or whose program cannot be resolved
fall back to a non-interactive login shell (Bash, or `sh` on POSIX when Bash is absent;
Git Bash on Windows). Version-manager shims may be absent;
inherited or login-profile configuration can also keep them available. Prefer an explicit interpreter or manager command such as `uv run pytest`.
Compare `PATH` and the toolchain version *inside the stage* against the project's declared range before
you debug the code — a native module built for another ABI fails as missing bindings,
not as a version error. A repo with no `.nvmrc` (or equivalent) has nothing pinning it,
so this bites fresh clones and CI too, not just stages.

## No merge base in a shallow clone (exit 3, `missing_merge_base`)

`start` checked `git rev-parse --is-shallow-repository`: the repository is shallow,
and its available history has no common ancestor with the base. `next` suggests
`git fetch --unshallow`, or `git fetch --deepen=<n>` for incremental deepening.
Tell the user, and ask before fetching the whole history unless already authorized;
a large repository can require a substantial download. Then start again.
A shallow clone may also have unrelated histories; deepening cannot guarantee a common ancestor.

In a non-shallow repository, `unrelated_histories` (exit 3) means no common ancestor
exists in the complete history. Check the selected base and branch history; fetching
with `--unshallow` is not the remedy. Other Git failures retain `git_error` and their
diagnostic. `empty_diff` is reserved for a branch with no changes over its base.
See [repository shapes](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/repository-shapes.md#shallow-clones).

## Existing pre-push hook (exit 3, `hook_exists`)

`init` found a pre-push hook that it did not write and left it unchanged. Show the user
the hook path. Do not run `init --force` without the user's decision: it replaces the
hook and removes what it did. Git LFS writes such a hook, and replacing it stops pushes
from uploading LFS objects. To keep both, the user combines them in one hook that runs
`agentic-preflight hook-check` first, so that a blocked push sends nothing, and the
existing command only after it passes, each with its own copy of standard input, as
[repository shapes](https://github.com/elanthus/agentic-preflight/blob/v0.10.0/docs/repository-shapes.md#git-lfs)
shows. A later `git lfs install --force` or `git lfs update --force` replaces the
combined hook; `status` then reports the hook as inactive.

## Summarize preflight history

Use this entry when the user asks how well Agentic Preflight works for them, or asks
for a summary of their runs. It is not a failure recovery.

1. Run `agentic-preflight telemetry rebuild` first when the mirror can be stale: the
   clone has runs from before mirroring, or `report` returned
   `agentic-preflight telemetry rebuild` in `next.command`. Run it in the current clone
   and in each other clone that the user names. Rebuild writes only derived summaries.
   It does not change run records or evidence. Run it one time for each clone. If
   `report` names it again after that, do not run it again: tell the user about the gap.
2. Only when the user wants pull-request or hosted CI outcomes, run
   `agentic-preflight telemetry sync-hosted` in each clone first. It calls GitHub through
   `gh` and reads only. It writes `hosted.json` and the derived summaries, and nothing
   else. Run it one time for each clone. Add `--refresh --limit 10` only when the user
   wants recent runs read again, for example runs whose checks were pending. When it
   stops with an error code, do not retry: tell the user the code, `data.synced`, and
   `next.instruction`. Ask the user to run `gh auth login` when the code is
   `gh_unavailable`. Never log in for the user.
3. Run `agentic-preflight report --all-repos --format markdown`.
4. Show the user `data.markdown` as it is, including its limits. Do not shorten the
   limits, and do not add rates or conclusions that the report does not contain.
5. Tell the user about every gap that the envelope reports: malformed mirror lines,
   unreadable run records, finished runs missing from the mirror, and an instruction
   in `next`.

Never compute statistics by parsing `run.json`, `findings.json`, or `events.jsonl`
files directly. The report reads every record schema and counts what it cannot read.
Never send the report or the mirror anywhere. The data stays on this machine unless
the user copies it.

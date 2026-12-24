# Compatibility shim removal plan

Audience: maintainers. Status: proposal, 2026-10-22, written against `main` at `167546d`
(25 commits after the v0.7.0 tag of 2026-10-13).

## The rule this plan applies

A release reads data that the previous minor release wrote, and nothing older. Downgrade
is not supported: a newer release never bends its writes so that an older release can read
them. Every shim carries the release it is removed in, and a test fails when the package
version reaches that release while the shim still exists.

Under this rule, 0.8.0 must read 0.7.0 records, notes, and snapshots. It need not read
0.6.0 data, and it need not keep its own records readable by 0.7.0.

> **Schedule note, 2026-10-22.** 0.8.0 shipped the same day as stage 0, with nothing
> from stage 1. Every later release number below has therefore moved one minor later than
> the first draft: stage 1 lands in 0.9.0 and stage 2 in 0.10.0. The rule is unchanged.

> **Schedule note, 2026-11-17.** 0.9.0 ships the fixes from the November review together
> with stage 1 (rows 3 to 6), as the previous note scheduled. Rows 7 to 13 keep 0.10.0.
> The rule is unchanged.

> **Schedule note, 2026-12-24.** 0.10.0 ships the attestation schema 8 change and the
> reviewer sandbox with nothing from stage 2. Rows 7 to 13 move to 0.11.0. Notes from
> 0.9.0 and earlier already fail verification in 0.10.0 because of the schema change, so
> rows 7, 12, and 13 no longer protect a note that a verifier accepts. That break is a
> deliberate exception to the rule above, for attestation notes only: 0.10.0 still reads
> the run records and configuration snapshots that 0.9.0 wrote. The rule is otherwise
> unchanged.

## Inventory and schedule

| # | Shim | Introduced | Protects | Drop in |
| --- | --- | --- | --- | --- |
| 1 | `LegacyContractPlan`, `allow_legacy`, `previous_receipt` | after v0.7.0 | schema-1 receipts from unreleased dev builds | 0.8.0 (done) |
| 2 | `omit_absent_producer` serializer | after v0.7.0 | 0.7.0 reading records 0.8.0 rewrote (downgrade) | 0.8.0 (done) |
| 3 | `discard_legacy_rebased_tree` | 0.7.0 | 0.6.0 merge-back attempts | 0.9.0 (done) |
| 4 | `retire_ci_delegation` and `telemetry._effective_state` | 0.7.0 | 0.6.0 delegated runs | 0.9.0 (done) |
| 5 | `pending-update.json` handling (four sites) | 0.7.0 | 0.6.0 interrupted runs | 0.9.0 (done), the two evidence-reuse checks stay |
| 6 | `REMOVED_CONFIG_KEYS` entries removed in 0.6.0 | 0.6.0 | 0.5.x snapshots | 0.9.0 (done) |
| 7 | `discard_retired_null_fields` on attestations | 0.7.0 | 0.6.0 verified notes | 0.11.0 |
| 8 | `REMOVED_CONFIG_KEYS` entries removed in 0.7.0 | 0.7.0 | 0.6.0 snapshots and config files | 0.11.0 |
| 9 | `LEGACY_DIRNAME`, `legacy_worktrees`, runner reclamation at the old root | 0.7.0 | worktrees created before 0.7.0 | 0.11.0 |
| 10 | `record.get("producer")` raw fallback in `telemetry._producer` | after v0.7.0 | 0.7.0 records without the key | 0.11.0 |
| 11 | `docs/examples/reviewers/` wrapper copies | 0.9.0 | review commands that still run an example wrapper path | 0.11.0 |
| 12 | `legacy=True` in `gitx.diff_text_by_path` and `diff.build_bundle` (`_legacy_diff_text_by_path`), and the second pass in `refresh_validation._manifest` | after v0.8.1 | review digests in notes from 0.8.1 and earlier: abbreviated object IDs | 0.11.0 |
| 13 | The attribute-shaped text that `_legacy_diff_text_by_path` builds and its binary-marker check | after v0.8.1 | review digests in notes from 0.8.1 and earlier: text that followed the checkout's Git attributes | 0.11.0, with row 12 |

Run schema 2 and fingerprint version 2 do not change in any stage. The attestation schema 8 change is separate; see `COMPATIBILITY.md`.
No stage rewrites saved data or deletes user work. Rejected records keep the existing
`RUN_READ_RECOVERY` behaviour: preserved on disk, ownership pointers untouched.

## Stage 0: before 0.8.0, no compatibility note

These guard data that no release ever wrote. Items 1 and 2 are removed in
elanthus/agentic-preflight#301, with a `docs/CHANGELOG.d/*.removed.md` fragment and a
`COMPATIBILITY.md` wording update but no new compatibility entry. Stage 0 is complete.

### 1. Schema-1 contract receipts

Contract checks are opt-in, and the schema-2 plan landed in #290 after the v0.7.0 tag.
Any schema-1 receipt on disk came from a development build.

- `agentic_preflight/contract_models.py`: delete `LegacyContractCheck`,
  `LegacyContractUnit`, `LegacyContractPlan`; fold their fields into `ContractCheck` and
  `ContractUnit`; make `ContractReceipt.schema_version` `Literal["2"]` and `plan` a plain
  `ContractPlan`; drop the discriminated union and the version-match validator.
- `agentic_preflight/runs/contracts.py`: delete the `allow_legacy` parameter of
  `receipt_for`, its two call sites, and the `previous_receipt` branch of
  `contract_context`. A receipt that fails validation raises `InvalidFindings` as it
  already does for any other unreadable receipt.
- `tests/test_contract_checks.py`: remove the schema-1 fixtures and the `previous_receipt`
  assertions.
- `docs/review-contracts.md` lines 150 to 152 and the "Opt-in contract-check evidence"
  paragraphs of `COMPATIBILITY.md` that describe schema-1 readability.

### 2. Producer omission on write

`omit_absent_producer` exists so 0.7.0 can read a record that 0.8.0 loaded and rewrote.
That is downgrade support, which the rule excludes.

- `agentic_preflight/models.py`: delete the `@model_serializer` on `RunDoc`. Records
  without a producer serialise with `"producer": null`.
- `tests/test_producer.py`: drop the tests that assert the key is absent after a rewrite.
  Keep the tests that load a record without the key, since that is item 10.
- `COMPATIBILITY.md`, "Producer identity on run records": remove the sentence "A rewrite of
  such a record does not add the key". The warning that 0.7.0 reports the record as
  unreadable stays, labelled as the normal downgrade position.

### Also removed in stage 0: `StageRecord.omit_absent_start`

Same pattern as item 2, same introduction date, same reasoning. Two look-alike
serializers stay: `Finding.omit_absent_response_reason` and
`ReviewCoverage.omit_disabled_contracts`. Both models sit inside `OriginalExecution`,
whose digest `origin_sha256` is checked on every load, and inside attestation notes
that a separately pinned protected verifier reads. Removing either would change the
bytes of every existing 0.7.0 evidence record and note, which breaks the rule rather
than applying it. They are wire-shape decisions for attested data, not downgrade shims,
and belong with any future attestation schema bump.

## Stage 1: 0.9.0

Stage 1 is complete. The 0.9.0 changelog lists the four removals under "Removed", and the
`COMPATIBILITY.md` entry "Run records from before 0.7.0 are no longer read" states what
0.9.0 reads. The per-feature paragraphs in `COMPATIBILITY.md` now say that they describe
0.7.0 through 0.8.1, and `docs/upgrade-0.7.md` sends a reader on 0.6.0 through 0.8.1 first.

The removal found one thing that the sections below did not expect. 0.6.0 wrote
`test_delegation` (as `null`) and `mergeback_attempt.rebased_tree` in finished records
too, and a later release dropped a key only when it rewrote a record, which never happens
to a finished one. Rows 3 and 4 therefore make those finished records unreadable, not only
the unfinished ones: `status --all` and `gc` list them, and `gc` keeps them. The package
ships no migration. The 0.9.0 release has a one-off script instead; see
[One-off migration scripts](#one-off-migration-scripts). Check for the same effect before
any later row removes a key that a finished record can hold.

### 3. `mergeback_attempt.rebased_tree`

Neither 0.7.0 nor 0.8.0 writes the field. Delete `discard_legacy_rebased_tree` from `MergebackAttempt`
in `agentic_preflight/models.py` and its test in `tests/test_store.py`. A 0.6.0 attempt
then fails with `extra_forbidden`, which `store.py` already reports as `invalid` with the
preserve-and-use-a-compatible-tool recovery.

### 4. CI delegation retirement

0.7.0 writes no `test_delegation` key and no `TEST_DELEGATED` or `PUBLICATION_READY` state,
and its `start`, like 0.8.0's, already orphaned any such run it met.

- `agentic_preflight/models.py`: delete `retire_ci_delegation`. The states are not in
  `State`, so such a record fails validation naturally.
- `agentic_preflight/run_summary.py`: delete `_RETIRED_DELEGATED_STATES`,
  `_RETIRED_DELEGATION_REASON`, and the retired branch of `effective_state`, which
  duplicates the model logic for raw records. `telemetry rebuild` then reads such a record
  as it is stored: it skips one in a delegated state because that state is not terminal,
  and summarizes a finished one that carries the key.
- Tests: the four `test_models.py` cases at lines 352 to 378, plus the delegation cases in
  `tests/test_store.py` and `tests/test_telemetry.py`.

### 5. Interrupted legacy updates

0.7.0 and 0.8.0 orphan a run with `pending-update.json` on the next `start`, so by 0.9.0
the only such runs are ones nobody has started since 0.6.0. Collapse the four sites into one.

- `agentic_preflight/store.py`: in `load_run`, treat a nonterminal record with a
  `pending-update.json` beside it as a `RunReadError` with reason `invalid` and a message
  naming 0.8.1 as the release that can abort or replace it.
- Delete `interrupted_legacy_update` and its callers in `runs/_session.py`
  (`load_current`), `runs/start.py` (the orphan-and-restart branch around line 272), and
  `runs/lifecycle.py` (the `status` branch around line 612 and the
  `interrupted_legacy_update` envelope key).
- `runs/evidence.py`: keep both exclusions in `_prior_runs` until another filter replaces
  them. Do not drop either one on a schedule.
  - The `pending-update.json` existence check stays. `load_run` will reject only a
    nonterminal record with a journal. `abort` accepts an interrupted run and moves it to
    `ABORTED` without removing the journal, and `ABORTED` is a state that evidence reuse
    accepts. The existence check is the only thing that keeps that record's green evidence
    out of reuse.
  - The `orphaned_reason == "interrupted legacy update"` comparison stays. `start` removes
    the journal when it orphans such a run, so the persisted string is the only mark left
    on that record, and `ORPHANED` is also a state that evidence reuse accepts.
  - To remove them, first add one filter that covers both cases. Then drop both checks
    and the string constant in the same release.
- Docs: `skill/reference/commands.md` lines 83 to 90, the row in `skill/SKILL.md` line 200,
  `docs/state-machine.md` line 158. `tests/test_docs_match_cli.py` pins the state-machine
  doc, so update the doc and the test fixture together.
- Tests: `tests/test_restart_limit.py`, `tests/test_cli_m0.py`,
  `tests/test_evidence_refresh.py`, `tests/test_store.py`.

### 6. Config keys removed in 0.6.0

`("review", "require_fix_commits")` and `("worktree", "ttl_hours")` were removed in 0.6.0,
so only 0.5.x snapshots contain them. Remove the two entries from `REMOVED_CONFIG_KEYS`
in `agentic_preflight/config.py` and their cases in `tests/test_config.py`. A 0.5.x note
then fails verification with `incompatible_schema`-style recovery text, which is correct:
0.6.0 already refused to read 0.5.x run records.

## Stage 2: 0.11.0

### 7. Null retired attestation fields

Attestation notes outlive runs: a branch verified under 0.6.0 can still be open when the
verifier moves to 0.9.0. Keeping `discard_retired_null_fields` one release longer costs
six lines and avoids forcing a re-run on an open PR. Delete it, and the matching cases in
`tests/test_models.py`, `tests/test_store.py`, `tests/test_evidence_transport.py`, and
`tests/test_telemetry.py`, in 0.11.0.

### 8. Config sections removed in 0.7.0

`("reuse", "*")`, `("ci", "*")`, and `("hook", "enabled")` serve two readers: historical
snapshots in notes, and user configuration files that still carry the sections. In 0.11.0
both become plain unknown-key errors. Delete the entries, `discard_retired_sections`, the
wildcard warning branch in `load_config`, `_without_removed_keys` and its call in
`snapshot_config`, and the `tolerate_removed_keys` parameter of `load_config` together
with its three callers in `cli_telemetry.py` (`telemetry rebuild`, `telemetry
sync-hosted`) and `cli_report.py` (`report`). Delete the tolerance tests too:
`test_removed_keys_are_tolerated_with_a_warning_on_request` and
`test_tolerating_removed_keys_still_rejects_other_unknown_keys` in
`tests/test_config.py`, and the `tolerates_a_removed_config_key` cases in
`tests/test_telemetry.py`, `tests/test_report.py`, and `tests/test_hosted.py`. Drop the
exception sentences from `docs/configuration.md`, `docs/local-telemetry.md`,
`skill/reference/commands.md`, and `COMPATIBILITY.md`. At that point
`REMOVED_CONFIG_KEYS` is empty and should be deleted rather than left as an invitation.

### 9. Old sibling worktree directory

`legacy_worktrees` only reports, but it also feeds runner reclamation in
`runs/lifecycle.py` around line 361 and appears in `gc` envelopes, `skill/SKILL.md`,
`skill/reference/commands.md`, and `docs/worktree-modes.md`. Two releases after the
default moved is long enough for `gc` to have reported them. Delete `LEGACY_DIRNAME`,
`legacy_worktrees`, the `data.legacy_worktrees` key, and the sibling-path candidates in
`_reclaim_released_runners`. Keep the commented `root` example in `initcmd.py` since an
explicit root of that name stays valid. Note the envelope key removal in
`COMPATIBILITY.md`, since `gc` consumers may read it.

### 10. Producer key becomes required, but stays nullable

`producer` itself is not a shim and never becomes required. A 0.7.0 record has no
producer, and 0.8.0 rewrites it with `"producer": null` rather than inventing one, so
0.11.0 still meets null producers inside its support window and must read them. Null is
the honest value for "unknown", and the summary keeps reporting it as such.

What does expire is the missing key. Every record 0.8.0 writes carries the key, so in
0.11.0 the `record.get("producer")` fallback in `telemetry._producer`, which exists for
raw records without it, can go. The model field stays `Producer | None`.

### 11. Reviewer example copies

Issue #364 moved the example reviewer wrappers into `agentic_preflight/reviewers/` behind
`agentic-preflight reviewer run --provider claude|codex`. The three files in
`docs/examples/reviewers/` stay for one release as standard-library copies, which
`test_example_wrappers_stay_in_sync_with_the_packaged_reviewer` in
`tests/test_reviewer_examples.py` keeps identical to the legacy adapter modules in the package, so that a configured
`python3 -S -B docs/examples/reviewers/<provider>_review.py` command keeps working. In 0.11.0:

- Before the removal, switch the callers that still run a copy: this repository's
  `[review] command` in `.agentic-preflight.toml` (a human-review path; update
  `human_review_paths` accordingly), the example configurations, and `evals/run.py`, whose
  real mode sets `AP_EVAL_EXECUTOR` to the copy.
- Delete `docs/examples/reviewers/` and the tests in `tests/test_reviewer_examples.py` that
  run or compare the copies.
- Decide whether `docs/examples/reviewers/**` stays in the `init` template's
  `human_review_paths` (`agentic_preflight/initcmd.py`), in `docs/configuration.md`, and in
  the example configurations. It then protects only wrappers that users copied before
  0.11.0. `tests/test_hook.py` and `tests/test_reviewer_examples.py` pin those entries.
- Update `docs/independent-review.md`, and add a `removed` changelog fragment.

### 12. Abbreviated review patches

Review patches name full object IDs since 0.9.0. Notes that 0.8.1 and
earlier wrote hash patches whose `index` lines abbreviate them, and the verifier rebuilds
that text when the full-ID text does not reproduce a note's digest. In 0.11.0 a release
no longer reads 0.8 notes, so delete:

- `agentic_preflight/gitx.py`: `_LEGACY_ABBREV_CONFIG`, `_legacy_diff_text_by_path`, the
  `legacy` parameter of `diff_text_by_path`, and the docstring sentences about the
  earlier form.
- `agentic_preflight/diff.py`: the `legacy` parameter of `build_bundle` and its
  docstring sentence.
- `agentic_preflight/refresh_validation.py`: the loop over both formats in `_manifest`,
  leaving one build and the existing "review fingerprint does not match the Git diff"
  error.
- `tests/test_diff_config_independence.py`:
  `test_the_abbreviated_format_reproduces_the_patches_of_earlier_releases`,
  `test_a_note_written_with_abbreviated_object_ids_still_verifies`,
  `test_a_run_reviewed_by_an_earlier_release_is_reviewed_again_after_an_upgrade`,
  `test_the_abbreviated_format_ignores_the_verifiers_abbreviation_setting`, and the
  `_EARLIER_DIFF` constant once nothing uses it. In
  `tests/test_diff_attribute_independence.py`,
  `test_the_earlier_format_refuses_an_attribute_that_hides_a_text_file` goes with row 13. Keep
  `test_a_digest_that_matches_neither_format_is_rejected` and rename it for one format.
- `tests/test_gitx.py`: the `earlier` half of
  `test_crlf_patch_text_and_digests_match_main`, which pins the abbreviated digests.
- The fallback paragraphs in `docs/fingerprint-contract.md` (from "Notes from 0.8.1 and
  earlier" to "disambiguates") and the matching upgrade bullets in the `COMPATIBILITY.md`
  entry "Review patches no longer depend on Git configuration". Add a
  `COMPATIBILITY.md` note that notes from 0.8.1 and earlier no longer verify and must be
  replaced by validating the commit again, and a `removed` changelog fragment.

### 13. Attribute-shaped earlier text

The earlier text followed the checkout's Git attributes, so `_legacy_diff_text_by_path`
also checks that no attribute turned a text file into a binary marker. It goes with row
12, in the same change: delete the `strict=False` branch of `_check_binary_markers` (the
attribute-free form always passes `strict=True`, so the parameter can go too) and the
COMPATIBILITY.md and fingerprint-contract sentences about attribute-shaped notes.

## One-off migration scripts

The package carries no migration code. When a removal strands finished data, the release
that makes the removal attaches one standalone script to its GitHub Release, and the
`COMPATIBILITY.md` entry for that removal links to it.

- The script uses only the standard library and imports nothing from the package.
- It is validated once, before the release, and the pull request records that.
- It is not stored in this repository, so nothing lints, tests, or updates it.
- It is never changed after the release. A later problem gets a new script on a later release.

`migrate-finished-records.py` on the 0.9.0 release is the first one. It removes
`test_delegation` and `mergeback_attempt.rebased_tree` from finished run records.

## Guardrail: keep this from growing back

Add `agentic_preflight/_compat.py` holding one table:

```python
REMOVALS: Final = (
    # (identifier, introduced_in, remove_in)
    ("models.Attestation.discard_retired_null_fields", "0.7.0", "0.11.0"),
    ...,
)
```

and one test that parses `pyproject.toml`'s version and fails when any row's `remove_in`
is less than or equal to it. Each shim's docstring names its row. A shim without a row is
a review finding. `AGENTS.md` gets one sentence under "Docs that change with code": a
compatibility shim adds a `REMOVALS` row with its removal release.

Two further habits remove most future rows before they are written:

- A change that lands between tags needs no shim. Items 1 and 2 would not have existed.
- Prefer rejection with recovery text over rewriting state on load. Item 4 cost two
  implementations (model and telemetry) because the rewritten state then had to be
  recognised downstream.

`COMPATIBILITY.md` becomes a policy page: supported platforms, the previous-minor rule,
and a pointer to the changelog. Per-release detail moves to `docs/upgrade-<version>.md`.

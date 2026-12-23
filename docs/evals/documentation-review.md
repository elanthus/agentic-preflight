# Why Agentic Preflight reviews documentation separately

I added a separate documentation review because coding agents regularly skipped documentation updates, even when I explicitly asked for them.

A review limited to changed files has a blind spot.
If an agent changes how a command works and leaves the guide alone, the guide never appears in the diff. [Preflight’s documentation stage](https://github.com/elanthus/agentic-preflight/blob/7ba1257d93463308ce494865129e9510eb6bcce5/agentic_preflight/stages/docs.py#L1-L16) lets the reviewer flag configured documentation files outside the diff.

## What changed in practice

In [news-briefing #188](https://github.com/elanthus/news-briefing/pull/188), the workflow guide still told contributors that Preflight inspected up to 250,000 bytes and ran the standard-library suite.
The configuration had changed.
The preceding code review reported zero findings.
The documentation review flagged the guide, and [the repair](https://github.com/elanthus/news-briefing/commit/b76b613a28e1469a1aca7da31150a0defa773c48) updated the limit to 400,000 bytes and named the core and evaluator suites.
The guide was identical at [the run’s merge base](https://github.com/elanthus/news-briefing/blob/85892a718b95efe6a32b34ae15c77066881d5e5c/docs/ai-workflow.md#L38-L50) and [the start of the run](https://github.com/elanthus/news-briefing/blob/86f01af7fc7e771542ca233b2670016c6bc60e62/docs/ai-workflow.md#L38-L50).

Another change affected two documents. [news-briefing #211](https://github.com/elanthus/news-briefing/pull/211) changed what readers saw in an integrity report.
Two runs each recorded a clean code review followed by a documentation finding.
The first repair [removed the promise of a full annotated preview](https://github.com/elanthus/news-briefing/commit/293c2a56e4e08b6e4fcef071e767845865a3036e).
The second [corrected an evaluation report](https://github.com/elanthus/news-briefing/commit/e06021767cf7cbb80c8edfd211ef23ff2395bbc3) that still described repeating the text for every check.
That counts as one pull request.

## Across three repositories

I matched 869 completed local runs to 415 distinct merged pull requests (PRs).
Of those PRs, **26 had at least one recorded documentation fix**.
In 23 of those 26 PRs, a documentation fix followed a code review that reported zero findings.
In 16 of the 26, a fix updated a file whose contents still matched the run’s merge base.

| Repository | Matched PRs | Docs finding | Docs fix | Docs fix after a clean review | Fix outside the prior diff |
|---|---:|---:|---:|---:|---:|
| Agentic Preflight | 144 | 13 | 12 | 11 | 6 |
| PixelGym-OSWorld | 127 | 9 | 8 | 7 | 6 |
| news-briefing | 144 | 10 | 6 | 5 | 4 |
| Total | 415 | 32 | 26 | 23 | 16 |

Each column counts a PR at most once.
The last two columns overlap.
The [per-PR data](documentation-review-prs.csv) includes public PR and repair links.
Each row gives the number of matched runs and four flags (1 for yes, 0 for no) in the order shown above.
The local event logs supply the stage order and findings.
GitHub alone cannot reproduce those fields.

## How I counted

- The linked runs started between August 9 and November 17, 2026 UTC.
  I included completed runs where the local GitHub record matched the repository and pushed commit and identified a merged PR.
  Coverage varies by repository.
  This sample and the [October 30 study of PR descriptions](../dogfooding-case-study.md#public-snapshot-as-of-103026) use different selection rules and overlap.
- I counted findings from the documentation stage only.
  I counted a fix when a run recorded a resolution commit, then a clean documentation submission and a push.
  I checked all 26 PRs on GitHub.
  For 27 of 28 repairs, I verified the commit in the PR head history locally.
  For news-briefing #188, I checked the original commit and the matching change in the merged diff on GitHub.
- A clean review means the preceding code review submission in the same run reported zero findings.
  Earlier rounds may already have found problems.
  A file outside the prior diff had the same contents at the run’s merge base and immediately before the fix.
  That comparison cannot rule out an earlier edit that was reverted.

These are observations from my own projects.
The records show where the extra review surfaced work and a repair followed.
They cannot tell us how often agents skipped an explicit instruction, how much stale documentation remained, or what would have shipped without the check.
They also say nothing about use by other developers.

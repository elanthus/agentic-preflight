- `start` now warns when its synchronizing rebase rewrites commits that the local
  remote-tracking ref shows `origin` already holds for the branch, because the verified
  head can then be pushed only by force. It reports `data.published_rewrite`, appends the
  warning to `next.instruction`, and records a `published_branch_rewritten` event. The run
  continues. `start` reads that ref as it stands and does not fetch the branch, so there
  is no warning when the ref is absent or the branch had already diverged from it; a plain
  push is still rejected then.

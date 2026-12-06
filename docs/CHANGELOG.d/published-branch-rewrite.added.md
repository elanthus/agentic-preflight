- `start` now warns when its synchronizing rebase rewrites commits that `origin` already
  holds for the branch, because the verified head can then be pushed only by force. It
  reports `data.published_rewrite`, appends the warning to `next.instruction`, and records
  a `published_branch_rewritten` event. The run continues.

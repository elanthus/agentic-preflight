- In `reusable` mode, a run with no fix commits that is orphaned after merge-back now
  releases its runner. Merge-back
  rebases the source branch separately from the runner, which leaves two commits with one
  tree; the release compared commit ids, so it kept the runner leased until `gc`, without
  an event, and every later `start` in the clone was refused.
- An orphaned run that keeps its runner now records a `runner_held` event with the reason.
- A kept runner that was detached is put back on its branch when the branch contains its
  `HEAD`, so the next run cannot lease and reset it. Before, a detached runner kept for
  uncommitted changes was reset by the same `start`.
- Orphaning a run no longer releases a runner that another run has since leased.
- A `start` that cannot lease the reusable runner no longer creates a run record. Before,
  each refused `start` left an `ABORTED` record behind.
- The refusal now names the run that holds the runner. For an ended run it says to run
  `gc`; before, it said to finish, abort, or recover the run, which an ended run does not
  allow. For an active run whose source worktree is gone or has moved on it also says `gc`;
  for any other active run it says to wait.

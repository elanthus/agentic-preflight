- In `reusable` mode, a run orphaned after merge-back now releases its runner. Merge-back
  rebases the source branch separately from the runner, which leaves two commits with one
  tree; the release compared commit ids, so it kept the runner leased until `gc`, without
  an event, and every later `start` in the clone was refused.
- An orphaned run that keeps its runner now records a `runner_held` event with the reason.
- A `start` that cannot lease the reusable runner no longer creates a run record. Before,
  each refused `start` left an `ABORTED` record behind.
- The refusal now names the run that holds the runner. For an ended run it says to run
  `gc`; before, it said to finish, abort, or recover the run, which an ended run does not
  allow. For a run still active in another worktree it says to wait.

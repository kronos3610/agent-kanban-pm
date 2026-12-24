# Stage handoff and review

This page describes how a card moves from "an agent is working" to "done": the
verified handoff, the stage gates (strict workflow only), and the review
decision that finishes a task.

## Stages and starting work

The default board stages are Backlog, To Do, In Progress, Review and Done.
**Start** on a card moves it to To Do, assigns the worker if the card has none,
and queues the launch. A worker assignment can start from To Do or In Progress.

Handoff follows each stage's `workflow_key` (`backlog`, `to_do`, `in_progress`,
`review`, `done`), not its label, so stages can be renamed freely: a Done
column relabelled "Shipped" still completes the tasks moved into it. The key is
derived from the name when a stage is created and is kept when it is renamed;
pass `workflow_key` when creating a custom stage to give it workflow meaning.
Stages with no recognised key leave a moved task's status unchanged.

## The handoff

A successful run requires a **verified handoff**: the agent reports through
`POST /agents/sessions/{id}/handoff` (or the MCP tools), or leaves a valid
`STATUS.md` in its worktree. A zero process exit alone leaves the card where it
is and the run is marked failed. Commit implementation changes before handing
off.

An explicit handoff sends `project_id`, `task_id`, the session's `run_token`,
`state`, and a non-empty `summary`, plus the named `outputs` produced by the
run. The `run_token` is what ties the handoff to its session.

The database session is the durable source of truth. `STATUS.md` is an
optional, agent-readable input and can be deleted with the worktree after its
verified contents are recorded. The streamer checks for a submitted handoff
before it handles an exited process. An exit without a verified handoff records
an error and leaves the card in its current stage. In a non-Git workspace the
launcher runs one agent session at a time, so tasks cannot overwrite a shared
handoff. Chat planning records its decisions and cards in the database without
writing `STATUS.md`. Inspect a worktree with `kanban handoff status --workspace .`.

## Moving on from a handoff

On the default (plain) board a verified handoff moves the card to Review and you
move cards yourself; the only automatic waits are for work genuinely in flight:
a reviewer you configured that has not finished, a review of an older revision,
or an open pull request. Entering Review starts any of the roles `test`,
`diff_review` and `git_pr` that you have assigned in `~/.kanban/preferences.yaml`;
with none assigned the card simply waits for your decision.

With [strict workflow](configuration.md#strict-workflow) on, the stage policies
also apply. A move into a stage whose policy has `requires_orchestrator_move`
(every default stage) must be made by a human or the orchestrator, so a
handoff no longer advances the card by itself unless you disable that flag on
the destination (Review, for example). Required outputs, independent review and
critical-change decisions must be satisfied, and a human who overrides a gate
gives a reason.

An open GitHub pull request can finish the Git/PR session while the task stays
in Review. The server waits 60 seconds between polling passes, and verifies the
destination and reviewed revision again before recording a merge. Automatic
completion requires all gates to pass. Request Git/PR again if the PR is
rejected.

Task worktrees remain after a session ends so reviewers and Git handoffs can
inspect uncommitted changes. Automatic cleanup never removes a dirty worktree;
`kanban worktrees prune` removes finished ones on request.

## Reviewing and finishing a task

Open a task's **Reviews** tab to inspect its Git changes file by file. The
preview includes committed, staged, unstaged and untracked text changes from the
task worktree. If the worktree is gone, it shows committed task-branch changes
or a saved review snapshot when available; an empty task branch cannot
reconstruct uncommitted changes from a removed worktree. Pending saved reviews
have **Approve** and **Reject** actions with optional notes, which record an
opinion on the saved patch only.

**Your decision**, at the top of the same tab, is what finishes a task:

- **Accept and merge** uses the latest implementation preview; refresh it after
  changes to the task, branch or destination. The server commits pending
  implementation changes (excluding runtime files), then merges the reviewed
  revision into the displayed destination. It preserves existing merge work and
  keeps the task worktree if ignored or staged files are left. Cleanup runs
  after the board records completion. A merge conflict leaves the task branch
  available for resolution. For a task without a Git branch, choose **Mark done
  without merging** when available, or move the card manually with a reason.
- **Send back** needs a note. The note is added to the task, the card returns to
  In Progress, and the agent that did the work is started again with the note in
  its prompt.

Both are refused while an agent session is still running on the task.

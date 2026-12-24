# Using the board

`kanban` opens the board at `http://localhost:8000` (or the port it printed).
The API documentation is at `/docs` on the same address.

## First task

1. Open **Projects**, create a project, and choose its workspace folder: type or
   paste the path, or browse. A Git repository works best; a folder that is not
   one is used directly, without worktree isolation.
2. The board's setup checklist walks through four steps: **choose the folder**,
   **pick your worker**, **create a task**, **Start**. Your worker was chosen on
   first run from the agent CLIs installed on your machine; change it under
   **Agents & roles**. Roles beyond the worker are optional and sit under
   **Advanced**.
3. Use **New task** to create a card. **Start** on a Backlog card moves it to
   To Do, assigns your worker if the card has none, and queues the launch. The card
   shows the latest agent activity, while **Activity** provides the full
   session and whether execution is queued, running, blocked or failed. A launch
   that cannot start, or a CLI that exits at once (for example because it is not
   signed in), stops as **failed** with its reason on the card and a **Retry**
   button.
4. Open a task card to read its description, change its stage, inspect output or
   answer a pending approval. The dashboard's **Needs attention** list and the
   board's **Needs me** filter take you directly to tasks waiting for a
   decision.
5. After a verified handoff the card moves to Review. Open its **Reviews** tab,
   read the diff, then choose **Accept and merge**, or write a note and choose
   **Send back** ([details](handoff-protocol.md#reviewing-and-finishing-a-task)).
6. Use **Plan work** to add several cards at once: one line per card. A single
   line becomes a single card. Review and edit the proposed cards, remove or
   deselect any you do not want, then choose **Create selected tasks**.
   Cancelling the preview creates nothing.

## Board controls

Click a card to open its task panel. Its link includes the task ID, so it can be
shared or bookmarked; browser Back closes the panel. Overview shows the current
task and execution state, while the other tabs contain approvals, activity,
terminal output, logs and reviews. The task's terminal preview and the Activity
workbench show a short, de-duplicated Focused view by default; the workbench's
**Raw output** button reveals the recent captured entries. Live output keeps your
scroll position while you read. An edit draft stays intact during a live refresh;
if someone else changes the task, saving reports the conflict.

The bell lists all pending approvals in request order. New requests wait while
you review the current one, and resolving it opens the next. Closing a dialog
keeps its note in this tab until you reload or the request is resolved.
Reconnecting refreshes the queue from the server. See
[security and audit](security-and-audit.md#autonomy-and-approval) for how
supervised approvals work.

Search by task title, ID or #ID. Filters for **Needs me**, **Blocked**,
**Running**, **Unassigned**, agent and priority use pending approvals and the
latest durable agent session where relevant. Matching counts and **Clear
filters** distinguish an empty project from a filter with no results. The
connection label shows when data is refreshing or reconnecting and returns to
**Live** after a successful refresh.

Cards can be moved by drag and drop, the stage selector in the task panel, or
the keyboard: press `Tab` until a card is focused, then `Left Arrow` or
`Right Arrow` to move it to the adjacent stage. Dialogs keep focus inside, close
with `Escape` and restore focus to their opener. A rejected move returns the
card to its original stage and shows the server's reason. **Board view** and
**List view** are remembered across reloads; choose **White** or **Night** and
set density under **Appearance**.

## Per-task execution

Each task assigned to an agent runs in its own background process session.
`tmux` is used when it is installed; otherwise the runtime falls back to a
native PTY subprocess manager, so tmux is optional. Terminal output is captured
into the task's activity so the board can show live progress without attaching to
the shell. With tmux the sessions are also detachable, and `tmux list-sessions`
shows them.

For Git projects, each task runs in an isolated worktree under
`~/.kanban/worktrees/project-{id}/task-{id}-{agent}` on a branch named
`kanban/task-{id}-{agent}`. The branch starts from the project's detected base
ref (`origin/HEAD`, then `origin/main` or `origin/master`, then a local `main` or
`master`). Before each session starts the launcher:

1. fetches the base ref when an `origin` remote exists;
2. rebases the task branch onto the base so parallel tasks do not drift from
   mainline;
3. records the result (`rebased onto ...`, `skipped (uncommitted changes)`,
   `aborted (conflicts)` and so on) as an activity entry you can audit from the
   board.

If the project directory is not a Git worktree, the agent runs in the project
folder directly with no Git isolation. Worktrees remain after a session ends;
list and clean them with `kanban worktrees`.

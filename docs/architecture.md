# Bridge architecture

The [upstream audit and design decisions](../ARCHITECTURE.md) describe the starting revision. The current implementation keeps the upstream stdio bridge and native CLI adapters.

| Module | Responsibility |
| --- | --- |
| `src/agent_orchestrator.py` | MCP dispatch, adapter configuration, task orchestration, native CLI processes, provider result parsing and usage reporting. |
| `src/task_service.py` | Starts a detached scheduler, selects eligible jobs and spawns independent per-task supervisors. |
| `src/native_guard.py` | Holds the CLI process group and stops it if its supervisor dies. |
| `src/task_store.py` | Versioned SQLite migrations, task metadata, transition history, execution slots and per-task file locks. |
| `src/task_git.py` | Plan and validate task branches and worktrees, page through patches and changed paths, and identify reviewed snapshots. |
| `src/task_cleanup.py` | Validate the recorded integration and worktree contents and finish an explicit removal request. |
| `src/task_archive.py` | Read the immutable approved final diff after worktree cleanup. |
| `scripts/codex_plugin_mcp.py` | Start the same bridge with Codex selected as the host. |

## Task lifecycle

The MCP bridge pins the source commit and worktree identity, starts the scheduler if needed, commits the task and its original instructions to SQLite, and returns. Each database has one scheduler protected by a file lock. It scans eligible jobs in submission order, including corrections. A prerequisite becomes eligible to unblock dependants when it reaches `approved` or `integrated`.

Before spawning a supervisor the scheduler acquires the task's worktree lock. The supervisor inherits that descriptor. In a single SQLite write transaction it rechecks the dependencies and concurrency cap, reserves the task's call budget, removes the queued instructions and marks the task running. A retry of the original submission reuses the saved task. Corrections enter `changes_requested` and resume the same Claude session in the same worktree. Approval requires a fresh match against the reviewed Git snapshot.

Each supervisor owns its CLI's pipes, deadline, usage collection and durable cancellation check. A small process-group leader holds the worktree lock and watches a private pipe from the supervisor. Losing that supervisor closes the pipe and triggers group termination. Closing an MCP client or restarting the scheduler leaves the supervisor alive to finish and record its result.

On startup and during dispatch, the scheduler checks running rows. A live lease protects an active attempt and occupies one worker slot. A released lease with a remaining running row means its supervisor lost the result. The scheduler records an interruption and preserves the worktree, session and history. Replaying a partially executed prompt would risk duplicating edits. Queued work can be launched normally. Version 1 queued records contain only redacted descriptions. Migration records a failure explaining how to resubmit those tasks with their original instructions.

SQLite uses WAL, foreign keys, a busy timeout and explicit transactions. Only the private queue table holds unredacted pending instructions. Task APIs use the display description, bounded worker results and activity records. The record's original chat ID, the MCP request ID and the Claude session ID have separate lifetimes.

## Git and permissions

The source path must resolve under the user's home directory. Each task receives an isolated branch from the captured HEAD. Review works on a temporary Git index and includes tracked and non-ignored untracked files. Unmerged indexes, hidden index entries and changes within submodules require manual handling. A project can retain its existing submodule pointers through the workflow. Binary changes are identified by their object IDs. Task diffs are sensitive and are computed on demand.

An integrated task has a local merge commit. Its first parent is the explicitly expected branch tip. Its second parent captures the approved final working tree relative to the task's base. The review also displays staged-only changes and worker commits so the reviewer can distinguish them from what integration will apply. A target that has advanced since task submission uses Git's three-way merge. Conflicts are detected before updating the target.

Integration uses local Git plumbing with hooks, external merge drivers, external filters and on-demand network access disabled for that operation. Run the project's acceptance checks in its task worktree before approval. Projects that require custom drivers for the affected files can need manual integration.

SQLite records the prepared commit before the branch update. A retry checks the branch history and finishes the ledger entry if publication already succeeded. Cleanup likewise persists intent before removing the worktree and records completion afterwards. A repository lock serializes these operations across tasks and linked checkouts. The integration table is additive to the version 2 ledger so existing worker supervisors can finish during an upgrade.

Cleanup checks the original registration, approved snapshot, staged state and actual on-disk files. It retains the integration commit and task branch. Additional ignored files, populated submodules or unreviewed content block removal. After cleanup, the MCP and dashboard diff endpoints show the approved final snapshot using immutable Git objects. The equivalent local command is `git diff <base-commit> <integration-commit>^2`.

The CLI inherits the local account's filesystem and process permissions. Codex uses its read-only or workspace-write mode. Claude and OpenCode implementation use native permission settings. Antigravity keeps its upstream plan/accept-edits modes. Local adapter configuration can override command arguments. Workers run in a separate process group with stdin disconnected from MCP.

## Local monitor

The optional FastAPI entry point is `src.dashboard_api:app`. The built SvelteKit client polls via same-origin GET requests. Its cancellation action sends a same-origin POST with the last observed task revision. The backend checks the local peer, origin and revision before calling the shared store. FastAPI opens the same SQLite path as the bridge, with bounded query results for tasks, ledger usage, repositories and event history. Only worktrees registered to a task can be inspected through the diff endpoint. Displayed patches mask common credential formats before text pagination. Diffs stay on demand to keep background polling inexpensive.

The native dashboard launcher binds to `127.0.0.1` and serves the build and API together. Host checks and browser origin checks restrict access to local clients. Monitoring requires local access to the project and ledger. The settings endpoint exposes selected effective settings and excludes adapter arguments, credentials and environment contents. [Setup and API routes](../dashboard/README.md)

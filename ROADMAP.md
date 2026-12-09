# Implementation roadmap

## Phase 0 · Upstream audit

Complete. The [architecture audit](ARCHITECTURE.md) records the source revision, audit findings, baseline tests and reuse decisions. Git history and the upstream MIT license are retained.

## Phase 1 · Persistent review workflow

Complete for the offline acceptance workflow. Both MCP launchers were exercised with real Git repositories and a mock Claude CLI. A second bridge process recovered the task, resumed its saved session in the same worktree and approved the corrected snapshot.

| Delivered | Verification |
| --- | --- |
| Versioned task store, parent and dependency references, attempt history and legacy usage ledger | Concurrent migration, partial historical databases, rollback, private state files and bounded queries |
| Native Claude JSON result and session extraction, model selection, corrections | Missing or mismatched session rejected, original model selection reused after config change, three-correction default |
| Explicit Git review and approval | Dirty checkout preserved, untracked/staged/committed/binary changes visible, stale review ID rejected, branch movement detected |
| Execution controls | Concurrent task isolation, global implementation slot limits, timeout, cancellation, process-group cleanup and crash reconciliation |
| Operator workflow | Project instructions, bundled Codex skill, structured MCP results, local configuration and an opt-in two-turn live Claude smoke test |

Phase 1 introduced request-bound execution. Phase 3 supersedes that execution model. Unresolved submodules require manual review. A failed first run without a native session ID can be inspected but cannot be resumed. Native authentication was unavailable during development, so the two-turn live test remains unverified.

## Phase 2 · Read-only dashboard

Complete. The supplied SvelteKit starter is built as a static client. FastAPI serves it and the monitoring API on one loopback port. The dashboard shares the bridge's task store, usage ledger, lock and Git review implementation.

- Overview shows current status counts, daily activity in UTC, recent events, recorded usage and service health.
- Tasks support search, repository/status filters, pagination and deep links to session metadata, logs, usage and diffs. Patch pages and filenames are independently paginated. A changed snapshot requires a fresh read.
- Usage reports preserve missing provider counters, reported zeros, time by agent/model and historical calls. Repository and settings views are read-only.
- Dashboard setup, startup and Chromium tests are documented. The browser suite verifies a mock implementation with a real Git worktree, mobile navigation, saved theme, polling, error recovery and direct task links. API tests exercise shared-ledger access, filtered queries, locking, credential masking and local-only reads.

The monitoring UI reads state transitions and bounded completed-attempt output. Phase 3 adds worker activity events to the same timeline.

## Phase 3 · Durable worker service

Implemented. Both MCP launchers submit implementations and corrections to the durable SQLite queue. A detached scheduler honors approval dependencies and the configured global worker limit. Independent supervisors record outcomes across client exits and scheduler restarts.

- Schema v2 migrates the existing ledger, keeps pending instructions private and charges quota only when claiming an eligible task.
- Any client can cancel an implementation. Queued cancellations consume no worker budget. Running cancellations and timeouts terminate the native process group.
- Restart reconciles interrupted attempts under the task lock and preserves partial work for review. Losing a supervisor terminates its native group. An interrupted prompt is never automatically replayed.
- Offline process tests exercise client exit, parallel dispatch, cross-chat cancellation, dependency approval, duplicate submissions, scheduler restart and supervisor failure. The dashboard continues to read the same task, log, diff and usage APIs.

## Phase 4 · Integration and operations

Implemented. A task can be explicitly integrated into a named local branch, then cleaned up in a separate call. The Linux installer registers the MCP bridge and links the Codex skill once for use in other projects.

- Integration verifies the approved final tree, target commit and working copy. Real Git tests cover divergent targets, conflicting changes, binary files, staged-only changes, unchanged submodules and interrupted publication.
- Cleanup checks actual file contents, ignored files, locks and submodule data. It preserves the task branch, integration commit, results and usage. The approved final diff remains available from the saved commit after the worktree is removed.
- The dashboard displays integration metadata and supports confirmed cancellation of a task and its queued dependants, with origin and stale-state checks.
- Linux commands install, start, enable, check and uninstall the services. A disposable-home installation was exercised with the real Codex CLI from a separate project. The authenticated Claude smoke test remains opt-in.

# Strauss dashboard

The SvelteKit client uses the FastAPI monitor on the local machine. The backend reads the orchestrator's existing SQLite ledger and registered task worktrees. Production uses a single loopback port for both the compiled frontend and the API.

## Run locally

From the repository root, run `bash scripts/dashboard.sh setup` followed by `bash scripts/dashboard.sh start`. This builds the client with Bun and installs FastAPI and Uvicorn in `.venv`. Open [the local dashboard](http://127.0.0.1:8765). The bridge and monitor should share the same `XDG_DATA_HOME` and `XDG_CONFIG_HOME`.

For frontend development, leave the monitor running on its default port and run `bun run dev` from this directory. Vite forwards `/api` requests to the local backend. The monitoring workflow uses the Python store. The starter's optional Drizzle example and its `DATABASE_URL` are independent of this workflow.

## Read endpoints

| Path                                 | Data                                                                                  |
| ------------------------------------ | ------------------------------------------------------------------------------------- |
| `/api/health`                        | Availability of the task database                                                     |
| `/api/overview?days=7`               | Current counts, recent activity and daily UTC history over 7, 14 or 30 days           |
| `/api/tasks`                         | Page of task summaries, with `q`, `status`, `repository`, `limit` and `offset`        |
| `/api/tasks/{id}`                    | Session, branch, worktree, latest result and error                                    |
| `/api/tasks/{id}/logs`               | State changes, worker activity and bounded completed-attempt output                   |
| `/api/tasks/{id}/diff`               | Redacted patch, changed paths, review ID and independent text/file page cursors       |
| `/api/usage`                         | Per-task calls and per-model counters, filterable by task, repository, agent or model |
| `/api/repositories`, `/api/settings` | Repository summaries and selected effective configuration                             |

Git review uses the saved base and current worktree. A busy, missing or unsupported worktree yields HTTP 409. Git hooks and external clean/smudge filters are disabled for HTTP reads. Patches can still contain sensitive project content. Treat the dashboard as local developer tooling.

The `waiting` status filter includes initial tasks (`queued`) and corrections waiting for a worker (`changes_requested`). Task detail includes `blocked_by` with each unresolved prerequisite and its state, alongside `cancellation_requested` while a running task is stopping.

The **Cancel task** control asks for confirmation before sending a same-origin POST to `/api/tasks/{id}/cancel`. The request uses the displayed task's `updated_at` as a quoted `If-Match` value. A stale revision returns HTTP 409. Cancellation also cancels waiting dependants. Integration and cleanup are explicit MCP operations. Their commit, target branch and removal timestamp appear in the Git workspace section.

## Checks

From this directory, run `bun run check` and `bun run lint`. The browser tests compile the client and launch a temporary FastAPI service on loopback port 18765. They create a disposable Git repository and use a mock Claude executable. The normal ledger is separate.

```bash
bun x playwright install chromium
bun run test:e2e
```

Alternatively, set `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH` to an installed Chrome or Chromium binary. Run the backend suite from the repository root with `.venv/bin/python -m unittest discover -s tests -v`.

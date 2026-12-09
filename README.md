# Agent orchestrator

Use Codex, Antigravity, Claude Code, or OpenCode as the orchestrator. The active orchestrator can route bounded tasks to its peers, ask for parallel advice, and review implementation changes in a separate Git worktree.

[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

---

## Quick start

On Linux, keep this checkout in a stable location. Install Python 3.12+, Git 2.38+, Codex CLI and Claude Code. The dashboard build uses Node.js 24 and Bun. Run the following from the Strauss checkout with your normal user account.

```bash
claude auth login
python3 scripts/strauss.py install
~/.local/bin/strauss start
```

The installer registers the local MCP bridge and links the orchestration skill for your projects. The start command brings up the worker scheduler and the [local dashboard](http://127.0.0.1:8765). Run `~/.local/bin/strauss health` to check the registration and both services. On a machine without a systemd user manager, the dashboard can run in a terminal. See [Linux operations and uninstall](scripts/README.md).

### Use it in your project

Open a Git checkout under your home directory with at least one commit. Start a fresh Codex chat there.

```bash
cd ~/projects/your-project
codex
```

For example, ask:

> Use the agent-orchestration skill to delegate a fix for empty parser input to Claude. Add a regression test, review the actual diff, and run the project's tests in the task worktree. Show me the result before integration.

The worker starts from your committed HEAD. Follow the task ID in the dashboard or ask Codex for its status in a later chat. When ready, ask “Integrate the approved task into my local `main` branch.” Substitute the branch you intend to update. You can then ask “Clean up that integrated task's worktree.” Integration and cleanup each require an explicit call.

### Manual MCP registration

For a bridge-only installation, choose the command for your lead CLI and run it from this checkout. The installer above already registers Codex. [Codex MCP documentation](https://developers.openai.com/codex/mcp/)

```bash
codex mcp add --env AGENT_ORCHESTRATOR_HOST=codex local-agents -- python3 "$PWD/src/agent_orchestrator.py"
agy mcp add --env AGENT_ORCHESTRATOR_HOST=agy local-agents python3 "$PWD/src/agent_orchestrator.py"
claude mcp add --scope user --env AGENT_ORCHESTRATOR_HOST=claude local-agents -- python3 "$PWD/src/agent_orchestrator.py"
opencode mcp add local-agents --global --env AGENT_ORCHESTRATOR_HOST=opencode -- python3 "$PWD/src/agent_orchestrator.py"
```

## Codex plugin

This repository also contains a local Codex plugin package (`plugin.json`, `mcp.json`, and the `agent-orchestration` skill). It bundles the MCP bridge and uses the same local coding CLIs and logins already configured on the computer. Python 3 and the peer CLIs must be installed locally.

From this repository directory, install it through the included personal marketplace:

```bash
codex plugin marketplace add .
codex plugin add agent-orchestrator@agent-orchestrator-local
```

Start a new Codex chat after installation so it loads the plugin's skill. This is a desktop-only local plugin because it starts local programs; public-directory submission for local MCP plugins requires partner approval.

Implementation submissions return as soon as the task is queued. Long synchronous research and consultation calls can exceed the plugin's default tool timeout. For those calls, keep the plugin enabled for its skill and register the bridge as a regular MCP server with a longer timeout. Disable the plugin's bundled server to avoid duplicate tools. In `~/.codex/config.toml`:

```toml
[plugins."agent-orchestrator@agent-orchestrator-local"]
enabled = true

[plugins."agent-orchestrator@agent-orchestrator-local".mcp_servers.local-agents]
enabled = false

[mcp_servers.local-agents]
command = "python3"
args = ["/absolute/path/to/agent-orchestrator/src/agent_orchestrator.py"]
tool_timeout_sec = 7500
default_tools_approval_mode = "prompt"

[mcp_servers.local-agents.env]
AGENT_ORCHESTRATOR_HOST = "codex"
```

Restart the CLIs after registering. Whichever one you launch is the lead for that session. It can delegate bounded work or ask peers for a second opinion. The bridge removes the active lead from its own peer list to prevent recursive calls. For implementation, it queues the task and returns its ID and planned worktree. The local execution service creates the worktree and runs the selected peer. The lead fetches the diff, reviews it and coordinates integration.

## Persistent implementation tasks

Give Codex the repository directory, requirements and acceptance checks. With the bridge registered, ask it to delegate implementation to Claude, review the actual changes and run those checks. Each implementation task has one stable task ID. A new task starts from committed HEAD. The result flags a dirty source checkout with `source_dirty`; existing tracked edits and untracked files stay in the source checkout.

| MCP operation | What Codex gets |
| --- | --- |
| `agent_catalog`, `consult_agents` | Configured providers and models, or bounded read-only advice from peers. |
| `delegate_agent` | In implement mode, queues the task and immediately returns its state, ID and planned worktree. Research mode keeps the upstream read-only workflow. |
| `list_tasks`, `task_status`, `task_result` | Filter by repository or status, inspect the task binding, and retrieve the original description and latest completed output. |
| `get_diff`, `get_logs` | Page through the Git patch, filenames or execution history. Git review includes new files and separately staged content. |
| `resume_agent` | Queue specific review feedback for the saved Claude session, branch and working directory. |
| `approve_task` | Record approval for the `review_id` returned by `get_diff`. Changes since review require another inspection. Integration remains a separate explicit Git operation. |
| `integrate_task` | Integrate the approved final working tree into an existing local branch at a specified commit. Returns the local integration commit. |
| `cleanup_task` | Remove the integrated worktree after validating its contents. Retains the worker branch, integration commit, results and usage. |
| `cancel_task`, `recover_task` | Cancel queued work or request termination of running work from any chat. Check an interrupted attempt after its execution lock is free. |
| `usage_report` | Look up actual CLI-reported counters by task, provider and requested model. Missing counters stay unavailable. |

For example, the following arguments to `delegate_agent` start a task. Replace the path with an existing local Git checkout under your home directory.

```json
{"task_id":"parser-empty-input","session_id":"parser-maintenance","agent":"claude","mode":"implement",
 "cwd":"/home/you/projects/parser","title":"Handle empty input","task":"Handle empty input and add a regression test."}
```

Poll `task_status` until the task reaches `awaiting_review`. Use `get_diff({"task_id":"parser-empty-input"})` and independently run the relevant tests **in the returned worktree**. For a correction, call `resume_agent({"task_id":"parser-empty-input","feedback":"The whitespace-only case still fails. Cover it in the regression test."})`. Wait for the correction to reach `awaiting_review`, inspect the new diff, run the tests again, then pass the latest `review_id` and `task_id` to `approve_task`.

For explicit integration, pass the task ID, approved review ID, local `target_branch` and its full `expected_head` (for example, from `git rev-parse refs/heads/main`). Integration uses your local Git commit identity. A checked-out target must be clean. Allow the operation to finish before switching branches or editing that checkout. Git can combine nonconflicting target commits made since submission. If the branch moved or a conflict prevents integration, inspect the target and worker before retrying.

`cleanup_task` takes the task ID and approved review ID. Extra files such as ignored build products or a populated submodule may need your attention first. After removal, `get_diff` and the dashboard's Diff tab read the approved final snapshot from the integration commit.

`session_id` identifies the caller's chat. Claude supplies its own `claude_session_id`. Keep the same `task_id` throughout review. The default limits are three automated corrections, four total agent launches and three distinct peers per task. A consultation consumes one launch per peer. When a limit is reached, hand the decision to the user.

### Local worker service

The first implementation submission starts a detached scheduler. You can close Codex, open a new chat, and use the same task ID to read its status, cancel it, or review the result. A separate supervisor records each active attempt, including while the scheduler is stopped. To inspect, pause or restart dispatch from the repository root, run the appropriate command below.

```bash
python3 src/task_service.py status
python3 src/task_service.py stop
python3 src/task_service.py start
```

Stopping the scheduler pauses new launches. Active workers keep their deadlines and accept cancellation requests. The start command or another implementation submission or correction resumes dispatch. After a machine reboot, run the start command to recover the queue. The scheduler records interrupted attempts and preserves their worktrees for inspection. Use `resume_agent` when an interrupted task has a saved Claude session and needs another pass.

Supply `dependencies` as a list of existing task IDs. A task waits for approval of every prerequisite and for a free worker slot. `task_status.blocked_by` shows outstanding prerequisites and their states. A failed prerequisite can be corrected. Cancelling a prerequisite also cancels its queued dependants. Each worktree uses the commit captured at submission. If a task needs another task's code, integrate that change into the intended base before submitting it.

The scheduler uses the same local account, native CLI login and XDG directories as the bridge. Worktrees share the account's permissions. Delegate in trusted repositories using the native CLI permission settings.

For a concrete complex-task example, including an end-to-end DAG and sample MCP calls, see [the Russian workflow guide](docs/example-complex-task.ru.md). It shows how independent read-only analysis, isolated implementation, and review are intended to reduce reliance on one agent's first framing without promising to eliminate model bias.

## Local monitoring dashboard

From the repository root, install the optional dashboard dependencies and build the SvelteKit starter once. The setup command requires Python 3.12+, Node.js 24 and Bun. Re-run setup after changing dashboard code or dependencies.

```bash
bash scripts/dashboard.sh setup
bash scripts/dashboard.sh start
```

Open [the dashboard](http://127.0.0.1:8765). FastAPI serves the UI and monitoring API on one loopback port. The task detail page also provides confirmed cancellation of queued or running work. To choose another port, set `STRAUSS_PORT` when starting. Stop the foreground server with Ctrl+C.

Use the same account and `XDG_DATA_HOME` as the MCP bridge to monitor its SQLite ledger. A fresh ledger displays zero tasks. Overview, tasks, logs and usage refresh every five seconds while the page is visible. The log timeline records state changes, worktree preparation and native worker activity. The bounded worker result appears when the attempt finishes. Select **Diff** on a task to inspect its current patch and changed files. **Usage** preserves zero and missing counters separately. **Settings** displays the configuration loaded by the monitoring process.

![Phase 2 overview with one mock implementation awaiting review](docs/screenshots/phase-2-overview.png)

The screenshot uses the isolated browser-test fixture. See the [dashboard development guide](dashboard/README.md) for the API, development server and verification commands.

## Configuration

Each CLI stores its own MCP connection. The commands above record an absolute script path and select the active lead with `AGENT_ORCHESTRATOR_HOST`. Agent and model preferences are shared in `~/.config/agent-orchestrator/config.json`; the bridge reads this file when each CLI starts.

Give each agent separate `research` (complex analysis and consultation) and `implement` (making changes) models. Named profiles can override them for a particular task. If a model is missing, the CLI uses its own configured default. For example:

```json
{
  "default_profile": "balanced",
  "profiles": {
    "balanced": {"description": "Normal choices", "models": {}},
    "strong": {
      "description": "Use the stronger model for difficult tasks",
      "models": {
        "claude": "sonnet",
        "opencode": "provider/model-id"
      }
    }
  },
  "agents": {
    "claude": {
      "preferred_models": {
        "research": "opus",
        "implement": "sonnet"
      }
    }
  }
}
```

The leading agent can pass `profile: "strong"` to `delegate_agent` or `consult_agents`. Consultation and research use the `research` model; implementation uses the `implement` model. To add a CLI, add an entry under `agents` with its executable, label, mode arguments and task arguments; the example in [the configuration guide](docs/configuration.md) shows the complete entry. Commands are passed as argument arrays without a shell. Restart the leading CLI after editing the file.

Codex-specific timeout and approval settings go in `~/.codex/config.toml`:

| Setting | Value | What it does |
| --- | --- | --- |
| `tool_timeout_sec` | `7500` | Allows long synchronous research and consultation calls. |
| `default_tools_approval_mode` | `"prompt"` | Asks before a model invokes a bridge tool. |

The bridge searches `PATH` for configured executables. Override built-in paths with `AGY_BIN`, `CLAUDE_BIN`, or `OPENCODE_BIN`; custom agent `my-agent` can use `AGENT_ORCHESTRATOR_BIN_MY_AGENT`. The variable must point to an installed executable. Authentication remains in each CLI; the bridge passes a model only when one is set in the selected profile or as the agent's preference for that role.

| Bridge limit | Default | What it limits |
| --- | --- | --- |
| Task length | 20,000 characters | A single delegated prompt. |
| Consultation timeout | 7200 seconds | Each read-only agent call. |
| Implementation timeout | 7200 seconds | One implementation call. |
| Returned agent output | 18,000 characters | The tail of each CLI response. |
| Consultation agents | 3 | Maximum parallel opinions. |

## How it works

The active host calls the bridge over MCP (Model Context Protocol) using standard input and output. The bridge starts each provider's own CLI, so authentication stays in that CLI. Consultation runs up to three child processes concurrently. Implementation records the base commit, creates a unique branch and worktree, runs one peer there, and returns the resulting state for the lead to review. See the [architecture audit](ARCHITECTURE.md) and [implementation roadmap](ROADMAP.md).

## Development

The MCP bridge uses the Python standard library. To include FastAPI tests after dashboard setup, use `.venv/bin/python` in the commands below.

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q src
```

## License

[MIT](LICENSE), © Alexander Blinov.

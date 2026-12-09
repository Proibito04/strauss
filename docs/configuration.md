# Configuration

The bridge reads `~/.config/agent-orchestrator/config.json` at startup. Set `XDG_CONFIG_HOME` to use a different configuration directory. The file is shared by all orchestrator hosts on this machine.

## Model preferences

Give each agent a separate model for `research` (complex analysis and consultation) and `implement` (making changes). Define named profiles for exceptions, then pass the profile name to `delegate_agent` or `consult_agents` when needed:

```json
{
  "default_profile": "balanced",
  "profiles": {
    "balanced": {
      "description": "Use each agent's preferred model",
      "models": {}
    },
    "strong": {
      "description": "Use selected models for harder tasks",
      "models": {
        "agy": "MODEL_SLUG_FROM_AGY",
        "claude": "sonnet",
        "opencode": "provider/model-id"
      }
    }
  },
  "agents": {
    "claude": {"preferred_models": {"research": "opus", "implement": "sonnet"}},
    "opencode": {"preferred_models": {"research": "provider/strong-model", "implement": "provider/fast-model"}}
  }
}
```

Replace the example identifiers with models available in the corresponding CLI. A model in the selected profile takes precedence over the role-specific `preferred_models`; the legacy `preferred_model` is a fallback for both roles. If neither is set, the bridge leaves model selection to the CLI. Codex CLI, Antigravity, and Claude Code accept their model identifier with `--model`; OpenCode uses its provider-qualified model identifier. Codex runs research in read-only mode and implementation with workspace-write access. See the [Codex CLI reference](https://developers.openai.com/codex/cli/reference), [Antigravity CLI guide](https://antigravity.google/docs/cli/headless/), [Claude Code CLI reference](https://docs.anthropic.com/en/docs/claude-code/cli-usage), and [OpenCode model guide](https://opencode.ai/docs/models/).

The bridge requests structured output from each CLI and stores the input, output, cache, and reasoning token counts the CLI reports in `~/.local/share/agent-orchestrator/usage.sqlite3` (or `$XDG_DATA_HOME/agent-orchestrator/usage.sqlite3`). The usage ledger stores call metadata and counters. Separate task tables in that same private file hold implementation descriptions, bounded worker results, review events and session IDs. Git patches are generated on request. Use `usage_report` for recent task totals or details for a `task_id`. Filter by exact agent, model or repository. Follow `next_offset` for calls or recent tasks and `next_group_offset` with a task ID for additional model groups. Reuse a `task_id` across calls to group them. Totals are per agent and requested model: the report never adds counters across different agents or models, because providers account for cache and reasoning tokens differently. Each counter shows its sum and coverage as `(calls reporting it / calls)`; a missing count (`unavailable`) is not treated as zero, while a reported zero is. Cache counters retain the provider's own categories; the report does not infer a shared relationship between cached and ordinary input. The bridge does not estimate counts or money.

The bridge includes a `native` profile when no configuration file exists. If the file exists, its `default_profile` must name one of the configured profiles. An omitted `profile` uses this default.

Each `delegate_agent` and `consult_agents` call requires a `task_id` and a `session_id`. Reuse one `task_id` across all calls for the same task, and create a new `task_id` when moving to a new task in the same chat; reuse `session_id` for the chat. By default, the bridge atomically allows at most four launched agent calls and three distinct peer agents per `task_id` (configurable via top-level `max_task_calls`/`max_task_peers` or `max_session_calls`/`max_session_peers` integers in `config.json`). A consultation with two agents uses two call slots. `usage_report` accepts `task_id` to inspect usage and the remaining budget for that task. This is a hard limit per supplied identifier; it cannot authenticate that an identifier corresponds to a particular task.

## Persistent execution settings

Add the following top-level object to `config.json`. Restart the MCP server to load changes to its tool configuration. Run `python3 src/task_service.py stop` followed by `python3 src/task_service.py start` after changing the scheduler limit or its launch environment.

```json
{
  "execution": {
    "max_workers": 4,
    "timeout_seconds": 7200,
    "max_corrections": 3,
    "worktree_root": "~/.agent-orchestrator/worktrees"
  }
}
```

`max_workers` (1–64) limits simultaneous implementation attempts sharing the database. At capacity, a submission stays queued and the scheduler claims it automatically when a slot becomes available. `timeout_seconds` (1–86400) applies to each implementation attempt. `max_corrections` (0–100) applies per task together with its total call budget. Use an absolute or home-relative worktree storage path outside existing Git checkouts. Configure Claude permissions through its own settings. The default implementation adapter inherits those settings.

Optional `parent_task_id` and `dependencies` refer to existing tasks. A task can be submitted while its dependencies are pending. It starts after every dependency is approved or integrated and capacity is available. When a task depends on another task's code, integrate the prerequisite into the intended base before delegating the dependent task.

Store the ledger on a trusted local filesystem. The queue retains the full original task or correction privately until a worker claims it or it is cancelled. Task descriptions, feedback and results exposed to clients mask common credential formats. Arbitrary output and explicitly requested source diffs can contain sensitive project data. The local Claude transcript follows Claude's own storage and permission settings.

## Isolated Claude implementation on Linux

Set `execution.claude_worker_image` to an immutable local Docker image ID to run implementation tasks and corrections with worktree-scoped tools. Build the image on the worker host and get its ID with:

```bash
docker build -f src/worker.Dockerfile -t strauss-worktree-worker:local src
docker image inspect --format '{{.Id}}' strauss-worktree-worker:local
```

The host needs local Docker Engine, bubblewrap, socat, and a signed-in native Claude Code installation on Debian or Ubuntu. The controller reads the existing Linux Claude OAuth credential through a read-only mount and keeps its conversation state per task. If the sign-in expires, renew it with Claude Code on the host. A missing image, credential or isolation component fails the attempt.

Claude uses one worktree command tool. It can read and edit the assigned checkout, run dependency installations, tests and builds, and make local commits. Each command runs as the invoking non-root UID in a container with a read-only runtime, private temporary storage, a separate network namespace and ordinary outbound network access. The checkout and its private Git database persist across tool calls. The executor receives neither host credentials nor a Docker socket.

On return, the supervisor validates the worker’s commit and staged tree before updating its task branch. Uncommitted files remain available for review. Approval and integration use the normal task workflow. The image includes Node, Bun, Python, Git and a native build toolchain. Rebuild and update the image ID to change those tools.

When resuming a task created before isolation, Strauss starts a private Claude session with the original assignment, the latest feedback and the existing worktree. Later corrections reuse that private conversation.

## MCP call timeout

Implementation and correction submissions only wait for local validation and enqueueing. For synchronous research and consultation, allow time for the configured CLI timeout and shutdown when setting the host MCP timeout. Configure the per-server timeout in each client:

| Client | Configuration |
| --- | --- |
| Codex | `~/.codex/config.toml`: `[mcp_servers.local-agents]` → `tool_timeout_sec = 7500` |
| Antigravity | `~/.gemini/config/mcp_config.json`: `mcpServers.local-agents.timeoutSeconds = 7500` |
| Claude Code | `~/.claude.json`: `mcpServers.local-agents.timeout = 7500000` (milliseconds) |
| OpenCode | `~/.config/opencode/opencode.jsonc`: `mcp.servers.local-agents.timeout.execution = 7500000` (milliseconds) |

The Codex plugin's bundled MCP server uses the host's 60-second default. For long calls, keep its skill enabled and use the regular MCP registration with `tool_timeout_sec` above; disable the bundled server to avoid duplicate tools.

## Add a CLI agent

Add an entry under `agents`. The bridge builds a subprocess argument list directly; it does not run the configured command through a shell.

```json
{
  "agents": {
    "my-agent": {
      "command": "my-agent",
      "label": "My coding agent",
      "preferred_model": "model-name",
      "preferred_models": {
        "research": "reasoning-model",
        "implement": "coding-model"
      },
      "model_args": ["--model", "{model}"],
      "args": {
        "research": ["--plan"],
        "implement": ["--accept-edits"]
      },
      "task_args": {
        "research": ["--prompt", "{task}"],
        "implement": ["--prompt", "{task}"]
      }
    }
  }
}
```

Required fields are `command`, `label`, `args`, and `task_args`. Both modes are required. `model_args` is optional and is added only when a model is configured. Optional `parser` (`codex`, `claude`, `agy`, `opencode`, or `plain`) reuses structured output and token-usage parsing from a built-in CLI. Supported placeholders are `{task}`, `{model}`, `{agent}`, and `{mode}`. Each array item becomes one command-line argument, so spaces in a task stay within its argument. To disable a built-in agent without removing its settings, set `"enabled": false`.

For a custom agent named `my-agent`, set `AGENT_ORCHESTRATOR_BIN_MY_AGENT` in the MCP server environment to override its executable path. Built-in path overrides are `AGY_BIN`, `CLAUDE_BIN`, and `OPENCODE_BIN`.

After changing the file, restart the host application so it reloads the agent list and profile choices in the MCP tool schemas.

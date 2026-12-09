# Linux setup and service commands

Keep this Strauss checkout in a stable location. Install Git, Python 3.12+, Codex CLI and Claude Code. The first dashboard build also uses Node.js 24 and Bun. Sign in to Claude with its native CLI and run these commands from the Strauss checkout.

```bash
claude auth login
python3 scripts/strauss.py install
~/.local/bin/strauss start
~/.local/bin/strauss health
```

Installation registers a global stdio server named `local-agents` through the Codex CLI, links the `agent-orchestration` skill in `~/.agents/skills`, installs two user service definitions and creates the per-user `~/.local/bin/strauss` command. Each installation rebuilds the dashboard from the checkout and resolves its locked dependencies from the local cache first. Re-running install accepts an existing matching registration. A conflicting registration or file is reported before changes. [Codex MCP configuration](https://developers.openai.com/codex/mcp/)

Open a fresh Codex chat from a Git project under your home directory. The project needs an initial commit. Ask Codex to use the `agent-orchestration` skill and `local-agents` to delegate a task, test its worktree and show you the diff. Pick a separate task ID for each independent change. The dashboard is at [127.0.0.1:8765](http://127.0.0.1:8765).

| Command | Effect |
| --- | --- |
| `strauss start` | Starts the scheduler and monitor for the current login. On systems without a user systemd manager, runs the monitor in the foreground. |
| `strauss health` | Checks the Codex registration, scheduler lock and loopback database health endpoint. Returns a nonzero exit code when a check fails. |
| `strauss stop` | Stops the managed monitor and pauses dispatch. Active workers can finish. A new task submission can start dispatch again. |
| `strauss enable` | Enables both user services at login and starts them now. |
| `strauss run` | Starts the scheduler and runs the monitor in this terminal. Ctrl+C closes the foreground monitor. |
| `strauss uninstall` | Stops and disables the managed services, removes the installed links, launcher and installer-owned Codex registration. Preserves ledgers, config, worktrees, task branches and the Strauss checkout. |

Use the full path `~/.local/bin/strauss` if that directory is outside your shell's PATH. The start command reuses a running Phase 4 monitor when it belongs to this checkout and ledger. A different or older monitor needs to release the port before Strauss can serve this dashboard. You can also keep your existing monitor running and let the next implementation submission start the scheduler. Run `health` from another terminal while it is active.

The service launcher records the installation's XDG data/config paths, executable search path, native CLI binary overrides and monitor port. Set `STRAUSS_PORT` when installing to choose another port. To apply new service environment settings, re-run the installer from this checkout, then stop and start the services. In the user manager, `journalctl --user -u strauss-scheduler.service -u strauss-dashboard.service` shows service diagnostics. Inspect the active MCP registration with `codex mcp get local-agents`. Keep your CLI authentication in its own local store.

The standalone `bash scripts/dashboard.sh setup` command rebuilds the monitor after a frontend or dependency change. `bash scripts/dashboard.sh start` serves just the monitor in the foreground. The bundled plugin entry point `codex_plugin_mcp.py` starts the same stdio bridge with Codex selected as the host.

"""Run the trusted model client separately from the worktree command executor."""
import json
import os
from pathlib import Path
import re
import stat
import sysconfig
import uuid


_HOME = "/home/controller"
_SOCKET = "/ipc/tools.sock"
_TOOL = "mcp__worktree__run"
_CLIENT = "/usr/bin/claude"


def controller_command(claude_binary, state_dir, ipc_dir, task, *, model=None,
                       resume_session_id=None, credential_file=None, original_assignment=None):
    """Return a bubblewrap invocation with no project mount or native Claude tools.

    The supervisor owns state_dir (one per task) and has already bound tools.sock.
    A fresh process uses the same private state on each correction so Claude's
    own resume flag finds its transcript.
    """
    state = Path(state_dir)
    if not state.is_absolute() or state != state.resolve():
        raise ValueError("Claude controller state must use an absolute, canonical directory")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = state.stat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("Claude controller state must be a private directory owned by this user")
    client = Path(claude_binary).resolve(strict=True)
    if not client.is_file() or not os.access(client, os.X_OK):
        raise ValueError("Claude controller needs the installed native Claude executable")
    socket = Path(ipc_dir) / "tools.sock"
    if not socket.is_absolute() or socket != socket.resolve() or not socket.is_socket():
        raise ValueError("The trusted worktree executor socket must exist before Claude starts")
    credentials = Path(credential_file or (Path.home() / ".claude" / ".credentials.json"))
    if (not credentials.is_absolute() or credentials != credentials.resolve()
            or not credentials.is_file() or credentials.stat().st_uid != os.getuid()):
        raise ValueError("Sign in to Claude Code on the host to provide its Linux OAuth credential")

    command = [
        "/usr/bin/bwrap", "--unshare-all", "--share-net", "--cap-drop", "ALL",
        "--new-session", "--die-with-parent", "--clearenv",
        "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
        "--dir", "/controller", "--chdir", "/controller",
        "--bind", str(state), _HOME,
        "--ro-bind", str(credentials), f"{_HOME}/.claude/.credentials.json",
        "--ro-bind", str(socket), _SOCKET,
        "--ro-bind", str(client), _CLIENT,
        "--ro-bind", str(Path("/usr/bin/socat").resolve(strict=True)), "/usr/bin/socat",
        "--ro-bind", str(Path("/bin/sh").resolve(strict=True)), "/bin/sh",
    ]
    # Mount the distro's dynamic linker, libraries, CA bundle and resolver files.
    # No host config directory, home, agent socket or Docker socket is visible.
    arch = sysconfig.get_config_var("MULTIARCH")
    if not arch:
        raise RuntimeError("The Claude controller requires a Debian-style Linux runtime")
    lib = "/usr/lib/" + arch
    command += ["--ro-bind", lib, lib, "--symlink", "usr/lib", "/lib"]
    if Path("/usr/lib64").is_dir():
        command += ["--ro-bind", "/usr/lib64", "/usr/lib64", "--symlink", "usr/lib64", "/lib64"]
    for path in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf",
                 "/etc/ssl/certs/ca-certificates.crt"):
        command += ["--ro-bind", str(Path(path).resolve(strict=True)), path]
    for key, value in {
        "HOME": _HOME, "PATH": "/usr/bin:/bin", "SHELL": "/bin/sh", "LANG": "C.UTF-8",
        "NO_COLOR": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
    }.items():
        command += ["--setenv", key, value]

    relay = {"mcpServers": {"worktree": {
        "command": "/usr/bin/socat", "args": ["STDIO", "UNIX-CONNECT:" + _SOCKET],
    }}}
    command += [
        "--", _CLIENT, "--print", "--output-format", "json", "--tools", "",
        "--allowedTools", _TOOL, "--permission-mode", "dontAsk",
        "--strict-mcp-config", "--mcp-config", json.dumps(relay),
        "--disable-slash-commands", "--setting-sources", "", "--no-chrome",
        "--append-system-prompt",
        "Your only worktree tool is mcp__worktree__run. Use it for file access, commands, "
        "tests, builds, and local Git commits in the assigned worktree.",
    ]
    if model:
        if not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:\[\]-]*", model):
            raise ValueError("Invalid Claude model name")
        command += ["--model", model]
    if resume_session_id is not None:
        if not isinstance(resume_session_id, str):
            raise ValueError("Claude session_id must be a UUID")
        session = str(uuid.UUID(resume_session_id))
        if session != resume_session_id.lower():
            raise ValueError("Claude session_id must be a UUID")
        transcript = state / ".claude" / "projects" / "-controller" / (session + ".jsonl")
        if original_assignment and not transcript.is_file():
            # Keep the task's existing UUID when opening its first private conversation.
            command += ["--session-id", session]
            task = "Original assignment:\n" + original_assignment + "\n\nCurrent request:\n" + task
        else:
            command += ["--resume", session]
    if not isinstance(task, str) or not task.strip() or "\0" in task:
        raise ValueError("Claude needs a non-empty task")
    return command + ["--", task]

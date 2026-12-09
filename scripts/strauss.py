"""Install Strauss for a Linux user and operate its local services."""
import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "strauss.py"
SERVICE = ROOT / "src" / "task_service.py"
BRIDGE = ROOT / "src" / "agent_orchestrator.py"
DASHBOARD = ROOT / "scripts" / "dashboard.sh"
UNITS = ("strauss-scheduler.service", "strauss-dashboard.service")
NAME = "local-agents"
OWNER = "STRAUSS_INSTALL_ROOT"


def run(*args, capture=False, check=True, **kwargs):
    return subprocess.run(args, text=True, check=check, capture_output=capture, **kwargs)


def config_dir():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def data_dir():
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def environment():
    # GUI Codex and the service manager may have a shorter PATH than the shell.
    paths = [p for p in os.get_exec_path() if os.path.isabs(p)]
    values = {"PATH": os.pathsep.join(paths), "XDG_DATA_HOME": str(data_dir()), "XDG_CONFIG_HOME": str(config_dir())}
    for key in ("CLAUDE_BIN", "AGY_BIN", "OPENCODE_BIN", "CODEX_BIN"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def registration():
    result = run("codex", "mcp", "list", "--json", capture=True, cwd=Path.home())
    return next((r for r in json.loads(result.stdout) if r["name"] == NAME), None)


def compatible(row):
    transport = row["transport"]
    command = transport.get("command", "")
    env = transport.get("env") or {}
    return (row.get("enabled") and transport.get("type") == "stdio"
            and Path(command).name.startswith("python")
            and all(key not in env or Path(env[key]).resolve() == path.resolve()
                    for key, path in (("XDG_CONFIG_HOME", config_dir()), ("XDG_DATA_HOME", data_dir())))
            and ((transport.get("args") == [str(BRIDGE)]
                  and env.get("AGENT_ORCHESTRATOR_HOST") == "codex")
                 or transport.get("args") == [str(ROOT / "scripts" / "codex_plugin_mcp.py")]))


def links():
    units = config_dir() / "systemd" / "user"
    return {**{units / name: ROOT / "scripts" / "systemd" / name for name in UNITS},
            Path.home() / ".agents" / "skills" / "agent-orchestration": ROOT / "skills" / "agent-orchestration"}


def same_link(path, target):
    return path.is_symlink() and path.resolve() == target


def launcher_path():
    return Path.home() / ".local" / "bin" / "strauss"


def launcher_body():
    env = environment()
    runtime = {k: env.pop(k) for k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME")}
    runtime["STRAUSS_PORT"] = str(port())
    settings = "".join(f"export {k}={shlex.quote(v)}\n" for k, v in runtime.items())
    exports = "".join(f"    export {k}={shlex.quote(v)}\n" for k, v in env.items())
    body = (settings + 'case "$1" in\n  unit-*)\n' + exports + '    ;;\nesac\n'
            + f'exec {shlex.quote(sys.executable)} {shlex.quote(str(SCRIPT))} "$@"\n')
    digest = hashlib.sha256(body.encode()).hexdigest()
    return f"#!/bin/sh\n# Strauss launcher {digest}\n{body}"


def owns_launcher(path):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 128 * 1024:
        return False
    first, _, content = path.read_bytes().partition(b"\n")
    marker, _, body = content.partition(b"\n")
    if first != b"#!/bin/sh" or marker != b"# Strauss launcher " + hashlib.sha256(body).hexdigest().encode():
        return False
    return body.endswith(f' {shlex.quote(str(SCRIPT))} "$@"\n'.encode())


def write_launcher(launcher):
    content = launcher_body()
    if launcher.is_file() and launcher.read_text() == content:
        return
    launcher.parent.mkdir(parents=True, exist_ok=True)
    temporary = launcher.with_name(f".strauss-{uuid.uuid4().hex}")
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o700)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
        if owns_launcher(launcher):
            temporary.replace(launcher)
        else:
            os.link(temporary, launcher)
    finally:
        temporary.unlink(missing_ok=True)


def manager():
    return (shutil.which("systemctl") and
            run("systemctl", "--user", "show", "--property=Version", "--value", capture=True, check=False).returncode == 0)


def units_owned():
    for path, target in links().items():
        if path.name in UNITS and not same_link(path, target):
            raise ValueError(f"Run install first. Expected the Strauss user service at {path}")


def install():
    row = registration()
    if row and not compatible(row):
        raise ValueError("Codex already has a different or disabled local-agents registration. "
                         "Inspect it with 'codex mcp get local-agents' before installing.")
    launcher = launcher_path()
    if os.path.lexists(launcher) and not owns_launcher(launcher):
        raise ValueError(f"An existing launcher already uses {launcher}")
    for path, target in links().items():
        if os.path.lexists(path) and not same_link(path, target):
            raise ValueError(f"An existing file already uses {path}")
    run("bash", DASHBOARD, "setup")
    if not row:
        env = environment() | {"AGENT_ORCHESTRATOR_HOST": "codex", OWNER: str(ROOT)}
        options = [arg for key, value in env.items() for arg in ("--env", f"{key}={value}")]
        run("codex", "mcp", "add", NAME, *options, "--", sys.executable, BRIDGE, cwd=Path.home())
    write_launcher(launcher)
    for path, target in links().items():
        if not path.is_symlink():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(target)
    if manager():
        run("systemctl", "--user", "daemon-reload")
    print(f"Installed {launcher}. Open a new Codex chat from your target Git project.")


def port():
    value = int(os.environ.get("STRAUSS_PORT", "8765"))
    if not 1 <= value <= 65535:
        raise ValueError("STRAUSS_PORT must be between 1 and 65535")
    return value


def dashboard_identity():
    # The probe must stay on loopback even when HTTP proxy variables are set.
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port(), timeout=1)) as conn:
        try:
            conn.request("GET", "/api/health?identify=true")
            response = conn.getresponse()
            body = json.loads(response.read(4096))
            if response.status == 200 and body.get("status") == "ok":
                ledger = (data_dir() / "agent-orchestrator/usage.sqlite3").resolve()
                expected = hashlib.sha256(os.fsencode(ROOT) + b"\0" + os.fsencode(ledger)).hexdigest()
                return "matching" if body.get("instance") == expected else "other"
        except (OSError, ValueError, http.client.HTTPException, AttributeError):
            pass
    return "unavailable"


def health():
    row = registration() if shutil.which("codex") else None
    status = run(sys.executable, SERVICE, "status", capture=True)
    checks = {"Codex MCP": bool(row and compatible(row)), "Scheduler": json.loads(status.stdout)["running"],
              f"Dashboard http://127.0.0.1:{port()}": dashboard_identity() == "matching"}
    for name, healthy in checks.items():
        print(f"{name}  {'ok' if healthy else 'unavailable'}")
    return 0 if all(checks.values()) else 1


def start(action):
    endpoint = dashboard_identity()
    if endpoint == "other":
        raise ValueError(f"A different or older monitor is using port {port()}. "
                         "Close it before starting this checkout's dashboard.")
    if action == "enable" or (action == "start" and manager()):
        units_owned()
        if action == "enable":
            run("systemctl", "--user", "enable", *UNITS)
        launch = [UNITS[0]] if endpoint == "matching" else UNITS
        run("systemctl", "--user", "start", *launch)
        deadline = time.monotonic() + 8
        while dashboard_identity() != "matching":
            if time.monotonic() >= deadline:
                raise ValueError("Dashboard did not become ready. See journalctl --user -u strauss-dashboard.service")
            time.sleep(0.1)
    else:
        run(sys.executable, SERVICE, "start")
        if endpoint != "matching":
            print("Serving the dashboard in this terminal. Ctrl+C closes the dashboard.", flush=True)
            os.execlp("bash", "bash", str(DASHBOARD), "start")
    print(f"Dashboard http://127.0.0.1:{port()}")


def stop():
    if manager():
        units_owned()
        run("systemctl", "--user", "stop", *reversed(UNITS))
    if (data_dir() / "agent-orchestrator/usage.sqlite3.service").is_dir():
        run(sys.executable, SERVICE, "stop")
    print("Dispatch paused. A dashboard started in the foreground can be closed with Ctrl+C.")


def uninstall():
    owned = [p.name for p, target in links().items() if p.name in UNITS and same_link(p, target)]
    online = manager()
    if owned and online:
        run("systemctl", "--user", "disable", "--now", *owned)
    if owned and (data_dir() / "agent-orchestrator/usage.sqlite3.service").is_dir():
        run(sys.executable, SERVICE, "stop")
    row = registration() if shutil.which("codex") else None
    if row and (row["transport"].get("env") or {}).get(OWNER) == str(ROOT):
        if row["transport"].get("args") == [str(BRIDGE)]:
            run("codex", "mcp", "remove", NAME, cwd=Path.home())
    for path, target in links().items():
        if same_link(path, target):
            if path.name in owned:
                enabled = path.parent / "default.target.wants" / path.name
                if same_link(enabled, target):
                    enabled.unlink()
            path.unlink()
    if owns_launcher(launcher_path()):
        launcher_path().unlink()
    if online:
        run("systemctl", "--user", "daemon-reload")
    print("Uninstalled the Strauss registration and launchers owned by this checkout. "
          "Task history, repositories and worktrees are retained.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = ("install", "start", "health", "stop", "enable", "run", "uninstall")
    if sys.argv[1:] == ["unit-scheduler"]:
        os.execl(sys.executable, sys.executable, str(SERVICE), "run")
    if sys.argv[1:] == ["unit-pause"]:
        os.execl(sys.executable, sys.executable, str(SERVICE), "stop")
    if sys.argv[1:] == ["unit-dashboard"]:
        os.execlp("bash", "bash", str(DASHBOARD), "start")
    parser.add_argument("action", choices=actions)
    action = parser.parse_args().action
    if action in ("install", "uninstall"):
        directory = config_dir() / "agent-orchestrator"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (directory / "install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            (install if action == "install" else uninstall)()
    elif action in ("enable", "run", "start"):
        start(action)
    elif action == "stop":
        stop()
    else:
        return health()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        # CLI argument arrays can include local paths and environment settings.
        message = f"{exc.cmd[0]} exited with code {exc.returncode}" if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        sys.exit(message)

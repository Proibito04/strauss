"""MCP command executor running inside a single task's isolated container."""
import ctypes
import errno
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import time


SOCKET_PATH = "/ipc/tools.sock"
MAX_REQUEST = 1024 * 1024
MAX_OUTPUT = 64 * 1024
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
RUN_TOOL = {
    "name": "run",
    "description": (
        "Run a shell command inside the assigned worktree container. Each call starts "
        "in the assigned project directory under /work. Use commands to inspect and "
        "edit files, run tests and builds, and make local Git commits. Files persist "
        "between calls. Background processes end with their command."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "minLength": 1},
            "timeout": {"type": "integer", "minimum": 1, "maximum": 900, "default": 120},
        },
        "required": ["command"],
        "additionalProperties": False,
    },
}


def become_subreaper():
    # Orphaned build children, including detached sessions, must return to this server.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # Linux PR_SET_CHILD_SUBREAPER
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def reap_children():
    # Calls are serialized, so every remaining child belongs to the completed command.
    children_path = Path(f"/proc/self/task/{os.getpid()}/children")
    deadline = time.monotonic() + 5
    while True:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return
        for pid in children_path.read_text().split():
            try:
                os.kill(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
        if time.monotonic() >= deadline:
            raise RuntimeError("The executor could not reap all command children.")
        time.sleep(0.01)


def run_command(command, timeout, cwd):
    log = bytearray()
    total = 0
    deadline = time.monotonic() + timeout
    timed_out = False

    def retain(chunk):
        nonlocal total
        total += len(chunk)
        log.extend(chunk)
        if len(log) > MAX_OUTPUT:
            del log[:-MAX_OUTPUT]

    with subprocess.Popen(
        ["/bin/sh", "-c", command], cwd=cwd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
    ) as proc:
        try:
            with selectors.DefaultSelector() as streams:
                streams.register(proc.stdout, selectors.EVENT_READ)
                while proc.poll() is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    if streams.select(min(0.1, remaining)):
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if chunk:
                            retain(chunk)
                        else:
                            streams.unregister(proc.stdout)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            reap_children()
        while chunk := proc.stdout.read(65536):
            retain(chunk)

    status = f"Timed out after {timeout} seconds" if timed_out else f"Exit code {proc.returncode}"
    if total > len(log):
        status += f" ({total - len(log)} earlier output bytes omitted)"
    return {
        "isError": timed_out or proc.returncode != 0,
        "content": [{"type": "text", "text": status + "\n" + log.decode("utf-8", "replace")}],
    }


def error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def dispatch(message, cwd):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return error(None, -32600, "Invalid JSON-RPC request")
    method = message.get("method")
    request_id = message.get("id")
    if not isinstance(method, str) or ("id" in message and type(request_id) not in (int, str)):
        return error(None, -32600, "Invalid method or request id")
    if "id" not in message:
        return None  # JSON-RPC notifications do not receive responses.
    params = message.get("params", {})
    if not isinstance(params, dict):
        return error(request_id, -32602, "Expected object parameters")
    if method == "initialize":
        requested = params.get("protocolVersion")
        result = {
            "protocolVersion": requested if requested in PROTOCOLS else PROTOCOLS[0],
            "serverInfo": {"name": "strauss-worktree", "version": "1"},
            "capabilities": {"tools": {}},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [RUN_TOOL]}
    elif method == "tools/call":
        args = params.get("arguments", {})
        if params.get("name") != "run" or not isinstance(args, dict) or args.keys() - {"command", "timeout"}:
            return error(request_id, -32602, "Unknown tool or invalid arguments")
        command = args.get("command")
        timeout = args.get("timeout", 120)
        if not isinstance(command, str) or not command.strip() or "\0" in command:
            return error(request_id, -32602, "Expected a non-empty shell command")
        if type(timeout) is not int or not 1 <= timeout <= 900:
            return error(request_id, -32602, "Timeout must be an integer from 1 to 900 seconds")
        try:
            result = run_command(command, timeout, cwd)
        except OSError as exc:
            return error(request_id, -32603, f"Could not run command: {exc}")
    else:
        return error(request_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def serve_connection(conn, cwd):
    with conn.makefile("rb") as stream:
        while line := stream.readline(MAX_REQUEST + 1):
            if len(line) > MAX_REQUEST:
                conn.sendall(json.dumps(error(None, -32600, "Request too large")).encode() + b"\n")
                return
            try:
                message = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):
                reply = error(None, -32700, "Invalid JSON")
            else:
                reply = dispatch(message, cwd)
            if reply is not None:
                conn.sendall(json.dumps(reply, separators=(",", ":")).encode() + b"\n")


def serve(socket_path, cwd):
    become_subreaper()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(socket_path)
        os.chmod(socket_path, 0o600)
        listener.listen()
        while True:
            conn, _ = listener.accept()
            with conn:
                try:
                    serve_connection(conn, cwd)
                except OSError as exc:
                    if exc.errno not in (errno.EPIPE, errno.ECONNRESET):
                        raise


if __name__ == "__main__":
    serve(SOCKET_PATH, os.environ.get("WORKER_CWD", "/work"))

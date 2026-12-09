"""Run delegated Claude implementation with a separate controller and project container."""
from contextlib import contextmanager
import csv
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

# The supervisor launches this installed module with python -I and an untrusted cwd.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import isolated_claude, isolated_git, task_git
else:
    from . import isolated_claude, isolated_git, task_git

DOCKER = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]
TRANSFER_PENDING_EXIT = 75
TRANSFER_PENDING_MARKER = "strauss: isolated Git transfer pending"


class TransferPending(RuntimeError):
    pass


def capture_pending(record, seed, run_git):
    try:
        return isolated_git.capture(record, seed, run_git)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise TransferPending from exc


def bind(source, destination, *, readonly=False):
    # Docker's --mount format is CSV. Quote complete fields, including file names with commas.
    buf = io.StringIO()
    fields = ["type=bind", f"source={source}", f"target={destination}", "bind-recursive=disabled"]
    if readonly:
        fields.append("readonly")
    csv.writer(buf, lineterminator="\n").writerow(fields)
    return ["--mount", buf.getvalue().rstrip("\n")]


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    s = path.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_mode & 0o077 or s.st_uid != os.getuid():
        raise ValueError(f"Expected a private user-owned directory at {path}")
    return path


def reject_external_hardlinks(tree):
    # A bind mount preserves inode identity. An external hardlink would grant writes outside it.
    links = {}
    for directory, _, filenames in os.walk(tree, followlinks=False):
        for name in filenames:
            s = (Path(directory) / name).lstat()
            if not (stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode)):
                raise ValueError("A special file prevents safely mounting this worktree")
            if stat.S_ISREG(s.st_mode) and s.st_nlink > 1:
                key = (s.st_dev, s.st_ino)
                total, seen = links.get(key, (s.st_nlink, 0))
                links[key] = (total, seen + 1)
    if any(total != seen for total, seen in links.values()):
        raise ValueError("An external hardlink prevents safely mounting this worktree")


class ProjectContainer:
    def __init__(self, tree, attempt, image, ident, relative):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ValueError("Set the isolated worker image to a local immutable Docker image ID")
        uid, gid = os.getuid(), os.getgid()
        if uid == 0:
            raise ValueError("Run the worker as a non-root user")
        self.name = f"strauss-task-{ident}"
        self.ident = ident
        self.image = image
        self.relative = str(Path("/work") / relative)
        self.attempt = attempt
        self.tree = tree
        self.options = [
            "--pull=never", "--init", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--user", f"{uid}:{gid}", "--pids-limit=512",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g,mode=1777",
            "--tmpfs", f"/home/worker:rw,nosuid,nodev,size=1g,uid={uid},gid={gid},mode=700",
            "--env", "HOME=/home/worker", "--workdir", "/work",
            *bind(attempt / "gitfile", "/work/.git", readonly=True),
            *bind(attempt / "git", "/task-git"),
        ]

    def git(self, args, *, stdin=None, stdout=None):
        cmd = [*DOCKER, "run", "--rm", "-i", "--network=none", *bind(self.tree, "/work", readonly=True), *self.options,
               "--entrypoint", "/usr/bin/git", self.image, *args]
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(cmd, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                                    stdout=stdout if stdout is not None else output,
                                    stderr=subprocess.PIPE, timeout=300)
            if result.returncode:
                raise RuntimeError("Isolated Git command failed: " +
                                   result.stderr[-1500:].decode(errors="replace").strip())
            if stdout is None:
                output.seek(0)
                data = output.read(65537)
                if len(data) > 65536:
                    raise ValueError("Unexpectedly large Git reply")
                return data
        return b""

    def stop(self):
        # Remove only this task's container. Do not mount the checkout in a second runner until
        # the previous execution environment and every child process have been destroyed.
        info = subprocess.run([*DOCKER, "container", "inspect", self.name, "--format",
                               '{{.Id}} {{index .Config.Labels "org.strauss.worktree"}}'],
                              capture_output=True, timeout=20)
        if info.returncode:
            if b"No such" in info.stderr:
                return
            raise RuntimeError("Unable to inspect the task container")
        parts = info.stdout.decode().split()
        if len(parts) != 2 or not re.fullmatch(r"[a-f0-9]{64}", parts[0]) or parts[1] != self.ident:
            raise RuntimeError("Refusing to stop a container with a different task identity")
        proc = subprocess.run([*DOCKER, "rm", "-f", parts[0]], capture_output=True, timeout=20)
        if proc.returncode and b"No such container" not in proc.stderr:
            raise RuntimeError("Unable to stop the task container: " +
                               proc.stderr[-1000:].decode(errors="replace"))

    @contextmanager
    def running(self, timeout):
        ipc = self.attempt / "ipc"
        cmd = [*DOCKER, "run", "--rm", "--name", self.name, "--interactive",
               "--label", "org.strauss.worktree=" + self.ident, *bind(self.tree, "/work"), *self.options,
               *bind(ipc, "/ipc"), "--env", "WORKER_CWD=" + self.relative,
               "--entrypoint", "/bin/bash", self.image, "-c",
               'timeout "$1" python3 -I /opt/strauss/worktree_mcp.py & server=$!; '
               'cat <&0 >/dev/null & input=$!; wait -n "$server" "$input"', "worker", str(timeout)]
        # Container stdin serves as a lifetime lease if the supervisor dies.
        with tempfile.TemporaryFile() as log:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=log, stderr=log)
            try:
                until = time.monotonic() + 30
                while not (ipc / "tools.sock").is_socket():
                    if proc.poll() is not None or time.monotonic() >= until:
                        log.seek(0)
                        raise RuntimeError("Project container did not start: " +
                                           log.read(2000).decode(errors="replace"))
                    time.sleep(0.1)
                yield ipc
            finally:
                proc.stdin.close()
                self.stop()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def run(record, image, state_root, binary, prompt, model, resume, timeout, original_assignment=None):
    tree = Path(record["worktree"])
    ident = record["branch"].rsplit("-", 1)[-1]
    root = private_dir(private_dir(Path(state_root)) / ident)
    state = private_dir(root / "controller")
    attempt = private_dir(root / "attempt")
    container = ProjectContainer(tree, attempt, image, ident, record["relative_cwd"])
    container.stop()
    task_git.verify(record)
    reject_external_hardlinks(tree)
    pending = attempt / "pending.json"
    if pending.exists():
        saved = isolated_git.Seed(**json.loads(pending.read_bytes()))
        capture_pending(record, saved, container.git)
    shutil.rmtree(attempt)
    private_dir(attempt)
    private_dir(attempt / "git")
    private_dir(attempt / "ipc")
    (attempt / "gitfile").write_text("gitdir: /task-git\n")
    seeded = isolated_git.seed(record, container.git)
    scratch = attempt / "pending.tmp"
    scratch.write_text(json.dumps(seeded._asdict()))
    scratch.replace(pending)
    try:
        with container.running(timeout) as ipc:
            command = isolated_claude.controller_command(binary, state, ipc, prompt, model=model,
                                                         resume_session_id=resume,
                                                         original_assignment=original_assignment)
            # Do not expose a native success response until the committed and staged states
            # have been imported successfully.
            with tempfile.TemporaryFile() as response:
                result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=response)
                response.seek(0)
                text = response.read(2 * 1024 * 1024 + 1)
                if len(text) > 2 * 1024 * 1024:
                    raise RuntimeError("Claude response exceeded the transport limit")
    finally:
        capture_pending(record, seeded, container.git)
        pending.unlink()
        shutil.rmtree(attempt)
    sys.stdout.buffer.write(text)
    return result.returncode


if __name__ == "__main__":
    def terminate(signum, _frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, terminate)
    try:
        sys.exit(run(**json.loads(sys.argv[1])))
    except TransferPending:
        print(TRANSFER_PENDING_MARKER)
        sys.exit(TRANSFER_PENDING_EXIT)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print("Isolated worker:", error, file=sys.stderr)
        sys.exit(1)

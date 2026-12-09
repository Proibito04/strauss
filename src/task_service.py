"""Detach implementation workers from the MCP transport and dispatch durable SQLite jobs."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time

if __package__:
    from . import task_store
else:
    import task_store

POLL_SECONDS = 0.25
SCRIPT = Path(__file__).resolve()


def _controls(path):
    directory = path.parent / (path.name + ".service")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    state = directory.lstat()
    if not stat.S_ISDIR(state.st_mode) or state.st_uid != os.geteuid() or state.st_mode & 0o077:
        raise ValueError(f"{directory} must be a private scheduler directory owned by the current user")
    return directory


@contextlib.contextmanager
def _descriptor(path, flags=os.O_RDWR):
    fd = os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | flags, 0o600)
    try:
        state = os.fstat(fd)
        if (not stat.S_ISREG(state.st_mode) or state.st_uid != os.geteuid()
                or state.st_mode & 0o077 or state.st_nlink != 1):
            raise ValueError(f"{path} must be a private scheduler file owned by the current user")
        yield fd
    finally:
        os.close(fd)


def _take_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


@contextlib.contextmanager
def _control(path):
    directory = _controls(path)
    # Serialize start/stop/status without sharing the scheduler's lifetime lock.
    with _descriptor(directory / "control.lock") as control_fd, _descriptor(directory / "scheduler.lock") as lease:
        fcntl.flock(control_fd, fcntl.LOCK_EX)
        yield directory, lease


def _write_pid(lease, pid):
    encoded = str(pid).encode()
    os.pwrite(lease, encoded, 0)
    os.ftruncate(lease, len(encoded))


def _state(lease, running):
    pid = os.pread(lease, 32, 0).strip() if running else b""
    return {"running": running, "pid": int(pid) if pid else None}


def _spawn(path, action, lease, *args):
    with _descriptor(_controls(path) / "service.log", os.O_WRONLY | os.O_APPEND) as log:
        return subprocess.Popen(
            [sys.executable, str(SCRIPT), action, "--database", str(path),
             "--lease", str(lease), *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
            pass_fds=(lease,), start_new_session=True, cwd=path.parent,
        )


def _prepare(path, directory):
    task_store.ensure_schema(path)
    (directory / "stop").unlink(missing_ok=True)


def ensure_service(path):
    """Start at most one dispatcher for this database; do not wait for a worker."""
    path = Path(path).absolute()
    with _control(path) as (directory, lease):
        if _take_lock(lease):
            _prepare(path, directory)
            os.ftruncate(lease, 0)
            process = _spawn(path, "_dispatch", lease)
            threading.Thread(target=process.wait, daemon=True).start()
            # Wait only for dispatcher initialization. A malformed config or
            # missing runtime must surface before the caller acknowledges a job.
            deadline = time.monotonic() + 5
            while not os.pread(lease, 32, 0):
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError(f"scheduler did not initialize; inspect {directory / 'service.log'}")
                time.sleep(0.01)
        return _state(lease, True)


def service_status(path):
    with _control(Path(path).absolute()) as (_, lease):
        return _state(lease, not _take_lock(lease))


def stop_service(path):
    """Pause dispatch cooperatively, leaving active workers and their leases alone."""
    with _control(Path(path).absolute()) as (directory, lease):
        if not _take_lock(lease):
            with _descriptor(directory / "stop"):
                pass
            deadline = time.monotonic() + 15
            while not _take_lock(lease):
                if time.monotonic() >= deadline:
                    raise RuntimeError("scheduler has not stopped; its stop request remains pending")
                time.sleep(0.05)
        return _state(lease, False)


@contextlib.contextmanager
def _try_task_lease(path, task_id):
    with contextlib.ExitStack() as stack:
        try:
            lease = stack.enter_context(task_store.task_lock(path, task_id))
        except ValueError as exc:
            if not isinstance(exc.__cause__, BlockingIOError):
                raise
            lease = None
        yield lease


class _Cancellation:
    def __init__(self, path, task_id):
        self.path = path
        self.task_id = task_id
        self.next_check = 0
        self.cancelled = False

    def is_set(self):
        now = time.monotonic()
        if not self.cancelled and now >= self.next_check:
            self.cancelled = task_store.cancellation_requested(self.path, self.task_id)
            self.next_check = now + POLL_SECONDS
        return self.cancelled


def _bridge(path):
    # The bridge imports ensure_service when handling MCP requests. Load its
    # adapter only inside the service process, and route all ledgers to its DB.
    if __package__:
        from . import agent_orchestrator as bridge
    else:
        import agent_orchestrator as bridge
    bridge.USAGE_DB = str(path)
    bridge.ORCHESTRATOR = "generic"
    return bridge


def _work(path, task_id, lease, capacity):
    try:
        bridge = _bridge(path)
    except Exception:
        # A worker reloads configuration at launch. Never retry a malformed
        # configuration in a tight loop or include its raw values in a task log.
        try:
            task_store.finish(path, task_id, status="failed", error="Worker could not load the orchestrator configuration.")
        except ValueError:
            if task_store.get(path, task_id)["status"] != "cancelled":
                raise
        return
    agent = task_store.get(path, task_id)["agent"]
    job = task_store.claim(
        path, task_id, max_workers=capacity, max_corrections=bridge.EXECUTION["max_corrections"],
        reserve=lambda db: bridge.reserve_in_database(db, task_id, [agent]),
    )
    if job is None:
        return
    record, prompt, correction = job
    try:
        with bridge.task_git.worker_lease(lease):
            bridge.run_claimed_implementation(record, prompt, lease, _Cancellation(path, task_id), correction=correction)
    except Exception as exc:
        task_store.finish(path, task_id, status="failed", error=bridge.redact_text(str(exc)) or type(exc).__name__)


def _running_tasks(path):
    offset = 0
    while True:
        page = task_store.list_tasks(path, status="running", limit=100, offset=offset)
        yield from (row["task_id"] for row in page["tasks"])
        offset = page["next_offset"]
        if offset is None:
            return


def _schedule(path, capacity, children):
    for task_id, child in list(children.items()):
        if child.poll() is not None:
            del children[task_id]
    active = set(_running_tasks(path))
    for task_id in active.difference(children):
        # A previous dispatcher may have left a live supervisor (or its CLI)
        # holding this same open-file-description lock. Either keeps the slot.
        with _try_task_lease(path, task_id) as lease:
            if lease is not None:
                task_store.interrupted(path, task_id)
                active.discard(task_id)
    slots = capacity - len(active.union(children))
    if slots <= 0:
        return
    for task_id in task_store.runnable(path):
        if task_id in children:
            continue
        with _try_task_lease(path, task_id) as lease:
            if lease is None:
                continue
            # The worker inherits the lease before it can claim a slot. Even
            # a crash between fork and claim cannot launch this task twice.
            children[task_id] = _spawn(path, "_work", lease, "--task", task_id, "--capacity", str(capacity))
        slots -= 1
        if not slots:
            break


def _dispatch(path, lease):
    try:
        bridge = _bridge(path)
    except Exception:
        raise SystemExit("Scheduler could not load the orchestrator configuration.") from None
    directory = _controls(path)
    stopping = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stopping.set())
    _write_pid(lease, os.getpid())
    children = {}
    while not stopping.is_set() and (directory / "scheduler.lock").exists() and not (directory / "stop").exists():
        try:
            _schedule(path, bridge.EXECUTION["max_workers"], children)
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xff
            if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
        stopping.wait(POLL_SECONDS)


def _foreground(path):
    # Keep one descriptor alive for dispatch after releasing the command lock.
    with _control(path) as (directory, lease):
        if not _take_lock(lease):
            raise RuntimeError("scheduler is already running")
        _prepare(path, directory)
        _write_pid(lease, os.getpid())
        retained = os.dup(lease)
    try:
        _dispatch(path, retained)
    finally:
        os.close(retained)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "status", "stop", "run", "_dispatch", "_work"),
                        metavar="{start,status,stop,run}")
    parser.add_argument("--database", type=Path)
    parser.add_argument("--lease", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--task", help=argparse.SUPPRESS)
    parser.add_argument("--capacity", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    data = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    path = (args.database or Path(data) / "agent-orchestrator" / "usage.sqlite3").absolute()
    if args.action in ("_dispatch", "_work"):
        if args.lease is None:
            parser.error("internal worker commands require an inherited execution lease")
        try:
            if args.action == "_dispatch":
                _dispatch(path, args.lease)
            else:
                _work(path, args.task, args.lease, args.capacity)
        finally:
            os.close(args.lease)
    elif args.action == "run":
        _foreground(path)
    else:
        method = {"start": ensure_service, "stop": stop_service, "status": service_status}[args.action]
        print(json.dumps(method(path)))


if __name__ == "__main__":
    main()

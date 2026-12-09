"""SQLite storage and per-task execution locks for the local bridge."""
import contextlib
import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import time
from pathlib import Path


SCHEMA_VERSION = 2
STATUSES = ("queued", "running", "awaiting_review", "changes_requested", "approved",
            "integrated", "failed", "cancelled")
USAGE_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens",
                "cache_write_tokens", "reasoning_tokens", "total_tokens")
TASK_FIELDS = ("task_id", "parent_task_id", "repository", "title", "description", "agent",
               "model", "profile", "chat_id", "branch", "worktree", "base_commit",
               "relative_cwd", "source_dirty")
MAX_OUTPUT = 18000
MAX_ERROR = 2000
TASK_ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}"


class UnknownTask(ValueError):
    pass


class DuplicateTask(ValueError):
    pass


class StaleTask(ValueError):
    pass

# Version zero has either, both, or neither of the independent upstream ledger tables.
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS task_agent_budgets (
        task_id TEXT PRIMARY KEY, calls_reserved INTEGER NOT NULL, agents_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS agent_calls (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, agent TEXT NOT NULL,
        model TEXT NOT NULL, mode TEXT NOT NULL, created_at TEXT NOT NULL, exit_code INTEGER NOT NULL,
        timed_out INTEGER NOT NULL, duration_seconds REAL NOT NULL, usage_reported INTEGER NOT NULL,
        input_tokens INTEGER, output_tokens INTEGER, cached_input_tokens INTEGER,
        cache_write_tokens INTEGER, reasoning_tokens INTEGER, total_tokens INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_agent_calls_task_id ON agent_calls(task_id)",
    f"""CREATE TABLE tasks (
        task_id TEXT PRIMARY KEY, parent_task_id TEXT REFERENCES tasks(task_id),
        repository TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL, agent TEXT NOT NULL,
        model TEXT NOT NULL, profile TEXT NOT NULL, chat_id TEXT NOT NULL,
        branch TEXT NOT NULL, worktree TEXT NOT NULL UNIQUE, base_commit TEXT NOT NULL,
        relative_cwd TEXT NOT NULL, source_dirty INTEGER NOT NULL CHECK (source_dirty IN (0, 1)),
        status TEXT NOT NULL CHECK (status IN {STATUSES}), claude_session_id TEXT, approved_review_id TEXT,
        review_attempts INTEGER NOT NULL DEFAULT 0 CHECK (review_attempts >= 0),
        duration_seconds REAL NOT NULL DEFAULT 0 CHECK (duration_seconds >= 0),
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(repository, branch))""",
    "CREATE INDEX idx_tasks_status ON tasks(status)",
    "CREATE INDEX idx_tasks_updated ON tasks(updated_at DESC, task_id)",
    """CREATE TABLE task_dependencies (
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        dependency_id TEXT NOT NULL REFERENCES tasks(task_id), PRIMARY KEY(task_id, dependency_id))""",
    f"""CREATE TABLE task_events (
        id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id),
        status TEXT NOT NULL CHECK (status IN {STATUSES}), created_at TEXT NOT NULL,
        is_result INTEGER NOT NULL DEFAULT 0, output TEXT NOT NULL DEFAULT '', error TEXT,
        usage TEXT, exit_code INTEGER, timed_out INTEGER NOT NULL DEFAULT 0,
        duration_seconds REAL NOT NULL DEFAULT 0)""",
    "CREATE INDEX idx_task_events_task ON task_events(task_id, id)",
)


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")


def _data_directory(path):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path.parent


def _check_private(fd, path):
    if not os.fstat(fd).st_mode & 0o066:
        return
    for ancestor in path.resolve().parents:
        st = ancestor.stat()
        if st.st_uid == os.geteuid() and not st.st_mode & 0o011:
            return
    raise ValueError(f"database {path} is accessible to other users; set its permissions to 0600 "
                     "or place it in a private directory before storing task content")


@contextlib.contextmanager
def _open(path, *, private=False):
    path = Path(path)
    _data_directory(path)
    # SQLite otherwise creates the file with the user's umask, usually 0644.
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if private:
            _check_private(descriptor, path)
    finally:
        os.close(descriptor)
    with contextlib.closing(sqlite3.connect(path, timeout=10, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        yield db


def _migrate(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise ValueError(f"database schema {version} requires a newer orchestrator")
    # This additive table keeps v2 workers compatible during a rolling upgrade.
    # An already-running supervisor must still be able to record its CLI result.
    if version == SCHEMA_VERSION and db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='task_integrations' AND type='table'").fetchone():
        return

    # Two freshly launched clients can attempt the journal-mode change simultaneously.
    deadline = time.monotonic() + 10
    while True:
        try:
            db.execute("PRAGMA journal_mode=WAL").fetchone()
            break
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)

    with db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ValueError(f"database schema {version} requires a newer orchestrator")
        if version == 0:
            for statement in _SCHEMA:
                db.execute(statement)
        if version < 2:
            db.execute("""ALTER TABLE tasks ADD COLUMN cancellation_requested INTEGER
                NOT NULL DEFAULT 0 CHECK (cancellation_requested IN (0, 1))""")
            db.execute("""CREATE TABLE task_queue (
                task_id TEXT NOT NULL PRIMARY KEY REFERENCES tasks(task_id), prompt TEXT NOT NULL)""")
            db.execute("CREATE INDEX idx_dependencies_prerequisite ON task_dependencies(dependency_id)")
            # Version 1 persisted redacted descriptions. Replaying one could execute different instructions.
            legacy = db.execute("SELECT task_id FROM tasks WHERE status IN ('queued','changes_requested')").fetchall()
            for row in legacy:
                _record_outcome(db, row[0], "failed",
                                error="Original prompt unavailable after upgrade. Submit a new task.")
            db.execute("PRAGMA user_version=2")
        db.execute("""CREATE TABLE IF NOT EXISTS task_integrations (
            task_id TEXT PRIMARY KEY REFERENCES tasks(task_id), integration_branch TEXT NOT NULL,
            integration_base TEXT NOT NULL, integration_commit TEXT NOT NULL,
            integrated_at TEXT, cleanup_requested_at TEXT, cleaned_at TEXT)""")


def ensure_schema(path):
    with _open(path) as db:
        _migrate(db)


@contextlib.contextmanager
def _transaction(path, *, write=False):
    with _open(path, private=write) as db, db:
        _migrate(db)
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(TASK_ID_PATTERN, value):
        raise ValueError("invalid task identifier")
    return value


@contextlib.contextmanager
def task_lock(path, task_id):
    """Serializes worktree access across MCP instances, including inherited lock fds."""
    key = _id(task_id).encode()
    # The v1 bridge always used usage.sqlite3. Its surviving workers hold the original digest.
    if Path(path).name != "usage.sqlite3":
        key = os.fsencode(Path(path).name) + b"\0" + key
    digest = hashlib.sha256(key).hexdigest()
    directory = _data_directory(path) / "task-locks"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / digest, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"task {task_id!r} is busy in another operation") from exc
        yield fd
    finally:
        # Only the last surviving descriptor should release an inherited worker lock.
        os.close(fd)


def _row(db, task_id, *, required=True):
    row = db.execute("SELECT * FROM tasks WHERE task_id=?", (_id(task_id),)).fetchone()
    if row is None:
        if required:
            raise UnknownTask(f"unknown task {task_id!r}")
        return None
    return dict(row)


def _relationships(db, task_id):
    rows = db.execute("""SELECT d.dependency_id, t.status FROM task_dependencies d
        JOIN tasks t ON t.task_id=d.dependency_id WHERE d.task_id=? ORDER BY d.rowid""", (task_id,))
    dependencies = dict(rows)
    return {"dependencies": list(dependencies), "blocked_by": {
        key: status for key, status in dependencies.items() if status not in ("approved", "integrated")}}


def _decode_result(row):
    fields = dict(row)
    fields["timed_out"] = bool(fields["timed_out"])
    fields["usage"] = json.loads(fields["usage"]) if fields["usage"] else None
    return fields


def _task(db, task_id, *, required=True):
    task = _row(db, task_id, required=required)
    if task is None:
        return None
    task["source_dirty"] = bool(task["source_dirty"])
    task["cancellation_requested"] = bool(task["cancellation_requested"])
    task.update(_relationships(db, task_id))
    integration = db.execute("""SELECT integration_branch,integration_base,integration_commit,integrated_at,
        cleanup_requested_at,cleaned_at FROM task_integrations WHERE task_id=?""", (task_id,)).fetchone()
    if integration:
        task.update(integration)
    result = db.execute("""SELECT output, error, usage, exit_code, timed_out FROM task_events
        WHERE task_id=? AND is_result=1 ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
    if result:
        task.update(_decode_result(result))
    else:
        task.update(output="", error=None, usage=None, exit_code=None, timed_out=False)
    return task


def create(path, record, *, prompt=None):
    record = dict(record)
    task_id = _id(record.get("task_id"))
    parent = record.setdefault("parent_task_id", None)
    deps = record.get("dependencies", [])
    if not isinstance(deps, list) or len(deps) > 32:
        raise ValueError("dependencies must be a list of at most 32 task IDs")
    deps = [_id(dep) for dep in deps]
    if len(set(deps)) != len(deps) or task_id in deps or parent == task_id:
        raise ValueError("duplicate or self-referential task relationship")
    if prompt is None:
        prompt = record["description"]
    _validate_prompt(prompt)
    with _transaction(path, write=True) as db:
        if db.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone():
            raise DuplicateTask(f"task {task_id!r} already exists; inspect it or request a correction")
        if parent is not None:
            _row(db, parent)
        # Dependencies are immutable and can point only to existing tasks, so a cycle cannot form.
        cancelled = [dep for dep in deps if _row(db, dep)["status"] == "cancelled"]
        now = _now()
        db.execute(f"""INSERT INTO tasks ({', '.join(TASK_FIELDS)}, status, created_at, updated_at)
            VALUES ({', '.join('?' for _ in TASK_FIELDS)}, 'queued', ?, ?)""",
            (*[record[key] for key in TASK_FIELDS], now, now))
        db.executemany("INSERT INTO task_dependencies VALUES (?, ?)", [(task_id, dep) for dep in deps])
        db.execute("INSERT INTO task_events(task_id,status,created_at) VALUES (?,'queued',?)", (task_id, now))
        if cancelled:
            _record_outcome(db, task_id, "cancelled", error=f"Prerequisite {cancelled[0]!r} was cancelled.")
        else:
            db.execute("INSERT INTO task_queue(task_id,prompt) VALUES (?,?)", (task_id, prompt))
        return _task(db, task_id)


def get(path, task_id):
    with _transaction(path) as db:
        return _task(db, task_id)


def find(path, task_id):
    with _transaction(path) as db:
        return _task(db, task_id, required=False)


def _pagination(limit, offset):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100")
    if type(offset) is not int or not 0 <= offset < 2**63:
        raise ValueError("offset must be a nonnegative integer in SQLite range")


def list_tasks(path, *, status=None, repository=None, q=None, limit=20, offset=0):
    _pagination(limit, offset)
    predicates, values = [], []
    if status == "waiting":
        predicates.append("status IN ('queued','changes_requested')")
    elif status is not None:
        if status not in STATUSES:
            raise ValueError("unknown task status")
        predicates.append("status=?")
        values.append(status)
    if repository is not None:
        predicates.append("repository=?")
        values.append(repository)
    if q is not None:
        if not isinstance(q, str) or len(q) > 200:
            raise ValueError("search must contain at most 200 characters")
        columns = ("title", "task_id", "agent", "model", "repository")
        predicates.append("(" + " OR ".join(f"instr(lower({col}), lower(?)) > 0" for col in columns) + ")")
        values.extend([q.strip()] * len(columns))
    where = (" WHERE " + " AND ".join(predicates)) if predicates else ""
    with _transaction(path) as db:
        rows = db.execute("""SELECT task_id,parent_task_id,title,agent,model,repository,status,
            branch,worktree,review_attempts,duration_seconds,created_at,updated_at,cancellation_requested FROM tasks""" + where +
            " ORDER BY updated_at DESC, task_id LIMIT ? OFFSET ?", (*values, limit + 1, offset)).fetchall()
        tasks = [dict(row, cancellation_requested=bool(row["cancellation_requested"]),
                      **_relationships(db, row["task_id"])) for row in rows[:limit]]
    return {"tasks": tasks, "offset": offset, "limit": limit,
            "next_offset": offset + limit if len(rows) > limit else None}


def logs(path, task_id, *, limit=20, offset=0, desc=False):
    _pagination(limit, offset)
    order = "DESC" if desc else "ASC"
    with _transaction(path) as db:
        _row(db, task_id)
        rows = db.execute(f"""SELECT id,status,created_at,output,error,usage,exit_code,timed_out,
            duration_seconds FROM task_events WHERE task_id=? ORDER BY id {order} LIMIT ? OFFSET ?""",
            (task_id, limit + 1, offset))
        events = []
        size = 0
        for row in rows:
            length = len(row["output"]) + len(row["error"] or "")
            if len(events) == limit or (events and size + length > MAX_OUTPUT + MAX_ERROR):
                next_offset = offset + len(events)
                break
            events.append(_decode_result(row))
            size += length
        else:
            next_offset = None
    return {"events": events, "offset": offset, "limit": limit, "next_offset": next_offset}


def _transition(db, task_id, status, *, output=""):
    now = _now()
    db.execute("UPDATE tasks SET status=?, updated_at=? WHERE task_id=?", (status, now, task_id))
    db.execute("INSERT INTO task_events(task_id,status,created_at,output) VALUES (?,?,?,?)",
               (task_id, status, now, output[-MAX_OUTPUT:]))


def _validate_prompt(prompt):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 20000:
        raise ValueError("execution instructions must be a non-empty string of at most 20,000 characters")


def _validate_correction(task, max_corrections):
    if task["agent"] != "claude" or task["status"] not in ("awaiting_review", "failed") or not task["claude_session_id"]:
        raise ValueError("corrections require a reviewable or failed task with a saved Claude session")
    if task["review_attempts"] >= max_corrections:
        raise ValueError("correction limit reached; human review required")


def enqueue_correction(path, task_id, feedback, *, max_corrections=3, display_feedback=""):
    _validate_prompt(feedback)
    with _transaction(path, write=True) as db:
        task = _row(db, task_id)
        if task["status"] == "changes_requested":
            pending = db.execute("SELECT prompt FROM task_queue WHERE task_id=?", (task_id,)).fetchone()
            if pending and pending["prompt"] == feedback:
                return _task(db, task_id)
            raise ValueError("a different correction is already queued")
        _validate_correction(task, max_corrections)
        db.execute("INSERT INTO task_queue(task_id,prompt) VALUES (?,?)", (task_id, feedback))
        _transition(db, task_id, "changes_requested", output=display_feedback)
        return _task(db, task_id)


def runnable(path, *, limit=None):
    """FIFO candidates. The claiming worker must recheck eligibility under a write transaction."""
    if limit is not None and (type(limit) is not int or not 0 <= limit < 2**63):
        raise ValueError("invalid candidate limit")
    with _transaction(path) as db:
        return [row[0] for row in db.execute("""SELECT q.task_id FROM task_queue q
            WHERE NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks t ON t.task_id=d.dependency_id
                WHERE d.task_id=q.task_id AND t.status NOT IN ('approved','integrated'))
            ORDER BY q.rowid LIMIT ?""", (-1 if limit is None else limit,))]


def _at_capacity(db, max_workers):
    return db.execute("SELECT count(*) FROM tasks WHERE status='running'").fetchone()[0] >= max_workers


def _mark_running(db, task_id, correction):
    db.execute("DELETE FROM task_queue WHERE task_id=?", (task_id,))
    if correction:
        db.execute("UPDATE tasks SET review_attempts=review_attempts+1 WHERE task_id=?", (task_id,))
    _transition(db, task_id, "running")


def claim(path, task_id, *, max_workers=4, max_corrections=3, reserve=None):
    """Claim after acquiring task_lock. Clearing the prompt and charging quota commit together."""
    with _transaction(path, write=True) as db:
        task = _row(db, task_id)
        if (task["status"] not in ("queued", "changes_requested") or _at_capacity(db, max_workers)
                or _relationships(db, task_id)["blocked_by"]):
            return None
        queued = db.execute("SELECT prompt FROM task_queue WHERE task_id=?", (task_id,)).fetchone()
        if queued is None:
            return None
        correction = task["status"] == "changes_requested"
        # A quota refusal is a task outcome. Roll back any partial ledger updates from the callback.
        db.execute("SAVEPOINT reservation")
        try:
            if correction and task["review_attempts"] >= max_corrections:
                raise ValueError("correction limit reached; human review required")
            if reserve is not None:
                reserve(db)
        except ValueError as exc:
            db.execute("ROLLBACK TO reservation")
            _record_outcome(db, task_id, "failed", error=str(exc))
            return None
        finally:
            db.execute("RELEASE reservation")
        _mark_running(db, task_id, correction)
        return _task(db, task_id), queued["prompt"], correction


def start(path, task_id, *, correction=False, max_corrections=3, max_workers=4, reserve=None, feedback=""):
    """Immediate claim for local callers already executing synchronously."""
    with _transaction(path, write=True) as db:
        task = _row(db, task_id)
        if correction:
            _validate_correction(task, max_corrections)
        elif task["status"] != "queued":
            raise ValueError(f"cannot start a task in state {task['status']}")
        if _relationships(db, task_id)["blocked_by"]:
            raise ValueError("worker is waiting for dependency approval")
        if _at_capacity(db, max_workers):
            raise ValueError("worker limit reached")
        if reserve is not None:
            reserve(db)
        if correction:
            _transition(db, task_id, "changes_requested", output=feedback)
        _mark_running(db, task_id, correction)
        return _task(db, task_id)


def _record_outcome(db, task_id, status, *, output="", error=None, encoded_usage=None, exit_code=None,
                    timed_out=False, duration_seconds=0, claude_session_id=None):
    now = _now()
    db.execute("DELETE FROM task_queue WHERE task_id=?", (task_id,))
    db.execute("""UPDATE tasks SET status=?, updated_at=?, claude_session_id=coalesce(claude_session_id,?),
        duration_seconds=duration_seconds+?, cancellation_requested=0 WHERE task_id=?""",
        (status, now, claude_session_id, duration_seconds, task_id))
    db.execute("""INSERT INTO task_events (task_id,status,created_at,is_result,output,error,usage,
        exit_code,timed_out,duration_seconds) VALUES (?,?,?,1,?,?,?,?,?,?)""",
        (task_id, status, now, output[-MAX_OUTPUT:], error[:MAX_ERROR] if error else None, encoded_usage,
         exit_code, int(timed_out), duration_seconds))


def _cancel_dependents(db, task_id):
    rows = db.execute("""WITH RECURSIVE descendants(task_id) AS (
        SELECT task_id FROM task_dependencies WHERE dependency_id=?
        UNION SELECT d.task_id FROM task_dependencies d JOIN descendants p ON p.task_id=d.dependency_id)
        SELECT t.task_id FROM tasks t JOIN descendants USING(task_id)
        WHERE t.status IN ('queued','changes_requested')""", (task_id,)).fetchall()
    for row in rows:
        _record_outcome(db, row[0], "cancelled", error=f"Prerequisite {task_id!r} was cancelled.")


def cancel(path, task_id, *, expected_updated_at=None):
    with _transaction(path, write=True) as db:
        task = _row(db, task_id)
        if expected_updated_at is not None and task["updated_at"] != expected_updated_at:
            raise StaleTask("The task changed. Refresh its status before cancelling.")
        if task["status"] in ("queued", "changes_requested"):
            _record_outcome(db, task_id, "cancelled", error="Cancelled before execution.")
            _cancel_dependents(db, task_id)
        elif task["status"] == "running":
            if not task["cancellation_requested"]:
                db.execute("UPDATE tasks SET cancellation_requested=1 WHERE task_id=?", (task_id,))
                _transition(db, task_id, "running", output="Cancellation requested.")
        elif task["status"] != "cancelled":
            raise ValueError(f"cannot cancel a task in state {task['status']}")
        return _task(db, task_id)


def cancellation_requested(path, task_id):
    with _transaction(path) as db:
        row = db.execute("SELECT cancellation_requested FROM tasks WHERE task_id=?", (_id(task_id),)).fetchone()
        return bool(row and row[0])


def append_log(path, task_id, text):
    """Persist a bounded, already-redacted message from the supervising worker."""
    with _transaction(path, write=True) as db:
        if _row(db, task_id)["status"] == "running":
            _transition(db, task_id, "running", output=text)


def interrupted(path, task_id):
    """Reconcile a running record after the caller has acquired its process lease."""
    with _transaction(path, write=True) as db:
        task = _row(db, task_id)
        if task["status"] == "running":
            status = "cancelled" if task["cancellation_requested"] else "failed"
            _record_outcome(db, task_id, status,
                            error="Execution interrupted. Worker stopped before recording its result; inspect the worktree.")
            if status == "cancelled":
                _cancel_dependents(db, task_id)
        return _task(db, task_id)


RECOVERED_TRANSFER = "Recovered the pending Git transfer. Manual review required."


def transfer_was_recovered(path, task_id):
    with _transaction(path) as db:
        event = db.execute("""SELECT status, is_result, output FROM task_events
                            WHERE task_id=? ORDER BY id DESC LIMIT 1""", (_id(task_id),)).fetchone()
        return event is not None and tuple(event) == ("awaiting_review", 0, RECOVERED_TRANSFER)


def recover_transfer(path, task_id):
    with _transaction(path, write=True) as db:
        if _row(db, task_id)["status"] != "failed":
            raise ValueError("Pending Git transfer recovery requires a failed task")
        _transition(db, task_id, "awaiting_review", output=RECOVERED_TRANSFER)
        return _task(db, task_id)


def finish(path, task_id, *, status, output="", error=None, claude_session_id=None,
           duration_seconds=0, usage=None, exit_code=None, timed_out=False):
    if status not in ("awaiting_review", "failed", "cancelled"):
        raise ValueError("invalid execution outcome")
    if not math.isfinite(duration_seconds) or duration_seconds < 0:
        raise ValueError("invalid execution duration")
    counters = {field: usage[field] for field in USAGE_FIELDS if usage and field in usage}
    encoded_usage = json.dumps(counters) if counters else None
    with _transaction(path, write=True) as db:
        task = _row(db, task_id)
        pending_failure = task["status"] in ("queued", "changes_requested") and status in ("failed", "cancelled")
        if task["status"] != "running" and not pending_failure:
            raise ValueError(f"cannot finish a task in state {task['status']}")
        if task["claude_session_id"] and claude_session_id and task["claude_session_id"] != claude_session_id:
            raise ValueError("the returned Claude session differs from this task's saved session")
        if task["cancellation_requested"]:
            status, error = "cancelled", "Execution cancelled."
        _record_outcome(db, task_id, status, output=output, error=error, encoded_usage=encoded_usage,
                        claude_session_id=claude_session_id, timed_out=timed_out,
                        exit_code=exit_code, duration_seconds=duration_seconds)
        if status == "cancelled":
            _cancel_dependents(db, task_id)
        return _task(db, task_id)


def approve(path, task_id, *, review_id=None, supersede_unpublished=False):
    with _transaction(path, write=True) as db:
        task = _row(db, task_id)
        if task["status"] == "approved" and task["approved_review_id"] == review_id:
            return _task(db, task_id)
        pending = db.execute("SELECT 1 FROM task_integrations WHERE task_id=?", (task_id,)).fetchone()
        if task["status"] not in ("approved", "awaiting_review") or (pending and not supersede_unpublished):
            raise ValueError(f"approval requires an awaiting_review task or an unpublished approved snapshot; "
                             f"current state is {task['status']}")
        if pending:
            db.execute("DELETE FROM task_integrations WHERE task_id=?", (task_id,))
        db.execute("UPDATE tasks SET approved_review_id=? WHERE task_id=?", (review_id, task_id))
        _transition(db, task_id, "approved")
        return _task(db, task_id)


def prepare_publication(path, task_id, review_id, branch, expected_head, commit):
    with _transaction(path, write=True) as db:
        task = _row(db, task_id)
        if task["status"] != "approved" or task["approved_review_id"] != review_id:
            raise ValueError("Integration requires the approved review ID.")
        db.execute("""INSERT INTO task_integrations(task_id,integration_branch,integration_base,integration_commit)
            VALUES (?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET integration_branch=excluded.integration_branch,
            integration_base=excluded.integration_base,integration_commit=excluded.integration_commit""",
            (task_id, branch, expected_head, commit))
        _transition(db, task_id, "approved", output=f"Prepared integration into {branch} at {expected_head}.")
        return _task(db, task_id)


def finish_publication(path, task_id, commit, *, warning=None):
    with _transaction(path, write=True) as db:
        task = _task(db, task_id)
        if task["status"] != "approved" or task.get("integration_commit") != commit:
            raise ValueError("Prepared integration changed.")
        db.execute("UPDATE task_integrations SET integrated_at=? WHERE task_id=?", (_now(), task_id))
        message = f"Integrated {commit} into {task['integration_branch']}."
        _transition(db, task_id, "integrated", output=message if not warning else message + "\n" + warning)
        return _task(db, task_id)


def cleanup_progress(path, task_id, *, finished=False):
    with _transaction(path, write=True) as db:
        task = _task(db, task_id)
        if task["status"] != "integrated" or not task.get("integrated_at"):
            raise ValueError("Cleanup requires a recorded, successful integration.")
        if finished:
            if not task["cleanup_requested_at"]:
                raise ValueError("Missing cleanup request.")
            db.execute("UPDATE task_integrations SET cleaned_at=? WHERE task_id=?", (_now(), task_id))
            message = "Removed the task worktree. The task branch and integration commit are retained."
        else:
            db.execute("UPDATE task_integrations SET cleanup_requested_at=? WHERE task_id=?", (_now(), task_id))
            message = "Requested removal of the integrated worktree."
        _transition(db, task_id, "integrated", output=message)
        return _task(db, task_id)


def record_operation_error(path, task_id, operation, message):
    with _transaction(path, write=True) as db:
        task = _row(db, task_id)
        _transition(db, task_id, task["status"], output=f"{operation} stopped. {message[:MAX_ERROR]}")

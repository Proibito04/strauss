"""Loopback HTTP views over the same task and usage ledger as the stdio bridge."""
import datetime as dt
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Path as PathParam, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from . import agent_orchestrator as bridge
from . import task_archive, task_git, task_store


BUILD_DIR = Path(__file__).resolve().parents[1] / "dashboard" / "build"
LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?", re.IGNORECASE)
TaskID = Annotated[str, PathParam(pattern="^" + task_store.TASK_ID_PATTERN + "$")]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=2**63 - 1)]
Filter = Annotated[str | None, Query(min_length=1, max_length=4096)]


def overview(path, days):
    today = dt.datetime.now(dt.timezone.utc).date()
    first = today - dt.timedelta(days=days - 1)
    since = first.isoformat()
    end = (today + dt.timedelta(days=1)).isoformat()
    history = {}
    for i in range(days):
        day = (first + dt.timedelta(days=i)).isoformat()
        history[day] = {"date": day, "tasks": 0, "completed": 0, "failed": 0}

    with bridge.open_db(path) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        counts = dict.fromkeys(task_store.STATUSES, 0)
        counts.update(dict(db.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status")))
        active_agents = db.execute("SELECT COUNT(DISTINCT agent) FROM tasks WHERE status='running'").fetchone()[0]
        avg_duration = db.execute("""SELECT AVG(duration_seconds) FROM task_events
            WHERE is_result=1 AND (exit_code IS NOT NULL OR duration_seconds>0)
              AND created_at>=? AND created_at<?""", (since, end)).fetchone()[0]
        for row in db.execute("""SELECT substr(created_at,1,10) AS date,
            COUNT(DISTINCT CASE WHEN status='queued' THEN task_id END) AS tasks,
            COUNT(DISTINCT CASE WHEN status IN ('approved','integrated') THEN task_id END) AS completed,
            COUNT(DISTINCT CASE WHEN status='failed' THEN task_id END) AS failed
            FROM task_events WHERE created_at>=? AND created_at<? GROUP BY date""", (since, end)):
            history[row["date"]] = dict(row)
        activity = [dict(row) for row in db.execute("""SELECT e.task_id,t.title,t.agent,e.status,e.created_at
            FROM task_events e JOIN tasks t ON e.task_id=t.task_id ORDER BY e.id DESC LIMIT 12""")]
        groups, next_group = bridge.usage_groups(db, "WHERE created_at>=? AND created_at<?", [since, end], 20)
        usage = [{**{k: group[k] for k in ("agent", "model", "calls", "duration_seconds")},
                  "input_tokens": group["sums"]["input_tokens"], "output_tokens": group["sums"]["output_tokens"],
                  "input_reported": group["present"]["input_tokens"], "output_reported": group["present"]["output_tokens"]}
                 for group in groups]
    return {"counts": counts, "active_agents": active_agents, "avg_duration_seconds": avg_duration,
            "days": list(history.values()), "activity": activity, "usage": usage, "usage_truncated": next_group is not None}


def configured_settings():
    claude = bridge.AGENTS.get("claude")
    permission = "CLI default"
    if claude:
        args = claude["args"]["implement"]
        for index, value in enumerate(args):
            if value == "--dangerously-skip-permissions":
                permission = "bypassPermissions"
                break
            if value.startswith("--permission-mode=") or (value == "--permission-mode" and index + 1 < len(args)):
                mode = value.partition("=")[2] if "=" in value else args[index + 1]
                permission = mode if mode in {"default", "acceptEdits", "auto", "plan", "dontAsk", "bypassPermissions"} else "Custom"
    return {**{k: bridge.EXECUTION[k] for k in ("max_workers", "timeout_seconds", "max_corrections", "worktree_root")},
            "claude_model": (bridge.agent_model("claude", mode="implement") or None) if claude else None,
            "permission_mode": permission}


def create_app(db_path=None, static_dir=BUILD_DIR):
    db_path = Path(db_path or bridge.USAGE_DB)
    assets = Path(static_dir).resolve()
    app = FastAPI(title="Strauss monitor", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_requests(request: Request, call_next):
        host = request.headers.get("host", "")
        origin = request.headers.get("origin")
        try:
            local_origin = not origin or bool(LOCAL_HOST.fullmatch(urlsplit(origin).netloc))
        except ValueError:
            local_origin = False
        if not LOCAL_HOST.fullmatch(host):
            response = JSONResponse({"detail": "A loopback host is required"}, status_code=400)
        elif request.url.path.startswith("/api/") and (
                not local_origin or request.headers.get("sec-fetch-site") == "cross-site"):
            response = JSONResponse({"detail": "Cross-site requests are disabled"}, status_code=403)
        else:
            response = await call_next(request)
        response.headers.update({"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                                 "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"})
        return response

    @app.exception_handler(task_store.UnknownTask)
    async def missing_task(request, exc):
        return JSONResponse({"detail": "Unknown task"}, status_code=404)

    @app.exception_handler(ValueError)
    async def invalid_value(request, exc):
        return JSONResponse({"detail": bridge.redact_text(str(exc))[:500]}, status_code=422)

    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(OSError)
    async def database_unavailable(request, exc):
        return JSONResponse({"detail": "The local task database is unavailable"}, status_code=503)

    @app.get("/api/health")
    def health(identify: bool = False):
        with bridge.open_db(db_path) as db:
            db.execute("SELECT task_id FROM tasks LIMIT 1").fetchone()
        result = {"status": "ok"}
        if identify:
            identity = os.fsencode(Path(__file__).resolve().parents[1]) + b"\0" + os.fsencode(db_path.resolve())
            result["instance"] = hashlib.sha256(identity).hexdigest()
        return result

    @app.get("/api/overview")
    def get_overview(days: int = 7):
        if days not in (7, 14, 30):
            raise HTTPException(422, "days must be 7, 14 or 30")
        return overview(db_path, days)

    @app.get("/api/tasks")
    def tasks(status: Filter = None, q: Annotated[str | None, Query(max_length=200)] = None,
              repository: Filter = None, limit: Limit = 20, offset: Offset = 0):
        return task_store.list_tasks(db_path, status=status, q=q, repository=repository, limit=limit, offset=offset)

    @app.get("/api/tasks/{task_id}")
    def task(task_id: TaskID):
        record = task_store.get(db_path, task_id)
        for field in ("description", "title", "output", "error"):
            if record[field]:
                record[field] = bridge.redact_text(record[field])
        return record

    @app.get("/api/tasks/{task_id}/logs")
    def logs(task_id: TaskID, limit: Limit = 20, offset: Offset = 0, desc: bool = False):
        result = task_store.logs(db_path, task_id, limit=limit, offset=offset, desc=desc)
        for event in result["events"]:
            for field in ("output", "error"):
                if event[field]:
                    event[field] = bridge.redact_text(event[field])
        return result

    @app.post("/api/tasks/{task_id}/cancel")
    def cancel(task_id: TaskID, request: Request):
        # A browser must read the task from this origin before it can cancel that revision.
        origin = request.headers.get("origin")
        try:
            local = request.client and ipaddress.ip_address(request.client.host).is_loopback
        except ValueError:
            local = False
        if not local or origin != f"{request.url.scheme}://{request.headers['host']}":
            raise HTTPException(403, "Cancellation requires the local dashboard origin.")
        revision = request.headers.get("if-match", "")
        if not re.fullmatch(r'"[^"\s]{1,64}"', revision):
            raise HTTPException(428, "Refresh the task before cancelling.")
        try:
            record = task_store.cancel(db_path, task_id, expected_updated_at=revision[1:-1])
        except task_store.UnknownTask:
            raise
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"task_id": task_id, "status": record["status"],
                "cancellation_requested": record["cancellation_requested"]}

    @app.get("/api/tasks/{task_id}/diff")
    def diff(task_id: TaskID, limit: Annotated[int, Query(ge=1, le=18000)] = 12000,
             offset: Annotated[int, Query(ge=0, le=2**32-1)] = 0, file_limit: Limit = 50,
             file_offset: Annotated[int, Query(ge=0, le=2**32-1)] = 0):
        page = dict(limit=limit, offset=offset, file_limit=file_limit, file_offset=file_offset, redact=bridge.redact_text)
        try:
            with task_store.task_lock(db_path, task_id):
                record = task_store.get(db_path, task_id)
                if record["status"] in ("running", "queued", "changes_requested"):
                    raise HTTPException(409, "The diff is available after this execution finishes")
                if record.get("cleaned_at"):
                    snapshot = task_archive.review(record, **page)
                else:
                    with task_git.monitor_reads(record):
                        snapshot = task_git.review(record, **page)
        except task_store.UnknownTask:
            raise
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            detail = "The assigned worktree is unavailable. Check its location and Git configuration."
            if "clean filter" in str(exc):
                detail = "This worktree uses an external Git filter. Review the diff in Codex."
            if isinstance(exc, ValueError) and not str(exc).startswith("Git "):
                detail = bridge.redact_text(str(exc))[:500]
            raise HTTPException(409, detail) from exc
        snapshot["changed_files"] = [bridge.redact_text(name) for name in snapshot["changed_files"]]
        return dict(snapshot, task_id=task_id)

    @app.get("/api/usage")
    def usage(task_id: Annotated[str | None, Query(pattern="^" + task_store.TASK_ID_PATTERN + "$")] = None,
              agent: Filter = None, model: Filter = None, repository: Filter = None, limit: Limit = 20,
              offset: Offset = 0, group_offset: Offset = 0):
        filters = {"task_id": task_id, "agent": agent, "model": model, "repository": repository}
        args = {k: v for k, v in filters.items() if v is not None}
        args.update(limit=limit, offset=offset, group_offset=group_offset)
        return bridge.usage_data(args, path=db_path)

    @app.get("/api/repositories")
    def repositories(limit: Limit = 20, offset: Offset = 0):
        with bridge.open_db(db_path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT repository,COUNT(*) AS tasks,
                COUNT(DISTINCT CASE WHEN i.cleaned_at IS NULL THEN worktree END) AS worktrees,
                SUM(CASE WHEN status IN ('queued','running','awaiting_review','changes_requested') THEN 1 ELSE 0 END)
                AS active_tasks FROM tasks LEFT JOIN task_integrations i USING(task_id)
                GROUP BY repository ORDER BY repository LIMIT ? OFFSET ?""",
                (limit + 1, offset)).fetchall()
        return {"repositories": [dict(row) for row in rows[:limit]], "offset": offset, "limit": limit,
                "next_offset": offset + limit if len(rows) > limit else None}

    @app.get("/api/settings")
    def settings():
        return configured_settings()

    @app.get("/{route:path}", include_in_schema=False)
    def static(route: str):
        parts = route.rstrip("/").split("/")
        if parts[0] == "api" or any(p.startswith(".") or "\x00" in p for p in parts):
            raise HTTPException(404)
        candidate = (assets / route).resolve()
        if not candidate.is_relative_to(assets):
            raise HTTPException(404)
        if candidate.is_file():
            return FileResponse(candidate)
        ui = route.rstrip("/") in {"", "tasks", "repositories", "usage", "settings"}
        task_page = len(parts) == 2 and parts[0] == "tasks" and re.fullmatch(task_store.TASK_ID_PATTERN, parts[1])
        if not (ui or task_page):
            raise HTTPException(404)
        index = (assets / "index.html").resolve()
        if index.is_relative_to(assets) and index.is_file():
            return FileResponse(index)
        raise HTTPException(503, "Build the dashboard to serve the monitoring UI")

    return app


app = create_app()

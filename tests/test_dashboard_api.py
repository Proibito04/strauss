"""HTTP contract of the optional local monitor. All requests use an isolated ledger."""
import asyncio
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.parse import urlsplit

from src import agent_orchestrator as bridge
from src import task_git, task_store

try:
    from src.dashboard_api import create_app
except ModuleNotFoundError as exc:
    if exc.name != "fastapi":
        raise
    create_app = None


async def request(app, target, method="GET", **headers):
    url = urlsplit(target)
    raw_headers = {"host": "127.0.0.1:8000", **headers}
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
             "method": method, "scheme": "http", "path": url.path, "raw_path": url.path.encode(),
             "query_string": url.query.encode(), "root_path": "", "client": ("127.0.0.1", 54321),
             "server": ("127.0.0.1", 8000), "headers": [(k.encode(), v.encode()) for k, v in raw_headers.items()]}
    messages = []
    received = False

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Future()

    async def send(message):
        messages.append(message)

    async with asyncio.timeout(5):
        await app(scope, receive, send)
    head, *chunks = messages
    return head["status"], dict(head["headers"]), b"".join(chunk["body"] for chunk in chunks)


@unittest.skipUnless(create_app, "Install requirements-dashboard.txt for FastAPI endpoint tests")
class DashboardApiTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.home / "state" / "usage.sqlite3"
        self.assets = self.home / "build"
        self.assets.mkdir()
        (self.assets / "index.html").write_text("<html>Dashboard</html>")
        self.app = create_app(self.store, self.assets)
        self.repo = self.home / "repository"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "main.txt").write_text("baseline\n")
        self.git("add", "main.txt")
        self.git("commit", "-qm", "base")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), "-c", "user.name=Test",
                    "-c", "user.email=test@example.invalid", "-c", "core.hooksPath=/dev/null",
                    "-c", "commit.gpgSign=false", *args], stderr=subprocess.PIPE)

    def call(self, target, method="GET", **headers):
        return asyncio.run(request(self.app, target, method, **headers))

    def get(self, target, expected=200):
        status, headers, body = self.call(target)
        self.assertEqual(status, expected, body)
        self.assertIn(b"no-store", headers[b"cache-control"])
        return json.loads(body)

    def create_task(self, task_id, title="Example"):
        record = task_git.plan(str(self.repo), "claude", str(self.home / "worktrees"))
        return task_store.create(self.store, dict(record, task_id=task_id, title=title, description="Details",
                    agent="claude", model="fixture-model", profile="native", chat_id="chat", dependencies=[]))

    def test_empty_store_and_input_validation(self):
        self.assertEqual(self.get("/api/health"), {"status": "ok"})
        self.assertEqual(self.get("/api/tasks")["tasks"], [])
        self.assertEqual(self.get("/api/usage")["tasks"], [])
        summary = self.get("/api/overview?days=14")
        self.assertEqual(sum(summary["counts"].values()), 0)
        self.assertEqual(len(summary["days"]), 14)
        self.assertIsNone(summary["avg_duration_seconds"])
        for url in ("/api/tasks?limit=101", "/api/tasks?offset=-1", "/api/tasks?status=other",
                    "/api/tasks/bad%20id", "/api/overview?days=3", "/api/tasks/missing/diff?limit=99999"):
            with self.subTest(url=url):
                self.get(url, 422)
        for url in ("/api/tasks/missing", "/api/tasks/missing/logs", "/api/tasks/missing/diff", "/api/unknown"):
            self.get(url, 404)
        settings = self.get("/api/settings")
        self.assertEqual(set(settings), {"claude_model", "permission_mode", "max_workers", "max_corrections",
                         "timeout_seconds", "worktree_root"})

    def test_task_search_logs_aggregates_and_ledger_usage(self):
        self.create_task("task-a", "Save 50% work")
        self.create_task("task-b")
        task_store.start(self.store, "task-a")
        task_store.finish(self.store, "task-a", status="awaiting_review", output="password=sensitive",
                          exit_code=0, claude_session_id="session", duration_seconds=3.0)
        task_store.approve(self.store, "task-a", review_id="reviewed")
        task_store.start(self.store, "task-b")
        bridge.store_usage("task-a", "claude", "fixture-model", "implement", 0, False, 3.0,
                           {"input_tokens": 0}, path=self.store)

        task = self.get("/api/tasks?q=50%25&status=approved")["tasks"][0]
        self.assertEqual((task["task_id"], task["status"]), ("task-a", "approved"))
        self.assertIn("worktree", task)
        self.assertEqual(self.get("/api/tasks?limit=1")["next_offset"], 1)
        self.assertNotIn("sensitive", self.get("/api/tasks/task-a")["output"])
        logs = self.get("/api/tasks/task-a/logs?limit=2&offset=2")
        self.assertEqual([e["status"] for e in logs["events"]], ["awaiting_review", "approved"])
        self.assertNotIn("sensitive", logs["events"][0]["output"])
        summary = self.get("/api/overview")
        self.assertEqual((summary["counts"]["running"], summary["counts"]["approved"]), (1, 1))
        self.assertEqual((summary["active_agents"], summary["avg_duration_seconds"]), (1, 3.0))
        self.assertEqual((summary["days"][-1]["tasks"], summary["days"][-1]["completed"]), (2, 1))
        self.assertEqual(summary["activity"][0]["task_id"], "task-b")
        self.assertEqual((summary["usage"][0]["input_tokens"], summary["usage"][0]["output_tokens"]), (0, None))
        detail = self.get("/api/usage?task_id=task-a&model=fixture-model")
        self.assertEqual(detail["groups"][0]["sums"]["input_tokens"], 0)
        self.assertIsNone(detail["groups"][0]["sums"]["output_tokens"])
        self.assertEqual(self.get("/api/repositories")["repositories"], [
            {"repository": str(self.repo), "tasks": 2, "active_tasks": 1, "worktrees": 2}])

    def test_diff_read_only_redaction_pagination_and_busy_state(self):
        record = self.create_task("worker")
        task_git.create(record)
        task_store.start(self.store, "worker")
        self.get("/api/tasks/worker/diff", 409)
        task_store.finish(self.store, "worker", status="awaiting_review")
        worktree = Path(record["worktree"])
        (worktree / "new.txt").write_text("alpha\npassword=my-private-value\n"
             "-----BEGIN PRIVATE KEY-----\nmy-private-value\n-----END PRIVATE KEY-----\nlast\n")
        hooks_dir = self.home / "hooks"
        hooks_dir.mkdir()
        hook = hooks_dir / "post-index-change"
        hook.write_text("#!/bin/sh\ntouch \"$PWD/hook-ran\"\n")
        hook.chmod(0o700)
        self.git("config", "core.hooksPath", str(hooks_dir))
        result = self.get("/api/tasks/worker/diff")
        self.assertEqual(result["changed_files"], ["new.txt"])
        self.assertIn("[REDACTED", result["diff"])
        self.assertNotIn("my-private-value", result["diff"])
        self.assertFalse((worktree / "hook-ran").exists())
        first = self.get("/api/tasks/worker/diff?limit=27")
        cursor = first["next_offset"]
        rest = self.get(f"/api/tasks/worker/diff?offset={cursor}")
        self.assertEqual(first["diff"] + rest["diff"], result["diff"])
        self.assertEqual(first["review_id"], rest["review_id"])
        with task_store.task_lock(self.store, "worker"):
            self.get("/api/tasks/worker/diff", 409)
        (worktree / ".gitattributes").write_text("new.txt filter=fixture\n")
        self.git("config", "filter.fixture.clean", "touch filter-ran && cat")
        self.get("/api/tasks/worker/diff", 409)
        self.assertFalse((worktree / "filter-ran").exists())
        self.assertFalse((self.repo / "new.txt").exists())

    def test_local_read_only_routes_and_static_fallback(self):
        for route in ("/", "/tasks/task-a", "/tasks", "/repositories", "/usage", "/settings"):
            status, _, body = self.call(route, **{"sec-fetch-site": "cross-site"})
            self.assertEqual((status, body), (200, b"<html>Dashboard</html>"))
        for route in ("/unknown", "/api", "/api/unknown", "/../file", "/.env", "/_app/missing.js"):
            self.assertEqual(self.call(route)[0], 404)
        outside = self.home / "secret.txt"
        outside.write_text("hidden")
        (self.assets / "escape").symlink_to(outside)
        self.assertEqual(self.call("/escape")[0], 404)
        self.assertEqual(self.call("/api/tasks", "POST")[0], 405)
        self.assertEqual(self.call("/api/health", host="untrusted.example")[0], 400)
        self.assertEqual(self.call("/api/health", origin="https://untrusted.example")[0], 403)
        self.assertEqual(self.call("/api/health", **{"sec-fetch-site": "cross-site"})[0], 403)

    def test_database_failure_returns_service_unavailable(self):
        self.store.parent.mkdir()
        self.store.write_bytes(b"not a database")
        self.get("/api/health", 503)
        self.get("/api/tasks", 503)

    def test_logs_desc_param_reverses_order_across_page_boundary(self):
        self.create_task("seq")
        task_store.start(self.store, "seq")
        for i in range(7):
            task_store.append_log(self.store, "seq", f"step {i}")
        asc_ids = [e["id"] for e in self.get("/api/tasks/seq/logs?limit=20")["events"]]

        # Full desc page is exact reverse of ascending
        desc_ids = [e["id"] for e in self.get("/api/tasks/seq/logs?limit=20&desc=true")["events"]]
        self.assertEqual(desc_ids, list(reversed(asc_ids)))

        # Two-page split: pages concatenate to the full desc order
        page1 = self.get("/api/tasks/seq/logs?limit=5&desc=true")
        self.assertIsNotNone(page1["next_offset"])
        page2 = self.get(f"/api/tasks/seq/logs?limit=5&desc=true&offset={page1['next_offset']}")
        self.assertIsNone(page2["next_offset"])
        p1_ids = [e["id"] for e in page1["events"]]
        p2_ids = [e["id"] for e in page2["events"]]
        self.assertEqual(p1_ids + p2_ids, desc_ids)


    def test_cancellation_requires_same_origin_and_current_task(self):
        queued = self.create_task("cancel-me")
        route = "/api/tasks/cancel-me/cancel"
        revision = {"if-match": '"' + queued["updated_at"] + '"'}
        local = "http://127.0.0.1:8000"
        for origin in ("", "null", "http://127.0.0.1:9999", "https://example.invalid"):
            self.assertEqual(self.call(route, "POST", origin=origin, **revision)[0], 403)
        self.assertEqual(self.call(route, "POST", origin=local)[0], 428)
        self.assertEqual(self.call(route, "POST", origin=local, **{"if-match": '"old"'})[0], 409)
        self.assertEqual(self.get("/api/tasks/cancel-me")["status"], "queued")
        status, _, body = self.call(route, "POST", origin=local, **revision)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "cancelled")

import concurrent.futures
import fcntl
import hashlib
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from src import task_store as store


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "data" / "usage.sqlite3"

    def record(self, task_id, **kwargs):
        return dict({"task_id": task_id, "repository": "/repo", "title": "Title", "description": "Work",
                     "agent": "claude", "model": "cli-default", "profile": "native", "chat_id": "chat-1",
                     "branch": "worker/" + task_id, "worktree": "/work/" + task_id, "base_commit": "a" * 40,
                     "relative_cwd": ".", "source_dirty": False}, **kwargs)

    def test_existing_ledgers_migrate_without_changing_history(self):
        self.path.parent.mkdir()
        for partial in ("budget", "calls", "both"):
            with self.subTest(partial=partial):
                path = self.path.with_name(partial)
                with closing(sqlite3.connect(path)) as db, db:
                    if partial in ("budget", "both"):
                        db.execute("""CREATE TABLE task_agent_budgets (
                            task_id TEXT PRIMARY KEY, calls_reserved INTEGER NOT NULL, agents_json TEXT NOT NULL)""")
                        db.execute("""INSERT INTO task_agent_budgets VALUES ('history', 2, '["agy"]')""")
                    if partial in ("calls", "both"):
                        db.execute("""CREATE TABLE agent_calls (
                            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, agent TEXT NOT NULL,
                            model TEXT NOT NULL, mode TEXT NOT NULL, created_at TEXT NOT NULL, exit_code INTEGER NOT NULL,
                            timed_out INTEGER NOT NULL,duration_seconds REAL NOT NULL,usage_reported INTEGER NOT NULL,
                            input_tokens INTEGER, output_tokens INTEGER, cached_input_tokens INTEGER,
                            cache_write_tokens INTEGER,reasoning_tokens INTEGER,total_tokens INTEGER)""")
                        db.execute("""INSERT INTO agent_calls(task_id,agent,model,mode,created_at,exit_code,timed_out,
                            duration_seconds,usage_reported,output_tokens) VALUES ('history','agy','cli-default',
                            'research','2026-01-01',0,0,2.0,1,0)""")
                store.ensure_schema(path)
                store.ensure_schema(path)
                with closing(sqlite3.connect(path)) as db:
                    budget = db.execute("SELECT calls_reserved FROM task_agent_budgets").fetchall()
                    usage = db.execute("SELECT output_tokens,input_tokens FROM agent_calls").fetchall()
                    self.assertEqual(budget, [(2,)] if partial != "calls" else [])
                    self.assertEqual(usage, [(0, None)] if partial != "budget" else [])
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], store.SCHEMA_VERSION)
                self.assertEqual(store.list_tasks(path)["tasks"], [])

    def test_integration_metadata_upgrades_v2_without_interrupting_a_running_task(self):
        store.create(self.path, self.record("active"))
        store.claim(self.path, "active")
        # A v2 ledger from a live service has the same task and queue tables.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE task_integrations")
        store.ensure_schema(self.path)
        store.finish(self.path, "active", status="awaiting_review")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
        store.approve(self.path, "active", review_id="approved")
        prepared = store.prepare_publication(self.path, "active", "approved", "main", "a" * 40, "b" * 40)
        self.assertEqual(prepared["status"], "approved")
        self.assertIsNone(prepared["integrated_at"])
        integrated = store.finish_publication(self.path, "active", "b" * 40)
        self.assertEqual(integrated["integration_branch"], "main")
        self.assertEqual(integrated["status"], "integrated")
        self.assertTrue(store.cleanup_progress(self.path, "active")["cleanup_requested_at"])
        self.assertTrue(store.cleanup_progress(self.path, "active", finished=True)["cleaned_at"])

    def test_future_and_conflicting_schemas_fail_without_partial_migration(self):
        self.path.parent.mkdir()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=999")
        with self.assertRaisesRegex(ValueError, "newer orchestrator"):
            store.ensure_schema(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])
            db.execute("PRAGMA user_version=0")
            db.execute("CREATE TABLE tasks (existing TEXT)")
        with self.assertRaises(sqlite3.OperationalError):
            store.ensure_schema(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [("tasks",)])

    def test_v1_upgrade_preserves_running_lease_and_rejects_replaying_redacted_prompts(self):
        self.path.parent.mkdir()
        with closing(sqlite3.connect(self.path)) as db, db:
            for statement in store._SCHEMA:
                db.execute(statement)
            for status in ("queued", "running", "approved"):
                record = self.record(status, parent_task_id=None, description="[redacted]")
                db.execute(f"""INSERT INTO tasks ({', '.join(store.TASK_FIELDS)},status,created_at,updated_at)
                    VALUES ({', '.join('?' for _ in store.TASK_FIELDS)},?,'yesterday','yesterday')""",
                    (*[record[k] for k in store.TASK_FIELDS], status))
            db.execute("PRAGMA user_version=1")
        store.ensure_schema(self.path)
        store.ensure_schema(self.path)
        self.assertEqual(store.runnable(self.path), [])
        task = store.get(self.path, "queued")
        self.assertEqual(task["status"], "failed")
        self.assertIn("Original prompt unavailable", task["error"])
        self.assertEqual(len(store.logs(self.path, "queued")["events"]), 1)
        self.assertEqual(store.get(self.path, "approved")["status"], "approved")
        self.assertEqual(store.get(self.path, "running")["status"], "running")
        with store.task_lock(self.path, "running"):
            self.assertEqual(store.interrupted(self.path, "running")["status"], "failed")

    def test_state_transitions_history_and_correction_limit(self):
        store.create(self.path, self.record("one"))
        self.assertIsNone(store.find(self.path, "missing"))
        with self.assertRaisesRegex(ValueError, "already exists"):
            store.create(self.path, self.record("one", description="Overwrite"))
        with self.assertRaisesRegex(ValueError, "awaiting_review"):
            store.approve(self.path, "one")
        store.start(self.path, "one")
        with self.assertRaisesRegex(ValueError, "running"):
            store.start(self.path, "one")
        store.finish(self.path, "one", status="awaiting_review", output="initial", duration_seconds=2.5,
                     claude_session_id="provider-session", usage={"input_tokens": 0}, exit_code=0)
        for cycle in range(1, 4):
            task = store.start(self.path, "one", correction=True, feedback=f"Resolve finding {cycle}")
            self.assertEqual(task["review_attempts"], cycle)
            with self.assertRaisesRegex(ValueError, "differs"):
                store.finish(self.path, "one", status="awaiting_review", claude_session_id="wrong")
            task = store.finish(self.path, "one", status="awaiting_review", output=f"review {cycle}",
                                claude_session_id="provider-session", duration_seconds=1, exit_code=0)
        with self.assertRaisesRegex(ValueError, "human"):
            store.start(self.path, "one", correction=True)
        approved = store.approve(self.path, "one", review_id="review-hash")
        self.assertEqual(approved["approved_review_id"], "review-hash")
        self.assertEqual(approved["duration_seconds"], 5.5)
        self.assertEqual(approved["output"], "review 3")
        self.assertEqual(approved["status"], "approved")
        with self.assertRaisesRegex(ValueError, "approved"):
            store.finish(self.path, "one", status="failed")
        events = store.logs(self.path, "one")["events"]
        self.assertEqual([e["status"] for e in events],
                         ["queued", "running", "awaiting_review"] + ["changes_requested", "running", "awaiting_review"] * 3 +
                         ["approved"])
        self.assertEqual(events[2]["usage"], {"input_tokens": 0})
        self.assertEqual([e["output"] for e in events if e["status"] == "changes_requested"],
                         ["Resolve finding 1", "Resolve finding 2", "Resolve finding 3"])
        self.assertIsNone(events[-2]["usage"])

    def test_worker_limit_and_failed_reservation_roll_back(self):
        store.create(self.path, self.record("first"))
        store.create(self.path, self.record("second"))
        store.start(self.path, "first", max_workers=1)
        with self.assertRaisesRegex(ValueError, "worker limit"):
            store.start(self.path, "second", max_workers=1)
        self.assertEqual(store.get(self.path, "second")["status"], "queued")
        store.finish(self.path, "first", status="failed", claude_session_id="native-id", timed_out=True, exit_code=124)

        def reserve(db):
            db.execute("""INSERT INTO task_agent_budgets VALUES ('first',4,'[]')""")
            raise ValueError("budget exhausted")

        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            store.start(self.path, "first", correction=True, reserve=reserve)
        task = store.get(self.path, "first")
        self.assertTrue(task["timed_out"])
        self.assertEqual((task["status"], task["review_attempts"]), ("failed", 0))
        self.assertEqual(len(store.logs(self.path, "first")["events"]), 3)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_agent_budgets").fetchone()[0], 0)
        store.start(self.path, "second", max_workers=1)
        store.finish(self.path, "second", status="cancelled")
        with self.assertRaisesRegex(ValueError, "saved Claude session"):
            store.start(self.path, "second", correction=True)

    def test_dependencies_filtering_and_paginated_results(self):
        store.create(self.path, self.record("parent"))
        with self.assertRaisesRegex(ValueError, "unknown task"):
            store.create(self.path, self.record("child", parent_task_id="missing"))
        with self.assertRaisesRegex(ValueError, "unknown task"):
            store.create(self.path, self.record("child", dependencies=["missing"]))
        with self.assertRaisesRegex(ValueError, "self-referential"):
            store.create(self.path, self.record("child", dependencies=["child"]))
        child = store.create(self.path, self.record("child", parent_task_id="parent", dependencies=["parent"]))
        self.assertEqual(child["dependencies"], ["parent"])
        self.assertEqual(child["blocked_by"], {"parent": "queued"})
        self.assertEqual(store.runnable(self.path), ["parent"])
        self.assertIsNone(store.claim(self.path, "child"))
        with self.assertRaisesRegex(ValueError, "approval"):
            store.start(self.path, "child")
        store.start(self.path, "parent")
        store.finish(self.path, "parent", status="awaiting_review", claude_session_id="session")
        self.assertEqual(store.runnable(self.path), [])
        store.approve(self.path, "parent", review_id="hash")
        self.assertEqual(store.runnable(self.path), ["child"])
        page = store.list_tasks(self.path, repository="/repo", limit=1)
        self.assertEqual((page["tasks"][0]["task_id"], page["next_offset"]), ("parent", 1))
        self.assertNotIn("description", page["tasks"][0])
        self.assertIsNone(store.list_tasks(self.path, status="approved", limit=1)["next_offset"])
        self.assertEqual(store.logs(self.path, "parent", limit=2, offset=2)["events"][-1]["status"], "approved")
        for options in ({"limit": True}, {"offset": -1}, {"limit": 500}, {"offset": 2**64}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                store.logs(self.path, "parent", **options)

    def test_bounded_execution_output_and_log_pages(self):
        store.create(self.path, self.record("large"))
        store.start(self.path, "large")
        for _ in range(2):
            store.finish(self.path, "large", status="awaiting_review", claude_session_id="session",
                         output="x" * 30000)
            store.start(self.path, "large", correction=True)
        store.finish(self.path, "large", status="failed", error="e" * 10000)
        first = store.logs(self.path, "large")
        second = store.logs(self.path, "large", offset=first["next_offset"])
        self.assertIsNone(second["next_offset"])
        self.assertEqual(sum(len(e["output"]) for e in first["events"]), store.MAX_OUTPUT)
        self.assertEqual(sum(len(e["output"]) for e in second["events"]), store.MAX_OUTPUT)
        self.assertEqual(len(store.get(self.path, "large")["error"]), store.MAX_ERROR)

    def test_desc_ordering_across_page_boundary_and_timeline_subset(self):
        store.create(self.path, self.record("seq"))
        store.start(self.path, "seq")
        for i in range(7):
            store.append_log(self.path, "seq", f"step {i}")
        # 9 events total: queued + running + 7 running (append_log)
        asc_ids = [e["id"] for e in store.logs(self.path, "seq", limit=20)["events"]]
        self.assertEqual(len(asc_ids), 9)

        # Full desc page equals asc reversed exactly
        desc_ids = [e["id"] for e in store.logs(self.path, "seq", limit=20, desc=True)["events"]]
        self.assertEqual(desc_ids, list(reversed(asc_ids)))

        # Compact-six slice matches last 6 asc IDs reversed
        six = [e["id"] for e in store.logs(self.path, "seq", limit=6, desc=True)["events"]]
        self.assertEqual(six, list(reversed(asc_ids[-6:])))

        # Two-page split: concatenated pages reconstruct the full desc order
        page1 = store.logs(self.path, "seq", limit=5, desc=True)
        self.assertIsNotNone(page1["next_offset"])
        page2 = store.logs(self.path, "seq", limit=5, offset=page1["next_offset"], desc=True)
        self.assertIsNone(page2["next_offset"])
        p1_ids = [e["id"] for e in page1["events"]]
        p2_ids = [e["id"] for e in page2["events"]]
        self.assertEqual(p1_ids + p2_ids, desc_ids)


    def test_waiting_filter_paginates_initial_tasks_and_corrections_with_true_status(self):
        for task_id in ("initial", "correction", "review", "unrelated"):
            store.create(self.path, self.record(task_id, repository="/other" if task_id == "unrelated" else "/repo"))
        for task_id in ("review", "correction"):
            store.claim(self.path, task_id)
            store.finish(self.path, task_id, status="awaiting_review", claude_session_id="session")
        store.enqueue_correction(self.path, "correction", "Address findings")
        filters = {"status": "waiting", "repository": "/repo", "limit": 1}
        first = store.list_tasks(self.path, **filters)
        self.assertEqual(first["next_offset"], 1)
        last = store.list_tasks(self.path, **filters, offset=first["next_offset"])
        self.assertIsNone(last["next_offset"])
        rows = first["tasks"] + last["tasks"]
        self.assertEqual([(t["task_id"], t["status"]) for t in rows],
                         [("correction", "changes_requested"), ("initial", "queued")])

    def test_migration_and_claims_across_concurrent_clients(self):
        count = 8
        barrier = threading.Barrier(count)

        def try_task(index):
            task_id = str(index)
            barrier.wait(timeout=10)
            store.create(self.path, self.record(task_id))
            return store.claim(self.path, task_id, max_workers=2) is not None

        with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
            self.assertEqual(sum(pool.map(try_task, range(count))), 2)
        self.assertEqual(len(store.list_tasks(self.path, status="queued")["tasks"]), count - 2)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)

    def test_running_cancel_is_durable_idempotent_and_wins_finish_race(self):
        for task_id, deps in (("parent", []), ("child", ["parent"]), ("grandchild", ["child"])):
            store.create(self.path, self.record(task_id, dependencies=deps))
        store.claim(self.path, "parent")
        store.append_log(self.path, "parent", "CLI started")
        task = store.cancel(self.path, "parent")
        self.assertEqual(task["status"], "running")
        self.assertTrue(task["cancellation_requested"])
        self.assertTrue(store.cancellation_requested(self.path, "parent"))
        store.cancel(self.path, "parent")
        self.assertEqual(len(store.logs(self.path, "parent")["events"]), 4)
        self.assertEqual(store.finish(self.path, "parent", status="awaiting_review")["status"], "cancelled")
        self.assertFalse(store.cancellation_requested(self.path, "parent"))
        self.assertEqual(store.cancel(self.path, "parent")["status"], "cancelled")
        self.assertEqual(store.get(self.path, "child")["status"], "cancelled")
        self.assertIn("parent", store.get(self.path, "grandchild")["error"])
        late = store.create(self.path, self.record("late", dependencies=["child"]))
        self.assertEqual(late["status"], "cancelled")
        self.assertEqual(store.runnable(self.path), [])

    def test_failed_prerequisite_can_be_corrected_and_all_approvals_are_required(self):
        for task_id in ("first", "second"):
            store.create(self.path, self.record(task_id))
            store.claim(self.path, task_id)
        store.create(self.path, self.record("dependent", dependencies=["first", "second"]))
        store.finish(self.path, "first", status="failed", claude_session_id="session")
        store.finish(self.path, "second", status="awaiting_review")
        self.assertEqual(store.get(self.path, "dependent")["blocked_by"], {"first": "failed", "second": "awaiting_review"})
        self.assertEqual(store.runnable(self.path), [])
        store.enqueue_correction(self.path, "first", "Repair the failure")
        self.assertEqual(store.runnable(self.path), ["first"])
        store.claim(self.path, "first")
        store.finish(self.path, "first", status="awaiting_review")
        store.approve(self.path, "first")
        self.assertIsNone(store.claim(self.path, "dependent"))
        store.approve(self.path, "second")
        self.assertEqual(store.runnable(self.path), ["dependent"])

    def test_correction_prompt_is_private_and_counted_only_on_claim(self):
        raw = "private execution instructions"
        task = store.create(self.path, self.record("one"), prompt=raw)
        store.create(self.path, self.record("independent"))
        self.assertNotIn(raw, str(task))
        self.assertEqual(store.runnable(self.path, limit=1), ["one"])
        claimed, prompt, correction = store.claim(self.path, "one")
        self.assertEqual((claimed["status"], prompt, correction), ("running", raw, False))
        self.assertIsNone(store.claim(self.path, "one"))
        store.finish(self.path, "one", status="failed", claude_session_id="session")
        feedback = raw + " revisited"
        waiting = store.enqueue_correction(self.path, "one", feedback, display_feedback="[redacted]")
        self.assertEqual((waiting["status"], waiting["review_attempts"]), ("changes_requested", 0))
        store.enqueue_correction(self.path, "one", feedback)
        with self.assertRaisesRegex(ValueError, "different correction"):
            store.enqueue_correction(self.path, "one", "new instructions")
        self.assertNotIn(raw, str(store.logs(self.path, "one")))
        self.assertNotIn(raw, str(store.list_tasks(self.path)))
        self.assertEqual(store.runnable(self.path), ["independent", "one"])
        claimed, prompt, correction = store.claim(self.path, "one")
        self.assertEqual((claimed["review_attempts"], prompt, correction), (1, feedback, True))
        self.assertEqual(claimed["claude_session_id"], "session")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_queue WHERE task_id='one'").fetchone()[0], 0)

    def test_quota_refusal_is_terminal_and_preserves_partial_budget(self):
        store.create(self.path, self.record("one"))
        def reserve(db):
            db.execute("INSERT INTO task_agent_budgets VALUES ('one',1,'[]')")
            raise ValueError("budget exhausted")
        self.assertIsNone(store.claim(self.path, "one", reserve=reserve))
        self.assertEqual(store.runnable(self.path), [])
        task = store.get(self.path, "one")
        self.assertEqual((task["status"], task["error"]), ("failed", "budget exhausted"))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_agent_budgets").fetchone()[0], 0)

    def test_lock_excludes_other_operations_and_survives_duplicated_descriptor(self):
        with store.task_lock(self.path, "one") as fd:
            self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
            duplicate = os.dup(fd)
            with self.assertRaisesRegex(ValueError, "busy"):
                with store.task_lock(self.path, "one"):
                    self.fail("overlapping operation")
            with store.task_lock(self.path, "two"):
                pass
        try:
            with self.assertRaisesRegex(ValueError, "busy"):
                with store.task_lock(self.path, "one"):
                    self.fail("duplicated descriptor should retain lock")
        finally:
            os.close(duplicate)
        with store.task_lock(self.path, "one"):
            pass

    def test_sibling_ledgers_have_independent_leases_while_v1_leases_are_respected(self):
        legacy_directory = self.path.parent / "task-locks"
        legacy_directory.mkdir(parents=True)
        legacy = legacy_directory / hashlib.sha256(b"same").hexdigest()
        with legacy.open("wb") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "busy"), store.task_lock(self.path, "same"):
                self.fail("v1 worker is still running")
            alternate = self.path.with_name("alternate.sqlite3")
            with store.task_lock(alternate, "same"), store.task_lock(self.path.with_name("third.sqlite3"), "same"):
                with self.assertRaisesRegex(ValueError, "busy"), store.task_lock(alternate, "same"):
                    self.fail("v2 worker is still running")

    def test_public_legacy_ledger_remains_readable_but_refuses_sensitive_content(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            path = Path(directory) / "usage.sqlite3"
            store.ensure_schema(path)
            path.chmod(0o644)
            Path(directory).chmod(0o711)
            self.assertEqual(store.list_tasks(path)["tasks"], [])
            with self.assertRaisesRegex(ValueError, "0600"):
                store.create(path, self.record("secret", description="private task"))
            self.assertIsNone(store.find(path, "secret"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            Path(directory).chmod(0o700)
            self.assertEqual(store.create(path, self.record("private"))["task_id"], "private")

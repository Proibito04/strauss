"""Process-level checks for the local dispatcher's control and startup paths."""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from src import task_service, task_store


class ServiceControlTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / "separate state" / "test.sqlite3"
        self.env = dict(os.environ, HOME=directory.name, XDG_CONFIG_HOME=directory.name)
        self.addCleanup(self.command, "stop")

    def command(self, action):
        proc = subprocess.run(
            [sys.executable, str(task_service.SCRIPT), action, "--database", str(self.database)],
            capture_output=True, check=True, timeout=10, env=self.env,
        )
        return json.loads(proc.stdout)

    def test_concurrent_start_and_restart_share_one_scheduler(self):
        self.assertFalse(self.command("status")["running"])
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            states = list(pool.map(self.command, ["start"] * 8))
        self.assertEqual(len({state["pid"] for state in states}), 1)
        self.assertTrue(all(state["running"] for state in states))
        self.assertEqual(states[0], self.command("status"))
        self.assertFalse(self.command("stop")["running"])
        restarted = self.command("start")
        self.assertTrue(restarted["running"])
        self.assertNotEqual(restarted["pid"], states[0]["pid"])

    def test_invalid_configuration_at_worker_launch_records_one_prelaunch_failure(self):
        self.command("start")
        config = self.root / "agent-orchestrator" / "config.json"
        config.parent.mkdir()
        config.write_text('{"agents":{"PRIVATE CONFIG TEXT":{}}}')
        task = {"task_id": "job", "repository": "/repo", "title": "job", "description": "Work",
                "agent": "claude", "model": "cli-default", "profile": "native", "chat_id": "chat",
                "branch": "worker/job", "worktree": "/work/job", "base_commit": "a" * 40,
                "relative_cwd": ".", "source_dirty": False}
        task_store.create(self.database, task, prompt="Work")
        deadline = time.monotonic() + 5
        while (result := task_store.get(self.database, "job"))["status"] == "queued":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.assertEqual(result["status"], "failed")
        self.assertIn("configuration", result["error"])
        self.assertNotIn("PRIVATE", result["error"])
        self.assertEqual(task_store.runnable(self.database), [])
        self.assertTrue(self.command("status")["running"])
        self.command("stop")
        with self.assertRaises(subprocess.CalledProcessError):
            self.command("start")
        self.assertFalse(self.command("status")["running"])

    def test_preexisting_symlink_is_rejected_as_service_directory(self):
        other = self.root / "other.sqlite3"
        (self.root / "other.sqlite3.service").symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "private scheduler directory"):
            task_service.ensure_service(other)
        self.assertFalse((self.root / "control.lock").exists())


if __name__ == "__main__":
    unittest.main()

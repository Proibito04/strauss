"""Public MCP workflows over stdio with real Git and an offline Claude fixture."""
from contextlib import closing, contextmanager
from itertools import groupby
import json
import os
from pathlib import Path
import queue
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid


ROOT = Path(__file__).resolve().parents[1]
DIRECT = ROOT / "src" / "agent_orchestrator.py"
PLUGIN = ROOT / "scripts" / "codex_plugin_mcp.py"
SERVICE = ROOT / "src" / "task_service.py"
SESSION = "38671fb4-eeca-4c0e-bb22-789cbc139c52"

FAKE_CLAUDE = """
import json, os, signal, sys, time
from pathlib import Path

args = sys.argv[1:]
home = Path(os.environ["HOME"])
resuming = "--resume" in args
if resuming:
    assert args[args.index("--resume") + 1] == os.environ["TEST_SESSION"]
    assert Path("changed.txt").read_text() == "initial\\n"
Path("changed.txt").write_text("corrected\\n" if resuming else "initial\\n")
if args[-1].startswith("wait ignoring TERM"):
    signal.signal(signal.SIGTERM, lambda *_: (home / "native-term").touch())
with (home / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps({"cwd": os.getcwd(), "argv": args, "pid": os.getpid(), "parent": os.getppid()}) + "\\n")
if args[-1].startswith("wait"):
    deadline = time.monotonic() + 30
    while not (home / "release").exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("test did not release its worker")
        time.sleep(0.02)
print(json.dumps({"type": "result", "subtype": "success", "session_id": os.environ["TEST_SESSION"],
                  "result": "correction complete" if resuming else "implementation complete",
                  "usage": {"input_tokens": 0, "output_tokens": 12}}))
"""


class Client:
    def __init__(self, process):
        self.process = process
        self.inbox = queue.Queue()
        self.pending = {}
        self.last_id = 0

        def read():
            for line in process.stdout:
                self.inbox.put(json.loads(line))
            self.inbox.put(None)

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()

    def send(self, method, params):
        self.last_id += 1
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.last_id,
                                             "method": method, "params": params}) + "\n")
        self.process.stdin.flush()
        return self.last_id

    def receive(self, request_id, timeout=10):
        deadline = time.monotonic() + timeout
        while request_id not in self.pending:
            packet = self.inbox.get(timeout=max(0, deadline - time.monotonic()))
            if packet is None:
                raise AssertionError("MCP server exited before returning its response")
            self.pending[packet["id"]] = packet
        return self.pending.pop(request_id)["result"]

    def submit(self, name, args):
        return self.send("tools/call", {"name": name, "arguments": args})

    def tool(self, name, args, *, error=False, timeout=10):
        result = self.receive(self.submit(name, args), timeout)
        if result.get("isError", False) != error:
            raise AssertionError((name, result))
        return result["structuredContent"]


def service(env, action):
    result = subprocess.run([sys.executable, str(SERVICE), action], env=env, cwd=env["HOME"],
                            capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise AssertionError((action, result.stdout, result.stderr))
    return json.loads(result.stdout)


def wait_for_task(client, task_id, status, timeout=10):
    deadline = time.monotonic() + timeout
    while True:
        task = client.tool("task_status", {"task_id": task_id})
        if task["status"] == status:
            return task
        if task["status"] in ("failed", "cancelled", "approved", "integrated") or time.monotonic() >= deadline:
            raise AssertionError(f"Expected {task_id} to reach {status}, found {task}")
        time.sleep(0.05)


@contextmanager
def bridge_client(entry, env):
    with subprocess.Popen([sys.executable, str(entry)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, cwd=env["HOME"], env=env) as process:
        client = Client(process)
        try:
            client.receive(client.send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                     "clientInfo": {"name": "test", "version": "1"}}))
            process.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            process.stdin.flush()
            yield client
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            client.reader.join(timeout=3)


class PersistentWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.env = {"PATH": os.defpath, "HOME": str(self.home), "XDG_DATA_HOME": str(self.home / "data"),
                    "XDG_CONFIG_HOME": str(self.home / "config"), "AGENT_ORCHESTRATOR_HOST": "codex",
                    "TEST_SESSION": SESSION, "CLAUDE_BIN": sys.executable, "GIT_CONFIG_NOSYSTEM": "1"}
        self.config = self.home / "config" / "agent-orchestrator" / "config.json"
        self.config.parent.mkdir(parents=True)
        self.script = self.home / "fake_claude.py"
        self.script.write_text(FAKE_CLAUDE)
        self.configure()
        self.addCleanup(self.stop_fixture)
        self.git("init", "--quiet")
        (self.repo / "base.txt").write_text("baseline\n")
        self.git("add", "base.txt")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")

    def stop_fixture(self):
        (self.home / "release").touch()
        service(self.env, "stop")
        # stop leaves active supervisors running. Let any fixture worker finish
        # publishing its result before TemporaryDirectory removes the worktree.
        database = self.home / "data" / "agent-orchestrator" / "usage.sqlite3"
        if database.exists():
            with closing(sqlite3.connect(database)) as db:
                deadline = time.monotonic() + 6
                while db.execute("SELECT COUNT(*) FROM tasks WHERE status='running'").fetchone()[0]:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], env=self.env, text=True).strip()

    def configure(self, model="fixture-v1", **execution):
        self.config.write_text(json.dumps({
            "agents": {"claude": {"args": {"implement": [str(self.script), "--print", "--output-format", "json"]},
                                  "preferred_models": {"implement": model}}},
            "execution": {"worktree_root": str(self.home / "worktrees"), **execution},
        }))

    def delegate(self, task_id="feature", task="Implement a change"):
        return dict(task_id=task_id, task=task, title="Example feature", session_id="codex-chat",
                    agent="claude", mode="implement", cwd=str(self.repo))

    def calls(self):
        return [json.loads(line) for line in (self.home / "calls.jsonl").read_text().splitlines()]

    def wait_for_launches(self, count=1):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (self.home / "calls.jsonl").exists() and len(self.calls()) >= count:
                return
            time.sleep(0.02)
        self.fail("mock worker did not launch")

    def test_submit_restart_correct_review_and_approve(self):
        original_commit = self.git("rev-parse", "HEAD")
        (self.repo / "base.txt").write_text("dirty source\n")
        (self.repo / "user-only").write_text("untracked\n")
        args = self.delegate()
        key = {"task_id": args["task_id"]}
        with bridge_client(PLUGIN, self.env) as client:
            accepted = client.tool("delegate_agent", args)
            self.assertEqual((accepted["task_id"], accepted["status"]), ("feature", "queued"))
            first = wait_for_task(client, "feature", "awaiting_review")
            self.assertEqual((first["status"], first["claude_session_id"], first["chat_id"]),
                             ("awaiting_review", SESSION, "codex-chat"))
            self.assertTrue(first["source_dirty"])
            self.assertEqual(first["base_commit"], original_commit)
            self.assertEqual(client.tool("delegate_agent", args)["worktree"], first["worktree"])
            self.assertTrue(client.tool("delegate_agent", dict(args, task="different request"), error=True))
            self.assertEqual(len(self.calls()), 1)
        tree = Path(first["worktree"])
        self.assertEqual((tree / "base.txt").read_text(), "baseline\n")
        self.assertFalse((tree / "user-only").exists())
        self.configure(model="fixture-v2")
        with bridge_client(DIRECT, self.env) as client:
            listing = client.tool("list_tasks", {"status": "awaiting_review", "repository": str(self.repo)})
            self.assertEqual([task["task_id"] for task in listing["tasks"]], ["feature"])
            detail = client.tool("task_result", key)
            self.assertEqual((detail["output"], detail["description"]), ("implementation complete", args["task"]))
            initial = client.tool("get_diff", key)
            self.assertEqual(initial["changed_files"], ["changed.txt"])
            self.assertIn("+initial", initial["diff"])
            accepted = client.tool("resume_agent", dict(key, feedback="Correct the change"))
            self.assertEqual(accepted["status"], "changes_requested")
            correction = wait_for_task(client, "feature", "awaiting_review")
            for field in ("task_id", "branch", "base_commit", "worktree", "claude_session_id", "model"):
                self.assertEqual(correction[field], first[field])
            self.assertEqual(correction["review_attempts"], 1)
            self.assertEqual(correction["usage"], {"input_tokens": 0, "output_tokens": 12})
            client.tool("approve_task", dict(key, review_id=initial["review_id"]), error=True)
            revised = client.tool("get_diff", key)
            self.assertIn("+corrected", revised["diff"])
            approved = client.tool("approve_task", dict(key, review_id=revised["review_id"]))
            self.assertEqual((approved["status"], approved["approved_review_id"]), ("approved", revised["review_id"]))
            events = client.tool("get_logs", key)["events"]
            transitions = [status for status, _ in groupby(event["status"] for event in events)]
            self.assertEqual(transitions, ["queued", "running", "awaiting_review",
                             "changes_requested", "running", "awaiting_review", "approved"])
            self.assertEqual(events[-2]["output"], "correction complete")
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual([call["cwd"] for call in calls], [str(tree)] * 2)
        argv = calls[1]["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], SESSION)
        self.assertEqual(argv[argv.index("--model") + 1], "fixture-v1")
        self.assertEqual(self.git("rev-parse", "HEAD"), original_commit)
        self.assertEqual((self.repo / "base.txt").read_text(), "dirty source\n")
        self.assertEqual((self.repo / "user-only").read_text(), "untracked\n")
        self.assertFalse((self.repo / "changed.txt").exists())

    def test_explicit_integration_and_cleanup_from_another_chat(self):
        from src import agent_orchestrator as bridge

        self.git("config", "user.name", "Integration Test")
        self.git("config", "user.email", "integration@example.invalid")
        base = self.git("rev-parse", "HEAD")
        target = self.git("branch", "--show-current")
        key = {"task_id": "feature"}
        with bridge_client(PLUGIN, self.env) as lead:
            lead.tool("delegate_agent", self.delegate())
            completed = wait_for_task(lead, "feature", "awaiting_review")
            snapshot = lead.tool("get_diff", key)["review_id"]
            ref = dict(key, review_id=snapshot)
            publish = dict(ref, target_branch=target, expected_head=base)
            lead.tool("integrate_task", publish, error=True)
            lead.tool("approve_task", ref)
        with bridge_client(DIRECT, self.env) as lead:
            lead.tool("cleanup_task", ref, error=True)
            lead.tool("integrate_task", dict(publish, expected_head="0" * len(base)), error=True)
            self.assertEqual(self.git("rev-parse", "HEAD"), base)
            ledger = self.home / "data/agent-orchestrator/usage.sqlite3"
            self.git("branch", "alternative", base)
            small = bridge.task_git._small
            def disconnect_after_checkout(path, *args, **kwargs):
                result = small(path, *args, **kwargs)
                if args[0] == "read-tree" and "-u" in args:
                    raise OSError("simulated lost checkout acknowledgement")
                return result
            with mock.patch.object(bridge, "USAGE_DB", ledger), mock.patch.object(
                    bridge.task_git, "_small", side_effect=disconnect_after_checkout):
                with self.assertRaisesRegex(OSError, "checkout acknowledgement"):
                    bridge.call_tool("integrate_task", publish)
            refused = lead.tool("integrate_task", dict(publish, target_branch="alternative"), error=True)
            self.assertIn("pending publication", refused["error"])
            self.assertEqual(self.git("rev-parse", "alternative"), base)
            with mock.patch.object(bridge, "USAGE_DB", ledger), mock.patch.object(
                    bridge.task_store, "finish_publication", side_effect=RuntimeError("simulated disconnect")):
                with self.assertRaisesRegex(RuntimeError, "disconnect"):
                    bridge.call_tool("integrate_task", publish)
            self.assertEqual(lead.tool("task_status", key)["status"], "approved")
            published = self.git("rev-parse", "HEAD")
            integrated = lead.tool("integrate_task", publish)
            self.assertEqual(integrated["status"], "integrated")
            self.assertEqual(published, integrated["integration_commit"])
            self.assertEqual(self.git("rev-parse", "HEAD"), published)
            self.assertEqual((self.repo / "changed.txt").read_text(), "initial\n")
            self.assertEqual(lead.tool("integrate_task", publish)["integrated_at"], integrated["integrated_at"])
            self.assertTrue(Path(completed["worktree"]).exists())
            progress = bridge.task_store.cleanup_progress
            def disconnect_after_removal(*args, finished=False):
                if finished:
                    raise RuntimeError("simulated disconnect")
                return progress(*args)
            with mock.patch.object(bridge, "USAGE_DB", ledger), mock.patch.object(
                    bridge.task_store, "cleanup_progress", side_effect=disconnect_after_removal):
                with self.assertRaisesRegex(RuntimeError, "disconnect"):
                    bridge.call_tool("cleanup_task", ref)
            cleaned = lead.tool("cleanup_task", ref)
            self.assertTrue(cleaned["cleaned_at"])
            self.assertFalse(Path(completed["worktree"]).exists())
            self.assertEqual(lead.tool("cleanup_task", ref)["cleaned_at"], cleaned["cleaned_at"])
            self.assertTrue(self.git("rev-parse", "refs/heads/" + completed["branch"]))
            self.assertEqual(lead.tool("task_result", key)["output"], "implementation complete")
            archived = lead.tool("get_diff", key)
            self.assertTrue(archived["archived"])
            self.assertEqual(archived["approved_review_id"], snapshot)
            self.assertEqual(archived["changed_files"], ["changed.txt"])
            self.assertIn("+initial", archived["diff"])

    def test_worker_outlives_client_and_can_be_cancelled_from_another_client(self):
        args = self.delegate(task="wait until released")
        with bridge_client(DIRECT, self.env) as owner:
            accepted = owner.tool("delegate_agent", args, timeout=5)
            self.assertEqual(accepted["status"], "queued")
            self.wait_for_launches()
        # The originating stdio connection and MCP process are both gone.
        with bridge_client(PLUGIN, self.env) as observer:
            key = {"task_id": "feature"}
            self.assertEqual(observer.tool("task_status", key)["status"], "running")
            self.assertEqual(observer.tool("delegate_agent", args)["worktree"], accepted["worktree"])
            observer.tool("resume_agent", dict(key, feedback="concurrent edit"), error=True)
            other = observer.tool("delegate_agent", self.delegate("second"))
            self.assertNotEqual(other["worktree"], accepted["worktree"])
            wait_for_task(observer, "second", "awaiting_review")
            service(self.env, "stop")
            self.assertTrue(observer.tool("cancel_task", key)["cancellation_requested"])
            cancelled = wait_for_task(observer, "feature", "cancelled")
            self.assertTrue(cancelled["error"])
            self.assertFalse((self.home / "release").exists())
            self.assertEqual(len(self.calls()), 2)

    def test_simultaneous_retries_launch_one_worker_and_reserve_once(self):
        args = self.delegate(task="wait for a duplicate submission")
        with bridge_client(DIRECT, self.env) as left, bridge_client(PLUGIN, self.env) as right:
            a = left.submit("delegate_agent", args)
            b = right.submit("delegate_agent", args)
            responses = [left.receive(a), right.receive(b)]
            self.assertFalse(any(reply["isError"] for reply in responses), responses)
            self.assertEqual(responses[0]["structuredContent"]["worktree"], responses[1]["structuredContent"]["worktree"])
            self.wait_for_launches()
            (self.home / "release").touch()
            wait_for_task(left, "feature", "awaiting_review")
            usage = right.tool("usage_report", {"task_id": "feature"})
            self.assertEqual((len(self.calls()), usage["total_calls"], usage["budget"]["calls_used"]), (1, 1, 1))

    def test_dependency_waits_for_review_approval_and_queued_cancellation_uses_no_slot(self):
        self.configure(max_workers=1)
        with bridge_client(DIRECT, self.env) as client:
            client.tool("delegate_agent", self.delegate("upstream", "wait for approval"))
            self.wait_for_launches()
            client.tool("delegate_agent", dict(self.delegate("downstream"), dependencies=["upstream"]))
            pending = client.tool("delegate_agent", self.delegate("pending"))
            self.assertEqual(pending["status"], "queued")
            client.tool("delegate_agent", dict(self.delegate("grandchild"), dependencies=["pending"]))
            self.assertEqual(client.tool("cancel_task", {"task_id": "pending"})["status"], "cancelled")
            wait_for_task(client, "grandchild", "cancelled")
            usage = client.tool("usage_report", {"task_id": "pending"})
            self.assertEqual((usage["total_calls"], usage["budget"]["calls_used"]), (0, 0))
            # An unrelated task must wait for the worker slot and then bypass the
            # dependent task while its prerequisite is still awaiting review.
            independent = client.tool("delegate_agent", self.delegate("independent"))
            self.assertEqual(independent["status"], "queued")
            self.assertEqual(len(self.calls()), 1)
            (self.home / "release").touch()
            wait_for_task(client, "upstream", "awaiting_review")
            wait_for_task(client, "independent", "awaiting_review")
            blocked = client.tool("task_status", {"task_id": "downstream"})
            self.assertEqual((blocked["status"], blocked["blocked_by"]), ("queued", {"upstream": "awaiting_review"}))
            self.assertEqual(len(self.calls()), 2)
            review = client.tool("get_diff", {"task_id": "upstream"})
            client.tool("approve_task", {"task_id": "upstream", "review_id": review["review_id"]})
            wait_for_task(client, "downstream", "awaiting_review")
            self.assertEqual(len(self.calls()), 3)
            self.assertFalse(Path(pending["worktree"]).exists())

    def test_timeout_preserves_workspace_and_persists_error(self):
        self.configure(timeout_seconds=1)
        with bridge_client(DIRECT, self.env) as client:
            client.tool("delegate_agent", self.delegate(task="wait for timeout"))
            failed = wait_for_task(client, "feature", "failed")
        self.assertEqual((failed["exit_code"], failed["timed_out"]), (124, True))
        with bridge_client(PLUGIN, self.env) as client:
            result = client.tool("task_result", {"task_id": "feature"})
            self.assertTrue(result["error"])
            self.assertTrue((Path(result["worktree"]) / "changed.txt").is_file())

    def test_restart_keeps_worker_and_dispatches_saved_queue(self):
        self.configure(max_workers=1)
        with bridge_client(DIRECT, self.env) as client:
            client.tool("delegate_agent", self.delegate(task="wait for service restart"))
            self.wait_for_launches()
            client.tool("delegate_agent", self.delegate("second"))
        stopped = service(self.env, "stop")
        self.assertFalse(stopped["running"])
        self.assertFalse(service(self.env, "status")["running"])
        service(self.env, "start")
        with bridge_client(PLUGIN, self.env) as observer:
            self.assertEqual(observer.tool("task_status", {"task_id": "feature"})["status"], "running")
            self.assertEqual(observer.tool("task_status", {"task_id": "second"})["status"], "queued")
            (self.home / "release").touch()
            wait_for_task(observer, "feature", "awaiting_review")
            wait_for_task(observer, "second", "awaiting_review")
        self.assertEqual(len(self.calls()), 2)

    def test_scheduler_crash_leaves_supervisor_able_to_record_result(self):
        self.configure(max_workers=1)
        with subprocess.Popen([sys.executable, str(SERVICE), "run"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, env=self.env, cwd=self.home) as scheduler:
            try:
                deadline = time.monotonic() + 5
                while not service(self.env, "status")["running"]:
                    self.assertIsNone(scheduler.poll())
                    self.assertLess(time.monotonic(), deadline)
                self.assertEqual(service(self.env, "status")["pid"], scheduler.pid)
                with bridge_client(DIRECT, self.env) as client:
                    client.tool("delegate_agent", self.delegate(task="wait while scheduler crashes"))
                    self.wait_for_launches()
                    client.tool("delegate_agent", self.delegate("second"))
                    scheduler.kill()
                    scheduler.wait(timeout=5)
                    self.assertFalse(service(self.env, "status")["running"])
                    (self.home / "release").touch()
                    wait_for_task(client, "feature", "awaiting_review")
                    self.assertEqual(client.tool("task_status", {"task_id": "second"})["status"], "queued")
                    service(self.env, "start")
                    wait_for_task(client, "second", "awaiting_review")
                    self.assertEqual(len(self.calls()), 2)
            finally:
                if scheduler.poll() is None:
                    scheduler.kill()
                    scheduler.wait(timeout=5)

    @unittest.skipUnless(hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"),
                         "Linux pidfds identify the exact process to interrupt")
    def test_supervisor_crash_reaps_stubborn_worker_and_releases_slot(self):
        self.configure(max_workers=1)
        with bridge_client(DIRECT, self.env) as client:
            key = {"task_id": "feature"}
            client.tool("delegate_agent", self.delegate(task="wait ignoring TERM during recovery"))
            self.wait_for_launches()
            client.tool("delegate_agent", self.delegate("successor"))
            self.assertIn("busy", client.tool("recover_task", dict(key, worker_stopped=True), error=True)["error"])
            worker = self.calls()[0]
            # The guard is the native worker's direct parent. Interrupt only
            # its supervisor so the guard must stop the native process group.
            guard = Path(f"/proc/{worker['parent']}/status").read_text().splitlines()
            parent = next(int(line.split()[1]) for line in guard if line.startswith("PPid:"))
            pidfd = os.pidfd_open(worker["pid"])
            supervisor = os.pidfd_open(parent)
            try:
                argv = Path(f"/proc/{parent}/cmdline").read_bytes().split(b"\0")
                self.assertIn(os.fsencode(SERVICE), argv)
                self.assertIn(b"_work", argv)
                self.assertIn(os.fsencode(self.home / "data/agent-orchestrator/usage.sqlite3"), argv)
                signal.pidfd_send_signal(supervisor, signal.SIGKILL)
                self.assertTrue(select.select([supervisor], [], [], 5)[0], "supervisor did not exit")
                self.assertTrue(select.select([pidfd], [], [], 10)[0], "native worker survived its guard")
            finally:
                os.close(supervisor)
                os.close(pidfd)
            self.assertTrue((self.home / "native-term").exists(), "guard did not first request a graceful stop")
            self.assertFalse((self.home / "release").exists())
            recovered = wait_for_task(client, "feature", "failed")
            self.assertTrue(recovered["error"])
            self.assertIsNone(recovered["claude_session_id"])
            self.assertTrue((Path(recovered["worktree"]) / "changed.txt").exists())
            wait_for_task(client, "successor", "awaiting_review")
            self.assertEqual(len(self.calls()), 2)


@unittest.skipUnless(os.environ.get("AGENT_ORCHESTRATOR_TEST_REAL_CLAUDE") == "1",
                     "opt in to two authenticated Claude turns with AGENT_ORCHESTRATOR_TEST_REAL_CLAUDE=1")
class NativeClaudeSmokeTest(unittest.TestCase):
    def test_native_session_recall(self):
        # Preserve native HOME for CLI login and transcripts. The bridge validates
        # repository paths under HOME, so all disposable bridge state goes here.
        with tempfile.TemporaryDirectory(dir=Path.home()) as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                            "user.email=test@example.invalid", "-c", "commit.gpgSign=false",
                            "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-qm", "base"], check=True)
            env = dict(os.environ, HOME=str(Path.home()), XDG_CONFIG_HOME=str(root / "config"),
                       XDG_DATA_HOME=str(root / "data"), AGENT_ORCHESTRATOR_HOST="codex")
            config = Path(env["XDG_CONFIG_HOME"]) / "agent-orchestrator" / "config.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({"execution": {"worktree_root": str(root / "worktrees"),
                                                        "timeout_seconds": 120}}))
            marker = uuid.uuid4().hex
            key = {"task_id": "live-session-smoke"}
            args = dict(key, agent="claude", mode="implement", cwd=str(repo), session_id="live-smoke",
                        task=f"Remember the marker {marker}. Reply READY. Do not use any tools or change files.")
            try:
                with bridge_client(DIRECT, env) as client:
                    client.tool("delegate_agent", args)
                    first = wait_for_task(client, key["task_id"], "awaiting_review", timeout=150)
                with bridge_client(DIRECT, env) as client:
                    client.tool("resume_agent", dict(key, feedback="Return the original marker. "
                                                     "Do not use tools or change files."))
                    second = wait_for_task(client, key["task_id"], "awaiting_review", timeout=150)
                    self.assertEqual(second["claude_session_id"], first["claude_session_id"])
                    self.assertIn(marker, client.tool("task_result", key)["output"])
            finally:
                service(env, "stop")

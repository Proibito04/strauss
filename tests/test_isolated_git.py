"""Private task Git metadata, review handoff, and restart regression tests."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from src import agent_orchestrator as bridge
from src import isolated_git, isolated_worker, task_git, task_store


def git(cwd, *args):
    return subprocess.check_output(["git", "-C", str(cwd), *args], stderr=subprocess.DEVNULL).strip()


class IsolatedGitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        repo = self.root / "source"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.name", "Fixture")
        git(repo, "config", "user.email", "fixture@localhost")
        (repo / "file").write_text("initial\n")
        git(repo, "add", "file")
        git(repo, "commit", "-qm", "base")
        self.record = task_git.plan(repo, "claude", self.root / "trees")
        self.tree = Path(task_git.create(self.record))
        self.private = self.root / "private-git"

    def run_git(self, argv, *, stdin=None, stdout=None):
        # The real container sees its private .git file mounted over the host
        # linked-worktree pointer. Simulate discovery for this unit test.
        args = [a.replace("/task-git", str(self.private)) for a in argv]
        env = os.environ.copy()
        env.update(GIT_DIR=str(self.private), GIT_WORK_TREE=str(self.tree),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        if args[0] == "init":
            env.pop("GIT_DIR")
            env.pop("GIT_WORK_TREE")
        return subprocess.run(["git", *args], cwd=self.tree, env=env, stdin=stdin,
                              stdout=stdout or subprocess.PIPE, stderr=subprocess.PIPE,
                              check=True).stdout

    def test_commits_index_and_working_files_survive_review_and_reseed(self):
        state = isolated_git.seed(self.record, self.run_git)
        (self.tree / "file").write_text("committed\n")
        self.run_git(["commit", "-qam", "worker commit"])
        worker_head = self.run_git(["rev-parse", "HEAD"]).decode().strip()
        (self.tree / "file").write_text("staged\n")
        self.run_git(["add", "file"])
        (self.tree / "file").write_text("unstaged\n")
        (self.tree / "extra file").write_text("new\n")

        self.assertEqual(isolated_git.capture(self.record, state, self.run_git), worker_head)
        self.assertEqual(git(self.tree, "show", ":file"), b"staged")
        self.assertEqual(git(self.tree, "show", "HEAD:file"), b"committed")
        self.assertEqual(git(self.record["repository"], "show", "HEAD:file"), b"initial")
        review = task_git.review(self.record)
        self.assertEqual(review["worker_head"], worker_head)
        self.assertEqual(set(review["changed_files"]), {"file", "extra file"})
        for value in ("committed", "staged", "unstaged"):
            self.assertIn("+" + value, review["diff"])
        self.assertEqual(isolated_git.capture(self.record, state, self.run_git), worker_head)

        self.private = self.root / "correction-git"
        isolated_git.seed(self.record, self.run_git)
        self.assertEqual(self.run_git(["show", ":file"]), b"staged\n")
        self.assertEqual((self.tree / "file").read_text(), "unstaged\n")

    def test_discovers_covered_gitfile_without_exported_git_environment(self):
        mount = self.root / "simulated-mount"
        mount.mkdir()
        (mount / ".git").write_text(f"gitdir: {self.private}\n")
        (mount / "file").write_text("initial\n")

        def covered(argv, *, stdin=None, stdout=None):
            args = [a.replace("/task-git", str(self.private)) for a in argv]
            return subprocess.run(["git", *args], cwd=mount, stdin=stdin,
                                  stdout=stdout or subprocess.PIPE, stderr=subprocess.PIPE,
                                  check=True).stdout

        state = isolated_git.seed(self.record, covered)
        self.assertEqual(covered(["rev-parse", "--show-toplevel"]).decode().strip(), str(mount))
        self.assertEqual(covered(["rev-parse", "--absolute-git-dir"]).decode().strip(), str(self.private))
        self.assertEqual(covered(["rev-parse", "HEAD"]).decode().strip(), state.head)

    def test_competing_host_stage_is_preserved(self):
        state = isolated_git.seed(self.record, self.run_git)
        (self.tree / "file").write_text("worker\n")
        self.run_git(["commit", "-qam", "worker"])
        (self.tree / "file").write_text("user staging\n")
        git(self.tree, "add", "file")
        with self.assertRaisesRegex(ValueError, "changed while"):
            isolated_git.capture(self.record, state, self.run_git)
        self.assertEqual(git(self.tree, "show", ":file"), b"user staging")
        self.assertEqual(git(self.tree, "rev-parse", "HEAD").decode(), state.head)

    def test_competing_host_head_is_preserved(self):
        state = isolated_git.seed(self.record, self.run_git)
        self.run_git(["commit", "--allow-empty", "-qm", "worker"])
        git(self.tree, "commit", "--allow-empty", "-qm", "host")
        host_head = git(self.tree, "rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "changed while"):
            isolated_git.capture(self.record, state, self.run_git)
        self.assertEqual(git(self.tree, "rev-parse", "HEAD"), host_head)

    def test_rejects_unrelated_git_history(self):
        state = isolated_git.seed(self.record, self.run_git)
        detached = self.run_git(["commit-tree", state.staged_tree, "-m", "unrelated"]).decode().strip()
        self.run_git(["update-ref", "HEAD", detached])
        with self.assertRaises((task_git.GitError, ValueError)):
            isolated_git.capture(self.record, state, self.run_git)
        self.assertEqual(git(self.tree, "rev-parse", "HEAD").decode(), state.head)

    def test_recovers_after_ref_update_before_index_publication(self):
        state = isolated_git.seed(self.record, self.run_git)
        (self.tree / "file").write_text("committed\n")
        self.run_git(["commit", "-qam", "change"])
        real_replace = os.replace

        def interrupted(src, dst):
            if Path(src).name == "index.lock" and Path(dst).name == "index":
                raise RuntimeError("interrupted")
            return real_replace(src, dst)

        with mock.patch.object(os, "replace", interrupted):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                isolated_git.capture(self.record, state, self.run_git)
        self.assertNotEqual(git(self.tree, "rev-parse", "HEAD").decode(), state.head)
        self.assertEqual(git(self.tree, "show", ":file"), b"initial")
        self.private = self.root / "after-interruption"
        resumed = isolated_git.seed(self.record, self.run_git)
        self.assertNotEqual(resumed.head, state.head)
        self.assertEqual(self.run_git(["show", "HEAD:file"]), b"committed\n")

    def test_amending_a_commit_from_an_earlier_attempt_preserves_the_index_and_working_tree(self):
        (self.tree / "file").write_text("first attempt\n")
        git(self.tree, "commit", "-qam", "initial task change")
        seed = isolated_git.seed(self.record, self.run_git)
        (self.tree / "file").write_text("correction\n")
        self.run_git(["commit", "--amend", "-qam", "amended task change"])
        amended = self.run_git(["rev-parse", "HEAD"]).decode().strip()
        self.assertNotEqual(amended, seed.head)
        self.assertEqual(self.run_git(["rev-parse", "HEAD^"]).decode().strip(), self.record["base_commit"])
        staged = self.tree / "new"
        staged.write_text("staged\n")
        self.run_git(["add", "new"])
        staged.write_text("working\n")

        self.assertEqual(isolated_git.capture(self.record, seed, self.run_git), amended)
        self.assertEqual(isolated_git.capture(self.record, seed, self.run_git), amended)
        self.private = self.root / "next-attempt"
        self.assertEqual(isolated_git.seed(self.record, self.run_git).head, amended)
        self.assertEqual(self.run_git(["show", ":new"]), b"staged\n")
        self.assertEqual(staged.read_text(), "working\n")

    def create_recovery_task(self):
        db = self.root / "state" / "usage.sqlite3"
        self.enterContext(mock.patch.object(bridge, "USAGE_DB", str(db)))
        self.enterContext(mock.patch.dict(bridge.EXECUTION, {"claude_worker_image": "sha256:" + "0" * 64}))
        task_store.create(db, dict(self.record, task_id="job", title="Fix", agent="claude", description="Fix",
                                  chat_id="chat", profile="native", model="cli-default"))
        task_store.start(db, "job")
        attempt = db.parent / "isolated-tasks" / self.record["branch"].rsplit("-", 1)[-1] / "attempt"
        attempt.mkdir(parents=True)
        args = {"task_id": "job", "worker_stopped": True, "complete_pending_transfer": True}
        return db, attempt, args

    def test_pending_transfer_survives_an_interrupted_audit_and_retries_once(self):
        db, attempt, args = self.create_recovery_task()
        task_store.finish(db, "job", status="failed", exit_code=1, error="Worker failed")
        before = task_store.logs(db, "job")["events"]
        self.private = attempt / "git"
        seed = isolated_git.seed(self.record, self.run_git)
        (self.tree / "file").write_text("preserved change\n")
        self.run_git(["commit", "-qam", "worker change"])
        amended = self.run_git(["rev-parse", "HEAD"]).decode().strip()
        (attempt / "gitfile").write_text("gitdir: /task-git\n")
        pending = attempt / "pending.json"
        pending.write_text(json.dumps(seed._asdict()))
        external = self.root / "cache-entry"
        external.touch()
        os.link(external, self.tree / "installed-dependency")

        def container_git(container, args, **streams):
            self.assertNotEqual(container.tree, self.tree)
            self.assertTrue((container.tree / ".git").is_file())
            self.assertFalse((container.tree / "installed-dependency").exists())
            return self.run_git(args, **streams)

        self.enterContext(mock.patch.object(isolated_worker.ProjectContainer, "stop"))
        self.enterContext(mock.patch.object(isolated_worker.ProjectContainer, "git", new=container_git))
        with task_store.task_lock(db, "job"), self.assertRaisesRegex(ValueError, "busy"):
            bridge.task_operation("recover_task", args)
        with mock.patch.object(task_store, "recover_transfer", side_effect=RuntimeError("ledger stopped")):
            with self.assertRaisesRegex(RuntimeError, "ledger stopped"):
                bridge.task_operation("recover_task", args)
        self.assertEqual(git(self.tree, "rev-parse", "HEAD").decode(), amended)
        self.assertTrue(pending.is_file())
        self.assertEqual(task_store.logs(db, "job")["events"], before)

        for _ in range(2):
            result = bridge.task_operation("recover_task", args)["structuredContent"]
            self.assertEqual(result["status"], "awaiting_review")
            self.assertIsNone(result["claude_session_id"])
            self.assertEqual(result["review_attempts"], 0)
        history = task_store.logs(db, "job")["events"]
        self.assertEqual(history[:-1], before)
        self.assertEqual(history[-1]["output"], task_store.RECOVERED_TRANSFER)
        self.assertTrue(os.path.samefile(external, self.tree / "installed-dependency"))

    def test_normal_worker_result_is_distinct_from_the_recovery_audit(self):
        db, attempt, args = self.create_recovery_task()
        task_store.finish(db, "job", status="awaiting_review", output=task_store.RECOVERED_TRANSFER, exit_code=0)
        pending = attempt / "pending.json"
        pending.write_text("unrelated")
        with self.assertRaisesRegex(ValueError, "failed task"):
            bridge.task_operation("recover_task", args)
        self.assertEqual(pending.read_text(), "unrelated")

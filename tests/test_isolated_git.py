"""Private task Git metadata, review handoff, and restart regression tests."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from src import isolated_git, task_git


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

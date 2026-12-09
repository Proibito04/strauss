from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from src import task_cleanup, task_git


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], stderr=subprocess.PIPE).decode().strip()


class WorktreeCleanupTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.home / "source"
        self.source.mkdir()
        git(self.source, "init", "-qb", "main")
        git(self.source, "config", "user.name", "Test")
        git(self.source, "config", "user.email", "test@example.invalid")
        (self.source / "base").write_text("original\n")
        (self.source / ".gitignore").write_text("private/\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "base")

    def assign(self):
        self.task = dict(task_git.plan(self.source, "claude", self.home / "workers"), task_id="cleanup-test")
        self.tree = Path(task_git.create(self.task))
        (self.tree / "base").write_text("approved\n")
        (self.tree / "new").write_bytes(b"\0approved binary\xff")
        (self.tree / "link").symlink_to("../external")

    def integrate(self):
        review = task_git.review(self.task)["review_id"]
        self.task.update(approved_review_id=review, integration_branch="delivery",
                         integration_base=self.task["base_commit"])
        git(self.source, "branch", "delivery")
        commit = task_git.prepare_integration(self.task, "delivery", self.task["base_commit"])
        task_git.publish_integration(self.task, "delivery", self.task["base_commit"], commit)
        self.task.update(integration_commit=commit, status="integrated")

    def request(self):
        task_cleanup.preflight(self.task)
        self.task["cleanup_requested_at"] = "2026-01-01T10:00:00Z"

    def test_removes_only_integrated_files_and_keeps_source_branch_and_records(self):
        self.assign()
        self.integrate()
        with self.assertRaisesRegex(ValueError, "recorded request"):
            task_cleanup.cleanup(self.task)
        with self.assertRaisesRegex(ValueError, "integrated task"):
            task_cleanup.preflight(dict(self.task, status="approved"))
        self.request()
        (self.source / "base").write_text("private edit\n")
        task_cleanup.cleanup(self.task)
        self.assertFalse(self.tree.exists())
        self.assertEqual(git(self.source, "rev-parse", self.task["branch"]), self.task["base_commit"])
        self.assertEqual(git(self.source, "rev-parse", "delivery"), self.task["integration_commit"])
        self.assertEqual((self.source / "base").read_text(), "private edit\n")
        task_cleanup.cleanup(self.task)

    def test_preserves_ignored_changed_and_nested_data_and_locked_worktree(self):
        self.assign()
        self.integrate()
        self.request()
        private = self.tree / "private"
        private.mkdir()
        (private / "mine").write_text("local")
        with self.assertRaisesRegex(ValueError, "unreviewed or ignored"):
            task_cleanup.cleanup(self.task)
        (private / "mine").unlink()
        private.rmdir()
        (self.tree / "base").write_text("unreviewed")
        with self.assertRaisesRegex(ValueError, "changed since approval"):
            task_cleanup.cleanup(self.task)
        self.assertEqual((self.tree / "base").read_text(), "unreviewed")
        (self.tree / "base").write_text("approved\n")
        git(self.source, "worktree", "lock", str(self.tree))
        with self.assertRaisesRegex(ValueError, "lock"):
            task_cleanup.cleanup(self.task)
        git(self.source, "worktree", "unlock", str(self.tree))
        private.mkdir()
        git(private, "init", "-q")
        with self.assertRaisesRegex(ValueError, "unreviewed or ignored"):
            task_cleanup.cleanup(self.task)
        self.assertTrue((private / ".git" / "HEAD").exists())

    def test_preserves_staged_content_excluded_from_integration(self):
        self.assign()
        (self.tree / "base").write_text("staged only\n")
        git(self.tree, "add", "base")
        (self.tree / "base").write_text("final\n")
        self.integrate()
        with self.assertRaisesRegex(ValueError, "staged-only"):
            task_cleanup.preflight(self.task)
        self.assertEqual(git(self.tree, "show", ":base"), "staged only")

    def test_detects_an_index_change_during_final_validation(self):
        self.assign()
        self.integrate()
        self.request()
        verify = task_cleanup._verify_contents

        def stage_after_check(path, snapshot):
            verify(path, snapshot)
            if path != self.tree:
                git(path, "add", "new")

        with mock.patch.object(task_cleanup, "_verify_contents", side_effect=stage_after_check):
            with self.assertRaisesRegex(ValueError, "index changed"):
                task_cleanup.cleanup(self.task)
        self.assertIn("new", git(self.tree, "diff", "--cached", "--name-only"))

    def test_preserves_bytes_hidden_by_git_normalization(self):
        self.assign()
        (self.tree / ".gitattributes").write_text("base text eol=lf\n")
        (self.tree / "base").write_bytes(b"approved\r\n")
        self.integrate()
        with self.assertRaisesRegex(ValueError, "Local bytes"):
            self.request()
        self.assertEqual((self.tree / "base").read_bytes(), b"approved\r\n")

    def test_external_move_does_not_count_as_cleanup(self):
        self.assign()
        self.integrate()
        self.request()
        moved = self.home / "moved-by-user"
        git(self.source, "worktree", "move", str(self.tree), str(moved))
        with self.assertRaisesRegex(ValueError, "still registered"):
            task_cleanup.cleanup(self.task)
        self.assertTrue((moved / "new").is_file())
        with self.assertRaisesRegex(ValueError, "missing or has moved"):
            task_cleanup.preflight(self.task)

    def test_resumes_after_interruption_and_restores_on_late_unreviewed_content(self):
        self.assign()
        self.integrate()
        self.request()
        _, _, quarantine, _ = task_cleanup._paths(self.task)
        small = task_git._small

        def interrupt_after_move(repo, *args, **kwargs):
            result = small(repo, *args, **kwargs)
            if args[:2] == ("worktree", "move"):
                raise KeyboardInterrupt
            return result

        with mock.patch.object(task_git, "_small", side_effect=interrupt_after_move):
            with self.assertRaises(KeyboardInterrupt):
                task_cleanup.cleanup(self.task)
        self.assertFalse(self.tree.exists())
        self.assertTrue(quarantine.is_dir())
        notes = quarantine.parent / "recovery-notes"
        notes.write_text("keep my notes")
        (quarantine / "new-local").write_text("keep")
        with self.assertRaisesRegex(ValueError, "changed since approval"):
            task_cleanup.cleanup(self.task)
        self.assertEqual((self.tree / "new-local").read_text(), "keep")
        (self.tree / "new-local").unlink()
        task_cleanup.cleanup(self.task)
        self.assertFalse(quarantine.exists())
        self.assertEqual(notes.read_text(), "keep my notes")
        task_cleanup.cleanup(self.task)

    def test_requires_integration_still_reachable_on_recorded_branch(self):
        self.assign()
        self.integrate()
        self.request()
        git(self.source, "update-ref", "refs/heads/delivery", self.task["base_commit"])
        with self.assertRaises(ValueError):
            task_cleanup.cleanup(self.task)
        self.assertTrue((self.tree / "new").is_file())

    def test_uninitialized_submodule_is_safe_and_populated_submodule_is_preserved(self):
        old = git(self.source, "rev-parse", "HEAD")
        git(self.source, "update-index", "--add", "--cacheinfo", "160000", old, "dependency")
        (self.source / ".gitmodules").write_text('[submodule "dependency"]\npath = dependency\nurl = ../source\n')
        git(self.source, "add", ".gitmodules")
        git(self.source, "commit", "-qm", "submodule")
        self.assign()
        self.integrate()
        self.request()
        dependency = self.tree / "dependency"
        (dependency / "my-file").write_text("preserve")
        with self.assertRaisesRegex(ValueError, "Submodule"):
            task_cleanup.cleanup(self.task)
        self.assertEqual((dependency / "my-file").read_text(), "preserve")
        (dependency / "my-file").unlink()
        task_cleanup.cleanup(self.task)
        self.assertFalse(self.tree.exists())

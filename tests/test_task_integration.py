"""Integration publication and review with real disposable repositories."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from src import task_git


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], stderr=subprocess.PIPE).decode().strip()


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.home / "source repo"
        self.source.mkdir()
        git(self.source, "init", "-qb", "main")
        git(self.source, "config", "user.name", "Integration test")
        git(self.source, "config", "user.email", "test@example.invalid")
        (self.source / "tracked").write_text("base\n")
        (self.source / ".gitignore").write_text("*.local\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "base")

    def assign(self):
        self.record = task_git.plan(self.source, "claude", self.home / "worktrees")
        self.record["task_id"] = "implement-one"
        self.worker = Path(task_git.create(self.record))
        self.base = self.record["base_commit"]

    def approve(self):
        self.record["approved_review_id"] = task_git.review(self.record)["review_id"]

    def integrate(self, target="main", tip=None):
        expected = tip or self.base
        prepared = task_git.prepare_integration(self.record, target, expected)
        task_git.publish_integration(self.record, target, expected, prepared)
        self.assertTrue(task_git.integration_published(self.record, target, prepared))
        return prepared

    def test_explicit_integration_uses_final_bytes_across_views(self):
        self.assign()
        (self.worker / "tracked").unlink()
        (self.worker / "new\nfile").write_bytes(b"\0binary\xff")
        (self.worker / "mixed").write_text("staged")
        git(self.worker, "add", "mixed")
        (self.worker / "mixed").write_text("final")
        (self.worker / "link").symlink_to("mixed")
        self.approve()
        approved_index = git(self.worker, "diff", "--cached")
        commit = self.integrate()
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), commit)
        self.assertEqual(git(self.source, "status", "--porcelain"), "")
        self.assertFalse((self.source / "tracked").exists())
        self.assertEqual((self.source / "new\nfile").read_bytes(), b"\0binary\xff")
        self.assertEqual(os.readlink(self.source / "link"), "mixed")
        self.assertEqual((self.source / "mixed").read_text(), "final")
        self.assertEqual(git(self.worker, "diff", "--cached"), approved_index)
        self.assertEqual(git(self.source, "rev-parse", commit + "^2^{tree}"),
                         task_git.snapshot_review(self.record)["snapshot_tree"])
        # A retry after SQLite publication was interrupted does not duplicate the commit.
        task_git.publish_integration(self.record, "main", self.base, commit)
        git(self.source, "commit", "--allow-empty", "-qm", "another change")
        task_git.publish_integration(self.record, "main", self.base, commit)

    def test_three_way_integrates_into_advanced_target_and_detects_conflict(self):
        (self.source / ".gitattributes").write_text("tracked merge=fixture\n")
        git(self.source, "add", ".gitattributes")
        git(self.source, "commit", "-qm", "record merge driver")
        marker = self.home / "driver-ran"
        git(self.source, "config", "merge.fixture.driver", f"touch '{marker}'")
        self.assign()
        (self.worker / "tracked").write_text("worker\n")
        self.approve()
        (self.source / "unrelated").write_text("new target content")
        git(self.source, "add", "unrelated")
        git(self.source, "commit", "-qm", "advance")
        advanced = git(self.source, "rev-parse", "HEAD")
        git(self.source, "branch", "feature", advanced)
        commit = self.integrate("feature", advanced)
        self.assertEqual(git(self.source, "show", commit + ":unrelated"), "new target content")
        self.assertEqual(git(self.source, "show", commit + ":tracked"), "worker")
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), advanced)

        (self.source / "tracked").write_text("conflicting edit\n")
        git(self.source, "commit", "-qam", "overlap")
        conflict = git(self.source, "rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "conflict"):
            self.integrate(tip=conflict)
        self.assertFalse(marker.exists())
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), conflict)
        self.assertEqual(git(self.source, "status", "--porcelain"), "")
        self.assertEqual((self.worker / "tracked").read_text(), "worker\n")

    def test_refuses_stale_review_tip_busy_target_and_dirty_checkout(self):
        self.assign()
        (self.worker / "tracked").write_text("approved\n")
        self.approve()
        (self.worker / "tracked").write_text("later\n")
        with self.assertRaisesRegex(ValueError, "approved"):
            self.integrate()
        self.approve()
        (self.source / "user-file").write_text("untracked")
        with self.assertRaisesRegex(ValueError, "local changes"):
            self.integrate()
        (self.source / "user-file").unlink()
        git(self.source, "worktree", "add", "-b", "other", str(self.home / "other"))
        with self.assertRaisesRegex(ValueError, "another worktree"):
            self.integrate("other")
        prepared = task_git.prepare_integration(self.record, "main", self.base)
        git(self.source, "commit", "--allow-empty", "-qm", "new head")
        with self.assertRaisesRegex(ValueError, "changed"):
            task_git.publish_integration(self.record, "main", self.base, prepared)
        for branch in ("HEAD", "-foo", "refs/heads/main", "main\nstart", self.record["branch"]):
            with self.subTest(branch=branch), self.assertRaises(ValueError):
                task_git.prepare_integration(self.record, branch, self.base)

    def test_equal_size_edit_is_reviewed_regardless_of_cached_index_stat(self):
        self.assign()
        git(self.worker, "config", "core.trustctime", "false")
        git(self.worker, "update-index", "--refresh")
        file = self.worker / "tracked"
        original = file.stat()
        file.write_text("edit\n")
        os.utime(file, ns=(original.st_atime_ns, original.st_mtime_ns))
        for _ in range(2):
            page = task_git.review(self.record)
            self.assertIn("+edit", page["diff"])
            captured = task_git.snapshot_review(self.record)
            self.assertEqual(page["review_id"], captured["review_id"])
            self.assertEqual(git(self.worker, "show", captured["snapshot_tree"] + ":tracked"), "edit")

    def test_ref_hooks_are_not_run_and_missing_pending_target_can_be_detected(self):
        self.assign()
        (self.worker / "tracked").write_text("approved\n")
        self.approve()
        git(self.source, "branch", "release")
        hooks = self.home / "hooks"
        hooks.mkdir()
        marker = self.home / "hook-ran"
        hook = hooks / "reference-transaction"
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        hook.chmod(0o700)
        git(self.source, "config", "core.hooksPath", str(hooks))
        commit = self.integrate("release")
        self.assertFalse(marker.exists())
        git(self.source, "-c", "core.hooksPath=/dev/null", "branch", "-D", "release")
        self.assertFalse(task_git.integration_published(self.record, "release", commit))

    def test_concurrent_checkout_after_target_check_reports_stale_index(self):
        self.assign()
        (self.worker / "tracked").write_text("approved\n")
        self.approve()
        git(self.source, "branch", "release")
        commit = task_git.prepare_integration(self.record, "release", self.base)
        checked = task_git._target_checked_out

        def switch_after_check(root, ref):
            attached = checked(root, ref)
            git(root, "switch", "-q", "release")
            return attached
        with mock.patch.object(task_git, "_target_checked_out", switch_after_check):
            with self.assertRaisesRegex(ValueError, "checked it out concurrently"):
                task_git.publish_integration(self.record, "release", self.base, commit)
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), commit)
        self.assertEqual((self.source / "tracked").read_text(), "base\n")

    def test_target_stat_cache_cannot_hide_user_edits_during_publication(self):
        self.assign()
        (self.worker / "tracked").write_text("approved\n")
        self.approve()
        commit = task_git.prepare_integration(self.record, "main", self.base)
        git(self.source, "config", "core.trustctime", "false")
        git(self.source, "config", "core.checkStat", "minimal")
        git(self.source, "update-index", "--really-refresh")
        file = self.source / "tracked"
        original = file.stat()
        file.write_text("mine\n")
        os.utime(file, ns=(original.st_atime_ns, original.st_mtime_ns))
        index = self.source / ".git/index"
        saved = index.stat()
        os.utime(index, ns=(saved.st_atime_ns, saved.st_mtime_ns + 2_000_000_000))
        self.assertEqual(git(self.source, "status", "--porcelain"), "")
        with self.assertRaisesRegex(ValueError, "local changes"):
            task_git.publish_integration(self.record, "main", self.base, commit)
        self.assertEqual(file.read_text(), "mine\n")
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.base)

    def test_ignored_local_file_survives_collision(self):
        self.assign()
        (self.worker / "private.local").write_text("worker")
        git(self.worker, "add", "-f", "private.local")
        self.approve()
        (self.source / "private.local").write_text("user")
        with self.assertRaises(ValueError):
            self.integrate()
        self.assertEqual((self.source / "private.local").read_text(), "user")
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.base)

    def test_retries_after_checkout_completed_before_ref_commit(self):
        self.assign()
        (self.worker / "tracked").write_text("approved\n")
        self.approve()
        prepared = task_git.prepare_integration(self.record, "main", self.base)
        small = task_git._small

        def interrupted(path, *args, **kwargs):
            result = small(path, *args, **kwargs)
            if args[0] == "read-tree":
                raise OSError("simulated process loss after index checkout")
            return result
        with mock.patch.object(task_git, "_small", interrupted), self.assertRaises(OSError):
            task_git.publish_integration(self.record, "main", self.base, prepared)
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.base)
        self.assertEqual((self.source / "tracked").read_text(), "approved\n")
        (self.source / "local-only").write_text("new untracked file")
        self.assertTrue(task_git.publication_checkout_pending(self.record, "main", self.base, prepared))
        with self.assertRaisesRegex(ValueError, "local changes"):
            task_git.publish_integration(self.record, "main", self.base, prepared)
        (self.source / "local-only").unlink()
        task_git.publish_integration(self.record, "main", self.base, prepared)
        self.assertEqual(git(self.source, "status", "--porcelain"), "")
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), prepared)

    def test_worktrees_share_integration_lock(self):
        self.assign()
        with task_git.repository_lock(self.record):
            with self.assertRaisesRegex(ValueError, "Another integration"):
                with task_git.repository_lock(dict(self.record, repository=str(self.worker))):
                    self.fail("competing integration acquired Git repository lock")

    def test_unchanged_submodule_is_preserved_and_local_edits_rejected(self):
        sub = self.home / "module"
        sub.mkdir()
        git(sub, "init", "-qb", "main")
        (sub / "content").write_text("submodule\n")
        git(sub, "add", "content")
        git(sub, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "module")
        git(self.source, "-c", "protocol.file.allow=always", "submodule", "add", str(sub), "library")
        git(self.source, "commit", "-qam", "track submodule")
        self.assign()
        self.assertEqual(list((self.worker / "library").iterdir()), [])
        (self.worker / "tracked").write_text("updated")
        self.approve()
        self.integrate()
        self.assertEqual((self.source / "library" / "content").read_text(), "submodule\n")
        (self.worker / "library" / "local-only").write_text("preserve")
        with self.assertRaisesRegex(ValueError, "Submodule"):
            task_git.review(self.record)
        (self.worker / "library" / "local-only").unlink()
        config = self.worker / ".gitmodules"
        original = config.read_bytes()
        config.write_bytes(original + b"\n# unreviewed configuration change\n")
        with self.assertRaisesRegex(ValueError, "Submodule configuration"):
            task_git.review(self.record)
        config.write_bytes(original)
        git(self.worker, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
        (self.worker / "library" / "content").write_text("nested changes")
        with self.assertRaisesRegex(ValueError, "Submodule"):
            task_git.snapshot_review(self.record)

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from src import task_git


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], stderr=subprocess.PIPE)


class TaskGitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "source repo"
        self.root.mkdir()
        self.storage = self.root.parent / "task trees"
        git(self.root, "init", "-q")
        git(self.root, "config", "user.name", "Fixture")
        git(self.root, "config", "user.email", "fixture@example.test")
        (self.root / "tracked").write_text("initial\n")
        git(self.root, "add", "tracked")
        git(self.root, "commit", "-qm", "base")

    def assign(self, path=None):
        record = task_git.plan(path or self.root, "claude", self.storage)
        return record, Path(task_git.create(record))

    def test_isolation_and_worktree_identity(self):
        (self.root / "tracked").write_text("pending\n")
        (self.root / "untracked").write_text("local only\n")
        cwd = self.root / "untracked directory"
        cwd.mkdir()
        record, worker_subdir = self.assign(cwd)
        tree = Path(record["worktree"])
        self.assertTrue(record["source_dirty"])
        self.assertEqual(worker_subdir, tree / "untracked directory")
        self.assertEqual(task_git.verify(record), str(worker_subdir))
        self.assertEqual((tree / "tracked").read_text(), "initial\n")
        self.assertFalse((tree / "untracked").exists())
        self.assertEqual((self.root / "tracked").read_text(), "pending\n")
        other_record, other = self.assign()
        self.assertNotEqual(other_record["worktree"], record["worktree"])
        with self.assertRaises(ValueError):
            task_git.verify(dict(record, worktree=str(other)))
        git(tree, "checkout", "-qb", "unrelated")
        with self.assertRaisesRegex(ValueError, "branch has changed"):
            task_git.verify(record)

    def test_staged_unstaged_committed_deleted_and_special_names(self):
        record, tree = self.assign()
        (tree / "committed").write_text("worker commit\n")
        git(tree, "add", "committed")
        git(tree, "commit", "-qm", "worker")
        (tree / "tracked").unlink()
        name = "--untracked\nnew"
        (tree / name).write_text("untracked payload\n")
        (tree / "mixed").write_text("staged payload\n")
        git(tree, "add", "--", "mixed")
        (tree / "mixed").write_text("final payload\n")
        real_index = Path(os.fsdecode(git(tree, "rev-parse", "--path-format=absolute",
                                          "--git-path", "index")).strip())
        before = real_index.read_bytes()
        first = task_git.review(record, file_limit=2)
        second = task_git.review(record, file_offset=first["next_file_offset"], file_limit=2)
        self.assertEqual(first["changed_files"] + second["changed_files"], [name, "committed", "mixed", "tracked"])
        self.assertIsNone(second["next_file_offset"])
        for text in ("untracked payload", "staged payload", "final payload", "worker commit", "-initial"):
            self.assertIn(text, first["diff"])
        self.assertEqual(before, real_index.read_bytes())
        self.assertEqual(git(self.root, "status", "--porcelain"), b"")

    def test_unicode_paging_digest_and_binary_content(self):
        record, tree = self.assign()
        (tree / "utf8").write_text("naïve 猫\n" * 25)
        (tree / "image").write_bytes(b"\0a\0")
        (tree / "link").symlink_to("/nonexistent/example")
        whole = task_git.review(record)
        self.assertIn("Binary files", whole["diff"])
        self.assertIn("nonexistent/example", whole["diff"])
        cursor = 0
        pages = []
        while cursor is not None:
            page = task_git.review(record, offset=cursor, limit=127)
            self.assertEqual(page["review_id"], whole["review_id"])
            pages.append(page["diff"])
            cursor = page["next_offset"]
        self.assertEqual("".join(pages), whole["diff"])
        (tree / "image").write_bytes(b"\0b\0")
        self.assertNotEqual(task_git.review(record)["review_id"], whole["review_id"])

    def test_committed_change_hidden_on_disk_still_requires_review(self):
        record, tree = self.assign()
        pristine = task_git.review(record)
        (tree / "tracked").write_text("committed edit\n")
        git(tree, "commit", "-qam", "edit")
        (tree / "tracked").write_text("initial\n")
        page = task_git.review(record)
        self.assertIn("+committed edit", page["diff"])
        self.assertEqual(page["changed_files"], ["tracked"])
        self.assertEqual(page["worker_head"], git(tree, "rev-parse", "HEAD").decode().strip())
        self.assertNotEqual(page["review_id"], pristine["review_id"])
        git(tree, "commit", "--allow-empty", "-qm", "advance without changing the tree")
        next_page = task_git.review(record)
        self.assertEqual(page["diff"], next_page["diff"])
        self.assertNotEqual(page["review_id"], next_page["review_id"])

    def test_review_rejects_branch_movement_during_collection(self):
        record, tree = self.assign()
        collect = task_git._text_page

        def collect_and_advance(*args):
            page = collect(*args)
            git(tree, "commit", "--allow-empty", "-qm", "concurrent commit")
            return page

        with mock.patch.object(task_git, "_text_page", side_effect=collect_and_advance):
            with self.assertRaisesRegex(ValueError, "changed during review"):
                task_git.review(record)

    def test_source_cwd_symlink_escape_in_committed_head(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        name = self.root / "target"
        name.symlink_to(outside, target_is_directory=True)
        git(self.root, "add", "target")
        git(self.root, "commit", "-qm", "base symlink")
        name.unlink()
        name.mkdir()
        record = task_git.plan(name, "claude", self.storage)
        with self.assertRaisesRegex(ValueError, "escapes"):
            task_git.create(record)
        self.assertEqual(list(outside.iterdir()), [])

    def test_storage_and_registration_checks(self):
        with self.assertRaisesRegex(ValueError, "separate"):
            task_git.plan(self.root, "claude", self.root / "tasks")
        record, tree = self.assign()
        git(tree, "worktree", "move", str(tree), str(self.root.parent / "moved"))
        with self.assertRaisesRegex(ValueError, "missing"):
            task_git.verify(record)

    def test_hidden_index_flags_and_staged_only_changes(self):
        record, tree = self.assign()
        (tree / "tracked").write_text("only staged\n")
        git(tree, "add", "tracked")
        (tree / "tracked").write_text("initial\n")
        page = task_git.review(record)
        self.assertIn("only staged", page["diff"])
        self.assertEqual(page["changed_files"], ["tracked"])
        git(tree, "update-index", "--assume-unchanged", "tracked")
        with self.assertRaisesRegex(ValueError, "assume-unchanged"):
            task_git.review(record)

    def test_gitlinks_and_nested_repositories_require_manual_review(self):
        record, tree = self.assign()
        nested = tree / "nested"
        nested.mkdir()
        git(nested, "init", "-q")
        git(nested, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "commit", "--allow-empty", "-qm", "nested")
        with self.assertRaisesRegex(ValueError, "Submodules"):
            task_git.review(record)
        git(self.root, "update-index", "--add", "--cacheinfo", "160000", record["base_commit"], "lib")
        git(self.root, "commit", "-qm", "add gitlink")
        planned = task_git.plan(self.root, "claude", self.storage)
        with self.assertRaisesRegex(ValueError, "Submodules"):
            task_git.create(planned)
        self.assertFalse(Path(planned["worktree"]).exists())

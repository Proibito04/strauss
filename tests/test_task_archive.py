"""Archived patch pagination after integration and guarded cleanup."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from src import task_archive, task_cleanup, task_git


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], stderr=subprocess.PIPE).decode().strip()


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = home / "repo"
        self.source.mkdir()
        git(self.source, "init", "-qb", "main")
        git(self.source, "config", "user.name", "Test")
        git(self.source, "config", "user.email", "test@example.invalid")
        (self.source / "gone").write_text("before\n")
        (self.source / ".gitattributes").write_text("*.data -diff\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "base")
        self.record = task_git.plan(self.source, "claude", home / "workers") | {"task_id": "archive-test"}
        tree = Path(task_git.create(self.record))
        (tree / "gone").unlink()
        (tree / "binary file").write_bytes(b"\0\xff")
        (tree / "classified.data").write_text("private fixture text\n")
        (tree / "worker.txt").write_text("approved héllo secret\n")
        self.record["approved_review_id"] = task_git.review(self.record)["review_id"]
        # The target has its own new content, which must stay out of the archived worker diff.
        (self.source / "source-only").write_text("other work\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "advance target")
        tip = git(self.source, "rev-parse", "HEAD")
        integration = task_git.prepare_integration(self.record, "main", tip)
        task_git.publish_integration(self.record, "main", tip, integration)
        self.record.update(status="integrated", integration_branch="main", integration_base=tip,
                           integration_commit=integration, cleanup_requested_at="now")
        task_cleanup.cleanup(self.record)
        self.record["cleaned_at"] = "now"
        self.assertFalse(tree.exists())

    def test_patch_and_file_pages_are_stable_across_target_changes(self):
        record = self.record
        first = task_archive.review(record, file_limit=1, limit=35)
        self.assertTrue(first["archived"])
        self.assertEqual(first["approved_review_id"], record["approved_review_id"])
        self.assertEqual(first["snapshot_commit"], git(self.source, "rev-parse", record["integration_commit"] + "^2"))
        self.assertEqual(first["worker_head"], first["snapshot_commit"])
        # A later commit changes file classification on the target branch.
        (self.source / ".gitattributes").write_text("*.txt -diff\n")
        (self.source / "worker.txt").write_text("next feature\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "change how the target computes its diffs")
        full = task_archive.review(record)
        self.assertEqual(full["review_id"], first["review_id"])
        self.assertEqual(full["changed_files"], ["binary file", "classified.data", "gone", "worker.txt"])
        self.assertIn("Binary files ", full["diff"])
        self.assertNotIn("private fixture text", full["diff"])
        self.assertIn("+approved héllo secret", full["diff"])
        self.assertNotIn("source-only", full["diff"])
        second = task_archive.review(record, offset=first["next_offset"], file_offset=first["next_file_offset"])
        self.assertEqual(first["diff"] + second["diff"], full["diff"])
        self.assertEqual(first["changed_files"] + second["changed_files"], full["changed_files"])
        redacted = task_archive.review(record, redact=lambda text: text.replace("secret", "masked"))
        self.assertEqual(redacted["review_id"], full["review_id"])
        self.assertIn("masked", redacted["diff"])
        self.assertNotIn("secret", redacted["diff"])

    def test_archive_rejects_mismatched_metadata_or_invalid_page(self):
        for changed in ({"integration_base": self.record["integration_commit"]},
                        {"base_commit": self.record["integration_base"]}, {"cleaned_at": None}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                task_archive.review(self.record | changed)
        with self.assertRaisesRegex(ValueError, "limit"):
            task_archive.review(self.record, limit=0)

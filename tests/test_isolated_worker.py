import os
from pathlib import Path
import tempfile
import unittest

from src.isolated_worker import ProjectContainer, bind, reject_external_hardlinks


class WorktreeMountTests(unittest.TestCase):
    def test_mount_preflight_detects_outside_links_and_special_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tree = root / "tree"
            tree.mkdir()
            (tree / "one").touch()
            os.link(tree / "one", tree / "two")
            reject_external_hardlinks(tree)
            os.link(tree / "one", root / "outside")
            with self.assertRaisesRegex(ValueError, "external hardlink"):
                reject_external_hardlinks(tree)
            (root / "outside").unlink()
            os.mkfifo(tree / "pipe")
            with self.assertRaisesRegex(ValueError, "special file"):
                reject_external_hardlinks(tree)

    def test_requires_immutable_image_and_quotes_bind_source(self):
        with self.assertRaisesRegex(ValueError, "immutable"):
            ProjectContainer(Path("/work"), Path("/attempt"), "latest", "a" * 32, ".")
        self.assertIn('"source=/a,b"', bind(Path("/a,b"), "/work")[1])

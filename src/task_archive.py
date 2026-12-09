"""Review an integrated task's final file contents after removing its worktree."""
import contextlib
import itertools
from pathlib import Path
import tempfile

if __package__:
    from . import task_git as git
else:
    import task_git as git


def _snapshot_attributes(directory, opts, index):
    # Older Git versions consult working .gitattributes files for tree-to-tree
    # diffs. Materialize only those regular files in the private worktree.
    paths = ["--", ".gitattributes", ":(glob)**/.gitattributes"]
    with tempfile.TemporaryFile() as attributes:
        with contextlib.closing(git._chunks(directory, *opts, "ls-files", "--stage", "-z", *paths, index=index)) as entries:
            for entry in git._entries(entries):
                mode_oid, _, name = entry.partition(b"\t")
                if mode_oid.startswith((b"100644 ", b"100755 ")):
                    attributes.write(name + b"\0")
        if attributes.tell():
            attributes.seek(0)
            git._small(directory, *opts, "checkout-index", "-z", "--stdin", index=index, stdin=attributes)


def review(record, *, offset=0, limit=12000, file_offset=0, file_limit=50, redact=None):
    git._validate_page(offset, limit, file_offset, file_limit)
    if record.get("status") != "integrated" or not record.get("cleaned_at") or not record.get("approved_review_id"):
        raise ValueError("Archived review requires an integrated, cleaned task with saved approval")
    root = git._canonical(record["repository"])
    base = git._require_oid(record["base_commit"])
    commit = git._require_oid(record["integration_commit"])
    target = git._require_oid(record["integration_base"])
    with git._local_git(root):
        if git._top(root) != root:
            raise ValueError("Source repository root changed")
        # Integration commits have the target tip and the reviewed snapshot as
        # parents. The latter is a standalone commit rooted at the task base.
        parents = git._small(root, "--no-replace-objects", "rev-list", "-1", "--parents", commit, "--").split()
        if len(parents) != 3 or parents[:2] != [commit, target]:
            raise ValueError("The recorded integration does not contain its reviewed snapshot")
        snapshot = git._require_oid(parents[2])
        ancestry = git._small(root, "--no-replace-objects", "rev-list", "-1", "--parents", snapshot, "--").split()
        if ancestry != [snapshot, base]:
            raise ValueError("The archived snapshot does not match the recorded task base")

        common = git._small(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        with tempfile.TemporaryDirectory(prefix="strauss-archive-") as directory:
            index = Path(directory) / "index"
            tree = Path(directory) / "tree"
            tree.mkdir()
            opts = ["--no-replace-objects", f"--git-dir={common}", f"--work-tree={tree}",
                    "-c", "core.splitIndex=false", "-c", "core.sparseCheckout=false"]
            git._small(tree, *opts, "read-tree", snapshot, index=index)
            _snapshot_attributes(tree, opts, index)
            args = [*opts, *git._diff_args([base, snapshot])]
            with contextlib.closing(git._chunks(tree, *args, "--", index=index)) as patch:
                diff, next_offset, review_id = git._text_page(patch, record, snapshot, offset, limit, redact)
            with contextlib.closing(git._chunks(tree, *args, "--name-only", "-z", "--", index=index)) as chunks:
                names = list(itertools.islice(git._entries(chunks), file_offset, file_offset + file_limit + 1))

    return dict(archived=True, approved_review_id=record["approved_review_id"], review_id=review_id,
                snapshot_commit=snapshot, worker_head=snapshot, diff=diff, offset=offset, next_offset=next_offset,
                changed_files=[name.decode("utf-8", "backslashreplace") for name in names[:file_limit]],
                file_offset=file_offset, next_file_offset=file_offset + file_limit if len(names) > file_limit else None)

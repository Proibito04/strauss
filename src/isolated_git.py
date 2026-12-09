"""Exchange task-scoped objects and index trees with an isolated Git process."""
import contextlib
import json
import os
from pathlib import Path
import tempfile
from typing import NamedTuple

if __package__:
    from . import task_git as git
else:
    import task_git as git


class Seed(NamedTuple):
    head: str
    staged_tree: str


_PRIVATE_GIT_DIR = "/task-git"
_MAX_PACK_BYTES = 1024 * 1024 * 1024


def _object_format(oid):
    return "sha256" if len(oid) == 64 else "sha1"


def _revisions(*revisions):
    stream = tempfile.TemporaryFile()
    stream.write(("\n".join(revisions) + "\n").encode("ascii"))
    stream.seek(0)
    return stream


def _host_pack(repo, revisions, output):
    with _revisions(*revisions) as inputs:
        with contextlib.closing(git._chunks(repo, "--no-replace-objects", "pack-objects",
                                            "--stdout", "--revs", stdin=inputs)) as chunks:
            for chunk in chunks:
                output.write(chunk)
    output.seek(0)


def _host_index_tree(tree):
    # Work on a private index so write-tree cannot refresh the shared index.
    with tempfile.TemporaryDirectory(prefix="strauss-stage-") as directory:
        index = Path(directory) / "index"
        git._visible_index(tree)
        git._fresh_index(tree, index)
        return git._require_oid(git._small(tree, "write-tree", index=index))


def _branch(record):
    return "refs/heads/" + record["branch"]


def _journal(tree):
    # This directory belongs to the linked worktree's host-side Git admin area.
    admin = Path(git._small(tree, "rev-parse", "--absolute-git-dir"))
    return admin / "strauss-isolated-git.json"


def _recover(record, tree):
    journal = _journal(tree)
    if not journal.exists():
        return
    original_head, original_index, head, index_tree = (
        git._require_oid(value) for value in json.loads(journal.read_text()))
    # Keep the new index outside the worker mount. A hard link reserves Git's
    # standard index lock. After a process interruption we can identify the
    # exact lock we own without removing a concurrently running Git command's.
    index = journal.parent / "index"
    lock = index.with_suffix(".lock")
    pending = journal.with_suffix(".index")
    if not pending.exists():
        with tempfile.TemporaryDirectory(dir=journal.parent, prefix="strauss-index-") as directory:
            prepared = Path(directory) / "index"
            git._small(tree, "read-tree", index_tree, index=prepared)
            os.replace(prepared, pending)
    try:
        os.link(pending, lock)
    except FileExistsError:
        if not os.path.samestat(pending.lstat(), lock.lstat()):
            raise ValueError("The host task index is locked by another Git operation")
    try:
        _, live_head = git._verify_tree(record)
        live_index = _host_index_tree(tree)
        if live_head not in (original_head, head) or live_index not in (original_index, index_tree):
            raise ValueError("The host task branch or index changed during isolated Git transfer")
        git._small(tree, "update-ref", "--no-deref", _branch(record), head, live_head)
        if live_index != index_tree:
            os.replace(lock, index)
    finally:
        # A Git client may already hold a new lock after the index was published.
        try:
            if os.path.samestat(pending.lstat(), lock.lstat()):
                lock.unlink()
        except FileNotFoundError:
            pass
    pending.unlink()
    journal.unlink()


def seed(record, run_git):
    """Initialize an empty private Git dir and return the host state for capture.

    run_git(argv, *, stdin=None, stdout=None) runs Git in the isolated worktree.
    Stream arguments are open binary files and small results are returned as bytes.
    """
    with git._local_git(git._canonical(record["repository"])), git.repository_lock(record):
        tree, _ = git._verify_tree(record)
        _recover(record, tree)
        _, head = git._verify_tree(record)
        state = Seed(head, _host_index_tree(tree))
        with tempfile.TemporaryFile() as objects:
            _host_pack(tree, state, objects)
            run_git(["init", "--bare", "--template=", "--object-format=" + _object_format(head),
                     _PRIVATE_GIT_DIR])
            run_git(["--git-dir=" + _PRIVATE_GIT_DIR, "config", "core.bare", "false"])
            run_git(["index-pack", "--stdin"], stdin=objects)
    for name, value in (("user.name", "Claude Worker"), ("user.email", "claude@localhost"),
                        ("core.hooksPath", "/dev/null")):
        run_git(["config", "--local", name, value])
    run_git(["symbolic-ref", "HEAD", _branch(record)])
    run_git(["update-ref", "--no-deref", _branch(record), state.head])
    run_git(["read-tree", state.staged_tree])
    return state


def _private_oid(run_git, argv):
    return git._require_oid(run_git(["--no-replace-objects", *argv]).decode("ascii").strip())


def _validated_pack(record, original, received, head, staged, output):
    # The worker may change its Git config, refs, index or pack output. The host
    # only interprets object data in a new bare repository with no alternates.
    with tempfile.TemporaryDirectory(prefix="strauss-git-import-") as directory:
        quarantine = Path(directory)
        git._small(quarantine, "init", "--bare", "--template=", "--object-format=" + _object_format(head))
        git._small(quarantine, "index-pack", "--stdin", "--strict",
                   "--max-input-size=" + str(_MAX_PACK_BYTES), stdin=received)
        if git._small(quarantine, "cat-file", "-t", head) != "commit" or (
                git._small(quarantine, "cat-file", "-t", staged) != "tree"):
            raise ValueError("The isolated Git export does not contain a commit and an index tree")
        if not git._ancestor(quarantine, original.head, head):
            raise ValueError("The isolated worker HEAD must descend from the initial task HEAD")
        links = git._base_links(quarantine, record["base_commit"])
        for treeish in (head, staged):
            git._same_links(links, git._gitlinks(quarantine, "ls-tree", "-r", "-z", treeish))
        _host_pack(quarantine, (head, staged, "^" + original.head), output)


def capture(record, original, run_git):
    """Validate a stopped worker's HEAD/index and publish only to its task ref."""
    if run_git(["symbolic-ref", "HEAD"]).decode("ascii").strip() != _branch(record):
        raise ValueError("The isolated worker left its assigned branch")
    head = _private_oid(run_git, ["rev-parse", "--verify", "HEAD^{commit}"])
    staged = _private_oid(run_git, ["write-tree"])
    if len(head) != len(original.head) or len(staged) != len(head):
        raise ValueError("The isolated worker changed Git object format")

    with git._local_git(git._canonical(record["repository"])), tempfile.TemporaryFile() as validated:
        with tempfile.TemporaryFile() as received, _revisions(head, staged) as inputs:
            run_git(["--no-replace-objects", "pack-objects", "--stdout", "--revs"],
                    stdin=inputs, stdout=received)
            if received.tell() > _MAX_PACK_BYTES:
                raise ValueError("The isolated Git export exceeded its object transfer limit")
            received.seek(0)
            _validated_pack(record, original, received, head, staged, validated)
        with git.repository_lock(record):
            tree, _ = git._verify_tree(record)
            _recover(record, tree)
            _, live_head = git._verify_tree(record)
            live = Seed(live_head, _host_index_tree(tree))
            if live == Seed(head, staged):
                return head
            if live != original:
                raise ValueError("Host task branch or index changed while the isolated worker ran")
            git._small(tree, "index-pack", "--stdin", "--strict", stdin=validated)
            journal = _journal(tree)
            with tempfile.NamedTemporaryFile(dir=journal.parent, delete=False) as pending:
                try:
                    pending.write(json.dumps([*original, head, staged]).encode("ascii"))
                    pending.flush()
                    os.fsync(pending.fileno())
                    os.replace(pending.name, journal)
                finally:
                    Path(pending.name).unlink(missing_ok=True)
            _recover(record, tree)
    return head

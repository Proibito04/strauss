"""Remove only an integrated, fully accounted-for task worktree under its task lock."""
import contextlib
import errno
import hashlib
import os
from pathlib import Path
import re
import stat
import sys

if __package__:
    from . import task_git as git
else:
    import task_git as git


def _entries(path, *args):
    with contextlib.closing(git._chunks(path, *args)) as chunks:
        yield from git._entries(chunks)


def _paths(record):
    if record["status"] != "integrated" or not record.get("approved_review_id"):
        raise ValueError("Cleanup requires an integrated task with its saved approval")
    repo, tree = git._validate_layout(record)
    commit = record.get("integration_commit") or ""
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", commit):
        raise ValueError("Cleanup requires the recorded integration commit")
    branch = "refs/heads/" + record["integration_branch"]
    git._small(repo, "check-ref-format", branch)
    git._small(repo, "merge-base", "--is-ancestor", commit, branch)
    snapshot = git._small(repo, "rev-parse", "--verify", commit + "^2^{tree}")
    # Renaming the worktree prevents a save to its usual path from being swept
    # up by removal after validation. The stable private path permits retries.
    holder = tree.parent / (".strauss-cleanup-" + record["branch"][-32:])
    return repo, tree, holder / tree.name, snapshot


def _verify_admin(tree):
    admin = Path(git._small(tree, "rev-parse", "--absolute-git-dir"))
    for name in ("locked", "index.lock", "HEAD.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                 "rebase-apply", "rebase-merge", "sequencer", "BISECT_START"):
        if os.path.lexists(admin / name):
            raise ValueError(f"Worktree has an active Git operation or lock ({name})")
    modules = admin / "modules"
    if modules.exists() and any(modules.iterdir()):
        raise ValueError("Worktree retains submodule Git data; preserve it before cleanup")
    if any(item.is_file() for item in (admin / "refs").rglob("*")):
        raise ValueError("Worktree-local Git references require manual review before cleanup")


def _check_mounts(tree):
    # ismount() alone misses same-device bind mounts. Removing a worktree
    # containing one can remove data from another mounted filesystem.
    if sys.platform.startswith("linux"):
        root = os.fsencode(tree)
        with open("/proc/self/mountinfo", "rb") as mounts:
            for entry in mounts:
                mount = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), entry.split()[4])
                if mount == root or mount.startswith(root + b"/"):
                    raise ValueError("Worktree contains a mount; unmount it before cleanup")


def _blob_matches(path, oid, info):
    # Reconstituting a filtered blob can discard local data (e.g. mixed line
    # endings). Verify the actual bytes that would be removed, including links.
    algorithm = "sha1" if len(oid) == 40 else "sha256"
    digest = hashlib.new(algorithm)
    if stat.S_ISLNK(info.st_mode):
        data = os.fsencode(os.readlink(path))
        digest.update(f"blob {len(data)}\0".encode())
        digest.update(data)
    else:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                return False
            digest.update(f"blob {opened.st_size}\0".encode())
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
    return digest.hexdigest() == oid


def _verify_contents(tree, snapshot):
    expected = {}
    for entry in _entries(tree, "ls-tree", "-r", "-t", "-z", snapshot):
        fields, name = entry.split(b"\t", 1)
        mode, _, oid = fields.split()
        expected[os.fsdecode(name)] = (mode, oid.decode())
    folders = [tree]
    verified = {tree: tree.lstat()}
    while folders:
        parent = folders.pop()
        for path in parent.iterdir():
            info = path.lstat()
            verified[path] = info
            if path == tree / ".git":
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Invalid worktree Git registration file")
                continue
            name = str(path.relative_to(tree))
            mode, oid = expected.pop(name, (None, None))
            if mode is None:
                raise ValueError(f"Worktree contains an unreviewed or ignored path: {name!r}")
            if stat.S_ISDIR(info.st_mode):
                if os.path.ismount(path):
                    raise ValueError(f"Worktree contains a mounted directory: {name!r}")
                if mode == b"160000" and not any(path.iterdir()):
                    continue
                if mode != b"040000":
                    raise ValueError(f"Populated submodule or changed directory requires manual review: {name!r}")
                folders.append(path)
                continue
            actual = None
            if stat.S_ISLNK(info.st_mode):
                actual = b"120000"
            elif stat.S_ISREG(info.st_mode):
                actual = b"100755" if info.st_mode & stat.S_IXUSR else b"100644"
            if mode != actual or not _blob_matches(path, oid, info):
                raise ValueError(f"Local bytes or file mode differ from the integrated snapshot: {name!r}")
    if any(mode != b"160000" for mode, _ in expected.values()):
        raise ValueError("Files are missing from the integrated worktree snapshot")
    # A writer may have updated an already-read file or created a new entry
    # while we hashed the rest of a large tree. Directory ctimes cover additions.
    for path, before in verified.items():
        after = path.lstat()
        if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
            raise ValueError("Worktree changed during cleanup verification")


def _check(record, snapshot):
    tree, head = git._verify_tree(record)
    _check_mounts(tree)
    _verify_admin(tree)
    index = Path(git._small(tree, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    before_index = index.stat()
    evidence = git.snapshot_review(record)
    if evidence["review_id"] != record["approved_review_id"] or evidence["snapshot_tree"] != snapshot:
        raise ValueError("Task worktree has changed since approval; cleanup refused")
    # Index-only edits can appear in the reviewed patch even when the approved
    # final working tree excludes their contents.
    staged = evidence["staged_tree"]
    if staged != snapshot:
        args = ("diff", "--no-ext-diff", "--no-renames", "--name-only", "-z")
        staged_paths = set(_entries(tree, *args, head, staged, "--"))
        if any(path in staged_paths for path in _entries(tree, *args, staged, snapshot, "--")):
            raise ValueError("Worktree contains staged-only changes; preserve them before cleanup")
    head_tree = git._small(tree, "rev-parse", head + "^{tree}")
    _verify_contents(tree, snapshot)
    after_index = index.stat()
    if not os.path.samestat(before_index, after_index) or before_index.st_ctime_ns != after_index.st_ctime_ns:
        raise ValueError("Worktree index changed during cleanup verification")
    if git._verify_tree(record)[1] != head:
        raise ValueError("Worker branch moved during cleanup verification")
    _verify_admin(tree)
    return staged != head_tree or snapshot != head_tree


def preflight(record):
    """Call before persisting a first cleanup intent. A fresh request needs a live worktree."""
    _, _, quarantine, snapshot = _paths(record)
    if os.path.lexists(quarantine):
        raise ValueError("Cleanup staging path already exists")
    _check(record, snapshot)


def _check_holder(holder):
    info = holder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Cleanup staging directory must be private and owned by the current user")


def _registered(repo, record, tree, quarantine):
    branch = os.fsencode("branch refs/heads/" + record["branch"])
    paths = {b"worktree " + os.fsencode(p) for p in (tree, quarantine)}
    return any(field == branch or field in paths for field in _entries(repo, "worktree", "list", "--porcelain", "-z"))


def cleanup(record):
    """Finish a persisted cleanup intent, including a retry after either Git operation."""
    if not record.get("cleanup_requested_at"):
        raise ValueError("Cleanup requires a recorded request")
    repo, tree, quarantine, snapshot = _paths(record)
    holder = quarantine.parent
    if os.path.lexists(holder):
        _check_holder(holder)
    if os.path.lexists(tree):
        if os.path.lexists(quarantine):
            raise ValueError("Both original and cleanup worktrees exist; inspect them before continuing")
        _check(record, snapshot)
        holder.mkdir(mode=0o700, exist_ok=True)
        _check_holder(holder)
        git._small(repo, "worktree", "move", "--", str(tree), str(quarantine))
    if os.path.lexists(quarantine):
        moved = dict(record, worktree=str(quarantine))
        try:
            dirty = _check(moved, snapshot)
            # One force flag permits removal of the exact approved edits. Git
            # still refuses locked worktrees. Never delete or reset the branch.
            force = ("--force",) if dirty else ()
            git._small(repo, "merge-base", "--is-ancestor", record["integration_commit"],
                       "refs/heads/" + record["integration_branch"])
            git._small(repo, "worktree", "remove", *force, "--", str(quarantine))
        except Exception:
            if not os.path.lexists(tree) and os.path.lexists(quarantine):
                git._verify_tree(moved)
                git._small(repo, "worktree", "move", "--", str(quarantine), str(tree))
            raise
    if os.path.lexists(tree) or _registered(repo, record, tree, quarantine):
        raise ValueError("Assigned worktree is still registered; inspect its location before cleanup")
    if os.path.lexists(holder):
        try:
            holder.rmdir()
        except OSError as exc:
            # The worktree is gone. Keep files an operator may have left next
            # to it during recovery and still acknowledge the completed cleanup.
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise

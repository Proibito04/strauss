"""Plan, validate and inspect a task's Git worktree on the local machine."""
import codecs
import contextlib
from contextvars import ContextVar
import fcntl
import hashlib
import heapq
import itertools
import os
from pathlib import Path
import re
import select
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
import uuid


# Monitor reads and integration share helpers across several Git commands.
# Keep local-only Git settings scoped to the current request.
_LOCAL_CONFIG = ContextVar("local_git_config", default=None)
_WORKER_LEASE = ContextVar("git_worker_lease", default=None)


@contextlib.contextmanager
def worker_lease(fd):
    # A supervisor can die during checkout, before the native CLI is launched.
    # Keep the task busy while its Git subprocess can still modify the worktree.
    token = _WORKER_LEASE.set(fd)
    try:
        yield
    finally:
        _WORKER_LEASE.reset(token)


@contextlib.contextmanager
def _local_git(path):
    baseline = ("-c", "core.hooksPath=/dev/null")
    token = _LOCAL_CONFIG.set(baseline)
    try:
        keys = _small(path, "config", "--includes", "--null", "--name-only", "--list").split("\0")
        # Fail if a path actually needs an external filter or merge driver.
        # Merely having a global LFS configuration should not prevent use.
        drivers = {key.rsplit(".", 1)[0] for key in keys if key.startswith("filter.")
                   and key.rsplit(".", 1)[-1] in ("clean", "smudge", "process")}
        options = list(baseline)
        for driver in sorted(drivers):
            for setting in ("process=", "clean=", "smudge=", "required=true"):
                options.extend(("-c", f"{driver}.{setting}"))
        for key in keys:
            if key.startswith("merge.") and key.endswith(".driver"):
                options.extend(("-c", f"{key}=false"))
        _LOCAL_CONFIG.set(tuple(options))
        yield
    finally:
        _LOCAL_CONFIG.reset(token)


@contextlib.contextmanager
def monitor_reads(record):
    with _local_git(_canonical(record["worktree"])):
        _verify_tree(record)
        yield


def worktree_environment():
    # A host launched from Git may export pointers into the source checkout.
    # Keep user/system Git configuration, including transport restrictions.
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
                "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_IMPLICIT_WORK_TREE"):
        env.pop(key, None)
    return env


def _environment(index=None):
    env = worktree_environment()
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    if _LOCAL_CONFIG.get() is not None:
        env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return env


class GitError(ValueError):
    def __init__(self, command, status, message):
        super().__init__(f"Git {command} failed ({status}): {message}")
        self.status = status


class PublishedCheckoutChanged(ValueError):
    """The target ref was published, but a concurrent external checkout needs attention."""


def _chunks(path, *args, index=None, stdin=subprocess.DEVNULL):
    """Stream stdout with a deadline, bounded diagnostics and early-reader cleanup."""
    cmd = ["git", "-c", "submodule.recurse=false", "-c", "core.fsmonitor=false", *(_LOCAL_CONFIG.get() or ()),
           "-C", str(path), *args]
    lease = _WORKER_LEASE.get()
    with subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True,
                          pass_fds=(lease,) if lease is not None else (),
                          env=_environment(index)) as proc, selectors.DefaultSelector() as selector:
        deadline = time.monotonic() + 30
        error = bytearray()
        try:
            selector.register(proc.stdout, selectors.EVENT_READ)
            selector.register(proc.stderr, selectors.EVENT_READ)
            while selector.get_map():
                ready = selector.select(max(0, deadline - time.monotonic()))
                if not ready or time.monotonic() > deadline:
                    raise ValueError(f"Git {args[0]} timed out")
                for key, _ in ready:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    elif key.fileobj is proc.stderr:
                        error.extend(chunk[:4096 - len(error)])
                    else:
                        yield chunk
            status = proc.wait(timeout=max(0, deadline - time.monotonic()))
            if status:
                raise GitError(args[0], status, error.decode("utf-8", "replace").strip())
        finally:
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)


def _small(path, *args, index=None, stdin=subprocess.DEVNULL):
    data = bytearray()
    with contextlib.closing(_chunks(path, *args, index=index, stdin=stdin)) as chunks:
        for chunk in chunks:
            data.extend(chunk)
            if len(data) > 65536:
                raise ValueError(f"Unexpectedly large Git {args[0]} result")
    return os.fsdecode(bytes(data)).removesuffix("\n")


def _entries(chunks):
    pending = b""
    for chunk in chunks:
        entries = (pending + chunk).split(b"\0")
        pending = entries.pop()
        if len(pending) > 65536:
            raise ValueError("Oversized Git path entry")
        yield from entries
    if pending:
        raise ValueError("Incomplete Git path entry")


def _gitlinks(path, *args, index=None):
    links = {}
    with contextlib.closing(_chunks(path, *args, index=index)) as chunks:
        for entry in _entries(chunks):
            meta, _, name = entry.partition(b"\t")
            fields = meta.split()
            if args[0] == "ls-files" and fields[-1] != b"0":
                raise ValueError("The worktree index contains unresolved merge conflicts")
            if fields[0] == b"160000":
                links[os.fsdecode(name)] = fields[1 if args[0] == "ls-files" else 2].decode("ascii")
    return links


def _base_links(path, base):
    links = _gitlinks(path, "ls-tree", "-r", "-z", base)
    if links:
        try:
            config = _small(path, "config", "-z", "--blob", base + ":.gitmodules",
                            "--get-regexp", r"^submodule\..*\.path$")
        except ValueError as exc:
            raise ValueError("Submodules require tracked path mappings in .gitmodules") from exc
        configured = {s.partition("\n")[2] for s in config.split("\0") if s}
        if not links.keys() <= configured:
            raise ValueError("Submodules require a tracked .gitmodules entry for each gitlink")
    return links


def _same_links(expected, actual):
    if actual != expected:
        raise ValueError("Submodules and embedded repositories with changed gitlinks require independent review")


def _working_links(tree, links):
    for name, commit in links.items():
        path = tree / name
        if path != path.resolve() or not path.is_dir():
            raise ValueError(f"Submodule path is missing or replaced: {name}")
        # A regular worktree checkout leaves an empty directory for an uninitialized gitlink.
        if next(path.iterdir(), None) is None:
            continue
        if not (path / ".git").exists() or _top(path) != path:
            raise ValueError(f"Submodule contains unreviewed local files: {name}")
        with _local_git(path):
            if _small(path, "rev-parse", "--verify", "HEAD") != commit or not _checkout_matches(path, commit):
                raise ValueError(f"Submodule has local changes and requires independent review: {name}")


def _dirty(path, *, ignore_submodules="none"):
    with contextlib.closing(_chunks(path, "status", "--porcelain=v1", "-z", "--untracked-files=normal",
                                   "--ignore-submodules=" + ignore_submodules)) as chunks:
        return bool(next(chunks, b""))


def _canonical(value):
    path = Path(value)
    if not path.is_absolute() or path != path.resolve():
        raise ValueError("Recorded Git path is no longer canonical")
    return path


def _top(path):
    return Path(_small(path, "rev-parse", "--show-toplevel")).resolve()


def _validate_layout(record):
    repository, tree = map(_canonical, (record["repository"], record["worktree"]))
    if tree.is_relative_to(repository) or repository.is_relative_to(tree):
        raise ValueError("Task worktree must be separate from the source repository")
    if any((parent / ".git").is_file() or (parent / ".git" / "HEAD").is_file() for parent in tree.parents):
        raise ValueError("Task worktree storage must be outside any existing Git checkout")
    if _top(repository) != repository:
        raise ValueError("Source repository root changed")
    if not re.fullmatch(r"agent-orchestrator/[a-z][a-z0-9_-]*-[a-f0-9]{32}", record["branch"]):
        raise ValueError("Invalid task branch")
    if not tree.name.endswith("-" + record["branch"][-32:]):
        raise ValueError("Worktree path does not match the recorded task branch")
    if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", record["base_commit"]):
        raise ValueError("Invalid task base commit")
    return repository, tree


def plan(path, agent, worktree_root):
    """Capture committed source HEAD and reserve a unique worktree identity."""
    path = Path(path).resolve(strict=True)
    root = _top(path)
    if not path.is_dir() or not path.is_relative_to(root):
        raise ValueError("Task directory must belong to its Git repository")
    base = _small(root, "rev-parse", "--verify", "HEAD^{commit}")
    dirty = _dirty(root)
    suffix = uuid.uuid4().hex
    record = dict(repository=str(root), relative_cwd=str(path.relative_to(root)),
                  base_commit=base, source_dirty=dirty, branch=f"agent-orchestrator/{agent}-{suffix}",
                  worktree=str(Path(worktree_root).expanduser().resolve() / f"{root.name}-{suffix}"))
    _validate_layout(record)
    return record


def _agent_cwd(record, tree):
    relative = Path(record["relative_cwd"])
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Invalid task working directory")
    path = (tree / relative).resolve()
    if not path.is_relative_to(tree):
        raise ValueError("Task working directory escapes the assigned worktree")
    return path


def _verify_tree(record):
    root, tree = _validate_layout(record)
    if not tree.is_dir() or _top(tree) != tree:
        raise ValueError("Assigned task worktree is missing or has moved")
    common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if _small(root, *common) != _small(tree, *common):
        raise ValueError("Task worktree belongs to another repository")
    # Check Git's reverse pointer as well as the .git file in the task directory.
    admin = Path(_small(tree, "rev-parse", "--absolute-git-dir"))
    with (admin / "gitdir").open("rb") as pointer:
        target = Path(os.fsdecode(pointer.read(65536)).removesuffix("\n"))
    if (admin / target).resolve() != (tree / ".git"):
        raise ValueError("Git worktree registration changed")
    if _small(tree, "symbolic-ref", "HEAD") != "refs/heads/" + record["branch"]:
        raise ValueError("Task branch has changed")
    head = _small(tree, "rev-parse", "--verify", "HEAD^{commit}")
    _small(tree, "merge-base", "--is-ancestor", record["base_commit"], head)
    return tree, head


def verify(record):
    """Verify repository, registration, branch, ancestry and execution directory."""
    tree, _ = _verify_tree(record)
    path = _agent_cwd(record, tree)
    if not path.is_dir():
        raise ValueError("Assigned working directory is missing")
    links = _base_links(tree, record["base_commit"])
    _same_links(links, _gitlinks(tree, "ls-files", "--stage", "-z"))
    _working_links(tree, links)
    return str(path)


def create(record):
    root, tree = _validate_layout(record)
    if os.path.lexists(tree):
        raise ValueError("Planned task worktree already exists")
    # Traverse the pinned tree in the worker, before modifying the repository.
    _base_links(root, record["base_commit"])
    tree.parent.mkdir(parents=True, exist_ok=True)
    _small(root, "worktree", "add", "-b", record["branch"], str(tree), record["base_commit"])
    # The source directory may have contained only untracked files.
    tree, _ = _verify_tree(record)
    cwd = _agent_cwd(record, tree)
    cwd.mkdir(parents=True, exist_ok=True)
    return verify(record)


def _diff_args(revisions):
    return ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--full-index",
            "--ignore-submodules=none", "-O/dev/null", *revisions]


def _patch_chunks(tree, views):
    for header, revisions, index, show_empty in views:
        with contextlib.closing(_chunks(tree, *_diff_args(revisions), "--", index=index)) as chunks:
            first = next(chunks, None)
            if first is not None:
                if header:
                    yield header
                yield first
                yield from chunks
            elif show_empty:
                yield header + b"(no changes)\n"


def _redacted_patch(parts, redact):
    # Redact complete lines before paging; a page boundary can bisect a credential.
    # Suppress oversized lines instead of buffering unbounded generated content.
    pending = ""
    oversized = private_key = False

    def display_line():
        nonlocal private_key
        if "-----BEGIN " in pending and "PRIVATE KEY-----" in pending:
            private_key = True
        if private_key or oversized:
            prefix = pending[:1] if pending[:1] in ("+", "-", " ") else ""
            line = prefix + ("[REDACTED PRIVATE KEY]" if private_key else "[oversized line omitted]")
        else:
            line = redact(pending)
        if "-----END " in pending and "PRIVATE KEY-----" in pending:
            private_key = False
        return line

    for part in parts:
        segments = part.split("\n")
        for i, segment in enumerate(segments):
            if not oversized:
                pending += segment
                oversized = len(pending) > 65536
            if i < len(segments) - 1:
                yield display_line() + "\n"
                pending, oversized = "", False
    if pending or oversized:
        yield display_line()


def _text_page(chunks, record, head, offset, limit, redact=None):
    body = []
    remaining = limit
    skip = offset
    more = False
    digest = hashlib.sha256((record["branch"] + "\0" + record["base_commit"] + "\0" + head + "\0").encode())
    decode = codecs.getincrementaldecoder("utf-8")(errors="replace")
    # Read through EOF for a digest of the *whole* reviewed change set.
    # Only the selected UTF-8 character page is retained in memory.
    def decoded():
        for chunk in itertools.chain(chunks, [b""]):
            digest.update(chunk)
            yield decode.decode(chunk, final=not chunk)

    parts = _redacted_patch(decoded(), redact) if redact else decoded()
    for part in parts:
        if skip:
            skipped = min(skip, len(part))
            part = part[skipped:]
            skip -= skipped
        if part and remaining:
            piece = part[:remaining]
            body.append(piece)
            remaining -= len(piece)
            more |= len(piece) < len(part)
        elif part:
            more = True
    return "".join(body), offset + limit if more else None, digest.hexdigest()


def _names(tree, revisions, index):
    with contextlib.closing(_chunks(tree, *_diff_args(revisions), "--name-only", "-z", "--",
                                   index=index)) as chunks:
        yield from _entries(chunks)


def review(record, *, offset=0, limit=12000, file_offset=0, file_limit=50, redact=None):
    """Read a sensitive, live patch page. Callers request it explicitly and do not log it."""
    return _review(record, offset, limit, file_offset, file_limit, redact, capture=False)


def snapshot_review(record):
    """Capture immutable working and staged trees in the repository's object store."""
    with _local_git(_canonical(record["worktree"])):
        return _review(record, 0, 1, 0, 1, None, capture=True)


def _visible_index(tree, index=None):
    with contextlib.closing(_chunks(tree, "ls-files", "-v", "-z", index=index)) as flags:
        if any(entry[:1].islower() or entry.startswith(b"S ") for entry in _entries(flags)):
            raise ValueError("Review requires visible files; this index has skip-worktree or assume-unchanged entries")


def _fresh_index(tree, index, source_index=None):
    # A copied index can incorrectly classify same-size edits as clean. Import
    # staged object IDs into an index without filesystem stat or fsmonitor data.
    with tempfile.TemporaryFile() as entries:
        with contextlib.closing(_chunks(tree, "ls-files", "--stage", "-z", index=source_index)) as chunks:
            for chunk in chunks:
                entries.write(chunk)
        entries.seek(0)
        _small(tree, "update-index", "-z", "--index-info", index=index, stdin=entries)


def _validate_page(offset, limit, file_offset, file_limit):
    for name, value, low, high in (("offset", offset, 0, 2**32 - 1), ("limit", limit, 1, 18000),
                                  ("file_offset", file_offset, 0, 2**32 - 1), ("file_limit", file_limit, 1, 100)):
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{name} must be an integer between {low} and {high}")


def _review(record, offset, limit, file_offset, file_limit, redact, *, capture):
    _validate_page(offset, limit, file_offset, file_limit)
    tree, head = _verify_tree(record)
    source_index = _small(tree, "rev-parse", "--path-format=absolute", "--git-path", "index")
    with tempfile.TemporaryDirectory(prefix="agent-orchestrator-index-") as directory:
        index = Path(directory) / "index"
        staged_index = Path(directory) / "staged"
        if os.path.exists(source_index):
            shutil.copy2(source_index, staged_index)
        _visible_index(tree, staged_index)
        base = record["base_commit"]
        links = _base_links(tree, base)
        _same_links(links, _gitlinks(tree, "ls-files", "--stage", "-z", index=staged_index))
        _working_links(tree, links)
        _fresh_index(tree, index, staged_index)
        # Intent-to-add lets native Git render untracked files, modes and symlink
        # targets. Only the disposable index is modified.
        _small(tree, "add", "-A" if capture else "--intent-to-add", "--", ".", index=index)
        _same_links(links, _gitlinks(tree, "ls-files", "--stage", "-z", index=index))
        # Working files, the staged index and the tip of the worker branch can
        # each contain edits that are absent from both of the other views.
        views = []
        snapshots = {}
        if head != base:
            _same_links(links, _gitlinks(tree, "ls-tree", "-r", "-z", head))
            views.append((b"--- Worker commits relative to base ---\n", [base, head], None, False))
        working_header = b"\n--- Final working tree relative to base ---\n" if head != base else b""
        final = [base]
        if capture:
            snapshots = {"snapshot_tree": _small(tree, "write-tree", index=index),
                         "staged_tree": _small(tree, "write-tree", index=staged_index)}
            final.append(snapshots["snapshot_tree"])
        views.append((working_header, final, index, head != base))
        views.append((b"\n--- Staged changes relative to worker HEAD ---\n", ["--cached", head],
                      staged_index, False))
        if links:
            for _, revisions, view_index, _ in views:
                if _small(tree, *_diff_args(revisions), "--name-only", "--", ".gitmodules", index=view_index):
                    raise ValueError("Submodule configuration changes require independent review")
        with contextlib.closing(_patch_chunks(tree, views)) as patch:
            diff, next_offset, review_id = _text_page(patch, record, head, offset, limit, redact)
        # Git uses its default path order for every view. Merge incrementally.
        with contextlib.ExitStack() as stack:
            name_streams = [stack.enter_context(contextlib.closing(_names(tree, revisions, snapshot_index)))
                            for _, revisions, snapshot_index, _ in views]
            unique = (key for key, _ in itertools.groupby(heapq.merge(*name_streams)))
            page = list(itertools.islice(unique, file_offset, file_offset + file_limit + 1))
    if (_small(tree, "symbolic-ref", "-q", "HEAD") != "refs/heads/" + record["branch"]
            or _small(tree, "rev-parse", "--verify", "HEAD^{commit}") != head):
        raise ValueError("Worker branch changed during review; inspect a fresh diff")
    return dict(**snapshots, diff=diff, offset=offset, next_offset=next_offset, review_id=review_id, worker_head=head,
                changed_files=[p.decode("utf-8", "backslashreplace") for p in page[:file_limit]],
                file_offset=file_offset,
                next_file_offset=file_offset + file_limit if len(page) > file_limit else None)


@contextlib.contextmanager
def repository_lock(record):
    """Serialize integrations and cleanup across tasks, database paths and linked checkouts."""
    root = _canonical(record["repository"])
    if _top(root) != root:
        raise ValueError("Source repository root changed")
    common = Path(_small(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    fd = os.open(common / "strauss-integration.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another integration or cleanup owns this repository; retry shortly") from exc
        yield
    finally:
        os.close(fd)


def _require_oid(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", value):
        raise ValueError("Specify a full lowercase Git object ID")
    return value


def _target(record, target_branch, *, missing_ok=False):
    root, _ = _validate_layout(record)
    if (not isinstance(target_branch, str) or not target_branch or target_branch in ("HEAD", "@")
            or target_branch.startswith(("-", "refs/", "agent-orchestrator/"))):
        raise ValueError("Choose an existing local target branch outside the task branch namespace")
    ref = "refs/heads/" + target_branch
    _small(root, "check-ref-format", ref)
    if missing_ok:
        try:
            _small(root, "show-ref", "--verify", "--quiet", ref)
        except GitError as exc:
            if exc.status == 1:
                return root, ref, None
            raise
    tip = _small(root, "show-ref", "--verify", "--hash", ref)
    if _small(root, "for-each-ref", "--format=%(symref)", ref):
        raise ValueError("The target branch cannot itself be a symbolic reference")
    return root, ref, tip


def _ancestor(root, ancestor, descendant):
    try:
        _small(root, "merge-base", "--is-ancestor", _require_oid(ancestor), _require_oid(descendant))
    except GitError as exc:
        if exc.status == 1:
            return False
        raise
    return True


def integration_published(record, target_branch, commit):
    root, _, tip = _target(record, target_branch, missing_ok=True)
    return tip is not None and _ancestor(root, commit, tip)


def publication_checkout_pending(record, target_branch, expected_head, commit):
    """Look for the staged half of a prior checkout, including later edits to files."""
    root, ref, tip = _target(record, target_branch, missing_ok=True)
    if tip != _require_oid(expected_head):
        return False
    try:
        if _small(root, "symbolic-ref", "-q", "HEAD") != ref:
            return False
    except GitError as exc:
        if exc.status == 1:  # detached HEAD
            return False
        raise
    incoming = _small(root, "rev-parse", _require_oid(commit) + "^{tree}")
    if incoming == _small(root, "rev-parse", expected_head + "^{tree}"):
        return False
    try:
        _small(root, "diff", "--cached", "--quiet", "--no-ext-diff", "--ignore-submodules=none", incoming, "--")
    except GitError as exc:
        if exc.status == 1:
            return False
        raise
    return True


def _branch_checkouts(root, ref):
    found = []
    current = None
    with contextlib.closing(_chunks(root, "worktree", "list", "--porcelain", "-z")) as chunks:
        for field in _entries(chunks):
            if field.startswith(b"worktree "):
                current = Path(os.fsdecode(field[9:])).resolve()
            elif field == b"branch " + os.fsencode(ref):
                found.append(current)
    return found


def _target_checked_out(root, ref):
    found = _branch_checkouts(root, ref)
    if found and found != [root]:
        raise ValueError("Target branch is checked out in another worktree")
    return bool(found)


def _check_checkout(root):
    git_dir = Path(_small(root, "rev-parse", "--absolute-git-dir"))
    if any((git_dir / name).exists() for name in (
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
            "sequencer", "BISECT_LOG", "index.lock")):
        raise ValueError("Finish the Git operation in the target checkout first")
    _visible_index(root)


def _merged_tree(root, expected, snapshot):
    # With a snapshot whose only parent is the pinned base, Git uses exactly
    # that common ancestor even if the worker has created intermediate commits.
    entries = []
    try:
        with contextlib.closing(_chunks(root, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                                       "-z", expected, snapshot)) as chunks:
            for entry in _entries(chunks):
                if len(entries) < 11:
                    entries.append(entry)
    except GitError as exc:
        if exc.status == 1:
            paths = ", ".join(ascii(os.fsdecode(path))[:180] for path in entries[1:])
            raise ValueError(f"Integration conflict in {paths or 'the target tree'}. "
                             "The approved task worktree is available for resolution.") from exc
        raise
    if len(entries) != 1:
        raise ValueError("Git returned an unexpected merge result")
    return entries[0].decode("ascii")


def prepare_integration(record, target_branch, expected_head):
    with _local_git(_canonical(record["repository"])):
        return _prepare_integration(record, target_branch, expected_head)


def _prepare_integration(record, target_branch, expected_head):
    root, ref, tip = _target(record, target_branch)
    if tip != _require_oid(expected_head):
        raise ValueError("Target branch changed; inspect its current HEAD before integration")
    if _target_checked_out(root, ref):
        _check_checkout(root)
        if not _checkout_matches(root, expected_head):
            raise ValueError("The target checkout has local changes; preserve them before integration")
    base = record["base_commit"]
    if not _ancestor(root, base, expected_head):
        raise ValueError("The target branch must contain the task's pinned base")
    snapshot = snapshot_review(record)
    if not record.get("approved_review_id") or snapshot["review_id"] != record["approved_review_id"]:
        raise ValueError("The worktree differs from the approved review; inspect and approve the current changes")
    task = record["task_id"]
    snapshot_commit = _small(root, "commit-tree", snapshot["snapshot_tree"], "-p", base,
                             "-m", f"Reviewed task snapshot: {task}")
    tree = snapshot["snapshot_tree"] if base == tip else _merged_tree(root, tip, snapshot_commit)
    commit = _small(root, "commit-tree", _require_oid(tree), "-p", tip, "-p", snapshot_commit,
                    "-m", f"Integrate task {task}", "-m", f"Reviewed snapshot: {record['approved_review_id']}")
    pin = "refs/agent-orchestrator/integrations/" + record["branch"][-32:]
    _small(root, "update-ref", "--no-deref", pin, commit)
    return commit


def _checkout_matches(root, commit):
    """Compare actual bytes, index and untracked paths without refreshing the user's index."""
    _visible_index(root)
    links = _base_links(root, commit)
    _same_links(links, _gitlinks(root, "ls-files", "--stage", "-z"))
    _working_links(root, links)
    with contextlib.closing(_chunks(root, "ls-files", "--others", "--exclude-standard", "-z")) as chunks:
        if next(chunks, b""):
            return False
    with tempfile.TemporaryDirectory(prefix="agent-orchestrator-checkout-") as directory:
        index = Path(directory) / "index"
        _fresh_index(root, index)
        try:
            _small(root, "diff", "--cached", "--quiet", "--ignore-submodules=none", commit, "--", index=index)
            # Every entry in this private index initially lacks stat data. Git
            # has to compare on-disk files to their blob IDs when refreshing.
            with contextlib.closing(_chunks(root, "update-index", "--ignore-submodules", "--really-refresh",
                                            index=index)) as chunks:
                for _ in chunks:
                    pass
        except GitError as exc:
            if exc.status == 1:
                return False
            raise
    return True


def _protect_ignored(root, expected, commit):
    # read-tree can overwrite ignored paths even without an explicit exclude
    # option. Check file/directory replacements in both directions as well.
    with contextlib.closing(_chunks(root, "diff", "--no-renames", "--name-only", "-z",
                                   expected, commit, "--")) as chunks:
        changed = set(_entries(chunks))
    parents = set()
    for path in changed:
        while b"/" in path:
            path = path.rpartition(b"/")[0]
            parents.add(path)
    with contextlib.closing(_chunks(root, "ls-files", "--others", "--ignored", "--exclude-standard",
                                   "--directory", "-z")) as chunks:
        for path in _entries(chunks):
            name = path.rstrip(b"/")
            if name in parents:
                raise ValueError("Integration would overwrite an ignored path in the target checkout")
            while name:
                if name in changed:
                    raise ValueError("Integration would overwrite an ignored path in the target checkout")
                name = name.rpartition(b"/")[0]


def publish_integration(record, target_branch, expected_head, commit):
    with _local_git(_canonical(record["repository"])):
        _publish_integration(record, target_branch, expected_head, commit)


def _publish_integration(record, target_branch, expected_head, commit):
    root, ref, tip = _target(record, target_branch)
    _require_oid(expected_head)
    _require_oid(commit)
    if _ancestor(root, commit, tip):
        return
    if tip != expected_head or _small(root, "rev-parse", commit + "^1") != expected_head:
        raise ValueError("Target branch changed; the prepared integration was not applied")
    # 'prepare' takes Git's ref lock (and HEAD's lock for the current branch).
    # All preconditions on the checkout are checked while those locks are held.
    with tempfile.TemporaryFile() as diagnostic, subprocess.Popen(
            ["git", *(_LOCAL_CONFIG.get() or ()), "-C", str(root), "update-ref", "-m", f"Integrate task {record['task_id']}", "--stdin"],
            env=_environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostic,
            start_new_session=True, bufsize=0) as transaction:

        def exchange(command, acknowledgement):
            transaction.stdin.write(os.fsencode(command + "\n"))
            if not select.select([transaction.stdout], [], [], 30)[0]:
                raise ValueError("Git branch transaction timed out")
            if transaction.stdout.readline() != acknowledgement:
                diagnostic.seek(0)
                message = diagnostic.read(2000).decode("utf-8", "replace").strip()
                raise ValueError(f"Git could not publish the prepared integration: {message}")

        try:
            exchange("start", b"start: ok\n")
            exchange(f"option no-deref\nupdate {ref} {commit} {expected_head}\nprepare", b"prepare: ok\n")
            attached = _target_checked_out(root, ref)
            if attached:
                _check_checkout(root)
                if not _checkout_matches(root, expected_head):
                    # An interrupted publication may already have populated both
                    # the index and files with the prepared tree before ref commit.
                    if not _checkout_matches(root, commit):
                        raise ValueError("The target checkout has local changes; integration is pending")
                else:
                    _protect_ignored(root, expected_head, commit)
                    _small(root, "read-tree", "-m", "-u", "--no-recurse-submodules", expected_head, commit)
            exchange("commit", b"commit: ok\n")
        finally:
            transaction.stdin.close()
            try:
                transaction.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(transaction.pid, signal.SIGTERM)
                try:
                    transaction.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(transaction.pid, signal.SIGKILL)
                    transaction.wait()
    if not attached:
        # External Git commands do not honor our repository lock. A simultaneous
        # checkout can attach this target after the last occupancy check.
        for checkout in _branch_checkouts(root, ref):
            try:
                _small(checkout, "diff", "--cached", "--quiet", "--no-ext-diff",
                       "--ignore-submodules=none", commit, "--")
            except GitError as exc:
                raise PublishedCheckoutChanged(f"Branch {target_branch} was updated to {commit}, but another Git "
                                 f"operation checked it out concurrently in {checkout}. Inspect git status "
                                 "and git diff --cached there and reconcile the staged files.") from exc

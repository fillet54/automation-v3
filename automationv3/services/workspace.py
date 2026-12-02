"""Workspaces: the scripts folder of each git worktree, as a file tree

A workspace is named by its scripts folder in one worktree, anywhere in
the repository (its top, or a folder below it). Every other worktree of
the repository has its workspace in the same folder: git finds them.
"""

import threading
from pathlib import Path, PurePosixPath

from ..framework.paths import posix
from . import repo


class FileNode:
    """A file or directory within a root directory.

    Every node keeps a reference to its root node and refuses to be
    created for a path outside of that root."""

    def __init__(self, path, root=None):
        if root is None:
            self.root = self
            self.path = Path(path).resolve()
        else:
            self.root = root
            self.path = (root.path / path).resolve()
            if not self.path.is_relative_to(root.path):
                raise ValueError(f"'{self.path}' is not within '{root.path}'")

    def children(self):
        return [FileNode(child, self.root) for child in self.path.iterdir()]

    @property
    def name(self):
        return self.path.name

    @property
    def relative_path(self):
        """Its path under the root, with "/" between folders on every
        platform (str() of it is how the app names the file)"""
        return PurePosixPath(self.path.relative_to(self.root.path).as_posix())

    @property
    def is_root(self):
        return self.path == self.root.path

    def is_dir(self):
        return self.path.is_dir()

    def is_file(self):
        return self.path.is_file()

    def __eq__(self, other):
        if isinstance(other, FileNode):
            return self.path == other.path
        return self.path == Path(other)

    def __hash__(self):
        return hash(self.path)

    def __lt__(self, other):
        return self.path < other.path

    def __str__(self):
        return str(self.path)

    def __repr__(self):
        return f"FileNode('{self.path}')"


def scripts_folder(path):
    """Where `path` is in its git worktree: its folder relative to the
    worktree's top, with "/" between folders ("" for the top itself).
    Raises GitError if it isn't in one."""
    return repo.prefix(path)


def find_worktrees(path):
    """Maps each branch checked out in the repository of `path` (a scripts
    folder in one of its worktrees) to the same folder in that branch's
    worktree. Branches whose worktree has no such folder are left out,
    as are worktrees on no branch."""
    folder = scripts_folder(path)
    worktrees = {}
    for top, branch in repo.worktrees(path):
        if not branch:
            continue  # a detached HEAD
        root = top / folder if folder else top
        if root.is_dir():
            worktrees[branch[len("refs/heads/"):]] = root
    return worktrees


def is_binary(path, sample_length=8000):
    """True if `path` doesn't read as text"""
    try:
        with path.open(mode="r", encoding="utf-8") as f:
            f.read(sample_length)
        return False
    except UnicodeDecodeError:
        return True


# Checked in and in work. A workspace's files on disk may have edits that
# aren't committed: scratch runs and reports use them as they are, unless
# asked for the files as checked in (the branch's HEAD).


def head_commit(root):
    """The commit checked out at `root`, or None if there is none yet"""
    try:
        return repo.head_commit(repo.open_repo(root))
    except repo.GitError:
        return None


def edited_files(root):
    """Paths (relative to `root`) whose files differ from what is checked
    in: modified, staged, deleted or new"""
    with repo.held(root) as found:  # kept open: a large index isn't read every time
        return repo.changed_paths(found, repo.prefix(root, found))


def committed_text(root, path):
    """The checked-in text of `path` (relative to `root`), or None if it
    isn't checked in"""
    try:
        found = repo.open_repo(root)
    except repo.GitError:
        return None
    commit = repo.head_commit(found)
    if commit is None:
        return None
    return repo.file_text(found, commit, PurePosixPath(repo.prefix(root, found), path))


def checked_in(root, cache):
    """A folder holding `root` as it is checked in (at HEAD), kept under
    `cache` by commit so it is written once. Raises ValueError if nothing
    is checked in yet."""
    found = repo.open_repo(root)
    commit = repo.head_commit(found)
    if commit is None:
        raise ValueError(f"{root}: nothing is checked in yet")
    folder = repo.prefix(root, found)
    out = Path(cache) / f"{commit}-{folder.replace('/', '_') or 'root'}"
    if out.is_dir():
        return out
    return repo.extract_atomic(found, repo.tree_at(found, commit, folder), out, cache,
                               prefix="checkout-")


# Workspace sources: where a server's branches and their files come from.
# Pages ask a source, never git, so a central server can mirror a remote
# (services/mirror.py) where a single-user server or a local client reads
# worktrees.


class LocalWorktrees:
    """The branches checked out as git worktrees of the repository whose
    scripts folder (in one of them) is `path`: each branch's scripts
    folder on disk (in work, edits included) and as checked in (its HEAD,
    extracted under `cache` by commit)"""

    editable = True  # files on disk may differ from what is checked in

    def __init__(self, path, cache):
        self.path = Path(path)
        self.cache = Path(cache)
        self._held = threading.local()

    def hold(self):
        """Until release(), on this thread, the worktrees are read once:
        a web request asks for them several times, and on Windows opening
        every worktree each time is slow"""
        self._held.branches = None
        self._held.on = True

    def release(self):
        self._held.on = False
        self._held.branches = None

    def branches(self):
        """branch -> its scripts folder on disk"""
        if not getattr(self._held, "on", False):
            return find_worktrees(self.path)
        if self._held.branches is None:
            self._held.branches = find_worktrees(self.path)
        return dict(self._held.branches)

    def root(self, name):
        """The scripts folder of branch `name` as it is on disk, or None"""
        return self.branches().get(name) if name else None

    def checked_in(self, name):
        """The scripts folder of branch `name` as checked in, or None for an unknown
        branch or one with nothing committed"""
        root = self.root(name)
        if root is None:
            return None
        try:
            return checked_in(root, self.cache)
        except ValueError:
            return None

    def edited(self, name):
        """Paths in branch `name` whose files differ from what is checked in"""
        root = self.root(name)
        return edited_files(root) if root else set()

    def committed_text(self, name, path):
        root = self.root(name)
        return committed_text(root, path) if root else None

    def commit(self, name):
        """The commit branch `name` has checked out, or None"""
        root = self.root(name)
        return head_commit(root) if root else None

    def has_commit(self, commit):
        """Whether the worktrees' repository holds `commit`"""
        for root in self.branches().values():
            try:
                return bool(commit) and repo.has_commit(repo.open_repo(root), commit)
            except repo.GitError:
                return False
        return False

    def refresh(self, name=None):
        """Worktrees are always current"""
        return None


# File name validation and workspace mutations


def valid_entry_name(name):
    """True if `name` is a single non-hidden file or folder name"""
    return bool(name) and "/" not in name and "\\" not in name and not name.startswith(".")


def safe_relative_path(path):
    """Normalized POSIX relative path inside a workspace, or None if invalid.
    A Windows path (with "\\") is taken with "/" instead."""
    if not path:
        return None
    parts = PurePosixPath(posix(path))
    if parts.is_absolute() or ".." in parts.parts:
        return None
    return str(parts)


def write_file(path, text):
    """Write `text` atomically to `path`."""
    from .util import atomic_write
    atomic_write(path, text)


def move_file(source, target):
    Path(source).rename(target)


def delete_file(path):
    Path(path).unlink()


def create_folder(path):
    Path(path).mkdir()

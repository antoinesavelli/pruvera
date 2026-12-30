"""Commit only this service's own change in a working tree other sessions share.

Other sessions leave staged and unstaged edits in the same repos. A commit here is built in a
temporary `GIT_INDEX_FILE` read from HEAD, plus each changed file's full new text (HEAD's text with
this service's edit applied by the caller), so no peer hunk is ever committed and nothing is staged
or unstaged for them. A path whose real index entry differs from HEAD (a peer staged it) is refused
before anything is written. The branch moves only from the commit the text was built on: a peer's
commit in between makes this one start again, or is refused when it changed the same file. The
repo's own commit hooks run as in `git commit`, but may not change what is committed. Git's own
index lock is held for the last step only, where the peers' work is checked once more, the branch
moves, and the real index entry of each committed path moves to the new blob with it, so the peer's
next commit does not undo this one; their unstaged hunks stay in the working tree, untouched.
Depends on: bench.gitutil.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path

from bench import gitutil

TRIES = 3  # a peer may move HEAD while this commit is built
LOCK_TRIES, LOCK_WAIT = 60, 0.5  # half a minute for a peer's git command to finish


class CommitRefused(RuntimeError):
    """The commit would touch a peer's staged work, or git failed: nothing was committed."""


def _entry(repo: Path, rev_or_index: str, path: str, env: dict[str, str] | None = None) -> str:
    """'<mode> <blob>' of a path in a tree (`HEAD`) or the index (`:`), or '' when absent."""
    if rev_or_index == ":":
        out = gitutil.text(repo, "ls-files", "-s", "--", path, env=env)
        return " ".join(out.split()[:2]) if out else ""
    out = gitutil.text(repo, "ls-tree", rev_or_index, "--", path, env=env)
    return " ".join(out.split()[i] for i in (0, 2)) if out else ""


def staged_by_peer(repo: Path, paths: list[str]) -> list[str]:
    """The paths whose real index entry is not HEAD's: someone staged them."""
    return [p for p in paths if _entry(repo, ":", p) != _entry(repo, "HEAD", p)]


def head_text(repo: Path, path: str) -> str | None:
    """A path's text at HEAD, or None when HEAD has no such file."""
    if not _entry(repo, "HEAD", path):
        return None
    return gitutil.raw(repo, "show", f"HEAD:{path}").decode()


def head(repo: Path) -> str:
    """The commit HEAD is at."""
    return gitutil.text(repo, "rev-parse", "HEAD")


def _build(repo: Path, base: str, changes: Mapping[str, str], message: str) -> tuple[str, str]:
    """(commit, its index entries as `update-index --index-info` reads them): `changes` on `base`,
    checked by the repo's hooks, on no branch yet."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        note = Path(tmp) / "message"
        note.write_text(message.strip() + "\n")
        gitutil.run(repo, "read-tree", base, env=env)
        info = ""
        for path, text in sorted(changes.items()):
            mode = (_entry(repo, base, path) or "100644 -").split()[0]
            blob = gitutil.text(repo, "hash-object", "-w", "--stdin", stdin=text)
            info += f"{mode} {blob}\t{path}\n"
        gitutil.run(repo, "update-index", "--add", "--index-info", env=env, stdin=info)
        asked = gitutil.text(repo, "write-tree", env=env)
        gitutil.run(repo, "hook", "run", "--ignore-missing", "pre-commit", env=env)
        gitutil.run(repo, "hook", "run", "--ignore-missing", "commit-msg", "--", str(note), env=env)
        tree = gitutil.text(repo, "write-tree", env=env)
        if tree != asked:  # it may have staged a peer's working text
            raise CommitRefused(f"{repo.name}: a commit hook changed what is being committed")
        return gitutil.text(repo, "commit-tree", tree, "-p", base, "-F", str(note)), info


def _take_lock(repo: Path) -> tuple[Path, Path]:
    """(index, its lock file), the lock held: no peer stages or commits until it is gone."""
    index = Path(gitutil.text(repo, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    lock = index.with_name(index.name + ".lock")
    for _ in range(LOCK_TRIES):
        with contextlib.suppress(FileExistsError):
            lock.open("x").close()
            return index, lock
        time.sleep(LOCK_WAIT)
    raise CommitRefused(f"{repo.name}: another git command holds the index; not committing")


def commit(repo: Path, changes: Mapping[str, str], message: str, since: str = "") -> str:
    """Commit `changes` (path -> full new text) on HEAD and nothing else; the new commit. `since` is
    the commit the texts were built from (default: HEAD now)."""
    try:
        since = since or head(repo)
        for _ in range(TRIES):
            if new := _commit_once(repo, changes, message, since):
                return new
    except subprocess.CalledProcessError as exc:
        raise CommitRefused(f"{repo.name}: git failed: {exc.stderr!r}") from exc
    raise CommitRefused(f"{repo.name}: HEAD moved {TRIES} times while committing")


def _refuse_peers_work(repo: Path, base: str, since: str, paths: list[str]) -> None:
    """No commit over a peer's committed or staged change to these files."""
    if moved := [p for p in paths if _entry(repo, base, p) != _entry(repo, since, p)]:
        raise CommitRefused(f"{repo.name}: a peer has just changed {', '.join(moved)}")
    if peers := staged_by_peer(repo, paths):
        raise CommitRefused(f"{repo.name}: a peer has staged {', '.join(peers)}; not committing")


def _commit_once(repo: Path, changes: Mapping[str, str], message: str, since: str) -> str:
    """The new commit, or '' when HEAD moved while it was built."""
    paths, base = sorted(changes), head(repo)
    _refuse_peers_work(repo, base, since, paths)
    new, info = _build(repo, base, changes, message)  # slow: the hooks run without the lock
    index, lock = _take_lock(repo)
    try:
        _refuse_peers_work(repo, base, since, paths)
        # The next index is ready before the branch moves, so nothing that can fail comes after it.
        shutil.copyfile(index, lock)
        env = {**os.environ, "GIT_INDEX_FILE": str(lock)}
        gitutil.run(repo, "update-index", "--add", "--index-info", env=env, stdin=info)
        subject = f"commit: {message.splitlines()[0]}"
        moved_on = gitutil.run(repo, "update-ref", "-m", subject, "HEAD", new, base, check=False)
        if moved_on.returncode:  # build it again on the peer's commit
            new = ""
            lock.unlink()
        else:
            os.replace(lock, index)  # the lock is gone with it: the next one there is a peer's
    except BaseException:
        lock.unlink(missing_ok=True)
        raise
    return new

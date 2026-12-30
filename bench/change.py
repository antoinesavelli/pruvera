"""Change the harness without touching a live run: work in a copy, check it there, land it at once.

Every trial records whether `bench/` had uncommitted edits, so an edit in the main checkout marks a
peer's running study.

    python3 -m bench.change new NAME              a `git worktree`: .claude/worktrees/NAME
    python3 -m bench.change run NAME -- COMMAND   one command in the copy, e.g. a single test file
    python3 -m bench.change check NAME            the linters, mypy and the whole suite
    python3 -m bench.change land NAME             main's checkout moves to the copy's commits

`run` and `check` show the copy with the parts git does not track (fixtures, the issue catalogue,
local plans and results), so their tests run instead of skipping. The main checkout is read-only
there, and what a command writes in the copy is thrown away. Never run a trial from a copy.
`land` moves the files and HEAD together, so `bench/` is never dirty. It refuses while a trial runs,
when the copy changed since its last passing check, or when main moved on (then rebase and check
again). It never pushes, and it keeps the copy.
Depends on: bench.{gitutil,layout,preflight}, git, bwrap 0.11, the main checkout's `.venv` (`uv
sync`).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from bench import gitutil, layout, preflight

# Written by runs and tools, or secret: a copy does not see the main checkout's.
HIDDEN = ("overlays", "artifacts", "runs", "xdg", "dummy.key", ".claude", ".coverage")
HIDDEN_SUFFIXES = ("__pycache__", ".venv", "_cache")
SHARDS = 6


class ChangeError(RuntimeError):
    """The step would be unsafe, or did not pass; the message says what to do."""


def main_checkout(root: Path = layout.ROOT) -> Path:
    """The main checkout that `root` belongs to: itself, or the one its worktree came from."""
    common = gitutil.text(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).parent


def copy_dir(main: Path, name: str) -> Path:
    """Where the copy called `name` lives."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        raise ChangeError(f"{name!r}: lower case letters, digits and dashes")
    return main / ".claude" / "worktrees" / name


def _hidden(name: str) -> bool:
    """Whether a gitignored path stays out of a copy."""
    path = Path(name)
    return path.parts[0] in HIDDEN or path.name.endswith(HIDDEN_SUFFIXES)


def local_parts(copy: Path, main: Path) -> list[Path]:
    """The gitignored files and directories to show in the copy, relative to the main checkout."""
    listed = gitutil.text(
        main, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"
    )
    shown = "\0".join(n for n in listed.strip("\0").split("\0") if n and not _hidden(n))
    # A peer's uncommitted .gitignore may hide a file that the copy would see as new.
    known = gitutil.run(copy, "check-ignore", "-z", "--stdin", stdin=shown, check=False).stdout
    parts = {Path(n) for n in known.decode().split("\0") if n}
    return sorted(p for p in parts if not parts & set(p.parents))


def new(name: str, main: Path) -> Path:
    """Make the copy, on a new branch from main's HEAD."""
    copy = copy_dir(main, name)
    if copy.exists():
        raise ChangeError(f"{copy} exists; pick another name")
    gitutil.run(main, "worktree", "add", "-q", "-b", name, str(copy), "HEAD")
    return copy


def _tree(copy: Path) -> str:
    """The copy's committed tree; refuses uncommitted edits, which `land` would leave behind."""
    if left := gitutil.text(copy, "status", "--porcelain"):
        raise ChangeError(f"commit these in the copy first:\n{left}")
    return gitutil.text(copy, "rev-parse", "HEAD^{tree}")


def _stamp(copy: Path) -> Path:
    """The file, inside git's own directory for the copy, naming the tree that last passed."""
    return Path(gitutil.text(copy, "rev-parse", "--absolute-git-dir")) / "change-checked"


def _commands(copy: Path, main: Path) -> dict[str, list[str]]:
    """The Definition of Done's checks (docs/agents/LOOP.md), the suite split across processes."""
    tools = main / ".venv" / "bin"
    tests = sorted(str(p.relative_to(copy)) for p in (copy / "tests").glob("test_*.py"))
    pytest = [str(tools / "python"), "-m", "pytest", "-q"]
    return {
        "ruff check": [str(tools / "ruff"), "check", "."],
        "ruff format": [str(tools / "ruff"), "format", "--check", "."],
        "mypy": [str(tools / "mypy")],
        **{
            f"tests {i + 1}": [*pytest, *tests[i::SHARDS]]
            for i in range(SHARDS)
            if tests[i::SHARDS]
        },
    }


def sealed(copy: Path, main: Path, command: list[str]) -> list[str]:
    """`command` run in the copy with the local parts shown; nothing it writes in either stays."""
    parts = [
        arg for p in local_parts(copy, main) for arg in ("--ro-bind", str(main / p), str(copy / p))
    ]
    return [
        "bwrap", "--dev-bind", "/", "/", "--ro-bind", str(main), str(main),
        "--overlay-src", str(copy), "--tmp-overlay", str(copy), *parts,
        # The sandbox tests mount an overlay of their own, which cannot sit on this one.
        "--tmpfs", str(copy / "overlays"), "--chdir", str(copy),
        "--", *command,
    ]  # fmt: skip


def check(
    copy: Path,
    main: Path,
    commands: Callable[[Path, Path], dict[str, list[str]]] = _commands,
) -> str:
    """Run every check at once in the copy and record the tree when all pass; returns a summary."""
    tree = _tree(copy)
    _stamp(copy).unlink(missing_ok=True)
    running = {
        name: subprocess.Popen(
            sealed(copy, main, command),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for name, command in commands(copy, main).items()
    }
    failed, last = [], []  # a warning printed at exit can follow pytest's own last line
    for name, process in running.items():
        out = process.communicate()[0].strip()
        lines = out.splitlines() or ["ok"]
        last.append(f"{name}: {next((n for n in reversed(lines) if ' passed' in n), lines[-1])}")
        if process.returncode:
            failed.append(f"--- {name} failed\n{out[-6000:]}")
    if failed:
        raise ChangeError("\n".join([*failed, *last]))
    if _tree(copy) != tree:
        raise ChangeError("the copy changed while the checks ran; run them again")
    _stamp(copy).write_text(tree)
    return "\n".join(last)


def land(
    copy: Path,
    main: Path,
    running: Callable[[], list[preflight.Problem]] = preflight.running_agents,
) -> str:
    """Fast-forward the main checkout to the copy's commits; returns the log of what landed."""
    stamp = _stamp(copy)
    if not stamp.exists() or stamp.read_text() != _tree(copy):
        raise ChangeError("the copy has no passing check for what it holds; run check")
    tip = gitutil.text(copy, "rev-parse", "HEAD")
    if gitutil.run(main, "merge-base", "--is-ancestor", "HEAD", tip, check=False).returncode:
        raise ChangeError(
            "main has moved on: `git rebase` the copy onto it, then check and land again"
        )
    # Holding the lock keeps a study from starting between the look for one and the change.
    with preflight.session_lock(main / "overlays" / ".session.lock"):
        if live := running():
            raise ChangeError("a trial is live: " + "; ".join(p.message for p in live))
        before = gitutil.text(main, "rev-parse", "HEAD")
        merged = gitutil.run(main, "merge", "--ff-only", "-q", tip, check=False)
    if merged.returncode:
        raise ChangeError(f"nothing landed: {merged.stderr.decode().strip()}")
    return gitutil.text(main, "log", "--oneline", "--stat", f"{before}..HEAD")


def main_cli(argv: list[str] | None = None) -> int:
    """The command line; a refusal prints why and returns 1."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("step", choices=("new", "run", "check", "land"))
    parser.add_argument("name")
    parser.add_argument("command", nargs="*", help="for run, after --")
    args = parser.parse_args(argv)
    try:
        main = main_checkout()
        copy = copy_dir(main, args.name)
        if args.step == "run":
            return subprocess.run(sealed(copy, main, args.command), check=False).returncode
        steps: dict[str, Callable[[], object]] = {
            "new": lambda: new(args.name, main),
            "check": lambda: check(copy, main),
            "land": lambda: land(copy, main),
        }
        print(steps[args.step]())
    except (ChangeError, preflight.PreflightError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"refused: {' '.join(exc.cmd)}: {exc.stderr.decode().strip()}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())

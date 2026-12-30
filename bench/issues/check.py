"""Run pytest inside the sandbox on a fixture tree, optionally with some files overridden.

Used to prove an issue's detector (the test fails with the issue, passes with the reference fix) and
to kill-check mutants. Depends on: bench.{layout,sandbox}; a fixture venv and data slice bound like
a trial.
"""

from __future__ import annotations

import re
import shlex
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from bench import layout, sandbox

# `--tb=line` prints one "<workdir>/path.py:123: ExceptionType: message" line per failure; the short
# summary drops its message when the test id is long, so the exception type is read from here.
_TB_LINE = re.compile(rf"^{re.escape(sandbox.WORKDIR)}/\S+:\d+: (\w+)", re.M)
# Scratch overlays live in the gitignored, backup-excluded `overlays/`, not beside a fixture.
SCRATCH = layout.OVERLAYS
# A parametrized id may hold spaces: `test_x[New York]`.
_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+?\[.*?\]|\S+?)(?: - (.*))?$", re.M)


@dataclass(frozen=True)
class Env:
    """The fixed parts of a check: which tree, interpreter and data to run against."""

    tree: Path
    venv: Path
    data: Path | None = None


@dataclass(frozen=True)
class Result:
    """One check run: exit code, failing tests with reasons, and the tail of the output."""

    rc: int
    failed: tuple[str, ...] = field(default_factory=tuple)
    tail: str = ""
    messages: dict[str, str] = field(default_factory=dict)  # failing test id -> short reason
    exceptions: tuple[str, ...] = ()  # exception type of each failure, read from --tb=line
    collection_error: bool = False  # a test file could not even be imported

    @property
    def passed(self) -> bool:
        """True when the run exited with status 0."""
        return self.rc == 0


def _run(
    env: Env, script: str, overrides: Mapping[str, str | None] | None, timeout: float
) -> tuple[int, str]:
    """Run `script` in the workdir (overrides written first, None deletes the file); returns (exit
    code, stdout + stderr).
    Stderr is kept because bwrap reports a sandbox that failed to start there, and `score._ran`
    reads it to call such a run the harness's failure, not a miss."""
    SCRATCH.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="check-", dir=SCRATCH))
    try:
        for sub in ("upper", "work", "xdg/config", "xdg/data", "xdg/state", "ov"):
            (work / sub).mkdir(parents=True)
        prep = ""
        for i, (rel, text) in enumerate((overrides or {}).items()):
            target = shlex.quote(f"{sandbox.WORKDIR}/{rel}")
            if text is None:
                prep += f"rm -f {target} && "
                continue
            (work / "ov" / str(i)).write_text(text)
            prep += f'mkdir -p "$(dirname {target})" && cp /ov/{i} {target} && '
        spec = sandbox.Spec(
            base=env.tree,
            upper=work / "upper",
            work=work / "work",
            xdg=work / "xdg",
            ro_binds=((env.venv, sandbox.VENV_DIR), (work / "ov", "/ov")),
            env={"PATH": f"{sandbox.VENV_DIR}/bin:/usr/bin:/bin"},
            net="none",
            data_base=env.data,
        )
        done = sandbox.run(
            spec, ["sh", "-c", f"cd {sandbox.WORKDIR} && {prep}{script}"], timeout=timeout
        )
        return done.returncode, done.stdout + done.stderr
    finally:
        sandbox.remove_trial_dirs(work)
        shutil.rmtree(work, ignore_errors=True)
        if work.exists():
            print(f"warning: scratch directory not removed: {work}", file=sys.stderr)


def run_pytest(
    env: Env,
    args: list[str],
    overrides: Mapping[str, str | None] | None = None,
    timeout: float = 600,
    keep_going: bool = False,
) -> Result:
    """`pytest <args>` in the workdir; `overrides` (repo path -> new text, None to delete) go first.
    `keep_going` runs every file even when one cannot be imported: by default pytest stops at a
    collection error and reports nothing else, which hides every other result of a combined run."""
    flags = "-q --tb=line -rfE --no-header -p no:cacheprovider"
    if keep_going:
        flags += " --continue-on-collection-errors"
    rc, out = _run(
        env,
        f"python -m pytest {flags} " + " ".join(shlex.quote(a) for a in args),
        overrides,
        timeout,
    )
    found = _FAILED.findall(out)
    messages = dict(found)
    types = tuple(_TB_LINE.findall(out))
    broken = "error during collection" in out or "Interrupted" in out
    failed = tuple(dict.fromkeys(node for node, _ in found))
    return Result(rc, failed, out[-1500:], messages, types, broken)


RERUNS = 2  # of a test that turned red, which may fail by chance on a busy machine


def every_time(red: set[str], rerun: Callable[[], Result]) -> set[str]:
    """The tests of `red` that fail in each rerun too: one that passes even once is not broken."""
    for _ in range(RERUNS):
        if not red:
            break
        again = rerun()
        if again.passed or again.failed:
            red = red & set(again.failed)
    return red


def run_cmd(
    env: Env,
    script: str,
    overrides: Mapping[str, str | None] | None = None,
    timeout: float = 300,
) -> Result:
    """Any shell command in the workdir (for example `ruff check <file>`), same override rules."""
    rc, out = _run(env, script, overrides, timeout)
    return Result(rc, (), out[-1500:])

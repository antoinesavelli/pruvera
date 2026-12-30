"""Run one command that uses the local models, once no trial needs the graphics card.

One model fits on the card at a time, so a stray call swaps out the model of a running study and
spoils its timing. This waits until no trial, agent or other work is using the card, then holds the
lock every run of trials takes while the command runs, so no study can start underneath it.
Use it for anything that calls Ollama or opencode outside a trial; the trial commands take the lock
themselves, so do not wrap those.

    python3 -m bench.when_free [--wait SECONDS] -- COMMAND ARG...

Returns the command's exit status, or 75 (try again later) when the card stayed busy.
Depends on: bench.{change,preflight}.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from bench import change, preflight

BUSY = 75  # sysexits' EX_TEMPFAIL


def run(
    command: list[str],
    lock: Path,
    wait: float,
    *,
    problems: Callable[[], list[preflight.Problem]] = preflight.problems,
    agents: Callable[[], list[preflight.Problem]] = preflight.running_agents,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Wait for a clear card, then run `command` under the session lock; BUSY after `wait`."""
    deadline = clock() + wait
    while True:
        why = [p.message for p in problems()]
        if not why:
            try:
                with preflight.session_lock(lock):
                    # Look again under the lock: a study may have started since.
                    why = [p.message for p in agents()]
                    if not why:
                        return subprocess.run(command, check=False).returncode
            except preflight.PreflightError as exc:
                why = [str(exc)]
        if clock() >= deadline:
            print(f"not run, still busy: {'; '.join(why)}", file=sys.stderr)
            return BUSY
        sleep(5)


def main(argv: list[str] | None = None) -> int:
    """The command line."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--wait", type=float, default=3600, help="seconds to wait (default 3600)")
    parser.add_argument("command", nargs="+")
    args = parser.parse_args(argv)
    # The main checkout's lock, also when this runs from a copy.
    lock = change.main_checkout() / "overlays" / ".session.lock"
    return run(args.command, lock, args.wait)


if __name__ == "__main__":
    sys.exit(main())

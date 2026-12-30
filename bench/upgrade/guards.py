"""When the upgrade service may run, and when it may change routing.

`busy` defers a whole run: an active pruvera trial unit (any `pruvera-*` unit but this service's own
and the read-only watch), a bilancia newrepo run (its transient `bilancia-nr` driver unit, a
`bilancia-nr-<run>` scope, or an `nr.py`/`nr.sh` process), or another agent or bench run
(`bench.preflight.running_agents`). `frozen` holds a promotion as a pending recommendation: any file
in the freeze directory (the owner's or another study's marker; its text is the reason), or a
bilancia newrepo study in progress (its `ledger.jsonl` has a `start` event and no `RESULTS.md`
exists yet), whose plan pauses if routing changes mid-study. `chartladen_lowered` lowers
`chartladen.slice` itself (scope-level weights barely bite) with `systemctl --user set-property
--runtime` while trials run and puts the old weight back; nothing of chartladen's is ever stopped or
killed.
Depends on: bench.preflight.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from bench import preflight

OWN_UNITS = ("pruvera-upgrade", "pruvera-watch")  # this service, and the read-only weekly watch
BILANCIA_UNIT = "bilancia-nr"
BILANCIA_SCRIPTS = ("nr.py", "nr.sh")
CHARTLADEN = "chartladen.slice"
LOW_WEIGHT = 25
Systemctl = Callable[[Sequence[str]], str]  # `systemctl --user <args>`, its stdout


def systemctl(args: Sequence[str]) -> str:
    """`systemctl --user` with these arguments; a failure raises."""
    done = subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, check=True, timeout=60
    )
    return done.stdout


def _active_units(ctl: Systemctl) -> list[str]:
    out = ctl(["list-units", "--state=active", "--plain", "--no-legend", "pruvera-*", "bilancia-*"])
    return [line.split()[0] for line in out.splitlines() if line.strip()]


def _bilancia_processes(proc: Path) -> list[str]:
    found = []
    for pid in proc.glob("[0-9]*"):
        try:
            argv = (pid / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        names = [Path(a.decode(errors="replace")).name for a in argv[:3]]
        if any(n in BILANCIA_SCRIPTS for n in names) and b"newrepo" in b" ".join(argv):
            found.append(f"bilancia newrepo process {pid.name}")
    return found


def busy(ctl: Systemctl = systemctl, proc: Path = Path("/proc")) -> list[str]:
    """Why a run must not start now; empty when it may."""
    reasons = [
        f"unit {u} is active"
        for u in _active_units(ctl)
        if not u.startswith(OWN_UNITS) and not u.endswith(".timer")
    ]
    reasons += _bilancia_processes(proc)
    reasons += [f"{p.code}: {p.message}" for p in preflight.running_agents(proc)]
    return reasons


def _study_open(newrepo: Path) -> bool:
    try:
        lines = (newrepo / "ledger.jsonl").read_text().splitlines()
    except FileNotFoundError:
        return False
    started = any(json.loads(line).get("event") == "start" for line in lines if line.strip())
    return started and not (newrepo / "RESULTS.md").exists()


def frozen(freeze_dir: Path, newrepo: Path) -> list[str]:
    """Why routing must not change now; empty when it may. An unreadable ledger freezes."""
    reasons = [
        f"freeze marker {p.name}: {p.read_text(errors='replace').strip()[:200]}"
        for p in sorted(freeze_dir.glob("*"))
        if p.is_file()
    ]
    try:
        if _study_open(newrepo):
            reasons.append(
                f"the bilancia newrepo study is in progress ({newrepo.name}/ledger.jsonl)"
            )
    except (OSError, ValueError, AttributeError) as exc:
        reasons.append(f"the bilancia newrepo ledger cannot be read ({exc!r}): assumed in progress")
    return reasons


@contextmanager
def chartladen_lowered(
    ctl: Systemctl = systemctl, log: Callable[[str], None] = print
) -> Iterator[None]:
    """chartladen.slice at CPUWeight 25 while the block runs, its old weight back after."""
    try:
        old = ctl(["show", CHARTLADEN, "-p", "CPUWeight", "--value"]).strip()
        ctl(["set-property", "--runtime", CHARTLADEN, f"CPUWeight={LOW_WEIGHT}"])
        log(f"{CHARTLADEN} CPUWeight {old or 'unset'} -> {LOW_WEIGHT} (runtime)")
    except (OSError, subprocess.SubprocessError) as exc:
        old = None
        log(f"{CHARTLADEN} not lowered: {exc!r}")
    try:
        yield
    finally:
        if old is not None:
            back = "" if old in ("", "[not set]") else old
            try:
                ctl(["set-property", "--runtime", CHARTLADEN, f"CPUWeight={back}"])
                log(f"{CHARTLADEN} CPUWeight back to {old or 'unset'}")
            except (OSError, subprocess.SubprocessError) as exc:
                log(f"{CHARTLADEN} CPUWeight not restored ({exc!r}); a reboot clears it")

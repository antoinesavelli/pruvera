"""The clean check of a routine trial: did another source use the GPU through the gateway meanwhile?

Every inference request of a trial goes through the pastore gateway (`pastore-gateway.service`, the
Ollama front door on :11434): the sandbox reaches Ollama through `bench.ollama_filter`, a thread of
the process that runs the screen, which connects to the gateway from that process. The gateway
attributes a local request to the process that holds the client socket, and journals one line per
gated request when it ends (pastore `gateway/server.py`, `gateway/attribution.py`):

    request level=coding source=ancestor:claude:636910 model=... host=workstation
        wait_ms=1 run_ms=3578 status=200   (one line)

For the `ancestor`, `under` and `local` rules the label ends in the pid of the socket holder, not
of the matching ancestor (`ancestor:<comm of the matching ancestor>:<pid of the socket holder>`).
So a request is ours exactly when its source is one of those labels and the pid is `os.getpid()` of
the screen process. Another process started by the same Claude session has the same `claude` in its
label and another pid, so it counts as another source; a pid cannot be ours at a time when we did
not exist. Every trial of a run shares that pid, so ours are decided against `began`, when this run
started, and without the slack: a request of ours that ended before `began` is the previous trial's
last and is ignored (neither ours nor another source's); one that began before `began` and ended
after it is a killed trial's leftover and counts as another source; one that began at or after
`began` is ours. (Trials follow each other about 2 s apart, so the slack must not apply to them.)

Launch context. Only a Claude Code Bash tool (`ancestor:claude:<pid>`) or an ssh session
(`local:<pid>`) gives a label with a pid. The desktop terminal panel, gnome-terminal and a systemd
service give a `cgroup:` label, which carries no pid: the check then finds no request of its own and
stops at the first trial, which is the loud answer, not a guess. Run the screen from a Claude Code
Bash tool or over ssh.

The check, per trial (`check`, called by `screen.run_cell` right after the trial, inside the lock):
1. Wait until the gateway's loopback status page (`GET /pastore/status`: `hosts.<host>.in_flight`
   and `queued`, per level) shows the workstation idle, for `IDLE_TIMEOUT` seconds at most, then
   `SETTLE` seconds more for the journal to take the last line. A request still running is not in
   the journal yet, so without this a peer hogging the GPU while our trial timed out would read
   as clean.
   A status page that cannot be read, or a host that is never idle, raises: it never guesses.
2. Read the journal from the window's start, with `SLACK` seconds on each side. A request's
   interval is `[ts - (wait_ms + run_ms) / 1000, ts]` (the line is written when it ends, at the
   journal's `__REALTIME_TIMESTAMP`). A request of another source whose interval overlaps the
   slackened window, a `starved` line of another source inside it, and a gateway restart line
   (`gateway listening`, systemd `Started`, `Stopping`, `Stopped`) inside it, make the trial not
   clean, since a restart may have killed requests that are never journaled; those lines go in
   the row's `clean_detail`. What was read, raw, with the window, is appended to a file beside
   the results before anything is judged, since the journal is short-lived.
3. It raises `GatewayCheckError` when `journalctl` or the status page fails, when an entry is not a
   request line of the strict pattern or one of the known non-request forms below, or when the
   window came from agent events and holds no request of our own (attribution would be broken).
   `screen.run_cell` writes no row on a raise, so that cell runs again on resume; a killed trial
   that raises the no-own-request error is rerun the same way.

The window is the trial's own (`trial_window`): from the earlier of the run's wall-clock start
(`began`, taken before `run_trial`) and the transcript's first event, to the later of the run's end
and the last event plus the record's exit wait (the whole stall of a hung agent). The first event
comes after the first request has queued and run, so the transcript alone would start too late. The
transcript decides only whether an own request is required: with no transcript events (the agent
never started) the window is the bracket alone and no own request is required.

Known limits: Ollama on 127.0.0.1:11435 can be reached around the gateway (nothing does today);
"no routine timer due" for Phase 2 is an operating rule the operator checks, not code.
Depends on: bench.{layout,transcript}; `journalctl --user` and the gateway's status page (read
only); the standard library.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bench import layout
from bench.transcript import Transcript

SERVICE = "pastore-gateway.service"
SLACK = 2.0  # seconds added on each side of the window
MAX_DETAIL = 20  # overlapping lines kept in a row's `clean_detail`
JOURNAL_TIMEOUT = 60  # seconds journalctl may take
STATUS_URL = "http://127.0.0.1:11434/pastore/status"  # loopback only (pastore `_pastore`)
STATUS_TIMEOUT = 5.0  # seconds one status read may take
HOST = "workstation"  # the gateway host the trials' requests queue on (pastore `WORKSTATION`)
IDLE_TIMEOUT = 600.0  # seconds to wait for the gateway to go idle before giving up
POLL = 0.5  # seconds between status reads
SETTLE = 1.0  # seconds after the gateway goes idle, for the journal to take the last lines
# The gateway's request line (`_write_journal`): strict, nothing else counts as a request.
REQUEST_RE = re.compile(
    r"request level=(\S+) source=(\S+) model=(\S+) host=(\S+)"
    r" wait_ms=(\d+) run_ms=(\d+) status=(\S+)"
)
# The starvation line (`_starved`): a request waited past the starve limit; a peer's counts.
STARVED_RE = re.compile(r"starved host=(\S+) level=(\S+) source=(\S+) waited_ms=(\d+)")
# A source label that ends in the pid of the process holding the client socket.
HELD_BY_RE = re.compile(r"(?:ancestor:[^:\s]+|under|local):(\d+)")
# A gateway restart: its `listening` line and systemd's lifecycle lines for the unit. Requests it
# killed may never be journaled, so one inside the window makes the trial not clean.
RESTART = tuple(
    re.compile(p)
    for p in (
        r"gateway listening \S+ policy=\S+",
        rf"(?:Started|Stopping|Stopped) {re.escape(SERVICE)} - .+",
    )
)
# The other forms the gateway and its unit write besides requests: the gateway's own `_log` and
# `_warn` lines, and systemd's accounting line. Anything else in the window is a stop.
NON_REQUEST = tuple(
    re.compile(p)
    for p in (
        r"refused route=\S+ peer=\S+",
        r"pastore gateway: .+",
        rf"{re.escape(SERVICE)}: Consumed .+",
    )
)

Reader = Callable[[float], list[dict[str, Any]]]  # since (epoch seconds) -> raw journal entries
StatusReader = Callable[[], Mapping[str, Any]]  # the gateway's parsed `/pastore/status` JSON


class GatewayCheckError(RuntimeError):
    """The check cannot judge: stop the run instead of guessing."""


@dataclass(frozen=True)
class Window:
    """A trial's wall-clock window in epoch seconds, where it came from, and `began`, when the run
    started (our requests that began before it and ended after it are leftovers of an earlier
    trial)."""

    start: float
    end: float
    source: str  # `transcript` or `bracket`
    began: float | None = None  # None: the window's start


@dataclass(frozen=True)
class Result:
    """`clean`, the overlapping request lines (capped), and how many own and other requests were
    in the window."""

    clean: bool
    detail: list[str]
    own: int
    other: int

    def fields(self) -> dict[str, Any]:
        """What a trial row records."""
        return {"clean_check": self.clean, "clean_detail": self.detail}


def journalctl(since: float) -> list[dict[str, Any]]:
    """The gateway's user-journal entries from `since` (epoch seconds, floored) to now, as JSON."""
    argv = [
        "journalctl", "--user", "-u", SERVICE, "-o", "json", "--no-pager", f"--since=@{int(since)}",
    ]  # fmt: skip
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=JOURNAL_TIMEOUT, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GatewayCheckError(f"journalctl could not run: {exc!r}") from None
    if proc.returncode != 0:
        raise GatewayCheckError(f"journalctl exited {proc.returncode}: {proc.stderr.strip()[:200]}")
    entries = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            raise GatewayCheckError(
                f"journalctl printed a line that is not JSON: {line[:100]!r}"
            ) from None
        if not isinstance(entry, dict):
            raise GatewayCheckError(
                f"journalctl printed a JSON line that is not an object: {line[:100]!r}"
            )
        entries.append(entry)
    return entries


def gateway_status() -> Mapping[str, Any]:
    """The gateway's `/pastore/status` JSON (loopback only), stdlib; raises if it cannot be read."""
    try:
        with urllib.request.urlopen(STATUS_URL, timeout=STATUS_TIMEOUT) as resp:  # noqa: S310
            doc = json.loads(resp.read())
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise GatewayCheckError(f"the gateway status page could not be read: {exc!r}") from None
    if not isinstance(doc, dict):
        raise GatewayCheckError(f"the gateway status page is not a JSON object: {str(doc)[:100]!r}")
    return doc


def _busy(doc: Mapping[str, Any]) -> bool:
    """Whether the workstation host has a request in flight or waiting; raises on another shape.

    The shape is pastore's `Snapshot`: `{"hosts": {name: {"slots", "in_flight", "queued":
    {level: count}, "oldest_wait_s"}}, "started_at"}`."""
    try:
        host = doc["hosts"][HOST]
        in_flight, queued = host["in_flight"], host["queued"]
        counts = [in_flight, *queued.values()]
    except (KeyError, TypeError, AttributeError):
        raise GatewayCheckError(
            f"the gateway status has no {HOST} counts: {str(doc)[:200]}"
        ) from None
    if not all(type(n) is int and n >= 0 for n in counts):
        raise GatewayCheckError(f"the gateway status counts are not counts: {str(doc)[:200]}")
    return any(counts)


def wait_idle(status: StatusReader = gateway_status) -> None:
    """Block until the workstation host has nothing in flight or queued, then `SETTLE` seconds;
    raises `GatewayCheckError` if it is still busy after `IDLE_TIMEOUT` or the status cannot be
    read."""
    deadline = time.monotonic() + IDLE_TIMEOUT
    while _busy(status()):
        if time.monotonic() >= deadline:
            raise GatewayCheckError(
                f"the gateway was not idle after {IDLE_TIMEOUT:.0f} s: the journal may lack a "
                "request still running, so the trial cannot be judged"
            )
        time.sleep(POLL)
    time.sleep(SETTLE)


def trial_window(record: Mapping[str, Any], bracket: tuple[float, float]) -> Window:
    """The trial's window: `bracket` (the wall clock around `run_trial`), widened to cover the
    transcript's first event to its last plus the record's `phases.exit_wait` (the stall of a hung
    or timed-out run). With no transcript events the window is the bracket alone.

    The first event comes after the first request has queued and run, so the bracket supplies the
    start; the exit wait can run past the bracket's end only through clock skew, so it is a floor.
    """
    began, ended = bracket
    artifact = record.get("artifact")
    if isinstance(artifact, str) and artifact:
        try:
            tr = Transcript().parse(
                (layout.artifact_dir(artifact) / "transcript.jsonl").read_text()
            )
        except OSError:
            tr = None
        if tr is not None and tr.first_ts is not None and tr.last_ts is not None:
            phases = record.get("phases")
            wait = phases.get("exit_wait") if isinstance(phases, dict) else None
            tail = (
                float(wait) if isinstance(wait, int | float) and not isinstance(wait, bool) else 0.0
            )
            start = min(began, tr.first_ts / 1000)
            end = max(ended, tr.last_ts / 1000 + max(tail, 0.0))
            return Window(start, end, "transcript", began)
    return Window(began, ended, "bracket", began)


@dataclass(frozen=True)
class _Request:
    """A parsed request line: its interval and whether it is ours."""

    start: float
    end: float
    source: str
    message: str
    starved: bool = False  # a `starved` line, not a request: a point in time
    restart: bool = False  # a gateway restart line: a point in time, no source


def _stamp(stamp: object, message: str) -> float:
    """The journal's `__REALTIME_TIMESTAMP` (µs, as text) in epoch seconds."""
    if not isinstance(stamp, str) or not stamp.isdecimal():
        raise GatewayCheckError(f"a gateway line has no usable __REALTIME_TIMESTAMP: {message!r}")
    return int(stamp) / 1_000_000


def _parse(entry: Mapping[str, Any]) -> _Request | None:
    """A request, `starved` or restart line as a `_Request`, None for another known non-request
    form; raises on any other."""
    message, stamp = entry.get("MESSAGE"), entry.get("__REALTIME_TIMESTAMP")
    if not isinstance(message, str):
        raise GatewayCheckError(f"a journal entry has no text MESSAGE: {str(entry)[:200]}")
    if any(p.fullmatch(message) for p in NON_REQUEST):
        return None
    if any(p.fullmatch(message) for p in RESTART):
        end = _stamp(stamp, message)
        return _Request(end, end, "", message, restart=True)
    m, starved = REQUEST_RE.fullmatch(message), STARVED_RE.fullmatch(message)
    if not (m or starved):
        raise GatewayCheckError(f"a journal line is not a known gateway form: {message[:200]!r}")
    end = _stamp(stamp, message)
    if starved:
        return _Request(end, end, starved[3], message, starved=True)
    assert m is not None
    return _Request(end - (int(m[5]) + int(m[6])) / 1000, end, m[2], message)


def _save(
    path: Path | None, window: Window, since: float, own_pid: int, entries: list[Any], trial: str
) -> None:
    """Append what was read, raw, with the window, as one JSON line."""
    if path is None:
        return
    row = {
        "trial": trial, "own_pid": own_pid, "read_since": since, "slack": SLACK,
        "window": {
            "start": window.start, "end": window.end,
            "source": window.source, "began": window.began,
        },
        "entries": entries,
    }  # fmt: skip
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _side(req: _Request, window: Window, pid: int) -> str:
    """`own`, `other` or `` (not counted) for one parsed line; the rules are in `_split`."""
    began = window.start if window.began is None else window.began
    hi = window.end + SLACK
    held = HELD_BY_RE.fullmatch(req.source)
    if held is None or int(held[1]) != pid:
        return "other" if window.start - SLACK <= req.end and req.start <= hi else ""
    if req.starved or req.end < began or req.start > hi:
        return ""
    return "own" if req.start >= began else "other"


def _split(entries: list[dict[str, Any]], window: Window, pid: int) -> tuple[int, list[str]]:
    """(requests of ours, lines of other sources) for the window.

    Another source's request or `starved` line counts when it overlaps the window with its slack,
    and so does a gateway restart line inside the window with its slack. Ours are decided without
    the slack, against `began`, when the run started: one that ended before is the previous trial's
    and is ignored (neither ours nor another's, and it does not satisfy the own-request
    requirement); one that began before and ended after is a leftover of an earlier trial and counts
    as another source; one that began at or after `began` (and within the window) is ours. Our own
    `starved` lines are ignored. Every entry is parsed, in or out of the window, so a changed format
    cannot hide."""
    own, other = 0, []
    for entry in entries:
        req = _parse(entry)
        if req is None:
            continue
        side = _side(req, window, pid)
        own += side == "own"
        if side == "other":
            other.append(f"{entry['__REALTIME_TIMESTAMP']} {req.message}")
    return own, other


def check(
    window: Window,
    *,
    reader: Reader = journalctl,
    status: StatusReader = gateway_status,
    own_pid: int | None = None,
    save: Path | None = None,
    require_own: bool = True,
    trial: str = "",
) -> Result:
    """Judge one trial window against the gateway journal (the module docstring has the rules):
    wait for the gateway to go idle, read the journal, save it, then judge."""
    pid = os.getpid() if own_pid is None else own_pid
    wait_idle(status)
    lo = window.start - SLACK
    entries = reader(lo)
    _save(save, window, lo, pid, entries, trial)  # first: the journal is short-lived
    own, other = _split(entries, window, pid)
    if require_own and not own:
        raise GatewayCheckError(
            f"no gateway request of our own (pid {pid}) in the window: attribution is broken"
        )
    shown = other[:MAX_DETAIL] + (
        [f"... and {len(other) - MAX_DETAIL} more"] if len(other) > MAX_DETAIL else []
    )
    return Result(not other, shown, own, len(other))


def check_trial(
    record: Mapping[str, Any],
    bracket: tuple[float, float],
    *,
    reader: Reader = journalctl,
    status: StatusReader = gateway_status,
    save: Path | None = None,
    own_pid: int | None = None,
) -> Result:
    """The check of a finished trial's record: its window, and an own request required when the
    transcript has events (a run that never started the agent has none)."""
    window = trial_window(record, bracket)
    return check(
        window, reader=reader, status=status, own_pid=own_pid, save=save,
        require_own=window.source == "transcript", trial=str(record.get("trial_id", "")),
    )  # fmt: skip

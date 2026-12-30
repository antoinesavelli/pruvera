"""Clean-trial check: no other source used the GPU's gateway while a trial ran.

A trial is clean if and only if exactly one source ran on each host it used during its window.
The gateway (pastore, `parallel: 1`) writes one journal line per request when it ENDS (`request
... wait_ms= run_ms=`) and the trial record keeps no pid, so no source is named as "own". The
window's hosts are those where lines of the row's own model ran (a line with host `-` failed
before attribution and names none); on each, every source but the one with most lines is foreign.
GPU use is the run part, `[end - run_ms, end]`: a queued wait uses no GPU. A window opens at the
trial's start (first event minus `phases.startup`) less `MARGIN_MS`, which extends the plan's "from
transcript timestamps": a foreign request that held up the first request falls in the gap before
the first event (3.9 to 6 s measured). It closes at the last event plus `phases.exit_wait` (a
killed trial's last request may still be queued behind a foreign one) plus `MARGIN_MS`.
A window with no line of the row's model, a gateway line of no known form, or a rotated journal
that no longer reaches the earliest window stops the check. The journal is short-lived, so `check`
saves what it read before it parses, and the report it saves goes stale when the results change.

Stays invisible: a foreign request on the same model when the trial's own line is missing; a
SIGKILLed in-flight request, which wrote no line; a gateway restart, which shows only as a
`gateway listening` line inside a window; and whether a `--journal` copy covers the windows (it
carries no proof, so the reach check is skipped for it).
Depends on: bench.{jsonl,layout,transcript}, bench.research.screen_report; `journalctl` (read-only).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from bench import layout
from bench.jsonl import read_jsonl
from bench.research.screen_report import GRADED_OUTCOMES, WARMUP
from bench.transcript import Transcript

UNIT = "pastore-gateway.service"
MARGIN_MS = 1000
LOOKAHEAD_S = 3600  # a request still running at the window's end is journalled when it ends
KEPT = ("__REALTIME_TIMESTAMP", "MESSAGE", "SYSLOG_IDENTIFIER")  # all a saved journal holds
UNSAFE = re.compile(r"[^A-Za-z0-9._:/@+-]")  # the gateway's journal-token rule
REQUEST = re.compile(
    r"request level=(\S+) source=(\S+) model=(\S+) host=(\S+)"
    r" wait_ms=(\d+) run_ms=(\d+) status=(\S+)"
)
OTHER_FORMS = (  # gateway lines that are not requests: they must still match a known form
    re.compile(r"starved host=\S+ level=\S+ source=\S+ waited_ms=\d+"),
    re.compile(r"refused route=\S+ peer=\S+"),
    re.compile(r"gateway listening \S+ policy=.+"),
    re.compile(r"pastore gateway: .+"),  # a start-up warning or refusal (journald strips the `<4>`)
)
Cell = tuple[str, str, int]
Window = tuple[int, int]


class CleanCheckError(ValueError):
    """An unparseable line, an unjudgeable trial or a journal that is too short."""


@dataclass(frozen=True)
class GatewayRequest:
    """One journalled request: when it ended (ms since the epoch) and what it was."""

    end_ms: int
    source: str
    model: str
    host: str
    wait_ms: int
    run_ms: int

    @property
    def start_ms(self) -> int:
        """When the request began to use the GPU: its end minus the run part."""
        return self.end_ms - self.run_ms


@dataclass(frozen=True)
class Overlap:
    arm: str
    label: str
    repeat: int
    source: str
    model: str
    run_ms: int


@dataclass(frozen=True)
class CleanReport:
    sources: tuple[str, ...]
    trials: int
    overlaps: tuple[Overlap, ...]


def parse_lines(lines: Iterable[str]) -> list[GatewayRequest]:
    """The requests in `journalctl -o json` lines; systemd's own lines are skipped, any other
    line that is not a known gateway form raises."""
    found: list[GatewayRequest] = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
            ident, message = entry["SYSLOG_IDENTIFIER"], entry["MESSAGE"]
            end_ms = int(entry["__REALTIME_TIMESTAMP"]) // 1000
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise CleanCheckError(
                f"journal line {number} is not a journal entry: {line[:80]}"
            ) from exc
        if ident == "systemd":
            continue
        if not isinstance(message, str):
            raise CleanCheckError(f"journal line {number} has no text message: {line[:80]}")
        if match := REQUEST.fullmatch(message):
            _, source, model, host, wait, run, _ = match.groups()
            found.append(GatewayRequest(end_ms, source, model, host, int(wait), int(run)))
        elif not any(form.fullmatch(message) for form in OTHER_FORMS):
            raise CleanCheckError(f"journal line {number} is no known gateway line: {message[:80]}")
    return found


def _journalctl(*args: str) -> list[str]:
    """The lines journalctl prints for the gateway unit."""
    cmd = ["journalctl", "--user", "-u", UNIT, "-o", "json", "--no-pager", *args]
    done = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise CleanCheckError(f"journalctl failed: {done.stderr.strip()[:200]}")
    return done.stdout.splitlines()


def _oldest_ms() -> int | None:
    """When the oldest journal entry of the gateway unit was written; None if it has none."""
    lines = _journalctl("-n", "+1")
    return int(json.loads(lines[0])["__REALTIME_TIMESTAMP"]) // 1000 if lines else None


def _read_journal(since_ms: int, until_ms: int) -> list[str]:
    """The unit's raw journal lines in the span (the `journalctl` call tests replace)."""
    return _journalctl("--since", f"@{since_ms // 1000}", "--until", f"@{until_ms // 1000 + 1}")


def _suffix(results: Path, suffix: str) -> Path:
    return results.with_name(results.name + suffix)


def _latest_rows(results: Path) -> dict[Cell, dict[str, Any]]:
    """Each non-warm-up cell's latest row; a file or row that can't be read raises."""
    try:
        rows = read_jsonl(results)
    except (OSError, ValueError) as exc:
        raise CleanCheckError(f"cannot read results {results}: {exc}") from exc
    latest: dict[Cell, dict[str, Any]] = {}
    for row in rows:
        try:
            cell = (str(row["arm"]), str(row["label"]), int(row["repeat"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise CleanCheckError(f"a results row has no arm, label and repeat: {exc!r}") from exc
        latest[cell] = row
    return {c: r for c, r in latest.items() if not c[1].startswith(WARMUP)}


def _phase_ms(row: dict[str, Any], name: str) -> int | None:
    """A recorded `phases` entry in ms (never negative); None when the row has none."""
    phases = row.get("phases")
    seconds = phases.get(name) if isinstance(phases, dict) else None
    if isinstance(seconds, int | float) and not isinstance(seconds, bool):
        return round(max(seconds, 0) * 1000)
    return None


def _startup_ms(cell: Cell, row: dict[str, Any]) -> int:
    """The trial's seconds before its first event; a scored row without it can't be judged."""
    startup = _phase_ms(row, "startup")
    if startup is None and row.get("outcome") in GRADED_OUTCOMES:
        raise CleanCheckError(f"{cell}: a scored row with no phases.startup")
    return startup or 0  # a failed trial that never reported it: its first event stands


def _window(cell: Cell, row: dict[str, Any]) -> Window:
    """A trial's window in ms, from its transcript and recorded start-up; raises if unjudgeable."""
    artifact = row.get("artifact")
    if not isinstance(artifact, str) or not artifact:
        raise CleanCheckError(f"{cell}: no artifact, so it can't be judged")
    try:
        raw = (layout.artifact_dir(artifact) / "transcript.jsonl").read_text()
    except (OSError, UnicodeDecodeError) as exc:
        raise CleanCheckError(f"{cell}: no readable transcript, so it can't be judged") from exc
    tr = Transcript().parse(raw)
    if tr.first_ts is None or tr.last_ts is None:
        raise CleanCheckError(f"{cell}: its transcript has no timestamps")
    tail = _phase_ms(row, "exit_wait") or 0  # a killed trial's last request may still be queued
    return tr.first_ts - _startup_ms(cell, row) - MARGIN_MS, tr.last_ts + tail + MARGIN_MS


def _inside(req: GatewayRequest, window: Window) -> bool:
    """Whether the request's GPU span touches the window (the ends count)."""
    return req.start_ms <= window[1] and req.end_ms >= window[0]


def _lines(path: Path) -> list[str]:
    try:
        return path.read_text().splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise CleanCheckError(f"cannot read journal {path}: {exc}") from exc


def _save(results: Path, lines: list[str]) -> None:
    """Keep the three fields that exist on each JSON line; any other line as it is, so a re-read
    of the copy stops where the fresh read did."""
    kept = []
    for line in lines:
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            entry = None
        kept.append(
            json.dumps({k: entry[k] for k in KEPT if k in entry})
            if isinstance(entry, dict)
            else line
        )
    _suffix(results, ".journal.jsonl").write_text("".join(f"{k}\n" for k in kept))


def _fresh_journal(results: Path, windows: dict[Cell, Window]) -> list[str]:
    """Read the unit's journal for the windows, refusing a short one, and save it before parsing."""
    start, end = min(w[0] for w in windows.values()), max(w[1] for w in windows.values())
    oldest = _oldest_ms()
    if oldest is None or oldest > start:
        raise CleanCheckError(f"the journal starts after the first window ({start} ms)")
    lines = _read_journal(start, end + LOOKAHEAD_S * 1000)
    _save(results, lines)
    return lines


def _token(model: str) -> str:
    """A model tag as the gateway journals it: unsafe characters become `_`, at most 100."""
    return UNSAFE.sub("_", model)[:100] or "-"


def _judge(
    window: Window, requests: list[GatewayRequest], model: str
) -> list[list[GatewayRequest]]:
    """The window's requests on each host where the row's model ran, one list per host.

    A host counts when it has an attributed line of the row's model, not when it has the most
    lines: a job on another host using the same model must not hide a foreign source on the
    trial's own host.
    """
    here = [r for r in requests if _inside(r, window)]
    hosts = sorted({r.host for r in here if r.model == _token(model) and r.host != "-"})
    if not hosts:
        raise CleanCheckError(f"no attributed gateway request for {model} in window {window}")
    return [[r for r in here if r.host == host] for host in hosts]


def _foreign(cell: Cell, on_host: list[GatewayRequest]) -> list[Overlap]:
    """An Overlap for each source but the one with most lines (on a tie, for each); none if the
    host saw one source."""
    counts = Counter(r.source for r in on_host)
    ranked = counts.most_common()
    tied = len(ranked) > 1 and ranked[0][1] == ranked[1][1]
    flagged = [s for s, _ in ranked[0 if tied else 1 :]]
    return [
        Overlap(
            *cell,
            source,
            ",".join(sorted({r.model for r in on_host if r.source == source})),
            sum(r.run_ms for r in on_host if r.source == source),
        )
        for source in sorted(flagged)
    ]


def check(results: Path, journal: Path | None = None) -> CleanReport:
    """Check a results file against the gateway journal and save the report beside it."""
    report_path = _suffix(results, ".clean.json")
    report_path.unlink(missing_ok=True)  # a failed check must not leave an old verdict standing
    rows = _latest_rows(results)
    windows = {cell: _window(cell, row) for cell, row in rows.items()}
    if not windows:
        raise CleanCheckError(f"{results}: no trial to check")
    lines = _lines(journal) if journal else _fresh_journal(results, windows)
    requests = parse_lines(lines)
    overlaps: list[Overlap] = []
    sources: set[str] = set()
    for cell, window in windows.items():
        for on_host in _judge(window, requests, str(rows[cell].get("model") or cell[0])):
            sources |= {r.source for r in on_host}
            overlaps += _foreign(cell, on_host)
    report = CleanReport(tuple(sorted(sources)), len(windows), tuple(overlaps))
    cells = [[*cell, rows[cell]["artifact"]] for cell in windows]
    report_path.write_text(json.dumps({**asdict(report), "cells": cells}, indent=1) + "\n")
    return report


def saved_unclean(results: Path) -> set[Cell]:
    """The (arm, label, repeat) cells the saved report flagged; raises if there is no report or
    the results changed since it (a row added, a cell rerun, a file shrunk)."""
    try:
        saved = json.loads(_suffix(results, ".clean.json").read_text())
        recorded = {tuple(c) for c in saved["cells"]}
        flagged = {(o["arm"], o["label"], int(o["repeat"])) for o in saved["overlaps"]}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CleanCheckError(
            f"no saved clean check for {results}: run bench.tuning.clean"
        ) from exc
    now = {(*cell, row.get("artifact")) for cell, row in _latest_rows(results).items()}
    if recorded != now:
        raise CleanCheckError(f"the saved clean check is stale for {results}: run it again")
    return flagged


def main(argv: Sequence[str] | None = None) -> int:
    """Check a results file; exit 1 if any trial overlaps, 2 if it can't be judged."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--journal", type=Path, help="re-read a saved journal copy")
    args = parser.parse_args(argv)
    try:
        report = check(args.results, args.journal)
    except CleanCheckError as exc:
        print(f"clean check stopped: {exc}", file=sys.stderr)
        return 2
    for o in report.overlaps:
        print(f"OVERLAP {o.arm} {o.label} #{o.repeat}: {o.source} {o.model} ran {o.run_ms} ms")
    flagged = len({(o.arm, o.label, o.repeat) for o in report.overlaps})
    print(f"{report.trials} trials, {flagged} overlapped (sources: {', '.join(report.sources)})")
    return 1 if report.overlaps else 0


if __name__ == "__main__":
    sys.exit(main())

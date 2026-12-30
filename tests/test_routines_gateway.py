"""bench.routines.gateway: the gateway-journal clean check, over canned journal entries.

No journalctl, status page, Ollama or GPU: the readers are injected and the clock is faked. The
entry shapes are the real ones, taken from `journalctl --user -u pastore-gateway.service -o json`
(2026-11-15): the `request` lines of pastore's `_write_journal`, `gateway listening ...`, and
systemd's lifecycle lines for the unit; the status document is pastore's `Snapshot` per host.
"""

from __future__ import annotations

import json
import subprocess
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bench.routines import gateway
from bench.routines.gateway import GatewayCheckError, Window

PID = 4242
T0 = 1_790_000_000.0  # the window's start, epoch seconds
WINDOW = Window(T0, T0 + 100.0, "transcript")
REQUEST = (
    "request level=coding source={source} model=qwen3.6:27b-64k host=workstation"
    " wait_ms={wait} run_ms={run} status=200"
)


HEAD = "request level=coding source=ancestor:claude:1 model=m host=w"


def req(end: float, run_ms: int, source: str, wait_ms: int = 0) -> dict[str, Any]:
    """A request journal entry that ended at `end` (epoch seconds)."""
    message = REQUEST.format(source=source, wait=wait_ms, run=run_ms)
    return {"MESSAGE": message, "__REALTIME_TIMESTAMP": str(int(end * 1_000_000)), "_PID": "7"}


def own(end: float, run_ms: int = 5000) -> dict[str, Any]:
    return req(end, run_ms, f"ancestor:claude:{PID}")


def reader(*entries: dict[str, Any]) -> Any:
    """A journal reader that returns `entries` and notes the `since` it was asked for."""
    seen: list[float] = []

    def read(since: float) -> list[dict[str, Any]]:
        seen.append(since)
        return list(entries)

    read.seen = seen  # type: ignore[attr-defined]
    return read


def status(in_flight: int = 0, **queued: int) -> dict[str, Any]:
    """The gateway's `/pastore/status` document (pastore `Snapshot`), workstation host only."""
    levels = {"hearth": 0, "webui": 0, "reins": 0, "coding": 0, "corsu": 0, "routine": 0}
    host = {"slots": 1, "in_flight": in_flight, "queued": levels | queued, "oldest_wait_s": None}
    return {"hosts": {"workstation": host}, "started_at": "2026-11-15T00:00:00+00:00"}


def statuses(*docs: dict[str, Any]) -> Any:
    """A status reader that returns each document once, then the last forever; counts its reads."""
    left = list(docs)
    reads: list[int] = []

    def read() -> dict[str, Any]:
        reads.append(1)
        return left.pop(0) if len(left) > 1 else left[0]

    read.reads = reads  # type: ignore[attr-defined]
    return read


class Clock:
    """A fake `time` for the module: `sleep` advances `monotonic`."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    fake = Clock()
    monkeypatch.setattr(gateway, "time", fake)
    yield fake


def run(*entries: dict[str, Any], window: Window = WINDOW, **kw: Any) -> gateway.Result:
    kw.setdefault("status", statuses(status()))
    return gateway.check(window, reader=reader(*entries), own_pid=PID, **kw)


def test_our_own_traffic_only_is_clean() -> None:
    result = run(own(T0 + 30), own(T0 + 90))
    assert result.clean and result.detail == [] and (result.own, result.other) == (2, 0)
    assert result.fields() == {"clean_check": True, "clean_detail": []}


def test_another_sources_overlapping_request_is_not_clean_and_is_listed() -> None:
    other = req(T0 + 50, 20_000, "ancestor:claude:111")  # ran T0+30 to T0+50
    result = run(own(T0 + 40), other)
    assert not result.clean and (result.own, result.other) == (1, 1)
    assert result.detail == [f"{other['__REALTIME_TIMESTAMP']} {other['MESSAGE']}"]
    assert result.fields()["clean_check"] is False


def test_another_process_of_the_same_claude_session_counts_as_other() -> None:
    """The label names the matching ancestor's comm and the socket holder's pid: same `claude`,
    another pid is another source."""
    result = run(own(T0 + 40), req(T0 + 41, 100, f"ancestor:claude:{PID + 1}"))
    assert not result.clean
    result = run(own(T0 + 40), req(T0 + 41, 100, f"ancestor:opencode:{PID + 1}"))
    assert not result.clean


def test_a_request_that_started_before_the_window_and_ended_inside_it_overlaps() -> None:
    long = req(T0 + 10, 60_000, "cgroup:memory-consolidation.service")  # ran T0-50 to T0+10
    assert not run(own(T0 + 40), long).clean


def test_a_request_that_started_inside_the_window_and_ended_after_it_overlaps() -> None:
    long = req(T0 + 130, 60_000, "cgroup:memory-consolidation.service", wait_ms=5000)  # T0+65..
    assert not run(own(T0 + 40), long).clean


def test_the_queue_wait_counts_as_part_of_the_requests_interval() -> None:
    waited = req(T0 - 10, 1000, "peer:10.0.0.5", wait_ms=60_000)  # waited T0-71, ran to T0-10
    assert run(own(T0 + 40), waited).clean  # it ended before the window
    waited = req(T0 + 5, 1000, "peer:10.0.0.5", wait_ms=60_000)
    assert not run(own(T0 + 40), waited).clean


def test_other_traffic_beside_the_window_but_not_overlapping_is_clean() -> None:
    before = req(T0 - 10, 5000, "ancestor:claude:111")  # ended 10 s before, slack is 2 s
    after = req(T0 + 100 + 10 + 5, 5000, "ancestor:claude:222")  # started 10 s after the end
    result = run(own(T0 + 40), before, after)
    assert result.clean and result.other == 0
    # but traffic within the slack on either side does count
    assert not run(own(T0 + 40), req(T0 - 1, 100, "peer:1.2.3.4")).clean
    assert not run(own(T0 + 40), req(T0 + 101.5 + 1, 1000, "peer:1.2.3.4")).clean


def test_other_non_request_forms_of_the_gateway_and_its_unit_are_known_and_ignored() -> None:
    unit = "pastore-gateway.service"
    forms = [
        f"{unit}: Consumed 1min 29.248s CPU time, 84.5M memory peak, 0B memory swap peak.",
        "refused route=/api/pull peer=10.0.0.9",
        "pastore gateway: policy /x failed to load (bad); started on the last good copy /y",
    ]
    noise = [{"MESSAGE": m, "__REALTIME_TIMESTAMP": str(int((T0 + 5) * 1e6))} for m in forms]
    assert run(own(T0 + 40), *noise).clean


@pytest.mark.parametrize(
    "message",
    [
        f"{HEAD} wait_ms=1 run_ms=2",  # no status
        f"{HEAD} wait_ms=x run_ms=2 status=200",
        f"{HEAD} wait_ms=1 run_ms=2 status=200 x",
        "Started something else.service - not ours",
        "pastore-gateway.service: Main process exited, code=killed, status=9/KILL",
        "Traceback (most recent call last):",
        "",
    ],
)
def test_an_unparseable_entry_stops_the_check(message: str) -> None:
    junk = {"MESSAGE": message, "__REALTIME_TIMESTAMP": str(int((T0 + 5) * 1e6))}
    with pytest.raises(GatewayCheckError, match="not a known gateway form"):
        run(own(T0 + 40), junk)


def test_an_entry_without_text_or_a_timestamp_stops_the_check() -> None:
    with pytest.raises(GatewayCheckError, match="no text MESSAGE"):
        run(own(T0 + 40), {"MESSAGE": [104, 105], "__REALTIME_TIMESTAMP": "1"})
    with pytest.raises(GatewayCheckError, match="no text MESSAGE"):
        run(own(T0 + 40), {"__REALTIME_TIMESTAMP": "1"})
    bad = own(T0 + 40) | {"__REALTIME_TIMESTAMP": "soon"}
    with pytest.raises(GatewayCheckError, match="__REALTIME_TIMESTAMP"):
        run(bad)


def test_an_unparseable_entry_outside_the_window_still_stops_the_check() -> None:
    """Strict: every entry read must be understood, so a changed format cannot hide."""
    junk = {"MESSAGE": "surprise", "__REALTIME_TIMESTAMP": str(int((T0 + 500) * 1e6))}
    with pytest.raises(GatewayCheckError):
        run(own(T0 + 40), junk)


def test_no_request_of_our_own_in_the_window_stops_the_check() -> None:
    with pytest.raises(GatewayCheckError, match=f"no gateway request of our own \\(pid {PID}\\)"):
        run(req(T0 + 40, 1000, "ancestor:claude:111"))
    with pytest.raises(GatewayCheckError, match="attribution is broken"):
        run()
    # our request outside the window does not count
    with pytest.raises(GatewayCheckError, match="no gateway request of our own"):
        run(own(T0 + 500))
    # and a source without a pid cannot be ours
    with pytest.raises(GatewayCheckError, match="no gateway request of our own"):
        run(req(T0 + 40, 1000, "cgroup:pruvera-campaign.service"))


def test_a_pid_that_only_starts_with_ours_is_not_ours() -> None:
    with pytest.raises(GatewayCheckError, match="no gateway request of our own"):
        run(req(T0 + 40, 1000, f"ancestor:claude:{PID}0"))


def test_no_own_request_is_required_when_the_window_is_only_the_wall_clock_bracket() -> None:
    window = Window(T0, T0 + 100, "bracket")
    assert run(window=window, require_own=False).clean
    assert not run(req(T0 + 40, 1000, "peer:1.2.3.4"), window=window, require_own=False).clean


def test_the_journal_is_read_from_the_windows_start_less_the_slack() -> None:
    read = reader(own(T0 + 40))
    gateway.check(WINDOW, reader=read, status=statuses(status()), own_pid=PID)
    assert read.seen == [T0 - gateway.SLACK]


def test_what_was_read_is_saved_beside_the_results_even_when_the_check_then_stops(
    tmp_path: Path,
) -> None:
    saved = tmp_path / "res" / "r.jsonl.gateway.jsonl"
    entries = [own(T0 + 40), req(T0 + 50, 1000, "peer:1.2.3.4")]
    run(*entries, save=saved, trial="t1")
    run(*entries, save=saved, trial="t2")
    junk = {"MESSAGE": "surprise", "__REALTIME_TIMESTAMP": "1"}
    with pytest.raises(GatewayCheckError):
        run(*entries, junk, save=saved, trial="t3")
    lines = [json.loads(line) for line in saved.read_text().splitlines()]
    assert [x["trial"] for x in lines] == ["t1", "t2", "t3"]
    assert lines[0]["entries"] == entries and lines[2]["entries"] == [*entries, junk]
    assert lines[0]["window"] == {
        "start": T0, "end": T0 + 100, "source": "transcript", "began": None,
    }  # fmt: skip
    assert lines[0]["own_pid"] == PID and lines[0]["slack"] == gateway.SLACK


def test_a_long_list_of_overlapping_lines_is_capped_in_the_detail() -> None:
    many = [req(T0 + 50, 1000, f"peer:10.0.0.{i}") for i in range(30)]
    result = run(own(T0 + 40), *many)
    assert result.other == 30 and len(result.detail) == gateway.MAX_DETAIL + 1
    assert result.detail[-1] == "... and 10 more"


def test_the_default_pid_is_this_process() -> None:
    import os

    mine = req(T0 + 40, 1000, f"ancestor:claude:{os.getpid()}")
    assert gateway.check(WINDOW, reader=reader(mine), status=statuses(status())).clean


# ---- the window of a trial ---------------------------------------------------------------------


def transcript(root: Path, *stamps_ms: int) -> str:
    root.mkdir(parents=True, exist_ok=True)
    events = [{"type": "step_start", "timestamp": ms} for ms in stamps_ms]
    (root / "transcript.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
    return str(root)


def test_the_window_is_the_run_bracket_widened_by_the_transcript(tmp_path: Path) -> None:
    art = transcript(tmp_path / "a", 1_000_000, 1_030_000, 1_090_000)
    record = {"artifact": art, "phases": {"exit_wait": 12.5}}
    # the bracket is inside the events: the first event comes late, after the first request ran
    window = gateway.trial_window(record, (900.0, 1095.0))
    assert window == Window(900.0, 1102.5, "transcript", 900.0)
    assert window.start < 1000.0  # not the first event
    # a bracket that does not reach the events is widened to them
    assert gateway.trial_window({"artifact": art}, (1010.0, 1020.0)) == Window(
        1000.0, 1090.0, "transcript", 1010.0
    )


def test_without_usable_transcript_timestamps_the_wall_clock_bracket_is_the_window(
    tmp_path: Path,
) -> None:
    assert gateway.trial_window({}, (5.0, 6.0)) == Window(5.0, 6.0, "bracket", 5.0)
    missing = {"artifact": str(tmp_path / "nowhere")}
    assert gateway.trial_window(missing, (5.0, 6.0)).source == "bracket"
    empty = {"artifact": transcript(tmp_path / "e")}
    assert gateway.trial_window(empty, (5.0, 6.0)).source == "bracket"


def test_check_trial_requires_an_own_request_only_for_a_transcript_window(tmp_path: Path) -> None:
    art = transcript(tmp_path / "a", int((T0 + 5) * 1000), int((T0 + 50) * 1000))
    other = req(T0 + 20, 1000, "peer:1.2.3.4")
    kw: dict[str, Any] = {"reader": reader(other), "status": statuses(status()), "own_pid": PID}
    with pytest.raises(GatewayCheckError, match="no gateway request of our own"):
        gateway.check_trial({"artifact": art}, (T0, T0 + 51), **kw)
    result = gateway.check_trial({}, (T0, T0 + 50), **kw)
    assert not result.clean


def test_a_peer_during_our_first_requests_queue_time_is_not_clean(tmp_path: Path) -> None:
    """The first event comes after our first request queued and ran: the window must not start
    there. Ours queued T0+10 to T0+40 behind a peer that ran T0+5 to T0+8."""
    art = transcript(tmp_path / "a", int((T0 + 45) * 1000), int((T0 + 50) * 1000))
    ours = req(T0 + 52, 10_000, f"ancestor:claude:{PID}", wait_ms=30_000)  # T0+12 to T0+52
    peer = req(T0 + 8, 3000, "ancestor:claude:111")  # T0+5 to T0+8, before the first event
    kw: dict[str, Any] = {"status": statuses(status()), "own_pid": PID}
    result = gateway.check_trial({"artifact": art}, (T0, T0 + 55), reader=reader(ours, peer), **kw)
    assert not result.clean and result.own == 1 and len(result.detail) == 1
    # the same journal against a window that began at the first event would have been clean
    late = Window(T0 + 45, T0 + 50, "transcript", began=T0)
    assert gateway.check(late, reader=reader(ours, peer), **kw).clean


def test_a_leftover_request_of_ours_from_before_the_run_began_counts_as_another_source() -> None:
    """All trials share the screen's pid: a killed trial's request still running into the next."""
    leftover = req(T0 + 20, 120_000, f"ancestor:claude:{PID}", wait_ms=0)  # T0-100 to T0+20
    window = Window(T0, T0 + 100, "transcript", began=T0)
    result = run(own(T0 + 40), leftover, window=window)
    assert not result.clean and (result.own, result.other) == (1, 1)
    assert result.detail[0].endswith("run_ms=120000 status=200")
    # without a request of the run's own, the leftover does not stand in for it
    with pytest.raises(GatewayCheckError, match="no gateway request of our own"):
        run(leftover, window=window)


def test_the_check_waits_for_the_gateway_to_go_idle_before_it_reads_the_journal(
    clock: Clock,
) -> None:
    order: list[str] = []
    docs = [status(in_flight=1), status(routine=2), status()]
    left = list(docs)

    def poll() -> dict[str, Any]:
        order.append(f"status@{clock.now}")
        return left.pop(0)

    def read(since: float) -> list[dict[str, Any]]:
        order.append(f"journal@{clock.now}")
        return [own(T0 + 40)]

    assert gateway.check(WINDOW, reader=read, status=poll, own_pid=PID).clean
    waited = 2 * gateway.POLL + gateway.SETTLE
    assert order == ["status@0.0", f"status@{gateway.POLL}", f"status@{2 * gateway.POLL}",
                     f"journal@{waited}"]  # fmt: skip


def test_a_gateway_that_is_never_idle_stops_the_check_without_reading_the_journal(
    clock: Clock,
) -> None:
    seen = reader(own(T0 + 40))
    with pytest.raises(GatewayCheckError, match="not idle after 600 s"):
        gateway.check(WINDOW, reader=seen, status=statuses(status(in_flight=1)), own_pid=PID)
    assert seen.seen == [] and clock.now >= gateway.IDLE_TIMEOUT


@pytest.mark.parametrize(
    "doc",
    [{}, {"hosts": {}}, {"hosts": {"workstation": {}}}, {"hosts": []},
     {"hosts": {"workstation": {"in_flight": "0", "queued": {}}}},
     {"hosts": {"workstation": {"in_flight": 0, "queued": {"routine": -1}}}},
     {"hosts": {"workstation": {"in_flight": True, "queued": {}}}}],
)  # fmt: skip
def test_a_status_page_of_another_shape_stops_the_check(doc: dict[str, Any]) -> None:
    with pytest.raises(GatewayCheckError, match="gateway status"):
        run(own(T0 + 40), status=statuses(doc))


def test_a_status_page_that_cannot_be_read_stops_the_check_before_the_journal() -> None:
    def broken() -> dict[str, Any]:
        raise GatewayCheckError("the gateway status page could not be read: boom")

    seen = reader(own(T0 + 40))
    with pytest.raises(GatewayCheckError, match="status page could not be read"):
        gateway.check(WINDOW, reader=seen, status=broken, own_pid=PID)
    assert seen.seen == []


def test_the_real_status_reader_uses_the_loopback_page_and_stops_on_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Resp:
        def __init__(self, body: bytes) -> None:
            self.body = body

        def read(self) -> bytes:
            return self.body

        def __enter__(self) -> Resp:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    urls: list[str] = []

    def answer(body: bytes) -> None:
        def fake(url: str, timeout: float) -> Resp:
            urls.append(url)
            return Resp(body)

        monkeypatch.setattr(urllib.request, "urlopen", fake)

    answer(json.dumps(status()).encode())
    assert gateway.gateway_status() == status() and urls == [
        "http://127.0.0.1:11434/pastore/status"
    ]
    answer(b"not json")
    with pytest.raises(GatewayCheckError, match="could not be read"):
        gateway.gateway_status()
    answer(b"[1]")
    with pytest.raises(GatewayCheckError, match="not a JSON object"):
        gateway.gateway_status()

    def refused(url: str, timeout: float) -> Resp:
        raise ConnectionRefusedError("down")

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    with pytest.raises(GatewayCheckError, match="could not be read"):
        gateway.gateway_status()


RESTART_LINES = [
    "gateway listening 0.0.0.0:11434 policy=/mnt/x/policy.yaml",
    "Stopping pastore-gateway.service - pastore gateway: the Ollama front door on :11434...",
    "Stopped pastore-gateway.service - pastore gateway: the Ollama front door on :11434.",
    "Started pastore-gateway.service - pastore gateway: the Ollama front door on :11434.",
]


@pytest.mark.parametrize("message", RESTART_LINES)
def test_a_gateway_restart_line_inside_the_window_is_not_clean(message: str) -> None:
    line = {"MESSAGE": message, "__REALTIME_TIMESTAMP": str(int((T0 + 50) * 1e6))}
    result = run(own(T0 + 40), line)
    assert not result.clean and result.detail == [f"{line['__REALTIME_TIMESTAMP']} {message}"]
    assert result.own == 1
    inside_slack = {**line, "__REALTIME_TIMESTAMP": str(int((T0 - 1.5) * 1e6))}
    assert not run(own(T0 + 40), inside_slack).clean
    for stamp in (T0 - 10, T0 + 150):  # outside the window and its slack: still parsed, not counted
        outside = {**line, "__REALTIME_TIMESTAMP": str(int(stamp * 1e6))}
        assert run(own(T0 + 40), outside).clean
    with pytest.raises(GatewayCheckError, match="__REALTIME_TIMESTAMP"):
        run(own(T0 + 40), {"MESSAGE": message})


BEGAN = Window(T0, T0 + 62, "transcript", began=T0)


@pytest.mark.parametrize("gap", [0.5, 1.0, 1.99])
def test_the_previous_trials_last_request_ending_just_before_the_run_began_is_clean(
    gap: float,
) -> None:
    previous = req(T0 - gap, 25_000, f"ancestor:claude:{PID}")  # ran T0-25-gap to T0-gap
    result = run(own(T0 + 30), previous, window=BEGAN)
    assert result.clean and (result.own, result.other) == (1, 0)
    # it is neither ours nor another's: it cannot stand in for a request of the run's own
    with pytest.raises(GatewayCheckError, match="no gateway request of our own"):
        run(previous, window=BEGAN)


def test_a_leftover_request_of_ours_spanning_the_runs_start_is_not_clean() -> None:
    spanning = req(T0 + 3, 10_000, f"ancestor:claude:{PID}")  # ran T0-7 to T0+3
    result = run(own(T0 + 30), spanning, window=BEGAN)
    assert not result.clean and (result.own, result.other) == (1, 1)
    # another source's request in the same slack is still another source's
    assert not run(own(T0 + 30), req(T0 - 1.0, 5000, "ancestor:claude:111"), window=BEGAN).clean


def starved(end: float, source: str) -> dict[str, Any]:
    msg = f"starved host=workstation level=routine source={source} waited_ms=601000"
    return {"MESSAGE": msg, "__REALTIME_TIMESTAMP": str(int(end * 1_000_000))}


def test_a_peers_starved_line_inside_the_window_is_not_clean_and_ours_or_a_stale_one_is_not() -> (
    None
):
    peer = starved(T0 + 50, "ancestor:claude:111")
    result = run(own(T0 + 40), peer)
    assert not result.clean and result.detail == [
        f"{peer['__REALTIME_TIMESTAMP']} {peer['MESSAGE']}"
    ]
    assert result.own == 1  # a starved line is not a request of ours
    assert run(own(T0 + 40), starved(T0 + 50, f"ancestor:claude:{PID}")).clean
    assert run(own(T0 + 40), starved(T0 - 10, "ancestor:claude:111")).clean
    assert run(own(T0 + 40), starved(T0 + 150, "ancestor:claude:111")).clean


# ---- the real reader ---------------------------------------------------------------------------


def fake_journalctl(monkeypatch: pytest.MonkeyPatch, out: str = "", rc: int = 0) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, rc, out, "boom")

    monkeypatch.setattr(subprocess, "run", fake)
    return calls


def test_the_real_reader_asks_for_the_units_user_journal_as_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = own(T0)
    calls = fake_journalctl(monkeypatch, json.dumps(entry) + "\n\n")
    assert gateway.journalctl(T0 - 2.5) == [entry]
    assert calls == [
        ["journalctl", "--user", "-u", "pastore-gateway.service", "-o", "json", "--no-pager",
         f"--since=@{int(T0 - 2.5)}"]
    ]  # fmt: skip


def test_the_real_reader_stops_on_a_failure_or_a_line_that_is_not_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_journalctl(monkeypatch, rc=1)
    with pytest.raises(GatewayCheckError, match="journalctl exited 1: boom"):
        gateway.journalctl(T0)
    fake_journalctl(monkeypatch, "-- No entries --\n")
    with pytest.raises(GatewayCheckError, match="not JSON"):
        gateway.journalctl(T0)
    fake_journalctl(monkeypatch, "[1]\n")
    with pytest.raises(GatewayCheckError, match="not an object"):
        gateway.journalctl(T0)

    def missing(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("journalctl")

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(GatewayCheckError, match="could not run"):
        gateway.journalctl(T0)

"""The clean-trial check: a trial is clean iff exactly one source ran on its host in its window.

All data is synthetic (invented pids and times). No test may reach journalctl: the argv test uses a
fake `subprocess.run`.
Depends on: bench.tuning.clean, pytest.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bench.tuning import clean
from bench.tuning.clean import CleanCheckError

T0 = 1_800_000_000_000  # ms; trial i's first event is at T0 + i * 100_000 + 10_000
STARTUP_MS = 4_000
MODEL = "m:7b-64k"
OWN = "ancestor:claude:111"
FOREIGN = "ancestor:opencode:222"


@pytest.fixture(autouse=True)
def no_journalctl(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a test reached journalctl")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)


def entry(end_ms: int, message: str, ident: str = "python") -> str:
    """One `journalctl -o json` line with the three fields we keep and noise we do not."""
    return json.dumps(
        {
            "__REALTIME_TIMESTAMP": str(end_ms * 1000),
            "MESSAGE": message,
            "SYSLOG_IDENTIFIER": ident,
            "_PID": "1",
            "_CMDLINE": "python -m gateway",
        }
    )


def request(
    end_ms: int,
    source: str = OWN,
    host: str = "workstation",
    run_ms: int = 5_000,
    wait_ms: int = 0,
    model: str = MODEL,
) -> str:
    msg = (
        f"request level=coding source={source} model={model} host={host}"
        f" wait_ms={wait_ms} run_ms={run_ms} status=200"
    )
    return entry(end_ms, msg)


def first(i: int) -> int:
    return T0 + i * 100_000 + 10_000


def last(i: int) -> int:
    return first(i) + 60_000


def win_start(i: int) -> int:
    return first(i) - STARTUP_MS - clean.MARGIN_MS


def win_end(i: int) -> int:
    return last(i) + clean.MARGIN_MS


def own_lines(trials: int = 2, source: str = OWN) -> list[str]:
    """Two requests of one source inside each trial's window."""
    return [request(first(i) + k, source) for i in range(trials) for k in (20_000, 40_000)]


def write_transcript(art: Path, start: int, end: int) -> None:
    events = [{"type": "step_start", "timestamp": start}, {"type": "step_finish", "timestamp": end}]
    (art / "transcript.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))


def make_results(root: Path, labels: list[str] | None = None, **fields: Any) -> Path:
    """A results file; each trial has an artifact with a timestamped transcript."""
    root.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    for i, label in enumerate(labels or ["Q0", "Q1"]):
        art = root / f"art{i}"
        art.mkdir()
        write_transcript(art, first(i), last(i))
        row = {"arm": "a", "label": label, "repeat": 0, "outcome": "completed", "model": MODEL}
        rows.append(
            {**row, "artifact": str(art), "phases": {"startup": STARTUP_MS / 1000}, **fields}
        )
    path = root / "results.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def run_check(tmp_path: Path, results: Path, lines: list[str]) -> clean.CleanReport:
    journal = tmp_path / "journal.jsonl"
    journal.write_text("\n".join(lines) + "\n")
    return clean.check(results, journal)


def overlaps(report: clean.CleanReport) -> list[tuple[str, str]]:
    return [(o.label, o.source) for o in report.overlaps]


def test_a_foreign_request_overlapping_a_trial_flags_that_trial_only(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    report = run_check(tmp_path, results, [*own_lines(), request(first(1) + 30_000, FOREIGN)])
    assert overlaps(report) == [("Q1", FOREIGN)]
    assert report.sources == (OWN, FOREIGN) and report.trials == 2
    assert clean.saved_unclean(results) == {("a", "Q1", 0)}


def test_one_source_per_window_is_clean_whichever_process_it_is(tmp_path: Path) -> None:
    results = make_results(tmp_path)  # a resumed run: trial 1 ran under another pid
    lines = [*own_lines(1), request(first(1) + 20_000, "ancestor:claude:333")]
    report = run_check(tmp_path, results, lines)
    assert report.overlaps == () and report.sources == (OWN, "ancestor:claude:333")


def test_a_foreign_request_outside_every_window_does_not_flag(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    before = request(win_start(0) - 1, FOREIGN)  # ended just before the first window
    after = request(win_end(1) + 1 + 5_000, FOREIGN)  # began just after the last
    gap = request(win_start(1) - 2_000, FOREIGN)  # in the gap between the windows
    assert run_check(tmp_path, results, [*own_lines(), before, after, gap]).overlaps == ()


def test_a_request_starting_inside_the_window_and_ending_after_it_flags(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    late = request(last(0) + 20_000, FOREIGN, run_ms=30_000)
    assert overlaps(run_check(tmp_path, results, [*own_lines(), late])) == [("Q0", FOREIGN)]


def test_a_request_that_began_before_the_window_and_ran_into_it_flags(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    early = request(first(0), FOREIGN, run_ms=60_000)
    assert overlaps(run_check(tmp_path, results, [*own_lines(), early])) == [("Q0", FOREIGN)]


@pytest.mark.parametrize(
    ("end_ms", "flagged"),
    [
        (win_start(0), True),  # the window opens at first - startup - margin, ends count
        (win_start(0) - 1, False),
        (first(0) - STARTUP_MS, True),  # the start-up gap is inside the window
        (first(0) - STARTUP_MS - 1, True),  # the margin is before that
    ],
)
def test_the_window_opens_at_the_trial_start_less_the_margin(
    tmp_path: Path, end_ms: int, flagged: bool
) -> None:
    results = make_results(tmp_path)
    foreign = request(end_ms, FOREIGN, run_ms=1)  # ended at the edge: its GPU span is 1 ms
    got = overlaps(run_check(tmp_path, results, [*own_lines(), foreign]))
    assert (got == [("Q0", FOREIGN)]) is flagged


@pytest.mark.parametrize(("start_ms", "flagged"), [(win_end(0), True), (win_end(0) + 1, False)])
def test_the_window_closes_at_the_last_event_plus_the_margin(
    tmp_path: Path, start_ms: int, flagged: bool
) -> None:
    results = make_results(tmp_path)
    foreign = request(start_ms + 100, FOREIGN, run_ms=100)  # began at the edge
    got = overlaps(run_check(tmp_path, results, [*own_lines(), foreign]))
    assert (got == [("Q0", FOREIGN)]) is flagged


def test_a_queued_wait_is_not_gpu_use(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    # waited through trial 0's window but ran only after it
    waited = request(win_end(0) + 1_000, FOREIGN, run_ms=500, wait_ms=60_000)
    assert run_check(tmp_path, results, [*own_lines(), waited]).overlaps == ()


def test_the_source_with_most_lines_is_not_flagged_and_a_tie_flags_both(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    one_each = [request(first(0) + 20_000), request(first(0) + 30_000, FOREIGN)]
    report = run_check(tmp_path, results, [*one_each, *own_lines(2)[2:]])
    assert sorted(overlaps(report)) == sorted([("Q0", OWN), ("Q0", FOREIGN)])
    heavy = [request(first(0) + k, FOREIGN) for k in (20_000, 30_000, 40_000)]
    report = run_check(tmp_path, results, [*heavy, request(first(0) + 25_000), *own_lines(2)[2:]])
    assert overlaps(report) == [("Q0", OWN)]  # the source with fewer lines is the foreign one
    assert report.overlaps[0].run_ms == 5_000 and report.overlaps[0].model == MODEL


def test_a_window_with_no_request_line_raises(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    with pytest.raises(CleanCheckError, match="no attributed gateway request"):
        run_check(tmp_path, results, own_lines(1))  # trial 1 read nothing
    assert not (tmp_path / "results.jsonl.clean.json").exists()


def test_a_request_on_another_host_does_not_count(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    elsewhere = [request(first(i) + 30_000, FOREIGN, host="executor") for i in range(2)]
    report = run_check(tmp_path, results, [*own_lines(), *elsewhere])
    assert report.overlaps == () and report.sources == (OWN, FOREIGN)
    lone = request(first(1) + 30_000, host="executor")  # the window's own host is then executor
    assert run_check(tmp_path, results, [*own_lines(1), lone]).overlaps == ()


def test_an_unparseable_gateway_line_raises(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    for bad in (
        entry(first(0), "request level=coding source=x"),  # a request missing its fields
        entry(first(0), "something new the gateway started to say"),
        entry(first(0), "<4>pastore gateway: a priority prefix journald would have stripped"),
        "not json at all",
        json.dumps({"MESSAGE": "no timestamp", "SYSLOG_IDENTIFIER": "python"}),
        json.dumps({"__REALTIME_TIMESTAMP": "1", "SYSLOG_IDENTIFIER": "python", "MESSAGE": [1]}),
    ):
        with pytest.raises(CleanCheckError):
            run_check(tmp_path, results, [*own_lines(), bad])


def test_systemd_lines_are_skipped_by_identifier() -> None:
    lines = [
        entry(T0, "Started pastore-gateway.service - pastore gateway", "systemd"),
        entry(T0, "pastore-gateway.service: Consumed 1min 2.0s CPU time", "systemd"),
        request(T0 + 1),
    ]
    assert [r.source for r in clean.parse_lines(lines)] == [OWN]


def test_the_other_gateway_line_forms_parse_and_are_no_overlap(tmp_path: Path) -> None:
    other = [
        entry(first(0) + 20_000, "starved host=workstation level=hearth source=x waited_ms=9"),
        entry(first(0) + 21_000, "refused route=/api/pull peer=172.17.0.2"),
        entry(first(0) + 22_000, "gateway listening 0.0.0.0:11434 policy=/p/policy.yaml"),
        entry(first(0) + 23_000, "pastore gateway: policy /p failed to load (x); started on /c"),
        entry(first(0) + 24_000, "pastore gateway: bad policy; last good copy /c: unreadable"),
    ]
    assert clean.parse_lines(other) == []
    results = make_results(tmp_path)
    assert run_check(tmp_path, results, [*own_lines(), *other]).overlaps == ()


def test_the_latest_row_of_a_retried_cell_is_the_one_checked(tmp_path: Path) -> None:
    results = make_results(tmp_path, ["Q0"])
    first_row = json.loads(results.read_text())
    art = tmp_path / "retry"
    art.mkdir()
    start = T0 + 500_000
    write_transcript(art, start, start + 9_000)
    with results.open("a") as handle:
        handle.write(json.dumps(first_row | {"artifact": str(art)}) + "\n")
    retry = [request(start + 3_000), request(start + 4_000)]
    old_attempt = request(first(0) + 30_000, FOREIGN)  # only the superseded row's window
    assert run_check(tmp_path, results, [*retry, old_attempt]).overlaps == ()
    assert (
        len(run_check(tmp_path, results, [*retry, request(start + 5_000, FOREIGN)]).overlaps) == 1
    )


def test_warmups_are_skipped(tmp_path: Path) -> None:
    results = make_results(tmp_path, ["warmup-1", "Q1"])
    report = run_check(tmp_path, results, own_lines(2)[2:])  # nothing read for the warm-up
    assert report.trials == 1
    only = make_results(tmp_path / "w", ["warmup-1", "warmup-2"])
    with pytest.raises(CleanCheckError, match="no trial"):
        run_check(tmp_path / "w", only, [])


def test_input_that_cannot_be_judged_raises_check_errors(tmp_path: Path) -> None:
    def results_of(name: str, text: str) -> Path:
        path = tmp_path / name
        path.write_text(text)
        return path

    row = {"arm": "a", "label": "Q", "repeat": 0, "outcome": "completed"}
    good = make_results(tmp_path / "g", ["Q0"])
    good_row = good.read_text()
    cases = {
        "gone": results_of("a.jsonl", json.dumps({**row, "artifact": "/no/such"}) + "\n"),
        "no artifact": results_of("b.jsonl", json.dumps(row) + "\n"),
        "partial row": results_of("c.jsonl", good_row + '{"arm": "a", "lab'),
        "no repeat": results_of("d.jsonl", json.dumps({"arm": "a", "label": "Q"}) + "\n"),
        "no results file": tmp_path / "missing.jsonl",
    }
    for path in cases.values():
        with pytest.raises(CleanCheckError):
            run_check(tmp_path, path, own_lines(1))


def test_a_transcript_without_timestamps_or_not_utf8_raises(tmp_path: Path) -> None:
    results = make_results(tmp_path, ["Q0"])
    transcript = tmp_path / "art0" / "transcript.jsonl"
    transcript.write_text('{"type": "text"}\n')
    with pytest.raises(CleanCheckError, match="timestamps"):
        run_check(tmp_path, results, own_lines(1))
    transcript.write_bytes(b"\xff\xfe\x00 not utf-8\n")
    with pytest.raises(CleanCheckError, match="transcript"):
        run_check(tmp_path, results, own_lines(1))


def test_a_scored_row_needs_its_startup_but_an_unscored_one_does_not(tmp_path: Path) -> None:
    scored = make_results(tmp_path / "s", ["Q0"], phases={})
    with pytest.raises(CleanCheckError, match="phases.startup"):
        run_check(tmp_path / "s", scored, own_lines(1))
    timeout = make_results(tmp_path / "t", ["Q0"], phases={}, outcome="timeout")
    assert run_check(tmp_path / "t", timeout, own_lines(1)).overlaps == ()


def test_a_missing_journal_file_raises(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    with pytest.raises(CleanCheckError, match="journal"):
        clean.check(results, tmp_path / "nope.jsonl")


class FakeJournalctl:
    """Stands in for `subprocess.run`: the oldest entry for `-n +1`, `lines` for a span."""

    def __init__(self, lines: list[str], oldest: int = T0 - 10_000_000, rc: int = 0) -> None:
        self.lines, self.oldest, self.rc, self.calls = lines, oldest, rc, []

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        out = [entry(self.oldest, "Started")] if "+1" in cmd else self.lines
        return subprocess.CompletedProcess(cmd, self.rc, "\n".join(out), "boom")


def test_the_journalctl_call_passes_seconds_and_reaches_past_the_last_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = make_results(tmp_path)
    late = request(win_end(1) + 600_000, FOREIGN, run_ms=650_000)  # ends long after the window
    fake = FakeJournalctl([*own_lines(), late])
    monkeypatch.setattr(subprocess, "run", fake)
    report = clean.check(results)
    base = ["journalctl", "--user", "-u", clean.UNIT, "-o", "json", "--no-pager"]
    assert fake.calls[0] == [*base, "-n", "+1"]
    since = win_start(0) // 1000
    until = (win_end(1) + clean.LOOKAHEAD_S * 1000) // 1000 + 1
    assert fake.calls[1] == [*base, "--since", f"@{since}", "--until", f"@{until}"]
    assert overlaps(report) == [("Q1", FOREIGN)]  # the request that ended after the last window


def test_the_journal_read_is_saved_before_parsing_with_the_fields_that_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = make_results(tmp_path)
    partial = json.dumps({"MESSAGE": "no timestamp", "SYSLOG_IDENTIFIER": "python", "_PID": "9"})
    monkeypatch.setattr(subprocess, "run", FakeJournalctl([*own_lines(), partial, "garbage"]))
    with pytest.raises(CleanCheckError):
        clean.check(results)
    path = tmp_path / "results.jsonl.journal.jsonl"
    *kept, last_line = path.read_text().splitlines()
    saved = [json.loads(x) for x in kept]
    assert len(saved) == 5 and saved[-1] == {
        "MESSAGE": "no timestamp",
        "SYSLOG_IDENTIFIER": "python",
    }
    assert all(set(x) <= set(clean.KEPT) for x in saved)
    assert set(saved[0]) == set(clean.KEPT)
    assert last_line == "garbage"  # a line that isn't JSON is kept as it is
    with pytest.raises(CleanCheckError):  # so a re-read of the copy stops as the fresh read did
        clean.check(results, path)


def test_a_saved_journal_can_be_read_again_for_the_same_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = make_results(tmp_path)
    monkeypatch.setattr(
        subprocess, "run", FakeJournalctl([*own_lines(), request(first(0) + 30_000, FOREIGN)])
    )
    report = clean.check(results)
    monkeypatch.undo()  # back to the autouse refusal: a re-read never calls journalctl
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("journalctl called"))
    assert clean.check(results, tmp_path / "results.jsonl.journal.jsonl") == report


def test_a_journal_that_starts_after_the_first_window_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = make_results(tmp_path)
    monkeypatch.setattr(subprocess, "run", FakeJournalctl(own_lines(), oldest=win_start(0) + 1))
    with pytest.raises(CleanCheckError, match="starts after"):
        clean.check(results)
    monkeypatch.setattr(subprocess, "run", FakeJournalctl(own_lines(), oldest=win_start(0)))
    assert clean.check(results).overlaps == ()  # reaching exactly the window start is enough
    monkeypatch.setattr(subprocess, "run", FakeJournalctl([], oldest=0))
    monkeypatch.setattr(clean, "_oldest_ms", lambda: None)  # a unit with no entry at all
    with pytest.raises(CleanCheckError, match="starts after"):
        clean.check(results)


def test_a_failing_journalctl_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", FakeJournalctl([], rc=1))
    with pytest.raises(CleanCheckError, match="journalctl failed"):
        clean.check(make_results(tmp_path))


def test_saved_unclean_needs_a_report_that_matches_the_results(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    with pytest.raises(CleanCheckError, match="no saved clean check"):
        clean.saved_unclean(results)
    run_check(tmp_path, results, [*own_lines(), request(first(0) + 5_000, FOREIGN)])
    assert clean.saved_unclean(results) == {("a", "Q0", 0)}
    row = json.loads(results.read_text().splitlines()[0])
    with results.open("a") as handle:  # a cell rerun since the check
        handle.write(json.dumps({**row, "artifact": str(tmp_path / "art1")}) + "\n")
    with pytest.raises(CleanCheckError, match="stale"):
        clean.saved_unclean(results)
    results.write_text(results.read_text().splitlines()[0] + "\n")  # a file that shrank
    with pytest.raises(CleanCheckError, match="stale"):
        clean.saved_unclean(results)


def test_a_new_check_replaces_the_report_and_a_failed_one_leaves_none(tmp_path: Path) -> None:
    results = make_results(tmp_path)
    run_check(tmp_path, results, own_lines())
    report_path = tmp_path / "results.jsonl.clean.json"
    assert report_path.exists()
    with pytest.raises(CleanCheckError):
        run_check(tmp_path, results, ["garbage"])
    assert not report_path.exists()
    with pytest.raises(CleanCheckError, match="no saved"):
        clean.saved_unclean(results)


def test_main_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    results = make_results(tmp_path)
    journal = tmp_path / "j.jsonl"
    journal.write_text("\n".join(own_lines()) + "\n")
    assert clean.main([str(results), "--journal", str(journal)]) == 0
    foreign = request(first(0) + 9_000, FOREIGN)
    journal.write_text("\n".join([*own_lines(), foreign]) + "\n")
    assert clean.main([str(results), "--journal", str(journal)]) == 1
    assert "OVERLAP a Q0 #0" in capsys.readouterr().out
    journal.write_text("garbage\n")
    assert clean.main([str(results), "--journal", str(journal)]) == 2
    assert "clean check stopped" in capsys.readouterr().err
    assert clean.main([str(tmp_path / "missing.jsonl"), "--journal", str(journal)]) == 2


def test_the_host_is_where_the_trials_own_model_ran_not_where_most_lines_are(
    tmp_path: Path,
) -> None:
    results = make_results(tmp_path, ["Q0"])
    busy = [
        request(first(0) + k, "peer:10.0.0.9", host="executor", model="x:1b") for k in (1, 2, 3)
    ]
    on_x = [*own_lines(1), request(first(0) + 30_000, FOREIGN)]
    assert overlaps(run_check(tmp_path, results, [*on_x, *busy])) == [("Q0", FOREIGN)]
    unattributed = [request(first(0) + k, FOREIGN, host="-") for k in (1, 2, 3)]  # failed early
    assert overlaps(run_check(tmp_path, results, [*on_x, *unattributed])) == [("Q0", FOREIGN)]


def test_a_window_with_no_attributed_line_of_the_rows_model_raises(tmp_path: Path) -> None:
    results = make_results(tmp_path, ["Q0"])
    only_foreign = [request(first(0) + 30_000, FOREIGN, model="x:1b")]
    with pytest.raises(CleanCheckError, match="no attributed gateway request"):
        run_check(tmp_path, results, only_foreign)
    unattributed = [request(first(0) + 30_000, OWN, host="-")]
    with pytest.raises(CleanCheckError, match="no attributed gateway request"):
        run_check(tmp_path, results, unattributed)


def test_a_killed_trials_window_runs_on_by_its_recorded_exit_wait(tmp_path: Path) -> None:
    phases = {"startup": STARTUP_MS / 1000, "exit_wait": 200.0}
    results = make_results(tmp_path, ["Q0"], phases=phases, outcome="timeout")
    # a foreign request from last + 5 s for 190 s: it blocked the queued request of the trial
    blocker = request(last(0) + 195_000, FOREIGN, run_ms=190_000)
    lines = [*own_lines(1), blocker]
    assert overlaps(run_check(tmp_path, results, lines)) == [("Q0", FOREIGN)]
    late = request(last(0) + 200_000 + clean.MARGIN_MS + 1 + 10, FOREIGN, run_ms=10)
    assert run_check(tmp_path, results, [*own_lines(1), late]).overlaps == ()  # past the new end
    bare = make_results(tmp_path / "b", ["Q0"], phases={}, outcome="timeout")  # nothing recorded
    assert run_check(tmp_path / "b", bare, lines).overlaps == ()


HEARTH = "cgroup:hearth"


def test_a_hearth_job_on_another_host_using_the_model_hides_no_foreign_source(
    tmp_path: Path,
) -> None:
    results = make_results(tmp_path, ["Q0"])
    own = own_lines(1)
    foreign = request(first(0) + 30_000, FOREIGN, model="x:1b")
    # A: the other host has more lines of the model than the trial's host has
    hearth3 = [request(first(0) + k, HEARTH, host="executor") for k in (1_000, 2_000, 3_000)]
    assert overlaps(run_check(tmp_path, results, [*own, foreign, *hearth3])) == [("Q0", FOREIGN)]
    # B: the other host's name sorts first and it has one line of the model
    one = [request(first(0) + 20_000, OWN), request(first(0) + 30_000, FOREIGN)]
    hearth1 = [request(first(0) + 1_000, HEARTH, host="executor")]
    got = overlaps(run_check(tmp_path, results, [*one, *hearth1]))
    assert sorted(got) == sorted([("Q0", OWN), ("Q0", FOREIGN)])  # a tie on the trial's host
    # a host with lines of the model and one source is clean
    assert run_check(tmp_path, results, [*own, *hearth3]).overlaps == ()


def test_the_rows_model_is_matched_as_the_gateway_journals_it(tmp_path: Path) -> None:
    for name, token in (
        ("m:7b q4!", "m:7b_q4_"),
        ("a" * 60 + ":" + "b" * 70, ("a" * 60 + ":" + "b" * 70)[:100]),
    ):
        root = tmp_path / token[:8]
        results = make_results(root, ["Q0"], model=name)
        lines = [request(first(0) + k, OWN, model=token) for k in (20_000, 40_000)]
        lines.append(request(first(0) + 30_000, FOREIGN, model=token))
        assert overlaps(run_check(root, results, lines)) == [("Q0", FOREIGN)]


@pytest.mark.parametrize(
    ("phase", "end_ms", "run_ms"),
    [
        ("exit_wait", last(0) + clean.MARGIN_MS + 100, 100),  # began at the window's end
        ("startup", first(0) - clean.MARGIN_MS // 2, 100),  # ended inside the margin before it
    ],
)
def test_a_negative_recorded_phase_does_not_shrink_the_window(
    tmp_path: Path, phase: str, end_ms: int, run_ms: int
) -> None:
    phases = {"startup": STARTUP_MS / 1000, "exit_wait": 0.0} | {phase: -5.0}
    results = make_results(tmp_path, ["Q0"], phases=phases)
    foreign = request(end_ms, FOREIGN, run_ms=run_ms)
    assert overlaps(run_check(tmp_path, results, [*own_lines(1), foreign])) == [("Q0", FOREIGN)]

"""Overflow flag: overflows are flagged; clean trials and compaction are not (synthetic data)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from bench.tuning import overflow
from bench.tuning.overflow import Step

Row = tuple[str, int, int | None]  # (tools hash, body_len, step input tokens; None: no step)
CLEAN = overflow.OverflowFlag(False, "")


def _artifact(
    root: Path,
    rows: Sequence[Row],
    failed: Sequence[tuple[float, int]] = (),
    tool: float = 0.5,
    reverse: bool = False,
    every: float = 10.0,
    total: float = 2.0,
    title: tuple[float, float] = (1.0, 1.0),
    open_step: bool = False,
) -> Path:
    """An artifact dir: a title request (end, seconds) and one request of `total` seconds per row,
    every `every` s; a row with an input has a step starting mid-request and finishing `tool`
    seconds after it; `failed` are status 500; `open_step` adds a step_start with no finish."""
    root.mkdir(parents=True)
    trace: list[dict[str, object]] = [
        {"t": title[0], "total_s": title[1], "status": 200, "body_len": 3000, "tools": "none"}
    ]
    events: list[dict[str, object]] = []
    for n, (tools, body, tokens) in enumerate(rows):
        began = every * (n + 1)
        trace.append(
            {"t": began + total, "total_s": total, "status": 200, "body_len": body, "tools": tools}
        )
        if tokens is not None:
            events.append({"type": "step_start", "timestamp": int((began + total / 2) * 1000)})
            finish = {"type": "step_finish", "timestamp": int((began + total + tool) * 1000)}
            events.append({**finish, "part": {"tokens": {"input": tokens}}})
    if open_step:
        events.append({"type": "step_start", "timestamp": 999000})
    trace += [{"t": t, "total_s": 1.0, "status": 500, "body_len": b} for t, b in failed]
    trace.sort(key=lambda r: float(str(r["t"])), reverse=reverse)
    (root / "ollama_trace.jsonl").write_text("".join(json.dumps(r) + "\n" for r in trace))
    (root / "transcript.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    return root


def _main(bodies: Sequence[int], inputs: Sequence[int]) -> list[Row]:
    """Rows of the main agent only."""
    return [("main", b, i) for b, i in zip(bodies, inputs, strict=True)]


def test_input_falling_while_the_body_grows_is_an_overflow(tmp_path: Path) -> None:
    rows = _main([23000, 120000, 200000, 240000], [6000, 33000, 56000, 45000])
    result = overflow.flag(_artifact(tmp_path / "a", rows), "x-64k")
    assert result == overflow.OverflowFlag(True, "step 3: body +40000 bytes, input -11000 tokens")


def test_a_small_growth_with_a_fall_is_an_overflow(tmp_path: Path) -> None:
    rows = _main([22980, 31163, 32560], [5926, 8086, 6553])
    result = overflow.flag(_artifact(tmp_path / "a", rows), "x-8k")
    assert result == overflow.OverflowFlag(True, "step 2: body +1397 bytes, input -1533 tokens")


@pytest.mark.parametrize(("body", "flagged"), [(24500, False), (24700, True)])
def test_a_fall_counts_only_near_the_context(tmp_path: Path, body: int, flagged: bool) -> None:
    rows = _main([20000, body], [5500, 5400])  # 8k: three quarters of 4 bytes a token is 24,576
    assert overflow.flag(_artifact(tmp_path / "a", rows), "x-8k").overflowed is flagged


def test_a_short_trial_whose_input_rises_far_too_little_is_an_overflow(tmp_path: Path) -> None:
    rows = _main([17000, 32000], [6000, 6500])  # 6,000 + 15,000 / 6 = 8,500 tokens, over 8,192
    result = overflow.flag(_artifact(tmp_path / "a", rows), "x-8k")
    assert result == overflow.OverflowFlag(True, "step 1: body +15000 bytes, input +500 tokens")


def test_matching_tokens_are_clean(tmp_path: Path) -> None:
    rows = _main([17000, 28000], [5000, 8000])
    assert overflow.flag(_artifact(tmp_path / "a", rows), "x-8k") == CLEAN


@pytest.mark.parametrize(
    ("model", "before", "after", "tokens"),
    [("x-32k", 95000, 97932, (26375, 26405)), ("x-8k", 26000, 30421, (6460, 6600))],
)
def test_small_rises_far_from_the_context_are_clean(
    tmp_path: Path, model: str, before: int, after: int, tokens: tuple[int, int]
) -> None:
    """Real clean gemma steps: +2,932 bytes for +30 tokens, +4,421 bytes for +140."""
    rows = _main([before, after], tokens)
    assert overflow.flag(_artifact(tmp_path / "a", rows), model) == CLEAN


def test_the_rise_ratio_is_six_bytes_per_token(tmp_path: Path) -> None:
    bodies = [23000, 216000, 240000]
    clean = _artifact(tmp_path / "a", _main(bodies, [6000, 60000, 64800]), reverse=True)
    assert overflow.flag(clean, "x-64k") == CLEAN  # +24,000 bytes for +4,800: 5.0 a token
    flagged = _artifact(tmp_path / "b", _main(bodies, [6000, 62000, 65500]))
    assert overflow.flag(flagged, "x-64k").overflowed  # +24,000 for +3,500: 6.9 a token


@pytest.mark.parametrize(("body", "flagged"), [(23999, False), (24000, True)])
def test_a_rise_is_judged_from_two_thousand_bytes(tmp_path: Path, body: int, flagged: bool) -> None:
    rows = _main([22000, body], [8100, 8100])
    assert overflow.flag(_artifact(tmp_path / "a", rows), "x-8k").overflowed is flagged


@pytest.mark.parametrize(("before", "flagged"), [(7191, False), (7192, True)])
def test_a_rise_must_reach_the_context_at_the_projection_rate(
    tmp_path: Path, before: int, flagged: bool
) -> None:
    rows = _main([22000, 25600], [before, before + 100])  # 7,192 + 3,600 / 3.6 is 8,192 exactly
    assert overflow.flag(_artifact(tmp_path / "a", rows), "x-8k").overflowed is flagged


def test_real_density_rises_that_the_old_projection_missed_are_flagged(tmp_path: Path) -> None:
    rows = _main([23021, 32000], [5937, 6553])  # +8,979 bytes for +616 tokens; 8,431 over 8,192
    result = overflow.flag(_artifact(tmp_path / "a", rows), "x-8k")
    assert result == overflow.OverflowFlag(True, "step 1: body +8979 bytes, input +616 tokens")
    short = _main([23021, 30021], [5937, 6437])  # 5,937 + 7,000 / 3.6 is 7,881, under 8,192
    assert overflow.flag(_artifact(tmp_path / "b", short), "x-8k") == CLEAN


def test_a_body_that_shrank_near_the_context_is_not_a_fall(tmp_path: Path) -> None:
    rows = _main([200000, 199000], [60000, 59000])
    assert overflow.flag(_artifact(tmp_path / "a", rows), "x-64k") == CLEAN


def test_a_request_body_too_long_to_fit_is_an_overflow(tmp_path: Path) -> None:
    rows = _main([23000, 38465], [5994, 6500])
    result = overflow.flag(_artifact(tmp_path / "a", rows), "x-8k")
    assert result == overflow.OverflowFlag(True, "request 2: body 38465 > 32768 bytes")


def test_the_trace_is_read_in_time_order_and_failed_requests_are_ignored(tmp_path: Path) -> None:
    rows = _main([23000, 38465], [5994, 6500])
    art = _artifact(tmp_path / "a", rows, reverse=True)
    assert overflow.flag(art, "x-8k").reason == "request 2: body 38465 > 32768 bytes"
    clean = _artifact(tmp_path / "b", _main([23000], [5994]), failed=[(10.2, 99999)])
    assert overflow.flag(clean, "x-8k") == CLEAN


def test_a_clean_trial_passes_with_a_subagent_request_among_the_steps(tmp_path: Path) -> None:
    rows: list[Row] = [("main", 23000, 6000), ("sub", 50000, None), ("main", 60000, 16000)]
    assert overflow.flag(_artifact(tmp_path / "a", rows), "x-64k") == CLEAN


@pytest.mark.parametrize(("model", "last"), [("x-64k", 42862), ("x-32k", 32014)])
def test_compaction_is_not_an_overflow(tmp_path: Path, model: str, last: int) -> None:
    """The input sizes of a real compaction (its own step and request, with another tool set)."""
    before = [13698, 30873, 32014, 42862][: 3 if last == 32014 else 4]
    after = [14596, 15119, 28249, 31531, 31807]
    rows: list[Row] = [("main", round(i * 3.8), i) for i in before]
    rows.append(("compact", round(before[-1] * 3.8) + 3000, 6090))
    rows += [("main", round(i * 3.8), i) for i in after]
    assert overflow.flag(_artifact(tmp_path / "a", rows), model) == CLEAN


def test_a_step_with_no_reported_input_is_skipped(tmp_path: Path) -> None:
    rows = _main([23000, 200000, 210000], [6000, 0, 58000])  # compared as if the 0 were a fall
    assert overflow.flag(_artifact(tmp_path / "a", rows), "x-64k") == CLEAN


def test_no_reported_input_at_all_raises_unless_the_body_is_too_long(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no step reported"):
        overflow.flag(_artifact(tmp_path / "a", _main([23000, 24000], [0, 0])), "x-64k")
    art = _artifact(tmp_path / "b", _main([23000, 38465], [0, 0]))
    assert overflow.flag(art, "x-8k").overflowed


def test_the_tag_sets_the_context(tmp_path: Path) -> None:
    art = _artifact(tmp_path / "a", _main([17000, 32000], [6000, 6500]))
    assert overflow.flag(art, "x-8k").overflowed
    assert not overflow.flag(art, "x-64k").overflowed


def test_a_missing_trace_or_transcript_raises(tmp_path: Path) -> None:
    art = _artifact(tmp_path / "a", _main([23000], [6000]))
    (art / "ollama_trace.jsonl").unlink()
    with pytest.raises(ValueError, match="ollama_trace"):
        overflow.flag(art, "x-64k")
    art = _artifact(tmp_path / "b", _main([23000], [6000]))
    (art / "transcript.jsonl").unlink()
    with pytest.raises(ValueError, match="transcript"):
        overflow.flag(art, "x-64k")


def test_a_slow_tool_neither_blocks_the_pairing_nor_hides_a_fall(tmp_path: Path) -> None:
    rows = _main([22980, 31163, 32560], [5926, 8086, 6553])
    art = _artifact(tmp_path / "a", rows, tool=60.0)  # each step_finish a minute after its request
    result = overflow.flag(art, "x-8k")
    assert result == overflow.OverflowFlag(True, "step 2: body +1397 bytes, input -1533 tokens")


@pytest.mark.parametrize(("start", "pairs"), [(12.09, True), (12.11, False)])
def test_a_step_start_must_be_in_its_requests_span_within_a_tick(
    tmp_path: Path, start: float, pairs: bool
) -> None:
    art = _artifact(tmp_path / "a", _main([23000], [6000]))  # its request spans [10, 12]
    (art / "transcript.jsonl").write_text(
        f'{{"type": "step_start", "timestamp": {int(start * 1000)}}}\n'
        '{"type": "step_finish", "timestamp": 14000, "part": {"tokens": {"input": 6000}}}\n'
    )
    if pairs:
        assert overflow.flag(art, "x-64k") == CLEAN
    else:
        with pytest.raises(ValueError, match="cannot pair"):
            overflow.flag(art, "x-64k")


def _spans(root: Path, requests: Sequence[tuple[float, float, int]], steps: Sequence[Step]) -> Path:
    """An artifact of main requests (end, seconds, body) and steps (start, finish, input)."""
    root.mkdir()
    trace = [
        {"t": t, "total_s": s, "status": 200, "body_len": b, "tools": "main"}
        for t, s, b in requests
    ]
    events: list[dict[str, object]] = []
    for start, finish, tokens in steps:
        events.append({"type": "step_start", "timestamp": int(start * 1000)})
        part = {"tokens": {"input": tokens}}
        events.append({"type": "step_finish", "timestamp": int(finish * 1000), "part": part})
    (root / "ollama_trace.jsonl").write_text("".join(json.dumps(r) + "\n" for r in trace))
    (root / "transcript.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    return root


def test_each_request_serves_one_step(tmp_path: Path) -> None:
    """Request A ends at 10.5, B begins at 10.55, and step 2 starts at 10.52, 0.02 s after A."""
    requests = [(10.5, 0.5, 20000), (12.0, 1.45, 30000)]
    art = _spans(tmp_path / "a", requests, [(10.3, 10.6, 6000), (10.52, 12.1, 5900)])
    result = overflow.flag(art, "x-8k")  # B is step 2's: 30,000 bytes near the context, input fell
    assert result == overflow.OverflowFlag(True, "step 1: body +10000 bytes, input -100 tokens")


def test_the_request_whose_span_is_closest_to_the_start_is_the_steps(tmp_path: Path) -> None:
    """Step 1 starts inside A and 0.09 s before B, which ends later: B is step 2's."""
    requests = [(10.5, 0.5, 20000), (12.0, 1.45, 30000)]
    art = _spans(tmp_path / "a", requests, [(10.46, 12.1, 6000), (11.0, 12.2, 8000)])
    assert overflow.flag(art, "x-64k") == CLEAN


def test_a_title_request_overlapping_the_first_step_is_not_its_request(tmp_path: Path) -> None:
    rows: list[Row] = [("main", 23000, 6000), ("main", 30000, 8000)]
    art = _artifact(tmp_path / "a", rows, every=20.0, total=14.0, title=(30.0, 25.0))
    assert (
        overflow.flag(art, "x-64k") == CLEAN
    )  # the title [5, 30] and step 0's request [20, 34] both hold its start, 27
    late = _artifact(tmp_path / "b", rows, every=20.0, total=4.0, title=(30.0, 25.0))
    assert overflow.flag(late, "x-64k") == CLEAN  # a title [5, 30] ends after step 0 [22, 24.5]


def test_a_request_of_the_main_tool_set_with_no_step_raises(tmp_path: Path) -> None:
    rows: list[Row] = [("main", 23000, 6000), ("main", 200000, 56000), ("main", 240000, None)]
    with pytest.raises(ValueError, match="no step"):
        overflow.flag(_artifact(tmp_path / "a", rows), "x-64k")


def test_a_step_that_never_finished_raises(tmp_path: Path) -> None:
    art = _artifact(tmp_path / "a", _main([23000], [6000]), open_step=True)
    with pytest.raises(ValueError, match="2 step_start, 1 step_finish"):
        overflow.flag(art, "x-64k")


def test_a_trial_with_no_steps_or_two_equal_tool_sets_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no step_finish"):
        overflow.flag(_artifact(tmp_path / "c", []), "x-64k")
    two: list[Row] = [("a", 23000, 6000), ("b", 24000, 6100)]
    with pytest.raises(ValueError, match="cannot tell"):
        overflow.flag(_artifact(tmp_path / "d", two), "x-64k")


def test_main_lists_the_flagged_trials_of_the_latest_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = _artifact(tmp_path / "bad", _main([17000, 32000], [6000, 6500]))
    good = _artifact(tmp_path / "good", _main([17000, 28000], [5000, 8000]))
    gone = _artifact(tmp_path / "gone", _main([20000], [5500]))
    (gone / "ollama_trace.jsonl").unlink()
    one = {"arm": "baseline", "model": "x-8k", "repeat": 1}  # an experiments row: the arm is not
    rows = [
        {**one, "label": "q1", "artifact": str(good)},
        {**one, "label": "q1", "artifact": str(bad)},  # latest row stands
        {**one, "label": "q2", "artifact": str(good)},
        {**one, "label": "q3", "artifact": str(gone)},
        {**one, "label": "warmup-1", "artifact": str(bad)},
        {**one, "label": "q4"},
        {"arm": "x-64k", "label": "q5", "repeat": 1, "artifact": str(bad)},  # no model: the arm
        {"arm": "baseline", "label": "q6", "repeat": 1, "artifact": str(bad)},  # default 32k
    ]
    results = tmp_path / "results.jsonl"
    results.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert overflow.main([str(results)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("overflow x-8k q1 1: step 1")
    assert out[1].startswith("unreadable x-8k q3 1")
    assert out[-1] == "1 of 5 trials overflowed, 1 unreadable"

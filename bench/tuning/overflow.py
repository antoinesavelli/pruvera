"""Whether a trial's context overflowed: Ollama dropped the oldest messages to fit `num_ctx`.

The request body (`ollama_trace.jsonl` `body_len`) keeps growing as the agent reads, but the prompt
tokens the server reports (`step_finish` input) stop following it: they fall or rise far too little.
Compaction shrinks body and tokens together, so it never trips this. Two signals:
 - a request body longer than `BYTES_PER_TOKEN` per context token cannot have fit at all;
 - a step of the main agent whose body grew while the input fell, near the context, or whose body
   grew by `GROWTH` bytes or more while the input rose by under `1 / MAX_BYTES_PER_TOKEN` of that,
   even though that growth, at `PROJECTION_BYTES_PER_TOKEN`, would pass the context.
A step is its `step_start` and `step_finish`; its request is the untaken one whose span (`t` is the
end, so it began `total_s` earlier) holds the start and ends before the step does, however long the
step's tools ran. The tools hash paired to most steps is the main agent's; a compaction step, with
its own request and tool set, and the title and subagent requests never enter the comparison. A
trial whose steps cannot be paired, that has a request of the main tool set with no step, or with
no step input to compare, raises `ValueError`.
Depends on: bench.{jsonl,layout}, bench.research.open_screen (context of a tag, its constants).
Run `python3 -m bench.tuning.overflow <results.jsonl>` to list the flagged trials of a results file.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bench import layout
from bench.jsonl import read_jsonl
from bench.research import open_screen

GROWTH = 2000  # bytes; 488 clean rises of 2000+ bytes vs a prior step: m5-64k, m5-final, m9/dev
MAX_BYTES_PER_TOKEN = 6.0  # 19 clean rises near the context top at 4.74; 12 cut ones start at 7.98
# Typical density. 425 trials re-run at tags 8k to 48k (8k steps), inputs above the tag set to 80%
# of it: 343 cuts. At 6.0, 4.0, 3.6, 3.3, 3.0 the rise and fall rules alone miss 74, 20, 11, 9, 4;
# with the too-long-body signal as well, 16, 14, 8, 6, 2.
PROJECTION_BYTES_PER_TOKEN = 3.6
TICK = 0.1  # seconds; a step_start fell at most 0.089 outside its request's span: 34,307 steps
Step = tuple[float, float, int]  # a step's start and finish seconds, and its input tokens


@dataclass(frozen=True)
class OverflowFlag:
    """Whether a trial overflowed; `reason` is empty, else the signal and step, numbers only."""

    overflowed: bool
    reason: str


def _input(event: dict[str, Any]) -> int:
    """The prompt tokens a `step_finish` reports: 0 where the server reported none."""
    value = ((event.get("part") or {}).get("tokens") or {}).get("input")
    return value if isinstance(value, int) and value > 0 else 0


def _events(transcript: Path) -> list[dict[str, Any]]:
    """The step_start and step_finish events, each with a timestamp."""
    kinds = ("step_start", "step_finish")
    events = [e for e in read_jsonl(transcript, skip_bad=True) if e.get("type") in kinds]
    if not all(isinstance(e.get("timestamp"), int | float) for e in events):
        raise ValueError(f"{transcript}: a step event has no timestamp")
    return events


def peak_input(transcript: Path) -> int:
    """The largest prompt, in tokens, the server reported for any step of a trial (0 if none)."""
    return max((_input(e) for e in _events(transcript)), default=0)


def _steps(transcript: Path) -> list[Step]:
    """Each step's start and finish seconds and input tokens."""
    events = _events(transcript)
    starts = [e["timestamp"] / 1000 for e in events if e["type"] == "step_start"]
    done = [e for e in events if e["type"] == "step_finish"]
    if len(starts) != len(done):
        raise ValueError(f"{transcript}: {len(starts)} step_start, {len(done)} step_finish")
    return [(a, e["timestamp"] / 1000, _input(e)) for a, e in zip(starts, done, strict=True)]


def _requests(trace: Path) -> list[dict[str, Any]]:
    """The trace's answered requests in time order (`t` is when one ended, after `total_s`)."""
    rows = [r for r in read_jsonl(trace, skip_bad=True) if r.get("status") == 200]
    for key in ("body_len", "t", "total_s"):
        if not all(isinstance(r.get(key), int | float) for r in rows):
            raise ValueError(f"{trace}: a request row has no {key}")
    return sorted(rows, key=lambda r: r["t"])


def _gap(request: dict[str, Any], step: Step) -> float:
    """Seconds the step's start lies outside the request's span; infinite if it ended after it."""
    began, ended = request["t"] - request["total_s"], request["t"]
    if ended > step[1] + TICK:
        return float("inf")
    return float(max(0.0, began - step[0], step[0] - ended))


def _pair(requests: list[dict[str, Any]], steps: list[Step]) -> list[dict[str, Any]]:
    """The request of each step: of those untaken whose span holds its start (within `TICK`), the
    closest to it, then the last to end."""
    free = list(range(len(requests)))
    paired: list[dict[str, Any]] = []
    for n, step in enumerate(steps):
        gaps = {i: _gap(requests[i], step) for i in free}
        held = [i for i in free if gaps[i] <= TICK]
        if not held:
            raise ValueError(f"step {n} has no request holding its start: cannot pair")
        best = min(held, key=lambda i: (gaps[i], -requests[i]["t"]))
        free.remove(best)
        paired.append(requests[best])
    return paired


def _main_tools(requests: list[dict[str, Any]], paired: list[dict[str, Any]]) -> object:
    """The tools hash paired to the most steps: the main agent's. A tie cannot be told, and a
    request of the main agent with no step means a step was lost, so neither can be judged."""
    counts = Counter(r.get("tools") for r in paired).most_common(2)
    if len(counts) > 1 and counts[0][1] == counts[1][1]:
        raise ValueError(f"{counts[0][1]} steps each for two tool sets: cannot tell the main one")
    unused = sum(r.get("tools") == counts[0][0] for r in requests) - counts[0][1]
    if unused:
        raise ValueError(f"{unused} requests of the main tool set have no step: cannot pair")
    return counts[0][0]


def _cut(body: int, grew: int, tokens: int, rose: int, ctx: int) -> bool:
    """Whether a step's input fell, or rose too little, for the body that grew."""
    if rose < 0:
        return grew > 0 and body > open_screen.FILL * open_screen.BYTES_PER_TOKEN * ctx
    return (
        grew >= GROWTH
        and grew > MAX_BYTES_PER_TOKEN * rose
        and tokens - rose + grew / PROJECTION_BYTES_PER_TOKEN >= ctx
    )


def _too_long(requests: list[dict[str, Any]], ctx: int) -> str:
    """The reason of the first request whose body cannot have fit the context, else ''."""
    fit = open_screen.BYTES_PER_TOKEN * ctx
    for n, request in enumerate(requests):
        if request["body_len"] > fit:
            return f"request {n}: body {request['body_len']} > {fit} bytes"
    return ""


def _first_cut(requests: list[dict[str, Any]], steps: list[Step], ctx: int) -> str:
    """The reason of the main agent's first cut step, else '' (`ValueError` if none compared)."""
    paired = _pair(requests, steps)
    main = _main_tools(requests, paired)
    before_body = before_tokens = compared = 0
    for n, (request, (_, _, seen)) in enumerate(zip(paired, steps, strict=True)):
        if not seen or request.get("tools") != main:
            continue
        body = request["body_len"]
        grew, rose = body - before_body, seen - before_tokens
        if _cut(body, grew, seen, rose, ctx):
            return f"step {n}: body {grew:+d} bytes, input {rose:+d} tokens"
        before_body, before_tokens, compared = body, seen, compared + 1
    if not compared:
        raise ValueError("no step reported its input tokens")
    return ""


def flag(artifact: Path, model: str) -> OverflowFlag:
    """Whether the trial in `artifact` overflowed the context of `model`'s tag."""
    transcript, trace = artifact / "transcript.jsonl", artifact / "ollama_trace.jsonl"
    if not transcript.exists() or not trace.exists():
        raise ValueError(f"{artifact}: no transcript.jsonl or ollama_trace.jsonl")
    ctx = open_screen.context_tokens(model)
    requests = _requests(trace)
    reason = _too_long(requests, ctx)
    if not reason:
        steps = _steps(transcript)
        if not steps:
            raise ValueError(f"{artifact}: no step_finish in the transcript")
        reason = _first_cut(requests, steps, ctx)
    return OverflowFlag(bool(reason), reason)


def main(argv: list[str] | None = None) -> int:
    """List the flagged trials of a results file: its latest row per (arm, model, label, repeat)."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("results", type=Path)
    rows = read_jsonl(ap.parse_args(argv).results)
    latest = {(r["arm"], str(r.get("model")), r["label"], r["repeat"]): r for r in rows}
    flagged = unread = scored = 0
    for (arm, _, label, repeat), row in sorted(latest.items(), key=str):
        if str(label).startswith("warmup-") or not row.get("artifact"):
            continue
        scored += 1
        model = row["model"] if isinstance(row.get("model"), str) and row["model"] else arm
        try:
            result = flag(layout.artifact_dir(row["artifact"]), model)
        except ValueError as exc:
            unread += 1
            print(f"unreadable {model} {label} {repeat}: {exc}")
            continue
        if result.overflowed:
            flagged += 1
            print(f"overflow {model} {label} {repeat}: {result.reason}")
    print(f"{flagged} of {scored} trials overflowed, {unread} unreadable")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

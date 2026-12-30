"""M2 tuning verdict (plans/M2_WIDE.md, Runs 4; plans/TUNING_TRACK.md, Phase 3): one paired study.

Splits a registered two-arm study's results by arm into `--out` (`<id>.<arm>.jsonl` and the
`.scored.jsonl` beside it), grades each arm with the M2-wide report (`tested_edit_report`: the
full suite, a new red confirmed 3 times), and decides with `bench.tuning.verdict.decide` in mode M2.

Issues are the unit, never repeats. Per issue and arm, pre-declared on 2026-12-15 before any tuning
trial ran: a repeat the overflow check flags counts as not correct; the issue is `correct` when at
least 2 of its 3 repeats are; otherwise `overflow` if any repeat was flagged, `silent_wrong` if any
repeat was, else `visible_failure`. Its agent time is the median of the repeats' `phases.agent`. A
repeat the overflow check cannot read is `unjudged`; a fault (no score) is lost and keeps a
promotion from clearing. Superseded trials (decision 48) are dropped first.
Depends on: bench.{gate,jsonl,layout,registry}, bench.tuning.{overflow,verdict},
spikes/tested_edit_report.py.
Run `python3 spikes/tune_m2_verdict.py ID --out results/tournament/m2-wide/tune`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import statistics
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bench import gate, layout, registry  # noqa: E402
from bench.jsonl import read_jsonl  # noqa: E402
from bench.tuning import overflow, verdict  # noqa: E402

ARMS = ("baseline", "candidate")


def _report() -> ModuleType:
    """The M2-wide grading report, a spike loaded by path."""
    spec = importlib.util.spec_from_file_location(
        "tested_edit_report", ROOT / "spikes" / "tested_edit_report.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tested_edit_report"] = mod
    spec.loader.exec_module(mod)
    return mod


def issue_trial(issue: str, repeats: Sequence[dict[str, Any]]) -> verdict.Trial:
    """One issue's result from its repeats (correct, silent_wrong, flagged, unjudged, agent_s)."""
    ok = sum(r["correct"] and not r["flagged"] for r in repeats)
    if ok * 2 > len(repeats):
        result = "correct"
    elif any(r["flagged"] for r in repeats):
        result = "overflow"
    elif any(r["silent_wrong"] for r in repeats):
        result = "silent_wrong"
    else:
        result = "visible_failure"
    return verdict.Trial(
        issue=issue,
        result=result,
        agent_s=statistics.median(r["agent_s"] for r in repeats),
        flagged=any(r["flagged"] for r in repeats),
        unjudged=result != "correct" and any(r["unjudged"] for r in repeats),
    )


def split(study: str, out: Path) -> dict[str, tuple[Path, str]]:
    """Write each arm's raw and scored rows under `out`; return its scored path and profile."""
    row = registry.registered(study)
    results = registry.results_dir() / "experiments" / f"{study}.jsonl"
    gone = registry.superseded_trials(registry.read(), study)
    raw = [
        r
        for r in read_jsonl(results, skip_bad=True)
        if "trial_id" in r and r["trial_id"] not in gone
    ]
    scored = gate.score_arms(results, row["baseline"], row["candidate"], superseded=gone)
    out.mkdir(parents=True, exist_ok=True)
    paths = {}
    for arm, profile in zip(ARMS, (row["baseline"], row["candidate"]), strict=True):
        base = out / f"{study}.{arm}"
        for suffix, rows in ((".jsonl", raw), (".scored.jsonl", scored)):
            mine = [r for r in rows if r.get("arm") == arm]
            Path(f"{base}{suffix}").write_text(
                "".join(json.dumps(r, sort_keys=True) + "\n" for r in mine)
            )
        paths[arm] = (Path(f"{base}.scored.jsonl"), profile)
    return paths


def _phases(rec: dict[str, Any]) -> dict[str, Any]:
    """A trial record's phase times (empty when it has none)."""
    return dict(rec.get("phases") or {})


def arm_trials(
    scored: Path, profile: str, repeats: int
) -> tuple[list[verdict.Trial], list[verdict.Lost]]:
    """One arm's per-issue trials and its lost (faulted) trials."""
    rep = _report()
    _, verdicts = rep.load_verdicts(scored, repeats, profile)
    raw = {
        r["trial_id"]: r for r in read_jsonl(Path(str(scored).replace(".scored.jsonl", ".jsonl")))
    }
    by_issue: dict[str, list[dict[str, Any]]] = {}
    lost: list[verdict.Lost] = []
    for v in verdicts:
        if v.fault:
            lost.append((profile, v.issue, v.fault))
            continue
        rec = raw[v.trial_id]
        try:
            flag, unjudged = (
                overflow.flag(layout.artifact_dir(rec["artifact"]), rec["model"]).overflowed,
                False,
            )
        except ValueError:
            flag, unjudged = False, True
        by_issue.setdefault(v.issue, []).append({
            "correct": v.correct, "silent_wrong": v.silent_wrong, "flagged": flag,
            "unjudged": unjudged, "agent_s": float(_phases(rec).get("agent") or v.secs),
        })  # fmt: skip
    return [issue_trial(i, rs) for i, rs in sorted(by_issue.items())], lost


def main(argv: Sequence[str] | None = None) -> int:
    """Split, grade and decide one study; print the verdict and write it beside the arm files."""
    ap = argparse.ArgumentParser(description=main.__doc__)
    ap.add_argument("study")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    repeats = int(registry.registered(args.study)["repeats"])
    trials, lost = {}, []
    for arm, (scored, profile) in split(args.study, args.out).items():
        trials[arm], arm_lost = arm_trials(scored, profile, repeats)
        lost += arm_lost
    v = verdict.decide(trials["baseline"], trials["candidate"], "M2", excluded=lost)
    text = verdict.report(v)
    print(text)
    (args.out / f"{args.study}.verdict.md").write_text(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

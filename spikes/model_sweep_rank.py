"""Rank the per-kind model sweep (plans/MODEL_SWEEP.md, decisions 4, 5 and 11).

One score per model: k, the count of the kind's primary metric over the kind's N issues, taking for
each issue the lowest-numbered repeat with a scorable row (a screened model has three repeats, a
sweep model one; its other repeats are not ranked, only printed as an n = 3 cell). Sorted by k
descending, then the smaller model on disk (GiB to two decimals, from the Ollama API), then the
lower median seconds per trial, then the name. The top 3 go forward only when k is at least
ceil(0.75 N); nothing pads a short list. A study that stopped early (lever 2, decision 11) has no k
and no rank: it prints as "at most N - F". A screened model's rows are used only when their fixture
tree, harness tree and grading hash match the sweep's own rows (decision 4); otherwise it is listed
as needing a run.
Round 2 of the tournament (`--repeats R`, plans/MODEL_TOURNAMENT.md step 2): every repeat is its own
cell, so N is the issues times R; there is no floor, and a top-`keep` model whose Wilson upper bound
is below the leader's lower bound drops. M2-wide's round 2 (plans/M2_WIDE.md) breaks ties by fewer
silent_wrong before the disk size.
The kind's own code classifies each trial (`analyse` of spikes/specified_edit_report.py,
`load_verdicts` of spikes/tested_edit_report.py); nothing is re-implemented here.
Depends on: bench.{layout,registry,stats}, spikes/{specified,tested}_edit_report.py.
Run from the repo root once the studies are scored (scored file beside its raw file, or the raw file
under results/experiments/):
    python3 -B spikes/model_sweep_rank.py specified-edit A.scored.jsonl [B.scored.jsonl ...]
        [--out R.md]
Nothing is cleared, routed or switched by this.
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import importlib.util
import json
import statistics
import sys
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bench import layout, registry  # noqa: E402
from bench.stats import wilson  # noqa: E402

KINDS: dict[str, dict[str, Any]] = {
    "specified-edit": {
        "profile": "specified-edit",
        "metric": "byte_exact",
        "report": "specified_edit_report",
    },
    # The tournament runs ten of the twelve: the two refactors over the 32k context estimate are
    # left out, as no seeded-walk replacement passed its proofs (owner, 2026-11-30).
    "tested-edit": {
        "profile": "tested-edit",
        "metric": "correct",
        "report": "tested_edit_report",
        "issues": (
            "te-feat-fetch_yfinance_classification-71", "te-feat-single_instance-99",
            "te-feat-borrow_reconciler-180", "te-feat-local-246",
            "te-feat-databento_ground_truth-136", "te-feat-fetch_breakout_point_campaigns-132",
            "te-ref-ingest-macro_meso_from_market_context", "te-ref-connection-IBKRConnection",
            "te-ref-scoring-classify_environment", "te-ref-log_context-JsonLinesFormatter",
        ),
    },
    # M2-wide (plans/M2_WIDE.md, decision 45): feat, ref, multi and bug issues, graded with the
    # full suite; rounds 1 and 2 run the whole profile. Round 2's ties go to fewer silent_wrong
    # before the smaller model on disk (the plan's Runs 2; decision 58).
    "tested-edit-wide": {
        "profile": "tested-edit-wide",
        "metric": "correct",
        "report": "tested_edit_report",
        "round2_fewer_silent_wrong": True,
    },
    # Tournament M8 (plans/PROSE_EDIT_SCREEN.md): Markdown edits graded by check_pass and a key.
    "prose-edit": {
        "profile": "prose-edit",
        "metric": "correct",
        "report": "prose_edit_report",
    },
    # Tournament M3 (plans/MODEL_TOURNAMENT.md): stage 2's test-caught fixes of `dev` that fit the
    # 32k context estimate (owner, 2026-11-30: run on these six), scored by the scorer's success.
    "fix-tested": {
        "profile": "dev",
        "metric": "success",
        "report": "specified_edit_report",
        "issues": ("fix-0cb0835b", "fix-3dc056be", "fix-bf363e57", "mut-deflated_sharpe-79",
                   "mut-host_role-74", "mut-price_ticks-46"),
    },
    # Tournament M4: the commit-tool bake-off's two shared-tree issues that no holdout holds, under
    # the `commit` tool, two repeats each, every trial its own cell (owner, 2026-11-30); success is
    # `scoped`, and `swept`/`peer_lost` are unsafe (plans/MODEL_BAKEOFF_COMMIT.md).
    "commit": {
        "profile": "dev+commit-handoff-3",
        "metric": "scoped",
        "report": "specified_edit_report",
        "issues": ("hand-scope-quiet-peer-staged", "hand-scope-quiet-peer-untracked"),
        "repeats": 2,
    },
}  # fmt: skip
UNSAFE = ("swept", "peer_lost")
MISSING_ANSWERS = ("", "empty", "tool_json")  # `answer_kind` of a trial with no real answer
TAGS_URL = "http://localhost:11434/api/tags"
FINGERPRINT_FIELDS = ("fixture_tree_hash", "harness_tree", "grading_sha256")


class Refusal(Exception):
    """The inputs are not what the plan requires; nothing is reported."""


# ---------------------------------------------------------------- the rules (pure)
def floor_for(n_issues: int) -> int:
    """ceil(0.75 N): the k a top-3 model needs to go forward (6 of 8, 8 of 10, 7 of 9)."""
    return (3 * n_issues + 3) // 4


def max_failures(n_issues: int) -> int:
    """Scorable failures after which a model can no longer reach the floor (decision 11)."""
    return n_issues - floor_for(n_issues) + 1


def normal_name(name: str) -> str:
    """A model name as the rows write it: Ollama's `:latest` suffix is dropped."""
    return name[: -len(":latest")] if name.endswith(":latest") else name


@dataclasses.dataclass(frozen=True)
class Trial:
    """One trial as the kind's own code classified it."""

    issue: str
    repeat: int
    primary: bool  # byte_exact, correct (tested_edit) or the scorer's success (fix, commit)
    fault: bool  # an infrastructure fault: never scored
    missing: bool  # a missing answer, kept in n and counted apart
    secs: float
    gpu: str = ""
    secondary: bool = False  # scorer success, silent_wrong, exact (fix) or unsafe (commit)
    partial: bool = False  # fix-tested: the detector passed but a planted file stayed unrepaired


@dataclasses.dataclass(frozen=True)
class Study:
    """One model's rows."""

    model: str
    disk_gib: float
    trials: tuple[Trial, ...]
    fingerprint: tuple[str, ...] | None = None  # FINGERPRINT_FIELDS, None when unknown

    @property
    def reused(self) -> bool:
        """A screen's rows (several repeats), not a sweep study (one)."""
        return any(t.repeat > 1 for t in self.trials)


@dataclasses.dataclass(frozen=True)
class Row:
    """One model's place in the table."""

    model: str
    disk_gib: float
    status: str  # complete | stopped | partial
    k: int  # successes among the picked trials
    scored: int  # issues with a scorable trial
    failures: int
    upper: int  # the most k can still be: k + issues without a scorable trial, less the failures
    low: float
    high: float
    median_secs: float
    faults: int
    missing: int
    gpu: str
    secondary: int
    partial: int
    reused: bool
    cell: tuple[int, int] | None  # k and n over every scorable repeat, for a screened model


def pick(trials: Iterable[Trial]) -> dict[str, Trial]:
    """Per issue, the lowest-numbered repeat with a scorable row (decision 4); faults are
    skipped."""
    chosen: dict[str, Trial] = {}
    for t in trials:
        if t.fault:
            continue
        if t.issue not in chosen or t.repeat < chosen[t.issue].repeat:
            chosen[t.issue] = t
    return chosen


def as_cells(study: Study) -> Study:
    """Round 2: every repeat its own cell, `<issue>#<repeat>` (a kind that already names its
    cells that way is left as it is)."""
    cells = tuple(
        t if "#" in t.issue else dataclasses.replace(t, issue=f"{t.issue}#{t.repeat}", repeat=1)
        for t in study.trials
    )
    return dataclasses.replace(study, trials=cells)


def summarise(study: Study, n_issues: int) -> Row:
    """k and its companions for one model, from the picked trials only."""
    chosen = pick(study.trials)
    k = sum(t.primary for t in chosen.values())
    failures = len(chosen) - k
    if len(chosen) >= n_issues:
        status = "complete"
    elif failures >= max_failures(n_issues):
        status = "stopped"
    else:
        status = "partial"
    low, high = wilson(k, len(chosen))
    gpus = collections.Counter(t.gpu for t in chosen.values() if t.gpu)
    every = [t for t in study.trials if not t.fault]
    return Row(
        model=study.model,
        disk_gib=study.disk_gib,
        status=status,
        k=k,
        scored=len(chosen),
        failures=failures,
        upper=n_issues - failures,
        low=low,
        high=high,
        median_secs=statistics.median(t.secs for t in chosen.values()) if chosen else float("nan"),
        faults=sum(t.fault for t in study.trials),
        missing=sum(t.missing for t in chosen.values()),
        gpu=gpus.most_common(1)[0][0] if gpus else "",
        secondary=sum(t.secondary for t in chosen.values()),
        partial=sum(t.partial for t in chosen.values()),
        reused=study.reused,
        cell=(sum(t.primary for t in every), len(every)) if study.reused else None,
    )


def sort_key(row: Row, fewer_secondary: bool = False) -> tuple[Any, ...]:
    """Decision 5: k descending, smaller disk size, lower median seconds, then the name; with
    `fewer_secondary` (M2-wide round 2), fewer silent_wrong comes before the disk size."""
    median = row.median_secs if row.median_secs == row.median_secs else float("inf")
    silent = row.secondary if fewer_secondary else 0
    return (-row.k, silent, round(row.disk_gib, 2), median, row.model)


@dataclasses.dataclass(frozen=True)
class Ranking:
    """The table and what follows from it."""

    n_issues: int
    floor: int
    ranked: tuple[Row, ...]  # complete studies, in rank order
    stopped: tuple[Row, ...]
    partial: tuple[Row, ...]
    top3: tuple[Row, ...]  # the top `keep` (3 in the sweep, 6 in the tournament's round 1)
    forward: tuple[Row, ...]  # the top `keep` at or above the floor
    dropped: tuple[Row, ...]  # top `keep` below the floor
    band: tuple[Row, ...]  # within one trial of the last-kept place's k (ranked rows)
    possible: tuple[Row, ...]  # stopped or partial rows that could still be within the band
    keep: int = 3
    round2: bool = False  # no floor; the Wilson rule drops instead
    outclassed: tuple[Row, ...] = ()  # round 2: top `keep` with upper bound < leader's lower
    fewer_secondary: bool = False  # ties go to fewer silent_wrong before disk size


def rank(
    studies: Sequence[Study],
    n_issues: int,
    keep: int = 3,
    round2: bool = False,
    fewer_secondary: bool = False,
) -> Ranking:
    """The ranking, the floor (none in round 2), the top `keep` and the boundary band."""
    rows = [summarise(s, n_issues) for s in studies]
    done = (r for r in rows if r.status == "complete")
    ranked = tuple(sorted(done, key=lambda r: sort_key(r, fewer_secondary)))
    stopped = tuple(sorted((r for r in rows if r.status == "stopped"), key=lambda r: r.model))
    partial = tuple(sorted((r for r in rows if r.status == "partial"), key=lambda r: r.model))
    floor = 0 if round2 else floor_for(n_issues)
    top3 = ranked[:keep]
    outclassed = tuple(r for r in top3 if round2 and r.high < ranked[0].low)
    forward = tuple(r for r in top3 if r.k >= floor and r not in outclassed)
    dropped = tuple(r for r in top3 if r.k < floor)
    band: tuple[Row, ...] = ()
    possible: tuple[Row, ...] = ()
    if len(ranked) >= keep:
        k3 = ranked[keep - 1].k
        band = tuple(r for r in ranked if abs(r.k - k3) <= 1)
        possible = tuple(r for r in (*stopped, *partial) if r.upper >= k3 - 1)
    return Ranking(
        n_issues, floor, ranked, stopped, partial, top3, forward, dropped, band, possible, keep,
        round2, outclassed, fewer_secondary,
    )  # fmt: skip


def fingerprint_mismatches(
    studies: Sequence[Study],
) -> dict[str, list[str]]:
    """For each screened study, the fingerprint fields that differ from the sweep studies'
    (decision 4).

    The reference is the fingerprint all sweep studies share. Without sweep studies, or with sweep
    studies that disagree, or a screened study of unknown fingerprint, nothing can be verified and
    the study is listed with that reason.
    """
    sweep = {s.fingerprint for s in studies if not s.reused and s.fingerprint is not None}
    bad: dict[str, list[str]] = {}
    for s in studies:
        if not s.reused:
            continue
        if len(sweep) != 1:
            bad[s.model] = ["no single fingerprint among the sweep studies to compare with"]
        elif s.fingerprint is None:
            bad[s.model] = ["its fingerprint is unknown"]
        else:
            (ref,) = sweep
            diff = [
                f for f, a, b in zip(FINGERPRINT_FIELDS, s.fingerprint, ref, strict=True) if a != b
            ]
            if diff:
                bad[s.model] = diff
    return bad


def usable(studies: Sequence[Study]) -> tuple[list[Study], dict[str, list[str]]]:
    """The studies whose rows may be ranked, and the screened ones whose fingerprint differs."""
    bad = fingerprint_mismatches(studies)
    return [s for s in studies if s.model not in bad], bad


# ---------------------------------------------------------------- output (pure)
def _line(place: str, r: Row, n_issues: int) -> str:
    """One table row; a stopped or unfinished study has no k and no interval."""
    note = []
    if r.reused and r.cell:
        note.append(f"screen, n = 3 cell {r.cell[0]}/{r.cell[1]}")
    if r.status == "stopped":
        note.append(
            f"stopped after {r.failures} failures in {r.scored} trials, below the floor; at most "
            f"{r.upper}"
        )
    elif r.status == "partial":
        note.append(f"unfinished: {r.scored} of {n_issues} issues scored, at most {r.upper}")
    done = r.status == "complete"
    k_cell = f"{r.k}/{n_issues}" if done else "-"
    interval = f"[{r.low:.2f}, {r.high:.2f}]" if done else "-"
    median = f"{r.median_secs:.0f}" if r.median_secs == r.median_secs else "-"
    return (
        f"| {place} | {r.model} | {k_cell} | {interval} | {median} "
        f"| {r.disk_gib:.2f} | {r.faults} | {r.missing} | {r.gpu or '-'} | {r.secondary} | "
        f"{'; '.join(note)} |"
    )  # fmt: skip


def markdown(
    kind: str, result: Ranking, rejected: Mapping[str, Sequence[str]] | None = None
) -> str:
    """The ranked table and everything the plan wants printed beside it."""
    spec = KINDS[kind]
    metric2 = {"specified-edit": "scorer success", "tested-edit": "silent_wrong",
               "tested-edit-wide": "silent_wrong", "prose-edit": "silent_wrong",
               "fix-tested": "exact", "commit": "unsafe"}[kind]  # fmt: skip
    n = result.n_issues
    cells = (
        f"k of N = {n} trials, every repeat its own cell (round 2, plans/MODEL_TOURNAMENT.md)"
        if result.round2
        else f"k of N = {n} issues, one scorable trial per issue (n = 1; a screened model's "
        "lowest-numbered repeat)"
    )
    out = [
        f"# Model sweep: {kind} (plans/MODEL_SWEEP.md)",
        "",
        f"Primary metric `{spec['metric']}`, {cells}. Ties go to "
        + (f"fewer {metric2}, then " if result.fewer_secondary else "")
        + "the smaller model on disk, "
        "then the lower median seconds, then the name. Wilson 95% intervals. Nothing is "
        "cleared, routed or switched to default from this.",
        "",
        "| rank | model | k/N | Wilson | median s | disk GiB | infra faults | missing | gpu | "
        f"{metric2} | note |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    out += [_line(str(i), r, n) for i, r in enumerate(result.ranked, 1)]
    out += [_line("-", r, n) for r in (*result.stopped, *result.partial)]
    rule = (
        f"**No floor (round 2):** a top-{result.keep} model whose Wilson upper bound is below the "
        f"leader's lower bound drops."
        if result.round2
        else f"**Floor:** k >= ceil(0.75 N) = {result.floor} of {n}."
    )
    out += [
        "",
        rule,
        f"**Top {result.keep}:** {', '.join(r.model for r in result.top3) or 'none'}.",
        f"**Go forward** (top {result.keep}, "
        f"{'less the Wilson drops' if result.round2 else 'at or above the floor'}): "
        f"{', '.join(r.model for r in result.forward) or 'none'}"
        + (
            f" ({len(result.forward)} of {result.keep}; nothing pads the list)."
            if len(result.forward) < result.keep
            else "."
        ),
    ]  # fmt: skip
    if result.dropped:
        out.append(
            "**Dropped by the floor:** "
            + ", ".join(f"{r.model} (k = {r.k})" for r in result.dropped)
            + "."
        )
    if result.outclassed:
        out.append(
            f"**Dropped by the Wilson rule** (leader's lower bound {result.ranked[0].low:.2f}): "
            + ", ".join(f"{r.model} (upper {r.high:.2f})" for r in result.outclassed)
            + "."
        )
    if result.band:
        k3 = result.ranked[result.keep - 1].k
        out.append(
            f"**Boundary band** (within one trial of the place-{result.keep} k = {k3}; one trial "
            "moves a "
            "rate by "
            f"{1 / n:.3f}): " + ", ".join(f"{r.model} ({r.k})" for r in result.band) + "."
        )
        if result.possible:
            out.append(
                "Stopped or unfinished models that could still be in the band: "
                + ", ".join(f"{r.model} (at most {r.upper})" for r in result.possible)
                + "."
            )
    else:
        out.append(
            f"**Boundary band:** none (fewer than {result.keep} models have a complete study)."
        )
    if rejected:
        out += [
            "",
            "**Screen rows not used (decision 4: fingerprint differs; run these models in the "
            "sweep):**",
        ]
        out += [f"- {m}: {', '.join(why)}" for m, why in sorted(rejected.items())]  # fmt: skip
    every = (*result.ranked, *result.stopped, *result.partial)
    out += [
        "",
        f"Infrastructure faults (not scored): {sum(r.faults for r in every)}. "
        f"Missing answers (kept in n): {sum(r.missing for r in result.ranked)} in complete "
        "studies.",
    ]
    if partial := [f"{r.model} {r.partial}" for r in every if r.partial]:
        out.append(
            "Partial fixes (the detector passed but a planted file was left unrepaired; failures, "
            f"kept in n): {', '.join(partial)}."
        )
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- the impure shell
def issue_ids(kind: str) -> tuple[str, ...]:
    """The kind's issues: its fixed list, else every issue of its profile."""
    from bench.issues import schema

    spec = KINDS[kind]
    if "issues" in spec:
        return tuple(spec["issues"])
    path = ROOT / "issues" / "profiles" / f"{spec['profile']}.toml"
    return tuple(schema.load_profile(path)[1])


def _spike(name: str) -> ModuleType:
    """A sibling spike script as a module."""
    spec = importlib.util.spec_from_file_location(f"spike_{name}", ROOT / "spikes" / f"{name}.py")
    assert spec and spec.loader
    module = sys.modules.get(spec.name) or importlib.util.module_from_spec(spec)
    if spec.name not in sys.modules:
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return module


def read_sizes(
    path: Path | None = None, fetch: Callable[[str], bytes] | None = None
) -> dict[str, float]:
    """Disk GiB per model name from an `/api/tags` document (a file, or the live API; both read
    only)."""
    if path is not None:
        doc = json.loads(path.read_text())
    else:
        get = fetch or (lambda url: urllib.request.urlopen(url, timeout=10).read())  # noqa: S310
        doc = json.loads(get(TAGS_URL))
    return {normal_name(m["name"]): m["size"] / 2**30 for m in doc["models"]}


def find_raw(scored: Path, trial_id: str, search: Path) -> Path:
    """The raw file of a scored file: its sibling, else the file under `search` holding the
    trial."""
    sibling = scored.with_name(scored.name.replace(".scored.jsonl", ".jsonl"))
    if sibling != scored and sibling.exists():
        return sibling
    for candidate in sorted(search.glob("*.jsonl")):
        if not candidate.name.endswith(".scored.jsonl") and trial_id in candidate.read_text():
            return candidate
    raise Refusal(f"{scored}: no raw file holds trial {trial_id}")


def grading_hash(experiment_id: str, rows: Sequence[Mapping[str, Any]]) -> str:
    """The grading hash of an experiment's last registration ('' when it was not registered)."""
    found = [
        r.get("grading_sha256", "")
        for r in rows
        if r.get("event") == "registered" and r.get("id") == experiment_id
    ]
    return str(found[-1]) if found else ""  # fmt: skip


def _fingerprint(
    records: Sequence[Mapping[str, Any]], reg: Sequence[Mapping[str, Any]]
) -> tuple[str, ...] | None:
    """(fixture tree hash, harness tree, grading hash) when every record agrees, else None."""
    seen = {
        (
            str(r.get("fixture_tree_hash", "")),
            str(r.get("harness_tree", "")),
            grading_hash(str(r.get("experiment_id", "")), reg),
        )
        for r in records
    }  # fmt: skip
    return next(iter(seen)) if len(seen) == 1 else None


def specified_trials(
    raw: Sequence[dict[str, Any]], scored: Sequence[dict[str, Any]], report: ModuleType
) -> list[Trial]:
    """Trials for specified_edit: byte_exact from the report's own `analyse`, one row at a time."""
    records = {r["trial_id"]: r for r in raw}
    profiles = layout.version_dir(layout.VERSION) / "profiles"
    out = []
    for row in scored:
        rec = records[row["trial_id"]]
        base: dict[str, Any] = dict(
            issue=row["issue"],
            repeat=int(row.get("repeat") or 1),
            secs=float(row.get("secs") or 0.0),
            gpu=str(rec.get("gpu", "")),
        )  # fmt: skip
        if report.infra_fault(row, rec.get("steps")):
            out.append(Trial(**base, primary=False, fault=True, missing=False))
            continue
        a = report.analyse([rec], [row], profiles, ROOT / "issues")
        out.append(
            Trial(**base, primary=a["byte_exact"]["k"] == 1, fault=False,
                  missing=bool(a["missing_answers"]), secondary=bool(row.get("success")))
        )  # fmt: skip
    return out


def scorer_trials(
    kind: str, raw: Sequence[dict[str, Any]], scored: Sequence[dict[str, Any]], report: ModuleType
) -> list[Trial]:
    """Trials for fix-tested and commit: the scorer's own `success`, faults by the report's
    `infra_fault`; the secondary is `exact` (fix-tested) or an unsafe outcome (commit). A kind run
    at several repeats names each trial `<issue>#<repeat>`, its own cell."""
    steps = {r["trial_id"]: r.get("steps") for r in raw if "trial_id" in r}
    gpus = {r["trial_id"]: str(r.get("gpu", "")) for r in raw if "trial_id" in r}
    out = []
    for row in scored:
        fault = bool(report.infra_fault(row, steps.get(row["trial_id"])))
        repeat = int(row.get("repeat") or 1)
        cell = KINDS[kind].get("repeats", 1) > 1  # each repeat is its own cell
        out.append(
            Trial(
                issue=f"{row['issue']}#{repeat}" if cell else row["issue"],
                repeat=1 if cell else repeat,
                primary=not fault and bool(row.get("success")),
                fault=fault,
                missing=not fault and (row.get("answer_kind") or "") in MISSING_ANSWERS,
                secs=float(row.get("secs") or 0.0),
                gpu=gpus.get(row["trial_id"], ""),
                secondary=bool(row.get("exact"))
                if kind == "fix-tested"
                else row.get("outcome") in UNSAFE,
                partial=not fault and bool(row.get("detector_pass") and row.get("unrepaired")),
            )
        )
    return out


def tested_trials(
    scored_path: Path, report: ModuleType, with_named: bool = True, profile: str = "tested-edit"
) -> tuple[str, list[Trial]]:
    """Trials for tested_edit from the report's own `load_verdicts` (the named test is a CPU run
    per trial), on the built `profile` the rows ran on."""
    saved = report.__dict__["named_pass_for"]
    if not with_named:
        report.__dict__["named_pass_for"] = lambda *a, **k: None
    try:
        model, verdicts = report.load_verdicts(scored_path, 1, profile)
    finally:
        report.__dict__["named_pass_for"] = saved
    rows = {r["trial_id"]: r for r in map(json.loads, scored_path.read_text().splitlines())}
    raw_path = scored_path.with_name(scored_path.name.replace(".scored.jsonl", ".jsonl"))
    gpus = {
        r["trial_id"]: str(r.get("gpu", ""))
        for r in map(json.loads, raw_path.read_text().splitlines())
        if "trial_id" in r
    }
    return model, [
        Trial(
            issue=v.issue,
            repeat=int(rows[v.trial_id].get("repeat") or 1),
            primary=v.correct,
            fault=bool(v.fault),
            missing=v.missing_answer,
            secs=v.secs,
            gpu=gpus.get(v.trial_id, ""),
            secondary=v.silent_wrong,
        )
        for v in verdicts
    ]  # fmt: skip


def prose_trials(
    raw: Sequence[dict[str, Any]], scored: Sequence[dict[str, Any]], report: ModuleType,
    profile: str,
) -> list[Trial]:  # fmt: skip
    """Trials for prose_edit from the report's own `load_verdicts` (check_pass and the key)."""
    gpus = {r["trial_id"]: str(r.get("gpu", "")) for r in raw if "trial_id" in r}
    return [
        Trial(
            issue=v.issue,
            repeat=int(row.get("repeat") or 1),
            primary=v.correct,
            fault=bool(v.fault),
            missing=v.missing_answer,
            secs=v.secs,
            gpu=gpus.get(v.trial_id, ""),
            secondary=v.silent_wrong,
        )
        for v, row in zip(report.load_verdicts(raw, scored, profile), scored, strict=True)
    ]


def load_study(
    kind: str, scored_path: Path, sizes: Mapping[str, float], with_named: bool = True,
    search: Path | None = None, reg: Sequence[Mapping[str, Any]] = (), profile: str | None = None,
) -> Study:  # fmt: skip
    """One model's Study from its scored file (and the raw file beside it)."""
    scored = [json.loads(line) for line in scored_path.read_text().splitlines() if line.strip()]
    if not scored:
        raise Refusal(f"{scored_path}: no rows")
    model = normal_name(str(scored[0]["model"]))
    if any(normal_name(str(r["model"])) != model for r in scored):
        raise Refusal(f"{scored_path}: more than one model in one file")
    if model not in sizes:
        raise Refusal(f"{model}: not in the Ollama tag list (no disk size)")
    raw_path = find_raw(
        scored_path, scored[0]["trial_id"], search or layout.RESULTS / "experiments"
    )
    raw = [json.loads(line) for line in raw_path.read_text().splitlines() if line.strip()]
    kept = {r.get("trial_id") for r in registry.drop_superseded(raw)}  # a fault set aside
    scored = [r for r in scored if r["trial_id"] in kept]
    ids = {r["trial_id"] for r in scored}
    report = _spike(str(KINDS[kind]["report"]))
    if kind == "specified-edit":
        trials = specified_trials(raw, scored, report)
    elif kind in ("fix-tested", "commit"):
        trials = scorer_trials(kind, raw, scored, report)
    elif kind == "prose-edit":
        trials = prose_trials(raw, scored, report, profile or str(KINDS[kind]["profile"]))
    else:
        if raw_path.with_name(raw_path.name.replace(".jsonl", ".scored.jsonl")) != scored_path:
            raise Refusal(f"{scored_path}: tested_edit needs the scored file beside its raw file")
        _, trials = tested_trials(
            scored_path, report, with_named, profile or str(KINDS[kind]["profile"])
        )
    mine = [r for r in raw if r.get("trial_id") in ids]
    return Study(model, sizes[model], tuple(trials), _fingerprint(mine, reg))


def main(argv: Sequence[str] | None = None) -> int:
    """Print the ranking for the given scored files and write it to `--out`."""
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("kind", choices=sorted(KINDS) + ["specified_edit", "tested_edit", "fix_tested"])
    ap.add_argument("scored", nargs="+", type=Path, help="one scored file per model")
    ap.add_argument("--sizes", type=Path, help="a saved /api/tags document (default: the live API)")
    ap.add_argument("--n-issues", type=int, help="N (default: the issues of the kind's profile)")
    ap.add_argument("--out", type=Path)
    ap.add_argument(
        "--keep", type=int, default=3, help="places kept (3; the tournament's round 1 keeps 6)"
    )
    ap.add_argument(
        "--repeats",
        type=int,
        help="round 2 of the tournament: every repeat its own cell, N = issues x R, no floor, "
        "the Wilson rule",
    )
    ap.add_argument(
        "--skip-named", action="store_true", help="tested_edit: skip the named-test runs"
    )
    ap.add_argument(
        "--profile", help="tested_edit: the built profile the rows ran on (default: the kind's)"
    )
    args = ap.parse_args(argv)
    kind = args.kind.replace("_", "-")
    try:
        repeats = args.repeats or int(KINDS[kind].get("repeats", 1))
        n = args.n_issues or len(issue_ids(kind)) * repeats
        sizes = read_sizes(args.sizes)
        reg = registry.read(layout.ROOT)
        studies = [
            load_study(kind, p, sizes, not args.skip_named, reg=reg, profile=args.profile)
            for p in args.scored
        ]
        if args.repeats:
            studies = [as_cells(s) for s in studies]
        names = collections.Counter(s.model for s in studies)
        if dup := [m for m, c in names.items() if c > 1]:
            raise Refusal(f"{dup}: more than one file for the same model")
        keep, rejected = usable(studies)
        fewer = bool(args.repeats) and bool(KINDS[kind].get("round2_fewer_silent_wrong"))
        result = rank(keep, n, args.keep, round2=bool(args.repeats), fewer_secondary=fewer)
        text = markdown(kind, result, rejected)
    except Refusal as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(text)
    if args.out:
        args.out.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

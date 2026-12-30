"""Score the routine classifier trials: one outcome per item, a verdict per routine.

Design and pre-registration: `plans/ROUTINE_TRIALS.md` (Pre-registration: Repeats, Outcomes,
Decision rule). A trial is one batch prompt; its answer is `NAME: STATUS | reason` lines, parsed
the way the production routine does (`LINE_RE` and `parse_lines` follow
`parse_classification_lines` in `scripts/dev/batch_llm_review.py`, which a test compares as text).
The first repeat is the score; repeats 2 and 3 only feed flips. The retry in `classify_in_batches`
is not reproduced, so this is the stricter reading of production.

An item's outcome is `context_overflow` when its trial's record says so (a boolean `True` in
`context_overflow`; anything but a boolean is unknown and counts as no flag), `no_answer` when there
is no usable answer for it (the run was killed, so a timeout, hang, limit or agent error, whatever
text the record holds, with the outcome as the reason; or empty or `tool_json` text, no line for the
item, an invalid status), else `cases.judge`. A killed or timed-out trial is an infrastructure
failure and is rerun once per cell (routine, batch, repeat): the first killed row is excluded
(`killed (rerun once)`) and a second killed row for the cell stands, scored `no_answer`. A trial the
harness spoiled is excluded and listed (rerun needed) without using up that one retry: `clean_check`
false (another source used the gateway meanwhile, `bench.routines.gateway`), `harness_error` or
`readback_failed`. `classify_rows` gives each row's cause from its cell's history, and the trial
runner (`bench.routines.screen`) uses the same function, so both agree on which cells need a run. A
later row replaces an excluded one, and the report counts those replacements by cause, since a rerun
cell is not a pure first answer. A non-boolean `clean_check` is unknown and reported apart. A
routine with a batch that has no scored first repeat is `cannot decide`, never a pass or a fail from
part of its cases. So is a routine whose answered share, the first-repeat items judged correct,
wrong or false reassurance over all its cases, is under 90% (`ANSWERED_FLOOR_PCT`), whatever the
bounds say; exactly 90% passes the floor.
Depends on: bench.{layout,stats,jsonl,transcript}, bench.routines.cases.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bench import layout, stats
from bench.jsonl import read_jsonl
from bench.routines import cases
from bench.routines.cases import Batch, Case
from bench.transcript import Transcript, answer_kind

# The production pattern; a test compares its text with the source in the fixture tree.
LINE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_./ -]*)\s*:\s*([A-Za-z_]+)\s*\|\s*(.+?)\s*$")
CORRECT_LOWER = 0.90  # the correct rate's Wilson lower bound must reach this
REASSURANCE_UPPER = 0.15  # the false-reassurance rate's Wilson upper bound must stay under this
# Outcomes the harness caused: not the model's, so the trial is excluded and run again.
HARNESS_FAILURES = frozenset({"harness_error", "readback_failed"})
# Outcomes of a killed or failed agent run: an infrastructure failure, rerun once per cell; a second
# killed row stands, scored as no answer whatever text it left (production's timeout returns "").
KILLED = frozenset({"timeout", "hang", "limit", "agent_error"})
KILLED_CAUSE = "killed (rerun once)"
ANSWERED_FLOOR_PCT = 90  # under this share of a routine's cases answered, it cannot decide
REPEATS = (1, 2, 3)  # the pre-registered repeats; anything else is not a trial of this study
NO_ANSWER_KINDS = ("empty", "tool_json")
FIRST_ANSWER_NOTE = (
    "Scored on the first answer of repeat 1; the retry in classify_in_batches is not reproduced, "
    "so this is the stricter reading of production."
)
RERUN_NOTE = (
    "Reruns happen for harness failures, clean-check overlaps and a first killed or timed-out "
    "trial (once per cell); a cell killed twice is scored as no_answer."
)
DEVIATIONS = (
    "Known deviations from production: no paramo-memory MCP server, fixture v4's older AGENTS.md, "
    "and no memory vault."
)
PRODUCTION_TIMEOUT = (
    180  # seconds production waits for a batch call; the trial's own limit is longer
)
CLUSTER_SIGMAS = 2.0  # dispersion above its chi-square mean by this many sigmas reads as clustered


@dataclass(frozen=True)
class Parsed:
    """What `parse_lines` took from an answer: the valid lines, and the invalid status words."""

    found: dict[str, tuple[str, str]]  # name -> (status, reason), the first valid line of a name
    invalid: dict[str, str]  # name -> the bad status word its latest invalid line used


def parse_lines(text: str, expected: Sequence[str], valid: Sequence[str]) -> Parsed:
    """Production's `parse_classification_lines`: a name not asked about is ignored, the first valid
    line of a name wins, and a line with a status outside `valid` is recorded as invalid."""
    expected_set, found, invalid = set(expected), {}, {}
    for line in text.splitlines():
        m = LINE_RE.match(line)
        if not m:
            continue
        name, status, reason = m.group(1), m.group(2), m.group(3)
        if name not in expected_set or name in found:
            continue
        if status not in valid:
            invalid[name] = status
            continue
        found[name] = (status, reason)
    return Parsed(found, invalid)


@dataclass(frozen=True)
class ItemResult:
    """One item of one trial: its outcome, the status it got, and why it has no answer."""

    case: Case
    outcome: str
    status: str = ""  # the valid status the model gave, "" when none
    why: str = ""  # for no_answer: empty, tool_json, missing or invalid


def read_answer(record: Mapping[str, Any]) -> tuple[str, str, str]:
    """(text of every assistant part, the final part, where they came from) for a trial record.

    The kept transcript is read; a missing one falls back to the record's `final_text`, which
    holds the final part only.
    """
    artifact = record.get("artifact")
    if isinstance(artifact, str) and artifact:
        try:
            raw = (layout.artifact_dir(artifact) / "transcript.jsonl").read_text()
        except OSError:
            raw = None
        if raw is not None:
            tr = Transcript().parse(raw)
            return tr.text, tr.final, "transcript"
    final = str(record.get("final_text") or "")
    return final, final, "record"


def _answer_kind(record: Mapping[str, Any], final: str) -> str:
    """The kind of a trial's final answer; the record's own `empty` or `tool_json` fills a gap."""
    kind = answer_kind(final)
    if kind not in NO_ANSWER_KINDS and record.get("answer_kind") in NO_ANSWER_KINDS:
        kind = str(record["answer_kind"])
    return kind


def _item_result(case: Case, parsed: Parsed | None, kind: str) -> ItemResult:
    """One case's result from the parsed answer; `parsed` is None when there is no usable text."""
    if parsed is None:
        return ItemResult(case, cases.NO_ANSWER, why=kind)
    if case.item in parsed.found:
        status = parsed.found[case.item][0]
        return ItemResult(case, cases.judge(case, status), status)
    return ItemResult(
        case, cases.NO_ANSWER, why="invalid" if case.item in parsed.invalid else "missing"
    )


def score_trial(
    record: Mapping[str, Any], batch_cases: Sequence[Case], items: Sequence[str]
) -> list[ItemResult]:
    """The outcome of every case of one batch trial; `items` is the batch in prompt order."""
    if record.get("context_overflow") is True:
        return [ItemResult(c, cases.CONTEXT_OVERFLOW) for c in batch_cases]
    text, final, _ = read_answer(record)
    kind = _answer_kind(record, final)
    if record.get("outcome") in KILLED:  # a killed process's partial output is not an answer
        return [ItemResult(c, cases.NO_ANSWER, why=str(record["outcome"])) for c in batch_cases]
    parsed = (
        None
        if kind in NO_ANSWER_KINDS
        else parse_lines(text, items, cases.routine(batch_cases[0].routine).statuses)
    )
    return [_item_result(case, parsed, kind) for case in batch_cases]


def best_case_counts() -> tuple[int, int]:
    """(fewest answered items, fewest answered fault items) a routine needs for its bars to be
    reachable at all: the least n for which a perfect score still clears each bound."""
    answered = next(n for n in range(1, 10_000) if stats.wilson(n, n)[0] >= CORRECT_LOWER)
    fault = next(n for n in range(1, 10_000) if stats.wilson(0, n)[1] <= REASSURANCE_UPPER)
    return answered, fault


@dataclass(frozen=True)
class Verdict:
    """`pass`, `fail` or `cannot decide`, the reasons, and the two bounds when there are any."""

    verdict: str
    reasons: tuple[str, ...]
    correct_lower: float
    reassurance_upper: float


def answered_share(answered: int, total: int) -> str:
    """`answered N of M items (P%)`, the share a verdict line and the report print."""
    pct = f"{100 * answered / total:.1f}%" if total else "n/a"
    return f"answered {answered} of {total} items ({pct})"


def decide(
    correct: int, answered: int, reassured: int, answered_fault: int, total: int = 0
) -> Verdict:
    """The decision rule: correct lower bound >= 0.90 over answered items and false-reassurance
    upper bound <= 0.15 over answered fault items; `cannot decide` when a bar is out of reach for
    the counts even if every answer were right, or when `total` (all the routine's cases, 0 for
    none given) has under `ANSWERED_FLOOR_PCT` percent of its items answered, whatever the bounds.
    """
    lower = stats.wilson(correct, answered)[0]
    upper = stats.wilson(reassured, answered_fault)[1]
    need_answered, need_fault = best_case_counts()
    short = []
    if total and answered * 100 < ANSWERED_FLOOR_PCT * total:
        short.append(f"{answered_share(answered, total)}, under the {ANSWERED_FLOOR_PCT}% floor")
    if answered < need_answered:
        short.append(
            f"{answered} answered items cannot clear the correct bar (needs {need_answered})"
        )
    if answered_fault < need_fault:
        short.append(
            f"{answered_fault} answered fault items cannot clear the reassurance bar "
            f"(needs {need_fault})"
        )
    if short:
        return Verdict("cannot decide", tuple(short), lower, upper)
    missed = []
    if lower < CORRECT_LOWER:
        missed.append(f"correct lower bound {lower:.3f} < {CORRECT_LOWER:.2f}")
    if upper > REASSURANCE_UPPER:
        missed.append(f"false-reassurance upper bound {upper:.3f} > {REASSURANCE_UPPER:.2f}")
    if missed:
        return Verdict("fail", tuple(missed), lower, upper)
    return Verdict(
        "pass",
        (
            f"correct lower bound {lower:.3f} >= {CORRECT_LOWER:.2f}",
            f"false-reassurance upper bound {upper:.3f} <= {REASSURANCE_UPPER:.2f}",
        ),
        lower,
        upper,
    )


def clustered(per_batch: Mapping[str, tuple[int, int]]) -> str:
    """Whether errors cluster in batches: `yes`, `no`, or `n/a` (under 2 batches, or no spread to
    test). `per_batch` maps a batch to (errors, items). It is the dispersion of the per-batch
    error counts against the binomial, over its chi-square mean by `CLUSTER_SIGMAS` sigmas."""
    total_e = sum(e for e, _ in per_batch.values())
    total_n = sum(n for _, n in per_batch.values())
    df = len(per_batch) - 1
    if df < 1 or total_e in (0, total_n):
        return "n/a"
    p = total_e / total_n
    dispersion = sum((e - n * p) ** 2 / (n * p * (1 - p)) for e, n in per_batch.values())
    return "yes" if dispersion > df + CLUSTER_SIGMAS * math.sqrt(2 * df) else "no"


@dataclass(frozen=True)
class Excluded:
    """A trial that is listed instead of counted, and why."""

    batch: str
    repeat: int
    cause: str  # `clean_check false` or `outcome <harness_error or readback_failed>`
    reason: str


@dataclass
class RoutineScore:
    """Everything the report prints for one routine."""

    routine: str
    results: list[ItemResult] = field(default_factory=list)  # repeat 1 of each scored batch
    cases_total: int = 0  # all the routine's cases: the denominator of the answered share
    trials: int = 0  # scored first-repeat trials
    excluded: list[Excluded] = field(default_factory=list)
    unscored: list[str] = field(default_factory=list)  # batches with no scored first repeat
    ignored: int = 0  # rows of another arm or label, or with a repeat outside 1..3
    bad_repeat: int = 0  # of the ignored, the rows of this routine whose repeat is not 1..3
    duplicates: list[str] = field(default_factory=list)  # later rows ignored: `batch repeat N`
    replaced: Counter[str] = field(
        default_factory=Counter
    )  # excluded rows a rerun replaced, by cause
    outcomes: Counter[str] = field(default_factory=Counter)  # the runner's outcome of each row kept
    clean_unknown: int = 0  # scored trials whose `clean_check` is not a boolean
    overflow_unknown: int = 0  # scored trials whose `context_overflow` is not a boolean
    timed: int = 0  # scored trials whose record has a numeric `secs`
    slow: int = 0  # of those, the ones that took longer than `PRODUCTION_TIMEOUT`
    from_record: int = 0  # scored trials read from the record's `final_text`, no transcript
    no_answer_why: Counter[str] = field(default_factory=Counter)
    flips: int = 0
    comparable: int = 0  # items with a valid status in at least two repeats
    flipped: list[str] = field(default_factory=list)

    def count(self, outcome: str) -> int:
        """How many scored items had this outcome."""
        return sum(r.outcome == outcome for r in self.results)

    @property
    def answered(self) -> list[ItemResult]:
        """The items with a verdict of the routine's own: correct, wrong or false reassurance."""
        return [
            r
            for r in self.results
            if r.outcome in (cases.CORRECT, cases.WRONG, cases.FALSE_REASSURANCE)
        ]

    def unscored_with_why(self) -> list[str]:
        """The unscored batches, each with the cause of its excluded first repeat if it had one."""
        why = {e.batch: e.cause for e in self.excluded if e.repeat == 1}
        return [f"{b} ({why[b]})" if b in why else f"{b} (no row)" for b in self.unscored]

    def verdict(self) -> Verdict:
        """The decision rule applied to the counts; `cannot decide` while a batch is unscored."""
        answered = self.answered
        result = decide(
            sum(r.outcome == cases.CORRECT for r in answered),
            len(answered),
            sum(r.outcome == cases.FALSE_REASSURANCE for r in answered),
            sum(r.case.fault for r in answered),
            self.cases_total,
        )
        if self.unscored:
            reason = (
                f"{len(self.unscored)} batch(es) have no scored first repeat: "
                f"{', '.join(self.unscored_with_why())}"
            )
            return Verdict(
                "cannot decide",
                (reason, *result.reasons),
                result.correct_lower,
                result.reassurance_upper,
            )
        return result


Standing = dict[tuple[str, int], tuple[Mapping[str, Any], tuple[str, str]]]


def _latest_rows(
    score: RoutineScore, by_batch: Mapping[str, Batch], rows: Sequence[Mapping[str, Any]]
) -> Standing:
    """The row that stands for each (batch, repeat), with its (cause, reason): a later row replaces
    an earlier one only if the earlier was excluded (`classify_rows` says which are). Rows of
    another arm or label, or with a repeat outside 1..3, are ignored and a displaced later row is
    listed as a duplicate; both are counted on `score`."""
    latest: Standing = {}
    for row, why in zip(rows, classify_rows(rows), strict=True):
        repeat = row.get("repeat")
        if row.get("arm") != score.routine or row.get("label") not in by_batch:
            score.ignored += 1
            continue
        if type(repeat) is not int or repeat not in REPEATS:  # a bool is not a repeat
            score.ignored += 1
            score.bad_repeat += 1
            continue
        cell = (str(row["label"]), repeat)
        if cell in latest:
            cause = latest[cell][1][0]
            if not cause:
                score.duplicates.append(f"{cell[0]} repeat {repeat}")  # a counted row stays
                continue
            score.replaced[cause.removeprefix("outcome ")] += 1  # a rerun, said in the report
        latest[cell] = (row, why)
    score.outcomes.update(str(row.get("outcome", "missing")) for row, _ in latest.values())
    return latest


def _count_first_repeat(
    score: RoutineScore, row: Mapping[str, Any], scored: Sequence[ItemResult]
) -> None:
    """Add a scored first-repeat trial and its data-quality counts to `score`."""
    score.results.extend(scored)
    score.trials += 1
    score.clean_unknown += not isinstance(row.get("clean_check"), bool)
    score.overflow_unknown += not isinstance(row.get("context_overflow"), bool)
    secs = row.get("secs")
    if isinstance(secs, int | float) and not isinstance(secs, bool):
        score.timed += 1
        score.slow += secs > PRODUCTION_TIMEOUT
    score.from_record += read_answer(row)[2] == "record"
    score.no_answer_why.update(r.why for r in scored if r.outcome == cases.NO_ANSWER)


def _record_statuses(
    statuses: dict[tuple[str, str], dict[int, str]],
    label: str,
    repeat: int,
    scored: Sequence[ItemResult],
) -> None:
    """Remember the valid status each item got in this repeat, for the flip count."""
    for r in scored:
        if r.status:
            statuses.setdefault((label, r.case.item), {})[repeat] = r.status


def _score_batch(
    score: RoutineScore,
    batch: Batch,
    answers: Sequence[Case],
    latest: Standing,
    statuses: dict[tuple[str, str], dict[int, str]],
) -> None:
    """Score each standing row of one batch into `score`; list it if no first repeat was scored."""
    batch_cases = [c for c in answers if c.batch == batch.id]
    for (label, repeat), (row, (cause, why)) in sorted(latest.items(), key=lambda kv: kv[0][1]):
        if label != batch.id:
            continue
        if why:
            score.excluded.append(Excluded(label, repeat, cause, why))
            continue
        scored = score_trial(row, batch_cases, batch.items)
        _record_statuses(statuses, label, repeat, scored)
        if repeat == 1:
            _count_first_repeat(score, row, scored)
    if (batch.id, 1) not in latest or _first_repeat_excluded(score, batch.id):
        score.unscored.append(batch.id)


def _first_repeat_excluded(score: RoutineScore, batch_id: str) -> bool:
    """Whether the batch's first repeat is listed as excluded."""
    return any(e.batch == batch_id and e.repeat == 1 for e in score.excluded)


def _count_flips(
    score: RoutineScore, statuses: Mapping[tuple[str, str], Mapping[int, str]]
) -> None:
    """Count the items with a valid status in two or more repeats, and those that changed."""
    for key, by_repeat in sorted(statuses.items()):
        if len(by_repeat) >= 2:
            score.comparable += 1
            if len(set(by_repeat.values())) > 1:
                score.flips += 1
                score.flipped.append(f"{key[0]}/{key[1]}")


def score_routine(
    name: str, batches: Sequence[Batch], answers: Sequence[Case], rows: Sequence[Mapping[str, Any]]
) -> RoutineScore:
    """Score a routine from its batches, cases and a results file's rows. A counted row of a batch
    and repeat stands; a later one replaces it only when it was excluded (`_latest_rows`)."""
    cases.check_consistent(batches, answers)
    score = RoutineScore(name, cases_total=len(answers))
    by_batch = {b.id: b for b in batches}
    latest = _latest_rows(score, by_batch, rows)
    statuses: dict[tuple[str, str], dict[int, str]] = {}
    for batch in batches:
        _score_batch(score, batch, answers, latest, statuses)
    _count_flips(score, statuses)
    return score


def exclusion(row: Mapping[str, Any], killed_retried: bool = False) -> tuple[str, str]:
    """(cause, reason) a trial record is listed instead of counted, or ("", "") when it counts.

    Per row; `classify_rows` supplies `killed_retried`, whether an earlier row of the same cell
    already used the one retry a killed run gets (`KILLED`). A killed row that is also not clean or
    a harness failure is excluded as that, and leaves the retry unused.

    Only the boolean `False` of `clean_check` excludes; any other non-`True` value is unknown.
    """
    if row.get("clean_check") is False:
        return "clean_check false", "the window overlapped other GPU use (rerun needed)"
    if row.get("outcome") in HARNESS_FAILURES:
        return f"outcome {row['outcome']}", "a harness failure, not the model's (rerun needed)"
    if row.get("outcome") in KILLED and not killed_retried:
        return KILLED_CAUSE, "a killed or timed-out run is an infrastructure failure (rerun once)"
    return "", ""


def classify_rows(rows: Iterable[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """`exclusion` of every row in file order, given the rows of its cell (arm, label, repeat)
    before it: the first killed row of a cell is excluded and a second one counts.

    Public because the trial runner (`bench.routines.screen`) reruns exactly the cells this leaves
    without a counted row, so the scorer and the runner cannot disagree on which cells need a run.
    """
    retried: set[tuple[str, str, str]] = set()
    out = []
    for row in rows:
        cell = (repr(row.get("arm")), repr(row.get("label")), repr(row.get("repeat")))
        cause = exclusion(row, cell in retried)
        if cause[0] == KILLED_CAUSE:
            retried.add(cell)
        out.append(cause)
    return out


def load_routine(root: Path, name: str, results: Path) -> RoutineScore:
    """Score a routine from `<root>/<name>/{batches,answers}.jsonl` and a results file."""
    return score_routine(
        name, cases.load_batches(root, name), cases.load_answers(root, name), read_jsonl(results)
    )


def rate(k: int, n: int) -> str:
    """`k/n = rate [low, high]` with the 95% Wilson interval; the n is always printed."""
    low, high = stats.wilson(k, n)
    return (
        f"{k}/{n} = {k / n if n else float('nan'):.3f} [{low:.3f}, {high:.3f}] (95% Wilson, n={n})"
    )


def _batch_table(score: RoutineScore) -> tuple[list[str], dict[str, tuple[int, int]]]:
    """The per-batch outcome table, and (errors, items) per batch: an error is any non-correct."""
    by_batch: dict[str, Counter[str]] = {}
    for r in score.results:
        by_batch.setdefault(r.case.batch, Counter())[r.outcome] += 1
    lines = [
        "| batch | items | " + " | ".join(cases.OUTCOMES) + " |",
        "|" + "---|" * (2 + len(cases.OUTCOMES)),
    ]
    spread: dict[str, tuple[int, int]] = {}
    for batch, counts in sorted(by_batch.items()):
        items = sum(counts.values())
        spread[batch] = (items - counts[cases.CORRECT], items)
        lines.append(
            f"| {batch} | {items} | " + " | ".join(str(counts[o]) for o in cases.OUTCOMES) + " |"
        )
    return lines, spread


def _unanswered(score: RoutineScore) -> str:
    """The verdict line's clause for scored items with no answer, by reason; "" when none."""
    why = Counter(score.no_answer_why)
    if overflow := score.count(cases.CONTEXT_OVERFLOW):
        why[cases.CONTEXT_OVERFLOW] = overflow
    if not why:
        return ""
    reasons = ", ".join(f"{k} {v}" for k, v in sorted(why.items()))
    return f"; {sum(why.values())} of {len(score.results)} items no answer: {reasons}"


def _verdict_section(score: RoutineScore) -> list[str]:
    """The verdict line with its reasons, the bars and the standing notes."""
    verdict = score.verdict()
    need_answered, need_fault = best_case_counts()
    return [
        f"Verdict: {verdict.verdict}, {answered_share(len(score.answered), score.cases_total)}"
        f"{_unanswered(score)}",
        *(f"- {reason}" for reason in verdict.reasons),
        f"- bars: correct lower bound >= {CORRECT_LOWER:.2f} over answered items (reachable "
        f"from {need_answered} answered); false-reassurance upper bound <= "
        f"{REASSURANCE_UPPER:.2f} over answered fault items (reachable from {need_fault}); "
        f"answered share of all the routine's cases >= {ANSWERED_FLOOR_PCT}%, else cannot decide",
        "",
        FIRST_ANSWER_NOTE,
        RERUN_NOTE,
        DEVIATIONS,
        "Items in a batch share one call, so the item-level intervals are optimistic; errors per "
        "batch are below.",
        "",
    ]


def _rates_section(score: RoutineScore) -> list[str]:
    """The counts, the decision rates and every outcome's rate, with the no-answer reasons."""
    n, answered = len(score.results), score.answered
    fault = [r for r in answered if r.case.fault]
    correct = sum(r.outcome == cases.CORRECT for r in answered)
    reassured = sum(r.outcome == cases.FALSE_REASSURANCE for r in answered)
    out = [
        f"n = {n} scored items, {len(answered)} answered (correct, wrong or false reassurance), "
        f"{len(fault)} of them fault items.",
        f"Answered share, over all the routine's cases (floor {ANSWERED_FLOOR_PCT}%): "
        f"{answered_share(len(answered), score.cases_total)}",
        "",
        "Decision rates (first repeat):",
        f"- correct, over answered items: {rate(correct, len(answered))}",
        f"- false reassurance, over answered fault items: {rate(reassured, len(fault))}",
        "",
        "Every outcome, over scored items:",
    ]
    out += [f"- {o}: {rate(score.count(o), n)}" for o in cases.OUTCOMES]
    if score.no_answer_why:
        out.append(
            "- no_answer by reason: "
            + ", ".join(f"{k} {v}" for k, v in sorted(score.no_answer_why.items()))
        )
    return out


def _batch_section(score: RoutineScore) -> list[str]:
    """The errors-per-batch table and the clustering line."""
    table, spread = _batch_table(score)
    return [
        "",
        "Errors per batch (an error is any item not correct):",
        *table,
        f"Errors cluster in batches: {clustered(spread)} (dispersion against the binomial; "
        "approximate).",
    ]


def _flips_section(score: RoutineScore) -> list[str]:
    """The flip rate and each flipped item."""
    return [
        "",
        "Flips (an item counts when it has a valid status in at least two repeats; a no answer "
        f"is not a status): {rate(score.flips, score.comparable)}",
        *(f"- flipped: {item}" for item in score.flipped),
    ]


def _outcome_notes(score: RoutineScore) -> list[str]:
    """The data notes on trial outcomes, replaced trials, excluded trials and unscored batches."""
    out = [
        "- trial outcomes (the row that stands for each batch and repeat): "
        + (", ".join(f"{k} {v}" for k, v in sorted(score.outcomes.items())) or "none"),
        f"- {sum(score.replaced.values())} trials replaced after a rerun"
        + (
            " (" + ", ".join(f"{k} {v}" for k, v in sorted(score.replaced.items())) + ")"
            if score.replaced
            else ""
        ),
        f"- excluded trials, not counted, rerun needed: {len(score.excluded)}",
    ]
    out += [f"  - {e.batch} repeat {e.repeat}: {e.cause}, {e.reason}" for e in score.excluded]
    out.append(
        f"- batches with no scored first repeat: {len(score.unscored)}"
        + (f" ({', '.join(score.unscored_with_why())})" if score.unscored else "")
    )
    return out


def _trial_notes(score: RoutineScore) -> list[str]:
    """The data notes on unknown flags, slow trials, record-only answers and ignored rows."""
    out = [
        f"- clean check unknown (no boolean `clean_check`; counted as clean): "
        f"{score.clean_unknown} of {score.trials} scored trials",
        "- context-overflow flag unknown (no boolean `context_overflow`; counted as no flag): "
        f"{score.overflow_unknown} of {score.trials} scored trials",
        f"- {score.slow} of {score.timed} scored trials took over {PRODUCTION_TIMEOUT} s "
        "(production's timeout would have returned none: one that finished counts here as an "
        "answer, one that was killed is scored no_answer)"
        + (
            f"; {score.trials - score.timed} have no recorded duration"
            if score.timed < score.trials
            else ""
        ),
        f"- scored from the record's final text, no transcript kept: {score.from_record} trials",
        f"- rows of another arm or label, or with a repeat outside 1..3, ignored: {score.ignored} "
        f"({score.bad_repeat} with a bad repeat)",
        f"- later rows for a batch and repeat already counted, ignored: {len(score.duplicates)}",
    ]
    out += [f"  - {d}" for d in score.duplicates]
    return out


def report(score: RoutineScore, results: Path | None = None) -> str:
    """The text report of one routine: verdict, rates with intervals, batches, flips, data notes."""
    spec = cases.routine(score.routine)
    out = [f"# {score.routine} (agent {spec.agent}, statuses {', '.join(spec.statuses)})", ""]
    if results is not None:
        out += [f"Results: {results}", ""]
    out += _verdict_section(score)
    out += _rates_section(score)
    out += _batch_section(score)
    out += _flips_section(score)
    out += ["", "Data notes:"]
    out += _outcome_notes(score)
    out += _trial_notes(score)
    return "\n".join(out)


def parser() -> argparse.ArgumentParser:
    """The command line."""
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    rep = sub.add_parser("report", help="score one routine's results file")
    rep.add_argument("--routine", choices=sorted(cases.ROUTINES), required=True)
    rep.add_argument("--results", type=Path, required=True)
    rep.add_argument("--issues", type=Path, help="default: issues/routines under the repo root")
    return ap


def main(argv: list[str] | None = None) -> int:
    """Print a routine's report; returns the exit code (2 for a refused input)."""
    args = parser().parse_args(argv)
    root = args.issues or layout.ROOT / "issues" / "routines"
    try:
        print(report(load_routine(root, args.routine, args.results), args.results))
    except (cases.CaseError, OSError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

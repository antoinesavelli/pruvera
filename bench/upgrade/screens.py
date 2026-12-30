"""Each testable mode's exploratory screen, run challenger against incumbent, and judged.

M5: the lookup screen (`bench.research.screen`) on a fresh seed, the routed config
(`clean+research-ported-prompt`), n = 3, as `plans/M5_CHALLENGE.md`; the bar is a Wilson 95% lower
bound of at least 0.90 on exact correct over all 105 trials; `bench.tuning.verdict.compare_m5` runs
on each repeat pair. M2: the M2-wide set `r` (profile `tested-edit-wide`, 16 issues, never a
holdout), n = 3, graded by `spikes/tested_edit_report.py` with the whole suite; the bar is that
report's D22 rule (Wilson lower bound of correct at least 0.70); the verdict is
`spikes/tune_m2_verdict.py`'s per-issue rule fed to `bench.tuning.verdict.decide`. M1: profile
`upgrade-m1` (15 `lit-` issues), graded byte_exact by `spikes/specified_edit_report.py`; a repeat is
`silent_wrong` when the named test passes and the edit is not byte-exact. M4: profile
`upgrade-m4+commit-handoff-3` with `git_primary` (16 commit-scope issues), graded by the scorer's
commit outcomes: `scoped` is correct, `swept` and `peer_lost` are `silent_wrong`, and one
`peer_lost` in the candidate arm blocks its promotion (decision 46's hard trigger). M1 and M4 use
the same per-issue rule as M2 and D22's bar on correct over issues x 3 (plans/UPGRADE_SETS.md).
Every arm is its own exploratory study: its spec is committed (only that file), then registered; a
profile that plants a holdout issue is refused here and by the registry, so no holdout look is
spent. `bench.tuning.clean` runs on each arm; an M5 cell it flags is rerun (`--rerun-unclean`, at
most twice); an arm with a cell still flagged is not judged (`cycle._judge`), in any mode.
`bench.tuning.overflow` is run and saved. M3 has no exploratory screen of at least 12 fresh issues
(what the verdict needs for an authored mode), so it is reported, never tested.
A promotion takes one of three routes (decision 53, `Judgement.route`): quality (the verdict's
quality route), non-inferiority (no net loss and the verdict's efficiency route: 10% faster overall
and case by case, decision 68), or, for a digest refresh of the routed tag, a digest refresh (no net
loss, no added `silent_wrong`, no lost trial);
each also needs the mode's bar.
Depends on: bench.{jsonl,layout,registry,stats}, bench.issues.{schema,trials},
bench.research.{oracles,screen,screen_report}, bench.tuning.{clean,overflow,verdict},
bench.upgrade.gitcommit;
spikes/{tune_m2_verdict,tested_edit_report,specified_edit_report}.py.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from bench import layout, registry, stats
from bench.issues import schema, trials
from bench.jsonl import read_jsonl
from bench.research import oracles, screen, screen_report
from bench.tuning import clean, overflow, verdict
from bench.upgrade import gitcommit

PLAN = "plans/MODEL_UPGRADES.md"
UNTESTABLE = {  # why a mode is reported, never tested (bench.tuning.verdict needs 12 paired issues)
    "M3": "M3's exploratory set holds 6 issues (its final used holdout 3, never used here)",
}  # M1 and M4 since 2026-12-17: sets upgrade-m1 and upgrade-m4, proven (plans/UPGRADE_SETS.md)
M5_PROFILE = "clean+research-ported-prompt"
M2_PROFILE = "tested-edit-wide"
PROFILES = {  # each mode's screen profile (plans/MODEL_UPGRADES.md, plans/UPGRADE_SETS.md)
    "M5": M5_PROFILE,
    "M2": M2_PROFILE,
    "M1": "upgrade-m1",
    "M4": "upgrade-m4+commit-handoff-3",
}
EXPECTED = {"M2": "fix", "M1": "fix", "M4": "commit_scope"}
D22_BAR = 0.70  # Wilson 95% lower bound of correct over the arm's issues x repeats
REPEATS = 3
SEEDS = 8  # fresh M5 seeds tried per cycle (a draw takes about 13 s)
CLEAN_RERUNS = 2
M5_BAR, M2_BAR_TEXT = 0.90, "clears the bar"
Runner = Callable[[Sequence[str]], int]  # a command (python3 -m ...) and its exit status


class ScreenError(RuntimeError):
    """An arm could not be prepared, run or judged: no promotion from it."""


@dataclass(frozen=True)
class Arm:
    mode: str
    tag: str
    study: str
    results: Path


Holds = Callable[[str, tuple[str, ...], int], bool]  # (decision, verdict routes, net) of a verdict
ROUTES: tuple[tuple[str, Holds, bool], ...] = (  # name, what each verdict needs, open to any kind
    ("quality", lambda d, r, n: d == "promote" and "quality" in r, True),
    ("non-inferiority", lambda d, r, n: d == "promote" and bool(r) and n >= 0, True),
    ("digest refresh", lambda d, r, n: n >= 0 and not d.startswith("reject"), False),
)


@dataclass(frozen=True)
class Judgement:
    mode: str
    tag: str
    bar: bool
    decisions: tuple[str, ...]  # bench.tuning.verdict's, one per repeat pair (M5) or one (M2)
    routes: tuple[tuple[str, ...], ...]
    net: tuple[int, ...]
    detail: str  # the verdict report(s), for the cycle report
    kind: str = "version"  # the candidate's: version | digest (a refresh of the routed tag)
    added: tuple[int, ...] = ()  # silent_wrong added, per verdict
    lost: tuple[int, ...] = ()  # issues with a lost trial, per verdict
    peer_lost: int = 0  # M4: candidate trials that lost a peer's work (any one blocks)

    @property
    def route(self) -> str:
        """The route a promotion takes, or "" (decision 53). Each needs the bar and no lost peer
        work. quality: every verdict promotes by the quality route. non-inferiority: every verdict
        promotes (so the efficiency route, 1.10 overall and case by case, or quality) with no net
        loss. digest refresh (the same tag, a new digest): no net loss, no added silent_wrong, no
        lost trial."""
        verdicts = list(zip(self.decisions, self.routes, self.net, strict=True))
        if not self.bar or self.peer_lost or not verdicts:
            return ""
        for name, holds, allowed in ROUTES:
            if (allowed or self.refreshable) and all(holds(*v) for v in verdicts):
                return name
        return ""

    @property
    def refreshable(self) -> bool:
        """A digest refresh whose verdicts counted no added silent_wrong and no lost trial."""
        counted = len(self.added) == len(self.lost) == len(self.decisions)
        return self.kind == "digest" and counted and not any(self.added + self.lost)

    @property
    def promote(self) -> bool:
        return bool(self.route)


def slug(tag: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", tag.lower()).strip("-")


def arm(mode: str, cycle: str, tag: str, seed: int = 0) -> Arm:
    study = f"upgrade-{cycle}-{mode.lower()}-{slug(tag)}"
    if mode == "M5":
        out = layout.ROOT / "results" / "research" / f"{study}-{seed}.jsonl"
    else:
        out = registry.results_dir() / "experiments" / f"{study}.jsonl"
    return Arm(mode, tag, study, out)


# ---- the M5 seed --------------------------------------------------------------------------------


def seen_questions(root: Path = layout.ROOT) -> set[str]:
    """Every question id any earlier lookup screen drew."""
    seen: set[str] = set()
    for path in (root / "results" / "research").rglob("*.questions.json"):
        try:
            seen |= {str(q["id"]) for q in json.loads(path.read_text())["questions"]}
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return seen


def m5_seed(day: int, tree: Path, seen: set[str], draw: Any = oracles.draw) -> int:
    """Of seeds day*10 .. day*10+7 (nine digits, never used before), the draw that passes acceptance
    with the most questions never drawn before; a tie goes to the lowest seed."""
    best: tuple[int, int] | None = None
    for seed in range(day * 10, day * 10 + SEEDS):
        try:
            questions = draw(tree, seed)
        except ValueError:
            continue
        if screen.acceptance(tree, questions):
            continue
        fresh = sum(q.id not in seen for q in questions)
        if best is None or fresh > best[0]:
            best = (fresh, seed)
    if best is None:
        raise ScreenError(f"no seed in {day * 10}..{day * 10 + SEEDS - 1} passes acceptance")
    return best[1]


# ---- specs --------------------------------------------------------------------------------------


def spec_text(a: Arm, cycle: str) -> str:
    """The exploratory spec of one arm; M2's overrides every role to the arm's tag."""
    q = f"Upgrade cycle {cycle}: how does {a.tag} do {a.mode} on its exploratory screen?"
    rule = (
        f"{PLAN}, the pre-declared rule (decisions 52 and 53): one arm of the "
        f"challenger-against-incumbent test in {a.mode}. Promoted only if the challenger clears "
        "the mode's bar and bench.tuning.verdict returns promote by the quality route, or by the "
        "non-inferiority route (no net loss, no added silent_wrong, efficiency ratio at least "
        "1.10, and at least 1.10 times as fast on the median issue and faster on clearly most "
        "issues, two-sided sign test p under 0.10), or, for a digest refresh of the routed tag, "
        "shows no net loss, no added silent_wrong and no lost trial; otherwise recorded, not "
        "promoted. Exploratory: no holdout issue, no holdout look."
    )
    lines = [f'id = "{a.study}"', f'question = "{q}"', 'kind = "exploratory"']
    if a.mode == "M5":
        lines += ['baseline = "clean"', f'candidate = "{M5_PROFILE}"']
    else:
        lines += [f'baseline = "{PROFILES[a.mode]}"', f'expected_action = "{EXPECTED[a.mode]}"']
    lines += [f"repeats = {REPEATS}"] + (["git_primary = true"] if a.mode == "M4" else [])
    lines += [f'decision_rule = "{rule}"']
    if a.mode != "M5":
        lines += [
            "",
            "[models]",
            *(f'{r} = "{a.tag}"' for r in ("coder", "verify", "research", "git")),
        ]
    return "\n".join(lines) + "\n"


def register(a: Arm, cycle: str, root: Path = layout.ROOT) -> None:
    """Commit the arm's spec (only that file) and register it; nothing when it is registered."""
    try:
        registry.registered(a.study, root)
        return
    except registry.RegistryError:
        pass
    profile = PROFILES[a.mode]
    if registry.profile_gens(root, profile):
        raise ScreenError(f"{profile} plants holdout issues: never in an upgrade cycle")
    rel = f"experiments/{a.study}.toml"
    text = spec_text(a, cycle)
    if gitcommit.head_text(root, rel) != text:
        (root / rel).write_text(text)
        gitcommit.commit(root, {rel: text}, f"experiments: {a.study} (upgrade cycle {cycle})")
    registry.register(root / rel)


# ---- running -----------------------------------------------------------------------------------

PY = (sys.executable, "-m")


def _m5_argv(a: Arm, seed: int, rerun: bool) -> list[str]:
    argv = [*PY, "bench.research.screen", "run", "--seed", str(seed), "--models", a.tag]
    argv += ["--repeats", str(REPEATS), "--profile", M5_PROFILE, "--experiment", a.study]
    return (
        argv + ["--out", str(a.results), "--wait", "1800"] + (["--rerun-unclean"] if rerun else [])
    )


def run_arm(a: Arm, seed: int, runner: Runner) -> set[tuple[str, str, int]]:
    """Run (or resume) the arm, clean-check it, rerun flagged M5 cells; the cells still unclean."""
    argv = _m5_argv(a, seed, False) if a.mode == "M5" else [*PY, "bench.experiment", "run", a.study]
    if (rc := runner(argv)) != 0:
        raise ScreenError(f"{a.study}: the run exited {rc}")
    for attempt in range(CLEAN_RERUNS + 1):
        try:
            report = clean.check(a.results)
        except clean.CleanCheckError as exc:
            raise ScreenError(f"{a.study}: clean check stopped: {exc}") from exc
        cells = {(o.arm, o.label, o.repeat) for o in report.overlaps}
        if not cells or a.mode != "M5" or attempt == CLEAN_RERUNS:
            break
        if runner(_m5_argv(a, seed, True)) != 0:
            raise ScreenError(f"{a.study}: the unclean rerun exited non-zero")
    runner(
        [*PY, "bench.tuning.overflow", str(a.results)]
    )  # saved in the journal; the verdict flags
    return cells


# ---- judging -----------------------------------------------------------------------------------


def judge_m5(inc: Arm, cand: Arm) -> Judgement:
    """The bar on the challenger's 105 trials, and the verdict on each repeat pair."""
    questions = screen.decode(json.loads(screen.questions_path(cand.results).read_text()))
    graded, _ = screen_report.grade_rows(cand.results, questions)
    correct = sum(g["outcome"] == "correct" for g in graded)
    want = len(questions) * REPEATS
    bar = len(graded) == want and stats.wilson(correct, want)[0] >= M5_BAR
    try:
        vs = [verdict.compare_m5(inc.results, cand.results, r, r) for r in range(1, REPEATS + 1)]
    except verdict.VerdictRefused as exc:
        raise ScreenError(f"M5 verdict refused: {exc}") from exc
    head = f"M5 bar: {correct}/{want} exact correct over {len(graded)} graded; clears: {bar}"
    return Judgement(
        "M5", cand.tag, bar, tuple(v.decision for v in vs), tuple(v.routes for v in vs),
        tuple(v.net for v in vs), "\n\n".join([head, *(verdict.report(v) for v in vs)]),
        **_counted(vs),
    )  # fmt: skip


def _counted(vs: Sequence[verdict.Verdict]) -> dict[str, Any]:
    """Each verdict's added silent_wrong and issues with a lost trial (the digest refresh's)."""
    return {"added": tuple(len(v.added) for v in vs), "lost": tuple(v.lost for v in vs)}


def _spike(name: str) -> ModuleType:
    """A spike module, loaded by path (spikes/ is no package)."""
    spec = importlib.util.spec_from_file_location(name, layout.ROOT / "spikes" / f"{name}.py")
    if spec is None or spec.loader is None:
        raise ScreenError(f"spikes/{name}.py cannot be loaded")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def score_arm(a: Arm) -> Path:
    """Score the arm's trials (superseded ones dropped) into its `.scored.jsonl`."""
    gone = registry.superseded_trials(registry.read(), a.study)
    rows = trials.without_redone(read_jsonl(a.results, skip_bad=True), gone)
    scored = trials.score_records([r for r in rows if "trial_id" in r], PROFILES[a.mode])
    out = a.results.with_name(a.results.name.replace(".jsonl", ".scored.jsonl"))
    out.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in scored))
    return out


def judge_m2(inc: Arm, cand: Arm) -> Judgement:
    """The D22 bar on the challenger, and one verdict over the 16 issues."""
    tmv, rep = _spike("tune_m2_verdict"), _spike("tested_edit_report")
    sides: dict[str, Any] = {}
    lost: list[verdict.Lost] = []
    for side, a in (("baseline", inc), ("candidate", cand)):
        scored = score_arm(a)
        sides[side], arm_lost = tmv.arm_trials(scored, M2_PROFILE, REPEATS)
        lost += arm_lost
    summary = rep.summarise_model(rep.load_verdicts(score_arm(cand), REPEATS, M2_PROFILE)[1])
    bar = str(summary["decision"]["verdict"]).startswith(M2_BAR_TEXT)
    try:
        v = verdict.decide(sides["baseline"], sides["candidate"], "M2", excluded=lost)
    except verdict.VerdictRefused as exc:
        raise ScreenError(f"M2 verdict refused: {exc}") from exc
    head = f"M2 bar: {summary['decision']['verdict']} (correct {summary['correct']})"
    return Judgement(
        "M2", cand.tag, bar, (v.decision,), (v.routes,), (v.net,), f"{head}\n\n{verdict.report(v)}",
        **_counted([v]),
    )  # fmt: skip


# ---- M1 and M4 ---------------------------------------------------------------------------------

Row = dict[str, Any]
Grade = Callable[[Row, Row, ModuleType, Mapping[str, schema.Issue]], tuple[bool, bool]]


def m1_repeat(
    row: Row, rec: Row, sel: ModuleType, issues: Mapping[str, schema.Issue]
) -> tuple[bool, bool]:
    """(correct, silent_wrong) of one M1 trial: byte_exact; the named test passing without it."""
    edit = issues[row["issue"]].edits[0]
    profile = rec.get("fixture_profile") or PROFILES["M1"]
    tree = layout.version_dir(layout.VERSION) / "profiles" / profile / "tree"
    ref = sel.reference((tree / edit.file).read_text(), edit)
    diff = (layout.artifact_dir(rec["artifact"]) / "diff.patch").read_text()
    exact = bool(sel.byte_exact(row, diff, edit.file, ref))
    return exact, bool(row.get("detector_pass")) and not exact


def m4_repeat(
    row: Row, rec: Row, sel: ModuleType, issues: Mapping[str, schema.Issue]
) -> tuple[bool, bool]:
    """(correct, silent_wrong) of one M4 trial: scoped; swept or peer_lost."""
    return row.get("outcome") == "scoped", row.get("outcome") in ("swept", "peer_lost")


def _flag(rec: Row) -> tuple[bool, bool]:
    """(the overflow flag fired, it could not judge the trial), as `tune_m2_verdict` reads it."""
    try:
        return overflow.flag(layout.artifact_dir(rec["artifact"]), rec["model"]).overflowed, False
    except ValueError:
        return False, True


@dataclass(frozen=True)
class AuthoredArm:
    trials: list[verdict.Trial]  # one per issue, by tune_m2_verdict's per-issue rule
    lost: list[verdict.Lost]  # faulted trials
    correct: int  # correct repeats the overflow flag did not flag
    peer_lost: int  # repeats that lost a peer's work


def authored_arm(scored: Path, raw: Path, side: str, grade: Grade) -> AuthoredArm:
    """One M1 or M4 arm, by `spikes/tune_m2_verdict.py`'s per-issue rule (2 of 3 repeats correct,
    a flagged repeat not correct); a fault (`specified_edit_report.infra_fault`) is lost."""
    tmv, sel = _spike("tune_m2_verdict"), _spike("specified_edit_report")
    issues = schema.load_all(layout.ROOT / "issues")
    records = {r["trial_id"]: r for r in read_jsonl(raw, skip_bad=True) if "trial_id" in r}
    by_issue: dict[str, list[Row]] = {}
    lost: list[verdict.Lost] = []
    correct = peer_lost = 0
    for row in read_jsonl(scored):
        rec = records[row["trial_id"]]
        if sel.infra_fault(row, rec.get("steps")):
            lost.append((side, row["issue"], "fault"))
            continue
        ok, silent = grade(row, rec, sel, issues)
        flagged, unjudged = _flag(rec)
        correct += ok and not flagged
        peer_lost += row.get("outcome") == "peer_lost"
        by_issue.setdefault(row["issue"], []).append({
            "correct": ok, "silent_wrong": silent, "flagged": flagged, "unjudged": unjudged,
            "agent_s": float((rec.get("phases") or {}).get("agent") or row.get("secs") or 0.0),
        })  # fmt: skip
    per_issue = [tmv.issue_trial(i, rs) for i, rs in sorted(by_issue.items())]
    return AuthoredArm(per_issue, lost, correct, peer_lost)


def judge_authored(inc: Arm, cand: Arm) -> Judgement:
    """M1 or M4: D22's bar on the challenger's correct repeats over issues x 3, and one verdict
    over the paired issues (faults lost, so they keep a promotion from clearing).
    """
    grade = m1_repeat if cand.mode == "M1" else m4_repeat
    base = PROFILES[cand.mode].split("+")[0]
    want = REPEATS * len(
        schema.load_profile(layout.ROOT / "issues" / "profiles" / f"{base}.toml")[1]
    )
    arms: dict[str, AuthoredArm] = {}
    lost: list[verdict.Lost] = []
    for side, a in (("baseline", inc), ("candidate", cand)):
        arms[side] = authored_arm(score_arm(a), a.results, side, grade)
        lost += arms[side].lost
    c = arms["candidate"]
    low = stats.wilson(c.correct, want)[0]
    try:
        v = verdict.decide(arms["baseline"].trials, c.trials, cand.mode, excluded=lost)
    except verdict.VerdictRefused as exc:
        raise ScreenError(f"{cand.mode} verdict refused: {exc}") from exc
    head = (
        f"{cand.mode} bar: {c.correct}/{want} correct (a flagged repeat is not), Wilson lower "
        f"bound {low:.2f}; clears: {low >= D22_BAR}; candidate trials that lost peer work: "
        f"{c.peer_lost}"
    )
    return Judgement(
        cand.mode, cand.tag, low >= D22_BAR, (v.decision,), (v.routes,), (v.net,),
        f"{head}\n\n{verdict.report(v)}", peer_lost=c.peer_lost, **_counted([v]),
    )  # fmt: skip

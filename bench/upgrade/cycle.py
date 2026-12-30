"""The upgrade service's cycle: check, pull, test, decide, route, report.

The rule is `plans/MODEL_UPGRADES.md`.

One cycle a week, named by its ISO week (`2026w51`); the timer fires daily so a cycle cut short by a
reboot, or deferred by a busy machine, resumes within a day. Every step's result is saved in
`results/upgrade/<cycle>/state.json` before the next starts, and a step found there is not run
again; the trial runs themselves skip recorded cells. A promotion is guarded by `promotions.jsonl`
(an `applied` row is never applied again) and by edits that check the old value first. A run starts
only when no pruvera trial unit, bilancia newrepo run or other agent is active (`guards.busy`); a
promotion found while routing is frozen (`guards.frozen`) is held as a pending recommendation,
applied only by `apply`. An M4 arm records the live git agent's permission block as it starts and
ends; arms that ran under different blocks are not judged (decision 53). Commands: `dry-run`
(checks the library and prints the plan; writes nothing), `run`, `status`, `apply --cycle C
--mode M`, `revert --cycle C --mode M`. Machine paths come from `~/.config/pruvera/upgrade.toml`
(never a tracked file).
Depends on: bench.{layout,paths,runner}, bench.upgrade.{allowlist,guards,library,models,plan,record,
routing,screens}.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import fcntl
import hashlib
import json
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date
from functools import partial
from pathlib import Path
from typing import Any

from bench import layout, paths, runner
from bench.upgrade import allowlist, guards, library, models, record, routing, screens
from bench.upgrade.library import Candidate
from bench.upgrade.plan import Plan
from bench.upgrade.plan import describe as describe_plan
from bench.upgrade.plan import make as make_plan

CONFIG = Path.home() / ".config" / "pruvera" / "upgrade.toml"
ORDER = ("M5", "M1", "M4", "M2")  # the cheap screens first
KNOWN = (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
# A known failure is recorded on its step, the cycle goes on, and the unit fails at its end (the
# pager); anything else stops the unit at once.


class Deferred(RuntimeError):
    """The machine became busy: stop here, resume on a later run."""


# Seconds one arm's command may take. Each trial has its own watchdog (bench.runner's 600 s; the
# M5 screen's 300 s), so the arm's limit only catches a harness hang: the worst complete arm is
# 105 M5 trials x 300 s + its 1,800 s lock wait = 9.25 h, or 48 trials x 600 s = 8 h elsewhere.
# Seen: M1 and M4 trials of 60 to 100 s (45 to 75 min an arm), M2 sweep arms of 1 to 1.8 h.
ARM_LIMIT = 12 * 3600.0


@dataclass
class Ctx:
    syslib: Path  # system-library
    newrepo: Path  # bilancia's newrepo study
    freeze: Path  # the routing freeze directory
    store: Path  # Ollama's model store (disk check)
    live: Path  # the live global opencode config
    state: Path = record.STATE
    root: Path = layout.ROOT
    today: date = field(default_factory=date.today)
    fetch: library.Fetch = library.http_fetch
    installed: Callable[[], dict[str, str]] = models.installed
    ollama: models.Ollama = models.ollama
    fits: Callable[[str], tuple[bool, str]] = models.fits
    show: models.Show = models.show
    ctl: guards.Systemctl = guards.systemctl
    proc: Path = Path("/proc")
    run: routing.Run = routing.run  # the routing checks
    arm_run: routing.Run = partial(routing.run, limit=ARM_LIMIT)  # an arm's run and its reruns
    tester: Callable[[Ctx, dict[str, Any], str, list[Candidate]], None] | None = None


def load_ctx(path: Path = CONFIG) -> Ctx:
    """The machine's paths, from the local config file."""
    doc = tomllib.loads(path.read_text())
    keys = ("system_library", "bilancia_newrepo", "freeze_dir", "model_store")
    syslib, newrepo, freeze, store = (Path(doc[k]).expanduser() for k in keys)
    return Ctx(syslib, newrepo, freeze, store, Path(paths.PATHS.opencode_global))


# ---- state -------------------------------------------------------------------------------------


def cycle_id(day: date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year}w{week:02d}"


def _path(ctx: Ctx, cycle: str) -> Path:
    return ctx.state / cycle / "state.json"


def save(ctx: Ctx, doc: dict[str, Any]) -> None:
    path = _path(ctx, doc["cycle"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1, sort_keys=True))
    tmp.replace(path)


def open_cycle(ctx: Ctx) -> dict[str, Any] | None:
    """The unfinished cycle, else this week's if it has not run, else None."""
    for path in sorted(ctx.state.glob("*/state.json")):
        doc: dict[str, Any] = json.loads(path.read_text())
        if not doc["done"]:
            return doc
    cycle = cycle_id(ctx.today)
    if _path(ctx, cycle).exists():
        return None
    doc = {"cycle": cycle, "day": ctx.today.strftime("%Y%m%d"), "done": False, "plan": None}
    doc.update(steps={}, outcomes={})
    save(ctx, doc)
    return doc


def step(ctx: Ctx, doc: dict[str, Any], key: str, fn: Callable[[], Any]) -> Any:
    """`fn()` once per cycle: its saved result after the first run, `{"error": ...}` on a known
    failure (not retried)."""
    if key not in doc["steps"]:
        try:
            doc["steps"][key] = fn()
        except Deferred:
            raise
        except KNOWN as exc:
            doc["steps"][key] = {"error": f"{type(exc).__name__}: {exc}"}
        save(ctx, doc)
        record.append(
            ctx.state / "log.jsonl", cycle=doc["cycle"], step=key, result=doc["steps"][key]
        )
    return doc["steps"][key]


def _clear(ctx: Ctx) -> None:
    why = guards.busy(ctx.ctl, ctx.proc)
    if why:
        raise Deferred("; ".join(why))


# ---- plan and models ---------------------------------------------------------------------------


def build_plan(ctx: Ctx) -> Plan:
    """This cycle's plan, read-only."""
    return make_plan(
        allowlist.load(ctx.root / "policy" / "model-upgrades.toml"), ctx.live.read_text(),
        (ctx.syslib / routing.YAML).read_text(), ctx.fetch, ctx.installed(),
        record.decided(ctx.state),
    )  # fmt: skip


def prepare(ctx: Ctx, c: Candidate, keep_gb: float) -> dict[str, Any]:
    """Disk check, pull, copy, build and fit probe of one candidate."""
    if c.pull:
        ok, disk = models.disk_ok(ctx.store, c.weights, keep_gb)
        if not ok:
            return {"ok": False, "detail": f"not pulled: {disk}"}
    _clear(ctx)
    models.fetch(c, ctx.ollama)
    have = ctx.installed()
    models.check_digest(c, have)
    models.build(c, have, ctx.ollama, ctx.show)
    fit, detail = ctx.fits(c.tag)
    return {"ok": fit, "detail": detail + ("" if fit else ": spills, not tested")}


# ---- testing -----------------------------------------------------------------------------------


def _judged(doc: dict[str, Any], mode: str) -> list[screens.Judgement]:
    out = []
    for key, val in doc["steps"].items():
        if key.startswith(f"judge:{mode}:") and "error" not in val:
            out.append(screens.Judgement(**{k: _tuples(v) for k, v in val.items()}))
    return out


def _tuples(v: Any) -> Any:
    return tuple(_tuples(x) for x in v) if isinstance(v, list) else v


def _register(a: screens.Arm, cycle: str) -> str:
    screens.register(a, cycle)
    return "registered"


def _run(a: screens.Arm, seed: int, ctx: Ctx) -> list[tuple[str, str, int]]:
    return sorted(screens.run_arm(a, seed, ctx.arm_run))


def _judge(
    inc: screens.Arm, a: screens.Arm, unclean: dict[str, Any], kind: str = "version"
) -> dict[str, Any]:
    """The judgement of one candidate arm (`kind`: version or digest); an arm whose run failed, or
    that shared the GPU with other work, cannot be judged. Another candidate's failure is not this
    one's."""
    mine = [unclean[s] for s in (inc.study, a.study)]
    if any(isinstance(cells, dict) for cells in mine):
        return {"error": "an arm did not run"}
    if shared := sum(len(cells) for cells in mine):
        return {"error": f"{shared} trials overlapped other GPU work: tested again next cycle"}
    judge = {"M5": screens.judge_m5, "M2": screens.judge_m2}.get(a.mode, screens.judge_authored)
    j = judge(inc, a)
    return dataclasses.asdict(dataclasses.replace(j, kind=kind))


def _seed(doc: dict[str, Any]) -> int:
    tree = runner.load_profile(layout.VERSION, "clean").tree
    return screens.m5_seed(int(doc["day"]), tree, screens.seen_questions())


def test_mode(ctx: Ctx, doc: dict[str, Any], mode: str, cands: list[Candidate]) -> None:
    """Register, run and judge the incumbent and each candidate in one mode."""
    cycle = doc["cycle"]
    seed = step(ctx, doc, "seed:M5", partial(_seed, doc)) if mode == "M5" else 0
    if isinstance(seed, dict):  # no fresh seed: nothing in M5 can be judged this cycle
        for c in cands:
            step(ctx, doc, f"judge:{mode}:{c.tag}", partial(dict, error=f"no seed: {seed}"))
        return
    inc = screens.arm(mode, cycle, doc["plan"]["routed"][mode], seed)
    arms = [screens.arm(mode, cycle, c.tag, seed) for c in cands]
    unclean: dict[str, Any] = {}
    for a in [inc, *arms]:
        step(ctx, doc, f"register:{a.study}", partial(_register, a, cycle))
        _clear(ctx)
        _pin(ctx, doc, a, "start")
        unclean[a.study] = step(ctx, doc, f"run:{a.study}", partial(_run, a, seed, ctx))
        _pin(ctx, doc, a, "end")
    for a, c in zip(arms, cands, strict=True):
        moved = _config_moved(doc, (inc.study, a.study))
        judge = partial(dict, error=moved) if moved else partial(_judge, inc, a, unclean, c.kind)
        step(ctx, doc, f"judge:{mode}:{a.tag}", judge)


PINNED = ("M4",)  # modes whose arms must run under one git agent permission block (decision 53)


def git_block(live: Path) -> str:
    """sha256 of the live global config's git agent permission block, which every trial reads."""
    block = json.loads(live.read_text()).get("agent", {}).get("git", {}).get("permission", {})
    return hashlib.sha256(json.dumps(block, sort_keys=True).encode()).hexdigest()


def _pin(ctx: Ctx, doc: dict[str, Any], a: screens.Arm, when: str) -> None:
    """Record the git block as an arm starts and ends (M4 only; once per cycle, as every step)."""
    if a.mode in PINNED:
        step(ctx, doc, f"config:{a.study}:{when}", partial(git_block, ctx.live))


def _config_moved(doc: dict[str, Any], studies: Sequence[str]) -> str:
    """Why the arms ran under different git blocks, or "" (a candidate so voided is tested again
    next cycle, since only a judged one is decided)."""
    seen = {
        v if isinstance(v, str) else f"unread ({v.get('error')})"
        for k, v in doc["steps"].items()
        if k.startswith("config:") and k.split(":")[1] in studies
    }
    if any(v.startswith("unread") for v in seen):
        return f"the git agent's permission block could not be read: {sorted(seen)}"
    if len(seen) > 1:
        return (
            f"the git agent's permission block changed between or during the arms: {sorted(seen)}"
        )
    return ""


def test_all(ctx: Ctx, doc: dict[str, Any], plan: Plan) -> None:
    keep = allowlist.load(ctx.root / "policy" / "model-upgrades.toml").min_free_disk_gb
    ready = []
    for c in plan.test:
        got = step(ctx, doc, f"model:{c.tag}", partial(prepare, ctx, c, keep))
        if got.get("ok"):
            ready.append(c)
    for mode in ORDER:
        cands = [c for c in ready if mode in c.modes]
        if cands:
            (ctx.tester or test_mode)(ctx, doc, mode, cands)


# ---- deciding and routing ----------------------------------------------------------------------


def _why(day: str, cycle: str, mode: str, old: str, new: str, j: screens.Judgement | None) -> str:
    base = f"{day} ({old} -> {new}), pruvera upgrade service, cycle {cycle}"
    if j is None:
        return f"{base}: the owner's revert of the cycle's promotion."
    return (
        f"{base}, on the owner's standing approval: {mode} bar cleared and bench.tuning.verdict "
        f"{'/'.join(j.decisions)}, the {j.route} route (net {'/'.join(map(str, j.net))}); "
        f"report results/upgrade/{cycle}/REPORT.md."
    )


def _change_of(
    ctx: Ctx, cycle: str, mode: str, old: str, new: str, j: screens.Judgement | None
) -> routing.Change:
    why = _why(ctx.today.isoformat(), cycle, mode, old, new, j)
    return routing.Change(mode, old, new, why, f"upgrade {cycle}", f"{cycle}-{mode}")


def _journal(ctx: Ctx, ch: routing.Change) -> Path:
    return ctx.state / f"undo-{ch.label}.json"


def _record_decision(
    ctx: Ctx, cycle: str, mode: str, old: str, new: str, j: screens.Judgement | None,
    day: str, lib: str,
) -> str:  # fmt: skip
    """The commit of a routing change's DECISIONS row, or '' when it is there already."""
    marker = f"upgrade cycle {cycle} {mode}" + ("" if j else " revert")
    evidence = _why(day, cycle, mode, old, new, j)
    evidence += f" Routed in system-library {lib[:7] or '(already at HEAD)'}."
    if j is not None:
        evidence += (
            f" Revert: `python3 -m bench.upgrade.cycle revert --cycle {cycle} --mode {mode}`."
        )
    return record.commit_decision(
        ctx.root, lambda n: record.decisions_row(n, day, mode, old, new, marker, evidence),
        marker, f"docs(decisions): {mode} routed to {new} ({marker})",
    )  # fmt: skip


def owed_decisions(ctx: Ctx) -> list[str]:
    """Commit the DECISIONS rows that were refused when their routing went live; the ones still
    refused."""
    owed = []
    for r in record.rows(ctx.state / "promotions.jsonl"):
        if "decisions_error" not in r:
            continue
        cycle, mode, new = r["cycle"], r["mode"], r["to"]
        try:
            js = _judged(_one(ctx, cycle), mode) if r["event"] == "applied" else [None]
            j = next(j for j in js if j is None or j.tag == new)
            _record_decision(ctx, cycle, mode, r["from"], new, j, r["t"][:10], r["library_commit"])
        except (*KNOWN, StopIteration) as exc:
            owed.append(f"{cycle} {mode}: {UNRECORDED}: {exc}")
    return owed


def change_routing(
    ctx: Ctx, cycle: str, mode: str, old: str, new: str, j: screens.Judgement | None
) -> dict[str, str]:
    """Route `mode` from `old` to `new` in every place, then the DECISIONS row; the commits. A row
    that cannot be committed does not undo a routing that is live: it comes back as an error."""
    ch = _change_of(ctx, cycle, mode, old, new, j)
    journal = _journal(ctx, ch)
    routing.recover(journal, ctx.syslib, ch)
    before, wrote = routing.route_live(ctx.live, ch, ctx.run, journal)
    try:
        lib = routing.route_library(ctx.syslib, ch, ctx.run, journal)
    except KNOWN:
        routing.undo_live(ctx.live, ch, wrote, before)
        raise
    journal.unlink(missing_ok=True)
    try:
        dec = _record_decision(ctx, cycle, mode, old, new, j, ctx.today.isoformat(), lib)
    except KNOWN as exc:
        return {"library_commit": lib, "decisions_error": f"{UNRECORDED}: {exc}"}
    return {"library_commit": lib, "decisions_commit": dec}


UNRECORDED = "routed, but its DECISIONS row is not committed"


def promote(
    ctx: Ctx, doc: dict[str, Any], mode: str, j: screens.Judgement, force_held: bool = False
) -> str:
    """Apply one promotion, or hold it; the outcome. Never applies the same cycle and mode twice,
    and never one the owner reverted."""
    cycle, ledger = doc["cycle"], ctx.state / "promotions.jsonl"
    old = doc["plan"]["routed"][mode]
    last = record.promotion(ctx.state, cycle, mode)
    settled = ("applied", "reverted") if force_held else ("applied", "reverted", "held")
    if last and last["event"] in settled:
        return f"{last['event']}: {last['to']}"
    ch = _change_of(ctx, cycle, mode, old, j.tag, j)
    routing.recover(_journal(ctx, ch), ctx.syslib, ch)  # also when routing is frozen by now
    frozen = guards.frozen(ctx.freeze, ctx.newrepo)
    now = set(routing.json_models(ctx.live.read_text(), mode))
    if now - {f"ollama/{old}", f"ollama/{j.tag}"}:
        frozen.append(f"{mode} is routed to {sorted(now)} now, not {old} as planned")
    if frozen:
        record.append(
            ledger, cycle=cycle, mode=mode, event="held", to=j.tag, why=frozen, **{"from": old}
        )
        return f"held: {j.tag} (pending recommendation: {'; '.join(frozen)})"
    record.append(ledger, cycle=cycle, mode=mode, event="applying", to=j.tag, **{"from": old})
    try:
        commits = change_routing(ctx, cycle, mode, old, j.tag, j)
    except KNOWN as exc:
        record.append(
            ledger, cycle=cycle, mode=mode, event="failed", to=j.tag, why=str(exc), **{"from": old}
        )
        again = f"python3 -m bench.upgrade.cycle apply --cycle {cycle} --mode {mode}"
        live = f"ollama/{j.tag}" in routing.json_models(ctx.live.read_text(), mode)
        state = "STILL IN THE LIVE CONFIG, put it back by hand" if live else "not routed"
        return f"failed: {j.tag} {state} ({exc}); once fixed: {again}"
    record.append(
        ledger, cycle=cycle, mode=mode, event="applied", to=j.tag, **commits, **{"from": old}
    )
    return f"promoted: {old} -> {j.tag} ({commits})"


def _outcome(j: screens.Judgement) -> str:
    """What `decided.jsonl` says of a judgement: a verdict of promote that takes no route (the bar
    missed, a net loss, lost peer work) is not a promotion."""
    if j.promote:
        return "promote"
    return f"not promoted: bar={j.bar} {'/'.join(j.decisions)}"


def _settled(j: screens.Judgement) -> bool:
    """Whether the candidate is decided for good: a promotion the harness's lost trials alone kept
    from clearing is not, so it is tested again next cycle."""
    if any(j.lost) and not j.promote and dataclasses.replace(j, lost=(0,) * len(j.lost)).promote:
        return False
    return "inconclusive" not in j.decisions or any(d.startswith("reject") for d in j.decisions)


TESTS_MAX = 3  # cycles that judge one candidate before "not clear" is its answer


def _tests(ctx: Ctx, mode: str, tag: str) -> int:
    """The cycles that have judged this candidate in this mode."""
    key = f"judge:{mode}:{tag}"
    done = (r for r in record.rows(ctx.state / "log.jsonl") if r.get("step") == key)
    return sum("error" not in r["result"] for r in done)


def _decided(ctx: Ctx, doc: dict[str, Any], mode: str, c: Candidate, outcome: str) -> str:
    row = {"cycle": doc["cycle"], "mode": mode, "digest": c.digest, "tag": c.tag}
    record.append(ctx.state / "decided.jsonl", **row, outcome=outcome)
    return outcome


def _closed(ctx: Ctx, mode: str, judged: list[screens.Judgement]) -> dict[str, str]:
    """tag -> outcome of each candidate that is not tested again."""
    return {
        j.tag: _outcome(j) for j in judged if _settled(j) or _tests(ctx, mode, j.tag) >= TESTS_MAX
    }


def _mode_outcome(ctx: Ctx, doc: dict[str, Any], mode: str, cands: list[Candidate]) -> str:
    judged = _judged(doc, mode)
    closed = _closed(ctx, mode, judged)
    for c in cands:  # a judged candidate is never tested again; one that errored is, next cycle
        if c.tag in closed:
            row = partial(_decided, ctx, doc, mode, c, closed[c.tag])
            step(ctx, doc, f"decided:{mode}:{c.tag}", row)
    winners = sorted((j for j in judged if j.promote), key=lambda j: -sum(j.net))
    if winners:
        return promote(ctx, doc, mode, winners[0])
    seen = "; ".join(f"{j.tag} bar={j.bar} {'/'.join(j.decisions)}" for j in judged)
    return f"not promoted: {seen or 'nothing judged'}"


def decide(ctx: Ctx, doc: dict[str, Any], plan: Plan) -> None:
    """Each tested mode's outcome; every judged candidate goes to `decided.jsonl` once."""
    for mode in ORDER:
        cands = [c for c in plan.test if mode in c.modes]
        if cands:
            doc["outcomes"][mode] = _mode_outcome(ctx, doc, mode, cands)
            save(ctx, doc)


# ---- the run -----------------------------------------------------------------------------------


@contextlib.contextmanager
def locked(state: Path) -> Iterator[bool]:
    state.mkdir(parents=True, exist_ok=True)
    with (state / ".lock").open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _steps(doc: dict[str, Any], prefix: str) -> list[tuple[str, Any]]:
    return [(k[len(prefix) :], v) for k, v in doc["steps"].items() if k.startswith(prefix)]


def _lines(items: list[str], sep: str = "\n") -> str:
    return sep.join(items) or "none"


def sections(doc: dict[str, Any], plan: Plan) -> dict[str, str]:
    """The cycle report's sections."""
    outcomes = sorted(doc["outcomes"].items())
    kept = [plan.routed[m] for m, o in outcomes if o.startswith("promoted")]
    judged = [f"### {k}\n\n```\n{v.get('detail') or v}\n```" for k, v in _steps(doc, "judge:")]
    return {
        "Plan": describe_plan(plan),
        "Pulled and fit": _lines([f"- {k}: {v}" for k, v in _steps(doc, "model:")]),
        "Tested": _lines(judged, "\n\n"),
        "Outcome": _lines([f"- {m}: {o}" for m, o in outcomes]),
        "Superseded models (left on disk; deleting is the owner's call)": _lines(
            [f"- {t}" for t in kept]
        ),
    }


def finish(ctx: Ctx, doc: dict[str, Any], plan: Plan) -> None:
    """The report, the notice, and the cycle closed."""
    parts = sections(doc, plan)
    record.report(ctx.state, doc["cycle"], parts)
    doc["done"] = True
    save(ctx, doc)
    record.append(
        ctx.state / "log.jsonl", cycle=doc["cycle"], event="done", outcomes=doc["outcomes"]
    )


def failures(doc: dict[str, Any]) -> list[str]:
    """What went wrong in a cycle that finished: the unit then fails, which pages the owner."""
    steps = [
        f"{k}: {v['error']}"
        for k, v in doc["steps"].items()
        if isinstance(v, dict) and "error" in v
    ]
    bad = [
        f"{m}: {o}" for m, o in doc["outcomes"].items() if o.startswith("failed") or UNRECORDED in o
    ]
    return steps + bad


def run(ctx: Ctx) -> int:
    """One pass of the timer: 0, or 1 when the cycle finished with a failure in it, or a live
    routing change still has no committed DECISIONS row."""
    with locked(ctx.state) as got:
        if not got:
            print("another upgrade run holds the lock")
            return 0
        wrong = [*owed_decisions(ctx), *_cycle(ctx)]
        for line in wrong:
            print(line, file=sys.stderr)
    return 1 if wrong else 0


def _cycle(ctx: Ctx) -> list[str]:
    """The open or due cycle, as far as the machine lets it go; what went wrong if it ended."""
    doc = open_cycle(ctx)
    if doc is None:
        print("no cycle due")
        return []
    try:
        _clear(ctx)
        if doc["plan"] is None:
            doc["plan"] = build_plan(ctx).to_json()
            save(ctx, doc)
        plan = Plan.from_json(doc["plan"])
        if plan.test:
            with guards.chartladen_lowered(ctx.ctl):
                test_all(ctx, doc, plan)
    except Deferred as exc:
        record.append(ctx.state / "log.jsonl", cycle=doc["cycle"], event="deferred", why=str(exc))
        return []
    decide(ctx, doc, plan)
    finish(ctx, doc, plan)
    return [f"{doc['cycle']}: {line}" for line in failures(doc)]


def dry_run(ctx: Ctx) -> str:
    """The library check and the plan, with the guards' answers; nothing is written."""
    p = build_plan(ctx)
    busy = guards.busy(ctx.ctl, ctx.proc)
    frozen = guards.frozen(ctx.freeze, ctx.newrepo)
    keep = allowlist.load(ctx.root / "policy" / "model-upgrades.toml").min_free_disk_gb
    lines = [
        f"Dry run {ctx.today.isoformat()} (cycle {cycle_id(ctx.today)}): "
        "nothing pulled, tested or changed.",
        describe_plan(p),
    ]
    lines += [
        f"Disk for {c.tag}: {models.disk_ok(ctx.store, c.weights, keep)[1]}"
        for c in p.test
        if c.pull
    ]
    lines.append("Busy now: " + ("; ".join(busy) or "no"))
    lines.append("Routing frozen now: " + ("; ".join(frozen) or "no"))
    return "\n".join(lines)


def _one(ctx: Ctx, cycle: str) -> dict[str, Any]:
    return dict(json.loads(_path(ctx, cycle).read_text()))


def apply_held(ctx: Ctx, cycle: str, mode: str) -> str:
    """Apply a held promotion (the routing freeze must be gone)."""
    doc = _one(ctx, cycle)
    winners = sorted((j for j in _judged(doc, mode) if j.promote), key=lambda j: -sum(j.net))
    if not winners:
        return f"{cycle} {mode}: no promotion to apply"
    return promote(ctx, doc, mode, winners[0], force_held=True)


def revert(ctx: Ctx, cycle: str, mode: str) -> str:
    """Put back the routing an applied promotion replaced."""
    last = record.promotion(ctx.state, cycle, mode)
    if not last or last["event"] != "applied":
        return f"{cycle} {mode}: nothing applied to revert ({last and last['event']})"
    owed_decisions(ctx)  # the promotion's row comes before its revert's
    commits = change_routing(ctx, cycle, mode, last["to"], last["from"], None)
    record.append(
        ctx.state / "promotions.jsonl",
        cycle=cycle,
        mode=mode,
        event="reverted",
        to=last["from"],
        **commits,
        **{"from": last["to"]},
    )
    return f"reverted: {mode} back on {last['from']} ({commits})"


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("dry-run", "run", "status"):
        sub.add_parser(name)
    for name in ("apply", "revert"):
        p = sub.add_parser(name)
        p.add_argument("--cycle", required=True)
        p.add_argument("--mode", required=True, choices=sorted(allowlist.MODES))
    return ap


def _change(ctx: Ctx, cmd: str, cycle: str, mode: str) -> int:
    with locked(ctx.state) as got:
        if not got:
            print("an upgrade run holds the lock; try later", file=sys.stderr)
            return 75
        print(apply_held(ctx, cycle, mode) if cmd == "apply" else revert(ctx, cycle, mode))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    a = _parser().parse_args(argv)
    try:
        ctx = load_ctx()
    except (OSError, KeyError, tomllib.TOMLDecodeError) as exc:
        print(f"no usable {CONFIG}: {exc!r}", file=sys.stderr)
        return 64
    if a.cmd == "dry-run":
        print(dry_run(ctx))
    elif a.cmd == "run":
        return run(ctx)
    elif a.cmd == "status":
        promos = record.rows(ctx.state / "promotions.jsonl")[-10:]
        print("\n".join(json.dumps(r) for r in promos) or "no promotions")
    else:
        return _change(ctx, a.cmd, a.cycle, a.mode)
    return 0


if __name__ == "__main__":
    sys.exit(main())

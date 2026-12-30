"""The weekly production-watch report: per routed mode and ISO week, from the collector's rows.

The alert levels are `plans/PRODUCTION_WATCH.md` §5 (owner, 2026-12-12): **send back** when the
Wilson 95% lower bound of the failure rate is above 0.30 (the mirror of D22's routing bar) or a
mode's hard trigger fires; **watch** when the failure point estimate is above 0.30 with n >= 5 or
any failure was silent; **too few** under n = 5. Only on-route delegations in a real repo or a
`delegate_edit` sandbox are judged; scratch runs and off-route models are counted apart. A level is
the report's word, never a routing change: the owner decides.
Depends on: bench.{jsonl,paths,stats}, bench.watch.collect.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bench import paths
from bench.jsonl import read_jsonl
from bench.stats import wilson
from bench.watch.collect import CURRENT, FLAGS, ROUTES, Route

BAR = 0.30
MIN_N = 5
JUDGED_PLACES = ("repo", "dedit")
WINDOW_WEEKS = 4


def judged(row: dict[str, Any]) -> bool:
    """Rows that count toward a level: the mode's own task, on the routed model, in a real repo or a
    dedit sandbox."""
    return row["route"] == "on" and row["place"] in JUDGED_PLACES and row["typed"]


def hard_trigger(mode: str, rows: Sequence[dict[str, Any]]) -> tuple[str, str] | None:
    """The mode's own trigger, if it fired (§5's table): its level and what fired it."""
    if mode == "M2":
        silent_red = len([r for r in rows if r["silent"] and "suite_red" in r["flags"]])
        return ("send back", f"{silent_red} silent suite_red") if silent_red >= 2 else None
    risky = len([r for r in rows if "peer_risk" in r["flags"]]) if mode == "M4" else 0
    # a red needs one case read by hand: the report names it, the owner confirms the loss
    return (
        ("watch", f"{risky} peer_risk to read by hand (red if a peer's work was lost)")
        if risky
        else None
    )


def _tally(rows: Sequence[dict[str, Any]]) -> tuple[int, int, int]:
    """n, failed and silent."""
    return (
        len(rows),
        len([r for r in rows if not r["usable"]]),
        len([r for r in rows if r["silent"]]),
    )


def level(rows: Sequence[dict[str, Any]], mode: str) -> tuple[str, str]:
    """The §5 level of a window's judged rows, with the figures behind it."""
    n, failed, silent = _tally(rows)
    lo, hi = wilson(failed, n)
    trigger = hard_trigger(mode, rows)
    if n and lo > BAR:
        word = "send back"
    elif trigger:
        word = trigger[0]
    elif n < MIN_N:
        word = "too few"
    else:
        word = "watch" if failed / n > BAR or silent else "ok"
    figures = f"failed {failed}/{n}, Wilson [{lo:.2f}, {hi:.2f}], silent {silent}"
    return word, figures + (f"; {trigger[1]}" if trigger else "")


def last_weeks(now: datetime, count: int) -> set[str]:
    """The ISO weeks of the last `count` complete weeks before `now`."""
    this = now - timedelta(days=now.weekday())
    weeks = set()
    for back in range(1, count + 1):
        iso = (this - timedelta(weeks=back)).isocalendar()
        weeks.add(f"{iso.year}-W{iso.week:02d}")
    return weeks


def routing_drift(global_config: Path, paramo_config: Path | None) -> list[str]:
    """Routed pairs the live opencode configs no longer give the agent."""
    found = []
    for config in (global_config, paramo_config):
        if config is None or not config.exists():
            continue
        agents = json.loads(config.read_text()).get("agent") or {}
        for route in CURRENT:
            model = (agents.get(route.agent) or {}).get("model")
            if model is not None and model != f"ollama/{route.model}":
                found.append(f"{route.mode}: `{route.agent}` is on `{model}` in {config.name}")
    return found


def _load_cells(rows: list[dict[str, Any]]) -> tuple[str, str]:
    seen = [r for r in rows if r["journal_seen"]]
    if not seen:
        return "?", "?"
    return str(sum(r["loads"] for r in seen)), f"{sum(r['load_secs'] for r in seen):.0f}"


def _week_line(week: str, got: list[dict[str, Any]], mode: str) -> str:
    flags = Counter(f for r in got for f in r["flags"])
    n, failed, silent = _tally(got)
    cells = [week, n, n - failed, *(flags[f] for f in FLAGS), silent, *_load_cells(got)]
    return "| " + " | ".join(map(str, cells)) + f" | {level(got, mode)[0]} |"


def _mode_table(route: Route, rows: list[dict[str, Any]], weeks: list[str]) -> list[str]:
    before = "".join(
        f"; before: {r.model} from {r.commit}"
        for r in ROUTES
        if r.mode == route.mode and r != route
    )
    out = [
        f"### {route.mode}: `{route.agent}` on {route.model} (since {route.commit}{before})",
        "",
        "| Week | n | usable | " + " | ".join(FLAGS) + " | silent | loads | load s | level |",
        "|---" * (len(FLAGS) + 7) + "|",
    ]
    for week in weeks:
        got = [r for r in rows if r["week"] == week]
        if got:
            out.append(_week_line(week, got, route.mode))
    return out


def _mine(rows: list[dict[str, Any]], mode: str, judge: bool) -> list[dict[str, Any]]:
    return [r for r in rows if r["mode"] == mode and judged(r) == judge]


def _levels(rows: list[dict[str, Any]], now: datetime) -> list[str]:
    recent = last_weeks(now, WINDOW_WEEKS)
    out = ["## Levels", "", "| Mode | Window | Level | Figures |", "|---|---|---|---|"]
    for route in CURRENT:
        # The current model's own rows: a level is not carried over from the one it replaced.
        mine = [r for r in _mine(rows, route.mode, True) if r["created_ms"] >= route.since_ms]
        last = [r for r in mine if r["week"] in recent]
        for name, got in (("since routing", mine), (f"last {WINDOW_WEEKS} weeks", last)):
            word, figures = level(got, route.mode)
            out.append(f"| {route.mode} | {name} | **{word}** | {figures} |")
    return out


def _bucket(row: dict[str, Any]) -> str:
    if row["route"] == "off":
        return "off"
    return "place" if row["typed"] else "untyped"


def _not_judged(rows: list[dict[str, Any]]) -> list[str]:
    out = ["## Not judged", "", "| Mode | not its task | scratch or other | off-route model |"]
    out.append("|---|---|---|---|")
    for route in CURRENT:
        c = Counter(_bucket(r) for r in _mine(rows, route.mode, False))
        out.append(f"| {route.mode} | {c['untyped']} | {c['place']} | {c['off']} |")
    return out


def render(rows: list[dict[str, Any]], now: datetime, drift: list[str]) -> str:
    """The report as Markdown."""
    out = [
        f"# Production watch, {now:%Y-%m-%d}",
        "",
        "Private (results/ is local-only). Rule: `plans/PRODUCTION_WATCH.md` §5. Judged rows are",
        "on-route delegations of the mode's own task in a real repo or a `delegate_edit` sandbox;",
        "a level is the report's word, the owner decides any change of routing.",
        "",
    ]
    if drift:
        out += ["**Routing changed since the table in `bench/watch/collect.py`:**", ""]
        out += [f"- {d}" for d in drift] + [""]
    out += [*_levels(rows, now), "", "## Per week (judged rows)", ""]
    weeks = sorted({r["week"] for r in rows})
    for route in CURRENT:
        out += [*_mode_table(route, _mine(rows, route.mode, True), weeks), ""]
    unseen = len([r for r in rows if judged(r) and not r["journal_seen"]])
    note = (
        f"Loads and load seconds are `?` where the journals did not reach ({unseen} judged rows)."
    )
    return "\n".join([*out, *_not_judged(rows), "", note, ""])


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", type=Path, default=paths.STATE / "results/real/watch")
    ap.add_argument("--config", type=Path, default=Path(paths.PATHS.opencode_global))
    ap.add_argument("--paramo-config", type=Path, default=Path(paths.PATHS.repo) / "opencode.json")
    args = ap.parse_args(argv)
    rows = read_jsonl(args.out / "delegations.jsonl")
    now = datetime.now(UTC)
    text = render(rows, now, routing_drift(args.config, args.paramo_config))
    iso = now.isocalendar()
    path = args.out / f"{iso.year}-W{iso.week:02d}.md"
    path.write_text(text)
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())

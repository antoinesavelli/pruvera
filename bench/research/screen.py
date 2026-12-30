"""The research screen's command line: `dry-run` (CPU only), `run` (trials) and `report`.

`dry-run` draws the seed's questions from the pinned clean tree and checks the instrument's
acceptance. `run` writes the drawn questions once, then runs each model (smallest on disk first)
through 2 warm-ups and every repeat's shuffled questions, appending to one results file and
skipping cells already recorded. `report` grades the file and prints the tournament table
(`screen_report`). Design and pre-registration: `plans/RESEARCH_SCREEN.md` (§4 U4, §5).
Depends on: bench.{jsonl,layout,ledger,modelinfo,preflight,registry,runner},
bench.research (Question), bench.research.{grade,oracles,screen_report}, bench.tuning.clean
(`--rerun-unclean`); a built fixture.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence, Set
from pathlib import Path
from typing import Any

from bench import layout, ledger, modelinfo, preflight, registry, runner
from bench.jsonl import read_jsonl
from bench.research import Question, grade, oracles, screen_report
from bench.tuning import clean

AGENT = "research"
RESEARCH_MODEL = "gpt-oss:20b-64k"
WARMUPS = 2
Cell = tuple[str, str, int]  # model, label, repeat


class Refusal(Exception):
    """The inputs are not what the study needs; nothing is run or reported."""


# ---- questions file ----------------------------------------------------------------------------


def questions_path(out: Path) -> Path:
    """Where the drawn questions (with keys) are kept beside the results file."""
    return out.with_name(out.name + ".questions.json")


def encode(seed: int, questions: Sequence[Question]) -> dict[str, Any]:
    """The questions as JSON-able data; a set key is a sorted list."""
    rows = []
    for q in questions:
        key = sorted(q.key) if isinstance(q.key, frozenset) else q.key
        rows.append({**{f: getattr(q, f) for f in Question.__dataclass_fields__}, "key": key})
    return {"seed": seed, "questions": rows}


def decode(doc: dict[str, Any]) -> list[Question]:
    """The questions of a questions file."""
    return [
        Question(
            id=r["id"],
            template=r["template"],
            text=r["text"],
            kind=r["kind"],
            key=frozenset(r["key"]) if r["kind"] == "set" else r["key"],
            source_files=tuple(r["source_files"]),
            decoys=tuple(r["decoys"]),
        )
        for r in doc["questions"]
    ]


def check_questions(out: Path, seed: int, questions: Sequence[Question]) -> None:
    """Refuse when the questions file exists with different content; writes nothing."""
    path = questions_path(out)
    if path.exists() and json.loads(path.read_text()) != json.loads(
        json.dumps(encode(seed, questions))
    ):
        raise Refusal(f"{path} holds other questions: the seed or the fixture changed")


def write_questions(out: Path, seed: int, questions: Sequence[Question]) -> None:
    """Write the questions once; refuse when the file exists with different content."""
    check_questions(out, seed, questions)
    path, doc = questions_path(out), encode(seed, questions)
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")


def chosen_questions(tree: Path, source: Path) -> list[Question]:
    """The questions of a file made beforehand, each exactly as the tree's oracles give it now.

    A question whose key or wording another fixture produced, or a hand edit changed, is refused.
    """
    questions = decode(json.loads(source.read_text()))
    known = {q.id: q for pool in oracles.pools(tree)[0].values() for q in pool}
    if bad := sorted({q.id for q in questions if known.get(q.id) != q}):
        raise Refusal(f"{source}: not questions of this fixture's oracles: {bad[:5]}")
    if not questions or len({q.id for q in questions}) != len(questions):
        raise Refusal(f"{source}: no questions, or one twice")
    return questions


def graded_path(out: Path) -> Path:
    """Where `report` writes one graded row per trial."""
    return out.with_name(out.name + ".graded.jsonl")


# ---- dry run -----------------------------------------------------------------------------------


def acceptance(tree: Path, questions: Sequence[Question]) -> list[str]:
    """What is wrong with a draw: its size, and any source file that is not in the tree."""
    problems = []
    if len(questions) != len(oracles.TEMPLATES) * 5:
        problems.append(f"{len(questions)} questions drawn, not {len(oracles.TEMPLATES) * 5}")
    for q in questions:
        none_set = q.template == "A" and q.key == frozenset()
        problems += [
            f"{q.id}: source {s} is not in the tree"
            for s in q.source_files
            if not none_set and not (tree / s).exists()
        ]
    return problems


def dry_run(tree: Path, seed: int) -> int:
    """Print pool sizes, disagreements and the drawn questions; non-zero if acceptance fails."""
    pooled, dropped = oracles.pools(tree)
    print("pool sizes: " + " ".join(f"{t}={len(pooled[t])}" for t in oracles.TEMPLATES))
    print("disagreements: " + " ".join(f"{t}={dropped[t]}" for t in oracles.TEMPLATES))
    try:
        questions = oracles.draw(tree, seed)
    except ValueError as exc:
        print(f"ACCEPTANCE FAILED: {exc}")
        return 1
    for q in questions:
        shown = sorted(q.key) if isinstance(q.key, frozenset) else q.key
        print(f"{q.id}\t{q.template}\t{q.kind}\tkey={shown}\tsources={list(q.source_files)}")
        print(f"\tdecoys={list(q.decoys)}")
    problems = acceptance(tree, questions)
    print("\n".join(f"ACCEPTANCE FAILED: {p}" for p in problems) or "acceptance: ok")
    return 1 if problems else 0


# ---- run ---------------------------------------------------------------------------------------


def sizes_path(out: Path) -> Path:
    """Where the disk sizes seen at the first run are kept (a later re-pull changes nothing)."""
    return out.with_name(out.name + ".sizes.json")


def read_tags(tags: Path) -> dict[str, int]:
    """Disk bytes per model name in a saved `/api/tags` document."""
    return modelinfo.sizes_from_tags(json.loads(tags.read_text()))


def raw_sizes(models: Sequence[str], tags: Path | None = None) -> dict[str, int]:
    """Disk bytes per model, from a saved `/api/tags` document or the live Ollama."""
    sizes = modelinfo.model_sizes() if tags is None else read_tags(tags)
    missing = [m for m in models if m.removesuffix(":latest") not in sizes]
    if missing:
        raise Refusal(f"no disk size for {missing}: not in the Ollama tag list")
    return {m: sizes[m.removesuffix(":latest")] for m in models}


def _kept_sizes(out: Path) -> dict[str, int]:
    path = sizes_path(out)
    return {k: int(v) for k, v in json.loads(path.read_text()).items()} if path.exists() else {}


def record_sizes(out: Path, sizes: dict[str, int]) -> dict[str, int]:
    """The sizes on file, plus any new model; a changed size warns and the first one stands."""
    kept = _kept_sizes(out)
    for model, size in sizes.items():
        if kept.setdefault(model, size) != size:
            print(f"warning: {model} is now {size} bytes, not {kept[model]}: keeping the first")
    sizes_path(out).write_text(json.dumps(kept, indent=1, sort_keys=True) + "\n")
    return kept


def disk_gib(models: Sequence[str], out: Path, tags: Path | None = None) -> dict[str, float]:
    """GiB per model: the sizes recorded at the first run, else the saved tags or live Ollama."""
    kept = _kept_sizes(out)
    unknown = [m for m in models if m not in kept]
    sizes = {**raw_sizes(unknown, tags), **kept} if unknown else kept
    return {m: sizes[m] / 2**30 for m in models}


def warmups(model: str, questions: Sequence[Question]) -> list[tuple[Cell, str]]:
    """A model's warm-ups: the first questions drawn, at repeat 0; the report ignores them."""
    return [
        ((model, f"{screen_report.WARMUP}{i}", 0), q.text + grade.ANSWER_TAIL)
        for i, q in enumerate(questions[:WARMUPS], 1)
    ]


def scored_cells(
    model: str, questions: Sequence[Question], seed: int, repeats: int
) -> list[tuple[Cell, str]]:
    """A model's (model, label, repeat) cells and prompts, in run order."""
    return [
        ((model, q.id, r), q.text + grade.ANSWER_TAIL)
        for r in range(1, repeats + 1)
        for q in oracles.order(list(questions), seed, r)
    ]


def plan(
    models: Sequence[str],
    questions: Sequence[Question],
    seed: int,
    repeats: int,
    out: Path,
    rerun: Set[Cell] = frozenset(),
) -> list[tuple[Cell, str]]:
    """What is left to run: per model, its unrecorded cells, behind fresh warm-ups.

    A cell in `rerun` counts as not recorded: it runs again and its new row is appended (the
    latest row of a cell stands).

    A model with scored cells left is warmed up again, so a resumed run does not load it cold
    into a scored trial; a model with nothing left runs nothing.
    """
    done = recorded(out) - rerun
    todo: list[tuple[Cell, str]] = []
    for model in models:
        left = [cp for cp in scored_cells(model, questions, seed, repeats) if cp[0] not in done]
        todo += [*warmups(model, questions), *left] if left else []
    return todo


def recorded(out: Path) -> set[Cell]:
    """The cells whose latest row in a results file needs no rerun.

    A `harness_error` row, or one whose artifact is gone, is a lost cell and is retried; a cell's
    latest row stands, so a failed rerun after a good row makes it lost again.
    """
    if not out.exists():
        return set()
    latest = {(r["arm"], r["label"], int(r["repeat"])): r for r in read_jsonl(out) if r.get("arm")}
    return {
        cell
        for cell, r in latest.items()
        if r.get("artifact")
        and r.get("outcome") != "harness_error"
        and layout.artifact_dir(r.get("artifact", "")).is_dir()
    }


def trial_spec(cell: Cell, prompt: str, experiment: str = "") -> runner.TrialSpec:
    """One trial: the `research` agent on a model, labelled by question and repeat."""
    model, label, repeat = cell
    return runner.TrialSpec(
        agent=AGENT,
        model=model,
        prompt=prompt,
        label=label,
        arm=model,
        repeat=repeat,
        timeout=300,
        hang_seconds=200,
        experiment_id=experiment,
    )


def check_profile(out: Path, profile: str) -> None:
    """Refuse a results file that holds rows of another profile (a row without the field is fine).

    `recorded` keys cells on model, label and repeat, so a resume over another profile's rows
    would run nothing and credit that file to this run.
    """
    if not out.exists():
        return
    other = {p for r in read_jsonl(out) if (p := r.get("fixture_profile")) and p != profile}
    if other:
        raise Refusal(f"{out} holds rows of profile {sorted(other)}, not {profile!r}")


def check_experiment_rows(out: Path, experiment: str) -> None:
    """Refuse a registered run over a file holding rows of another (or no) experiment.

    `recorded` ignores `experiment_id`, so those rows would count as this run's cells and the
    registration would be credited with trials it never authorized.
    """
    if not experiment or not out.exists():
        return
    other = {e for r in read_jsonl(out) if (e := r.get("experiment_id", "")) != experiment}
    if other:
        raise Refusal(f"{out} holds rows of experiment {sorted(other)}, not {experiment!r}")


def check_writable(out: Path) -> None:
    """Refuse an `out` the run could not write, or a corrupt sizes file; creates nothing."""
    where = out.parent
    while not where.exists():
        where = where.parent
    if not where.is_dir() or not os.access(where, os.W_OK | os.X_OK):
        raise Refusal(f"cannot write under {where}: --out {out} could not be created")
    for path in (out, questions_path(out), sizes_path(out)):
        if path.exists() and not os.access(path, os.W_OK):
            raise Refusal(f"{path} is not writable")
    try:
        _kept_sizes(out)
    except (ValueError, AttributeError, TypeError) as exc:
        raise Refusal(f"{sizes_path(out)} is corrupt: {exc}") from None


def check_profile_name(profile: str) -> None:
    """Refuse a `+` profile that names no variant: it would skip the registry's variant test."""
    if "+" in profile and not ledger.variant_of(profile):
        raise Refusal(f"{profile!r} has a '+' but names no variant")


def _checks(
    out: Path, seed: int, questions: Sequence[Question], profile: str, experiment: str
) -> None:
    """Every read-only test of the files a run would extend or write; run again under the lock."""
    check_questions(out, seed, questions)
    check_profile(out, profile)
    check_experiment_rows(out, experiment)
    try:
        recorded(out)
    except (KeyError, TypeError, ValueError) as exc:
        raise Refusal(f"{out} holds a malformed row: {exc!r}") from None
    check_writable(out)


def _clear(wait: float, force: bool) -> None:
    """Wait for the machine to clear; RuntimeError when it stays blocked and `force` is off."""
    if (blocked := preflight.wait_clear(wait)) and not force:
        raise RuntimeError(f"trials blocked: {[p.code for p in blocked]}")


def _check_first_trial(
    fx: runner.Fixture, todo: list[tuple[Cell, str]], wait: float, force: bool
) -> None:
    """Refuse what the first trial would, before the study is marked started; no trial, no check."""
    if todo:
        _clear(wait, force)
        runner.check_fixture(fx)
        runner.require_caps()
        runner.require_agent_tools(None)


def _authorize(experiment: str, profile: str, out: Path) -> str:
    """`registry.authorize` for a screen of `profile` (the candidate); Refusal if it says no."""
    try:
        return registry.authorize(
            experiment, {"baseline": "clean", "candidate": profile}, None, out
        )
    except registry.RegistryError as exc:
        raise Refusal(str(exc)) from None


def run(
    seed: int,
    models: Sequence[str],
    repeats: int,
    out: Path,
    wait: float = 120.0,
    force: bool = False,
    tags: Path | None = None,
    profile: str = "clean",
    experiment: str = "",
    rerun: Set[Cell] = frozenset(),
    source: Path | None = None,
) -> Path:
    """Run the screen (resumable); returns the results file. Cells in `rerun` run again.
    `source` is a questions file made beforehand; without it `seed` draws them.

    A `+variant` profile, or one that plants holdout issues, is a candidate run: it needs a live
    registration (`experiment`) whose baseline is `clean` and whose candidate is `profile`, as
    `registry.authorize` checks for `trials.run_arms`; otherwise `Refusal`. Nothing is written
    until every check has passed:
    an unregistered run is refused first, then the profile, questions, model sizes and results
    file are checked, then the session lock is taken, the file checks are repeated, the machine,
    fixture and agent tools are checked as the first trial would (if one is left to run), and the
    registration is authorized (which records the study as started); only then are the questions
    and sizes written. A registered run refuses a file holding rows of another experiment.
    """
    check_profile_name(profile)
    if not experiment:
        _authorize("", profile, out)  # nothing registered: refuses a candidate or a holdout one
    if repeats < 1 or not any(models):
        raise Refusal("nothing to run: needs at least one model and one repeat")
    try:
        fx = runner.load_profile(layout.VERSION, profile)
    except FileNotFoundError as exc:
        raise Refusal(f"no such profile {profile!r}: {exc}") from None
    questions = chosen_questions(fx.tree, source) if source else oracles.draw(fx.tree, seed)
    planned = {cp[0] for m in models for cp in scored_cells(m, questions, seed, repeats)}
    if outside := sorted(set(rerun) - planned):
        raise Refusal(f"cells to rerun that this run does not plan (other model?): {outside}")
    _checks(out, seed, questions, profile, experiment)
    raw = raw_sizes(models, tags)
    with preflight.session_lock():
        _checks(out, seed, questions, profile, experiment)  # another session may have written
        _check_first_trial(fx, plan(models, questions, seed, repeats, out, rerun), wait, force)
        experiment = _authorize(experiment, profile, out)
        write_questions(out, seed, questions)
        record_sizes(out, raw)
        sizes = disk_gib(models, out)
        ordered = sorted(models, key=lambda m: (round(sizes[m], 2), m))
        todo = plan(ordered, questions, seed, repeats, out, rerun)
        for i, (cell, prompt) in enumerate(todo, 1):
            _clear(wait, force)
            spec = trial_spec(cell, prompt, experiment)
            runner.run_trial(fx, spec, layout.ARTIFACTS, layout.OVERLAYS, out, force=force)
            print(f"[{i}/{len(todo)}] {cell[0]} {cell[1]} r{cell[2]}", flush=True)
    return out


# ---- report ------------------------------------------------------------------------------------


def report(out: Path, research_model: str, drop: float, keep: int, tags: Path | None = None) -> str:
    """Grade a results file, write `<out>.graded.jsonl` and return the Markdown report."""
    questions = decode(json.loads(questions_path(out).read_text()))
    graded, excluded = screen_report.grade_rows(out, questions)
    disk = disk_gib(sorted({r["model"] for r in [*graded, *excluded]}), out, tags)
    graded_path(out).write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in graded))
    return screen_report.markdown(graded, excluded, questions, disk, research_model, drop, keep)


def parser() -> argparse.ArgumentParser:
    """The command line."""
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    dry = sub.add_parser("dry-run")
    dry.add_argument("--seed", type=int, required=True)
    go = sub.add_parser("run")
    go.add_argument("--seed", type=int, required=True)
    go.add_argument("--models", required=True, help="comma-separated model tags")
    go.add_argument("--repeats", type=int, default=1)
    go.add_argument("--out", type=Path, required=True)
    go.add_argument("--wait", type=float, default=120.0)
    go.add_argument("--force", action="store_true")
    go.add_argument("--profile", default="clean", help="for example clean+<variant>")
    go.add_argument("--questions", type=Path, help="ask the questions of this file, not a draw")
    go.add_argument("--experiment", default="", help="the registered id a +variant profile needs")
    go.add_argument(
        "--rerun-unclean",
        action="store_true",
        help="run again the cells the saved `bench.tuning.clean` check flagged",
    )
    rep = sub.add_parser("report")
    rep.add_argument("out", type=Path)
    rep.add_argument("--research-model", default=RESEARCH_MODEL)
    rep.add_argument("--drop", type=float, default=0.75)
    rep.add_argument("--keep", type=int, default=6)
    for p in (go, rep):
        p.add_argument("--sizes", type=Path, help="a saved Ollama /api/tags document")
    return ap


def main(argv: list[str] | None = None) -> int:
    """Dispatch a command; returns the exit code."""
    args = parser().parse_args(argv)
    try:
        if args.cmd == "dry-run":
            return dry_run(runner.load_profile(layout.VERSION, "clean").tree, args.seed)
        if args.cmd == "run":
            models = [m for m in args.models.split(",") if m]
            again = clean.saved_unclean(args.out) if args.rerun_unclean else frozenset()
            run(
                args.seed,
                models,
                args.repeats,
                args.out,
                args.wait,
                args.force,
                args.sizes,
                args.profile,
                args.experiment,
                again,
                args.questions,
            )
        else:
            print(report(args.out, args.research_model, args.drop, args.keep, args.sizes))
    except (Refusal, clean.CleanCheckError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

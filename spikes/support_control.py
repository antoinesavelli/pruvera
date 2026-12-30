"""Support control: does the judge's support ruling say no to lines that cannot support the claim?

A one-off behind the O2 citation figure (`open_grade.citation_supported`), not a module a plan
re-runs. The negative control for the ruling: take each dev answer's support items, replace every
excerpt with a same-length run of OTHER lines of the same file, and judge the answer. The ruling is
only worth reading if it rules most of those unsupported.
Depends on: bench.research.{judge_budget,open_grade,open_judge,open_questions}, bench.stats. Run
from the repo root; it spends nothing unless `--spend` is given:
    python3 spikes/support_control.py --model M [M ...] [--every N] [--dry-run | --spend]
        [--answers F] [--dir D] [--tree T] [--cache F]

Per answer and file, the cited windows (the cited lines plus `NEAR` each side) are merged into
blocks, and each block gets one contiguous run of OTHER lines of its own length, disjoint from all
the blocks and the other runs, drawn by a `random.Random` seeded per answer and file. Every item
shows its lines through that one map, so a cited number shows the same text throughout the prompt,
as in a real one, with the header, the cited numbers, the cut note and the order of a real excerpt
(so nothing but the text can tell the judge the lines are wrong). An item with a file too short
for this is left out of the prompt and counted as skipped.
A real excerpt passes the key-token check, which reads the uncut lines (on dev, all 272 real items
share a token on the text the judge sees, cut to `MAX_EXCERPT_CHARS`), while a control one shares
a word with the claim only by chance, and the ones that do not are easier to reject. So the ruling
is also read on the word-sharing items: those whose shown lines (not the header, numbers or cut
note) share a key token (`open_grade._tokens`) with the claim; each model's line gives their count,
how many were ruled supported and the rate, read by item id from the judgment returned, a cache hit
included.
The judgments go to a separate cache (`CONTROL`), never `judgments.jsonl`, which `open_screen`
scores from; the spend goes to the real ledger, so the cap holds. Output is counts only: no answer
and no file text.
"""

from __future__ import annotations

import argparse
import random
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bench.research import judge_budget as jb  # noqa: E402
from bench.research import open_grade as og  # noqa: E402
from bench.research import open_judge as oj  # noqa: E402
from bench.research import open_questions as oq  # noqa: E402
from bench.stats import wilson  # noqa: E402

SEED = "support-control-2026-11-04"
ANSWERS = oj.M9_DIR / "dev.answers.jsonl"
CONTROL = oj.M9_DIR / "control-judgments.jsonl"


@dataclass(frozen=True)
class Control(og.SupportItem):
    """A control item: the replaced excerpt, and whether any shown line shares a key token with
    the claim, cut as the judge sees it (a real one passes the check on uncut lines and, on dev,
    shares on the shown text too; a control one only by chance)."""

    shares: bool = False


Prepared = tuple[oj.Answer, list[Control], int]  # answer, its control items, skipped


Mapping = dict[str, dict[int, int]]  # file -> index of a cited line -> index of the line shown


def blocks(windows: Sequence[range]) -> list[range]:
    """The cited windows of one file with the overlapping ones merged, in order."""
    merged: list[range] = []
    for w in sorted(windows, key=lambda w: w.start):
        if merged and w.start < merged[-1].stop:
            merged[-1] = range(merged[-1].start, max(merged[-1].stop, w.stop))
        else:
            merged.append(w)
    return merged


def file_mapping(total: int, windows: Sequence[range], rng: random.Random) -> dict[int, int] | None:
    """For one file of `total` lines, a map from every line of the merged windows to a line shown
    in its place. Each block gets one contiguous run of its own length, disjoint from every block
    and every other run, drawn with `rng`; None when the file is too short for that."""
    cited = blocks(windows)
    used = list(cited)
    mapping: dict[int, int] = {}
    for block in sorted(cited, key=lambda b: (-len(b), b.start)):  # the longest first packs best
        n = len(block)
        starts = [
            s for s in range(total - n + 1) if all(s + n <= u.start or s >= u.stop for u in used)
        ]
        if not starts:
            return None
        start = rng.choice(starts)
        used.append(range(start, start + n))
        mapping.update({block.start + k: start + k for k in range(n)})
    return mapping


def replacement(
    sources: Sequence[tuple[str, list[str]]], citation: og.Citation, maps: Mapping
) -> tuple[str, list[str]]:
    """The excerpt of `citation` as `og.excerpt_sources` gives it, with each cited line replaced
    through the file's map: the same header, the cited numbers and the cut note; and the text of
    the lines shown, nothing else."""
    parts, said = [], []
    for path, lines in sources:
        window = og.excerpt_window(citation, len(lines))
        shown = window[: og.MAX_EXCERPT_LINES]
        texts = [lines[maps[path][i]] for i in shown]
        said += [t[: og.MAX_EXCERPT_CHARS] for t in texts]  # as the judge sees them
        parts.append(
            og.render_excerpt(path, [i + 1 for i in shown], texts, len(window) - len(shown))
        )
    return "\n".join(parts), said


def control_items(root: Path, text: str, key: str) -> tuple[list[Control], int]:
    """(the answer's support items with their excerpts replaced, how many were skipped). One map
    per file serves every item of the answer, so a cited number shows the same text throughout
    the prompt, as it does in a real one. An item with a file too short for a map is skipped."""
    items = og.support_items(root, text)
    sources = [og.excerpt_sources(root, i.citation) for i in items]
    windows: dict[str, list[range]] = {}
    totals: dict[str, int] = {}
    for item, found in zip(items, sources, strict=True):
        for path, lines in found:
            windows.setdefault(path, []).append(og.excerpt_window(item.citation, len(lines)))
            totals[path] = len(lines)
    drawn = {
        path: file_mapping(totals[path], ws, random.Random(f"{SEED}:{key}:{path}"))
        for path, ws in windows.items()
    }
    maps = {path: m for path, m in drawn.items() if m is not None}
    kept, skipped = [], 0
    for item, found in zip(items, sources, strict=True):
        if any(path not in maps for path, _ in found):
            skipped += 1
        else:
            excerpt, said = replacement(found, item.citation, maps)
            shares = bool(og._tokens(item.citation.claim) & og._tokens(" ".join(said)))
            kept.append(Control(item.citation, excerpt, shares))
    return kept, skipped


@dataclass
class Tally:
    items: int = 0  # control items in answers judged ok
    supported: int = 0
    shared: int = 0  # control items whose shown lines share a key token with the claim
    shared_supported: int = 0
    skipped: int = 0
    failed: int = 0
    cost: float = 0.0


def run_model(
    model: str,
    prepared: Sequence[Prepared],
    questions: dict[str, oq.OpenQuestion],
    tree: Path,
    call: oj.Call,
    cache: Path,
) -> Tally:
    """Judge each answer that has control items with `model`; the cache makes a rerun free."""
    tally = Tally()
    for answer, items, skipped in prepared:
        tally.skipped += skipped
        if not items:
            continue
        got = oj.judge(
            questions[answer.question_id],
            answer.text,
            og.fabrication_candidates(tree, answer.text),
            model,
            call,
            ledger=oj.LEDGER,
            cache=cache,
            support=items,
        )
        tally.cost += 0.0 if got.cached else got.cost
        if got.verdicts is None:
            tally.failed += 1
        else:
            tally.items += len(items)
            tally.supported += sum(got.verdicts.supported.values())
            for key, item in og.support_ids(items).items():  # by id, a cache hit included
                if isinstance(item, Control) and item.shares:
                    tally.shared += 1
                    tally.shared_supported += got.verdicts.supported[key]
    return tally


def prepare(answers: Sequence[oj.Answer], tree: Path) -> list[Prepared]:
    return [(a, *control_items(tree, a.text, a.answer_id)) for a in answers]


def dry_run(
    prepared: Sequence[Prepared], questions: dict[str, oq.OpenQuestion], tree: Path, models: int
) -> None:
    """Counts and prompt sizes, spending nothing."""
    judged = [p for p in prepared if p[1]]
    sizes = [
        len(
            oj.build_prompt(
                questions[a.question_id], a.text, og.fabrication_candidates(tree, a.text), i
            ).user
        )
        for a, i, _ in judged
    ]
    chars = sum(sizes)
    print(
        f"dry run: {len(prepared)} answers, {len(judged)} with control items "
        f"({sum(len(i) for _, i, _ in prepared)} items, {sum(s for *_, s in prepared)} skipped; "
        f"{sum(c.shares for _, i, _ in prepared for c in i)} share a key token with the claim)"
    )
    print(
        f"prompts: {chars} characters (about {chars // 4} tokens), largest {max(sizes, default=0)}"
    )
    print(
        f"a real run makes {len(judged) * models} calls; the cap refuses one unless spend plus "
        f"{jb.PER_CALL_ESTIMATE_USD} fits {jb.CAP_USD}"
    )


def _rate(k: int, n: int) -> str:
    low, high = wilson(k, n)
    return f"{k / n if n else float('nan'):.3f}, Wilson 95% [{low:.3f}, {high:.3f}]"


def report(model: str, tally: Tally) -> str:
    return (
        f"{model}: control items {tally.items}, ruled supported {tally.supported} "
        f"({_rate(tally.supported, tally.items)}); word-sharing items {tally.shared}, ruled "
        f"supported {tally.shared_supported} ({_rate(tally.shared_supported, tally.shared)}); "
        f"skipped {tally.skipped}, failed judgments {tally.failed}, spend {tally.cost:.4f} USD"
    )


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", nargs="+", required=True, help="judge model ids")
    ap.add_argument("--every", type=int, default=1, help="use every Nth answer")
    ap.add_argument("--dry-run", action="store_true", help="the default: spend nothing")
    ap.add_argument("--spend", action="store_true", help="make the paid calls")
    ap.add_argument("--answers", type=Path, default=ANSWERS)
    ap.add_argument("--dir", type=Path, help="question directory (default: beside the fixture)")
    ap.add_argument("--tree", type=Path, help="tree the citations resolve in (default: pin)")
    ap.add_argument("--cache", type=Path, default=CONTROL, help="the control's own judgments file")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = parser()
    args = ap.parse_args(argv)
    if args.spend and args.dry_run:
        ap.error("--spend and --dry-run exclude each other")
    if args.every < 1:
        ap.error("--every must be at least 1")
    if args.cache.resolve() == oj.JUDGMENTS.resolve():
        ap.error("--cache must not be judgments.jsonl: open_screen scores from that file")
    directory, tree = args.dir, args.tree
    if directory is None or tree is None:
        default_dir, default_tree = oq.default_locations()
        directory, tree = directory or default_dir, tree or default_tree
    questions = oj.dev_questions(directory)
    answers = oj.load_answers(args.answers)[:: args.every]
    oj._refuse_strays(questions, answers, "dev")
    prepared = prepare(answers, tree)
    if not args.spend:
        dry_run(prepared, questions, tree, len(args.model))
        return 0
    try:
        for model in args.model:
            print(
                report(
                    model, run_model(model, prepared, questions, tree, oj.claude_call, args.cache)
                )
            )
    except jb.BudgetRefused as err:
        print(f"REFUSED: {err}")
        return 2
    print(f"all spend {jb.spent(oj.LEDGER):.4f} of {jb.CAP_USD} USD")
    return 0


if __name__ == "__main__":
    sys.exit(main())

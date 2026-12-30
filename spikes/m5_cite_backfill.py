"""Phase 1 of plans/M5_CITATION_WATCH.md: check the citations of real M5 answers, counts only.

For every top-level `research` session in the live opencode database (opened read-only, as the watch
opens it), the final answer's citations are found by the research screen's own extractor and checked
by its own checker (`bench.research.open_grade`), against two trees (decision C2): the repo's commit
at the session's start, unpacked from `git archive` into a temporary directory, and the repo as it
is now. A citation counts as the better of its two statuses, so a file added before the answer but
not yet committed, or moved after it, is not held against the model. Sessions outside a real repo
(scratch, benchmarks, deleted sandboxes) are `uncheckable` (C1). Rows hold a hashed session id,
closed-set words and counts; answer text is read in memory and dropped
(`plans/PREDICTIVE_VALIDITY.md` §3.5). `--show ID` prints one flagged answer for the owner-approved
audit (C5); its text goes to the terminal only, never to a file.
Depends on: bench.research.open_grade, bench.watch.collect, git, tar.
    python3 -B spikes/m5_cite_backfill.py [--db DB] [--out FILE] [--show ID]
Nothing is routed, judged or written outside --out.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.research.open_grade import (  # noqa: E402
    Citation,
    Status,
    check_citation,
    extract_citations,
)
from bench.watch.collect import BENCHMARKS, git_toplevel, open_ro, place_of, route_for  # noqa: E402

RANK: dict[str, int] = {"valid": 0, "mismatch": 1, "unreadable": 2, "fabricated": 3}
STATUSES = tuple(RANK)


@dataclass
class Answer:
    sid: str
    model: str
    directory: str
    created_ms: int
    text: str


def row_id(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()[:16]


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, timeout=120
    )
    return done.stdout.strip() if done.returncode == 0 else ""


def commit_at(root: Path, ms: int) -> str | None:
    """The newest commit on HEAD's history made before `ms`, or None."""
    return _git(root, "rev-list", "-1", f"--before=@{ms // 1000}", "HEAD") or None


def unpack(root: Path, commit: str, cache: Path) -> Path:
    """The tree of `commit`, unpacked once under `cache` (read-only on the repo: `git archive`)."""
    dest = cache / commit
    if not dest.is_dir():
        tmp = cache / f".{commit}.part"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        archive = subprocess.Popen(
            ["git", "-C", str(root), "archive", commit], stdout=subprocess.PIPE
        )
        subprocess.run(["tar", "-x", "-C", str(tmp)], stdin=archive.stdout, check=True)
        if archive.wait() != 0:
            raise RuntimeError(f"git archive failed for {commit[:12]}")
        tmp.rename(dest)
    return dest


def status_of(citation: Citation, trees: Sequence[Path]) -> Status:
    """The best status the citation has in any of the trees (C2)."""
    return min((check_citation(t, citation) for t in trees), key=RANK.__getitem__)


def check_answer(text: str, trees: Sequence[Path]) -> list[tuple[Citation, Status]]:
    """Every citation of the answer with its status; an inherited citation (a bare `line N` read on
    an earlier path) is a guess at the file, so it stays only when valid, as in the screen."""
    checked = [(c, status_of(c, trees)) for c in extract_citations(text)]
    return [(c, s) for c, s in checked if not c.inherited or s == "valid"]


def answers(db: Path) -> Iterator[Answer]:
    with open_ro(db) as con:
        sessions = con.execute(
            "SELECT id, json_extract(model, '$.id'), directory, time_created FROM session"
            " WHERE parent_id IS NULL AND agent = ? ORDER BY time_created",
            ("research",),
        ).fetchall()
        for sid, model, directory, created in sessions:
            texts = [
                str(part.get("text", ""))
                for (data,) in con.execute(
                    "SELECT data FROM part WHERE session_id = ? ORDER BY time_created", (sid,)
                )
                if (part := json.loads(data)).get("type") == "text"
            ]
            yield Answer(
                str(sid), str(model), str(directory or ""), int(created), texts[-1] if texts else ""
            )


def root_of(directory: str) -> Path | None:
    if directory.startswith(("/tmp/", *BENCHMARKS)):
        return None
    top = git_toplevel(directory)
    return Path(top) if top else None


def row_for(a: Answer, cache: Path) -> tuple[dict[str, Any], list[tuple[Citation, Status]]]:
    route = route_for("research", a.created_ms)
    root = root_of(a.directory)
    counts: dict[str, Any] = dict.fromkeys(STATUSES, 0)
    row: dict[str, Any] = {
        "id": row_id(a.sid),
        "route": "on" if a.model == route.model and a.created_ms >= route.since_ms else "off",
        "place": place_of(a.directory, None if root is None else str(root)),
        "answered": bool(a.text.strip()),
        "then_tree": False,
    }
    cites = extract_citations(a.text) if a.text.strip() else []
    if root is None or not cites:
        return row | counts | {"cites": len(cites), "checkable": False, "worst": "none"}, []
    trees = [root]
    commit = commit_at(root, a.created_ms)
    if commit:
        trees.insert(0, unpack(root, commit, cache))
        row["then_tree"] = True
    checked = check_answer(a.text, trees)
    for _, status in checked:
        counts[status] += 1
    worst = max((s for _, s in checked), key=RANK.__getitem__, default="none")
    return row | counts | {"cites": len(checked), "checkable": True, "worst": worst}, checked


def summary(rows: Sequence[dict[str, Any]]) -> str:
    lines = [f"sessions {len(rows)}"]
    for key in ("route", "place", "checkable", "worst"):
        lines.append(f"{key}: {dict(collections.Counter(str(r[key]) for r in rows))}")
    judged = [r for r in rows if r["checkable"] and r["place"] == "repo"]
    lines.append(
        f"checkable repo answers {len(judged)}, "
        f"then-tree found {sum(r['then_tree'] for r in judged)}"
    )
    lines.append("citations " + str({s: sum(r[s] for r in judged) for s in STATUSES}))
    lines.append(
        "flagged (worst fabricated or mismatch): "
        + " ".join(
            f"{r['id']}:{r['worst']}" for r in judged if r["worst"] in ("fabricated", "mismatch")
        )
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", type=Path, default=Path.home() / ".local/share/opencode/opencode.db")
    ap.add_argument("--out", type=Path, help="write the count rows here as JSONL")
    ap.add_argument("--show", help="print one answer and its flagged citations, for the audit")
    args = ap.parse_args(argv)
    cache = Path(tempfile.mkdtemp(prefix="m5cite-"))
    try:
        rows = []
        for a in answers(args.db):
            row, checked = row_for(a, cache)
            if args.show and row["id"] == args.show:
                print(a.text)
                print("---")
                for c, s in checked:
                    if s != "valid":
                        print(f"{s}: {c.path}:{c.start}-{c.end} | {c.claim[:200]}")
                return 0
            rows.append(row)
        if args.show:
            print(f"no session {args.show}", file=sys.stderr)
            return 1
        if args.out:
            args.out.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
        print(summary(rows))
        return 0
    finally:
        shutil.rmtree(cache, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

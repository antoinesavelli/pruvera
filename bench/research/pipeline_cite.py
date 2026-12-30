"""Step 3 of the decomposed research pipeline: the code check of a finding's citations.

Citations are found as the grader finds them (`open_grade.extract_citations`: the path citations
of each line, then a bare `line N` read on the nearest path before it, which is `inherited`), but
with offsets in the text as written (URLs masked to the same length), and checked against the tree
with `open_grade.check_citation`. Only a citation whose target does not exist (status
`fabricated`: no such file, or a line outside it) is dropped; `mismatch` and `unreadable` ones
stay, since whether the cited lines support the claim is for the support judge
(`plans/DECOMPOSED_RESEARCH.md`). A group of overlapping path citations is cut only when every one
of them is fabricated; otherwise its text stays and only its other hits count. A cut is the matched
span widened over the markdown around it (backticks, asterisks, a bracket that wraps it or that
the match opened and whose closer follows), replaced by `REMOVED`; an opener the span left
unclosed stays in front of it, so the brackets stay balanced. An inherited citation is a guess at
a file: when it exists it counts as a citation, when it is fabricated it is left in the text and
not counted, never cut. What a finding keeps (`Finding.citations`, `Finding.sources`,
`Finding.cited`) comes from the scan of the text as written: the hits whose target exists and that
lie outside every cut span. The cut text is never scanned again, since a bare `line N` could attach
to another path there. `unsourced` counts, descriptively, the citations of an answer that no
finding gave.
Depends on: bench.research.open_grade.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bench.research import open_grade

Row = dict[str, Any]
REMOVED = "[citation removed]"
FAILED_FINDING = "the lookup failed"
FORMAT = "`*"  # markdown around a citation that goes with it
BRACKETS = (("(", ")"), ("[", "]"))
Span = tuple[int, int]
Source = tuple[str, int, int]  # path, first line, last line of a kept citation


@dataclass(frozen=True)
class Finding:
    """One lookup's finding after step 3: the text with dropped citations cut out, the citations
    it keeps as (raw, status) and as sources (path, start, end), the raw text of those dropped, and
    whether the lookup failed."""

    text: str
    citations: tuple[tuple[str, str], ...] = ()
    dropped: tuple[str, ...] = ()
    failed: bool = False
    sources: tuple[Source, ...] = ()

    @property
    def cited(self) -> bool:
        """Whether a citation to a target that exists is left in the text."""
        return bool(self.citations)

    def row(self) -> Row:
        """The finding as a results-row entry."""
        return {
            "text": self.text,
            "citations": [{"raw": raw, "status": status} for raw, status in self.citations],
            "dropped": list(self.dropped),
            "cited": self.cited,
            "failed": self.failed,
        }


@dataclass(frozen=True)
class Hit:
    """One citation found in a text: its span (widened, unless inherited), the text as written
    without markdown, the status against the tree, and the target it names."""

    span: Span
    raw: str
    status: str
    inherited: bool
    source: Source

    @property
    def exists(self) -> bool:
        """Whether its target exists (any status but `fabricated`)."""
        return self.status != "fabricated"


def _bracket(line: str, start: int, end: int, opener: str, closer: str) -> Span:
    """The span with one kind of bracket: a closer right after it that the span opened, else one
    that wraps it."""
    if line[end : end + 1] != closer:
        return start, end
    inside = line[start:end]
    if inside.count(opener) > inside.count(closer):
        return start, end + 1
    return (start - 1, end + 1) if start > 0 and line[start - 1] == opener else (start, end)


def widen(line: str, start: int, end: int) -> Span:
    """The span of a match grown over its markdown: backticks and asterisks next to it, then a
    bracket the match opened whose closer follows, or one that wraps it."""
    while start > 0 and line[start - 1] in FORMAT:
        start -= 1
    while end < len(line) and line[end] in FORMAT:
        end += 1
    for opener, closer in BRACKETS:
        start, end = _bracket(line, start, end, opener, closer)
    return start, end


def _rows(line: str, named: str) -> list[tuple[int, str, int, int, str, bool]]:
    """The citations of one line as `extract_citations` finds them: (position, path, start, end,
    text as written, inherited), in order. `named` is the last path of the earlier lines."""
    hits, tokens = open_grade._hits(line), open_grade._paths(line)
    rows = [(pos, open_grade._normalise(p), s, e, t, False) for pos, p, s, e, t in hits]
    rows.extend(open_grade._bare_hits(line, hits, tokens, named))
    return sorted(rows)


def scan(root: Path, text: str) -> list[Hit]:
    """Every citation of a text, the status from `check_citation` with no claim (only whether the
    target exists, is readable and is not too long is decided here)."""
    masked = open_grade._URL.sub(lambda m: " " * len(m[0]), text)
    found: list[Hit] = []
    offset, named = 0, ""
    for line in masked.split("\n"):
        for pos, path, start, end, matched, inherited in _rows(line, named):
            cite = open_grade.Citation(path, start, end, matched, "", inherited)
            span = (pos, pos + len(matched)) if inherited else widen(line, pos, pos + len(matched))
            raw = matched.replace("`", "").replace("*", "")
            status = open_grade.check_citation(root, cite)
            found.append(
                Hit(
                    (offset + span[0], offset + span[1]), raw, status, inherited, (path, start, end)
                )
            )
        if tokens := open_grade._paths(line):
            named = tokens[-1][1]
        offset += len(line) + 1
    return found


def _groups(hits: Sequence[Hit]) -> list[list[Hit]]:
    """The path citations (not the inherited ones) grouped by overlapping spans, in order."""
    groups: list[list[Hit]] = []
    for hit in sorted((h for h in hits if not h.inherited), key=lambda h: h.span):
        if groups and hit.span[0] < max(h.span[1] for h in groups[-1]):
            groups[-1].append(hit)
        else:
            groups.append([hit])
    return groups


def _replacement(text: str) -> str:
    """`REMOVED`, behind each opener that the cut text leaves unclosed."""
    left = "".join(o * max(0, text.count(o) - text.count(c)) for o, c in BRACKETS)
    return left + REMOVED


def cut(text: str, spans: Sequence[Span]) -> str:
    """The text with each span replaced by `REMOVED` (see `_replacement`)."""
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + _replacement(text[start:end]) + text[end:]
    return text


def _fabricated(hits: Sequence[Hit]) -> tuple[list[Span], list[str]]:
    """The spans to cut, one per group of overlapping path citations that are all fabricated, and
    the raw text of those citations."""
    gone = [g for g in _groups(hits) if not any(h.exists for h in g)]
    spans = [(min(h.span[0] for h in g), max(h.span[1] for h in g)) for g in gone]
    return spans, [h.raw for g in gone for h in g]


def _overlaps(a: Span, b: Span) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def check_finding(root: Path, text: str | None) -> Finding:
    """Step 3 for one finding (None: the lookup failed)."""
    if text is None:
        return Finding(FAILED_FINDING, failed=True)
    hits = scan(root, text)
    spans, dropped = _fabricated(hits)
    shown = cut(text, spans)
    kept = [h for h in hits if h.exists and not any(_overlaps(h.span, s) for s in spans)]
    return Finding(
        shown,
        tuple((h.raw, h.status) for h in kept),
        tuple(dropped),
        sources=tuple(h.source for h in kept),
    )


def check_findings(root: Path, findings: Sequence[str | None]) -> tuple[Finding, ...]:
    """Step 3 for every finding: the text stays, citations to targets that do not exist are cut
    out, and a finding left with no citation stays, marked uncited (`Finding.cited`)."""
    return tuple(check_finding(root, f) for f in findings)


def unsourced(root: Path, answer: str, findings: Sequence[Finding]) -> tuple[int, int]:
    """(citations of the answer, those no finding gave): a citation is given when a finding keeps
    one of the same path and a range that holds it. A fabricated inherited citation of the answer
    is a guess and is not counted."""
    given = [s for f in findings for s in f.sources]
    cited = [h for h in scan(root, answer) if h.exists or not h.inherited]
    return len(cited), sum(not _held(h.source, given) for h in cited)


def _held(source: Source, given: Sequence[Source]) -> bool:
    """Whether some given source cites the same path over a range holding `source`."""
    path, start, end = source
    return any(path == p and s <= start and end <= e for p, s, e in given)

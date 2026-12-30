# M5 citation check in the production watch: plan (2026-12-21)

**Status 2026-12-21: Phase 0 answered (owner, in chat: "Yes, all as recommended": C1 to C5 as recommended). Phase 1 done. Gate 1 answered (owner, 2026-12-21: "Yes, fix the routes"): the check stops here and is not added to the watch; the watch's route table is fixed instead (decision 60).** The owner asked which
parts of M5 can be tested by code instead of an agent (2026-12-21, "Plan the citation check").

## Why

The production watch (decisions 46, 47; `bench/watch/collect.py`) judges real M5 lookups on two silent failures
only: `empty` (no answer) and `wrote` (a lookup changed a file or committed). It cannot tell a wrong answer from a
right one. (The 101/105 beside M5 in `plans/PRODUCTION_WATCH.md` is the research screen's final, not a watch count.) The research screen
already has a code-only citation checker (`bench/research/open_grade.py`: `extract_citations`, `check_citation`,
statuses `valid`, `mismatch`, `unreadable`, `fabricated`). It loads no model. Run on real answers, it would flag a
cited file that does not exist, or a cited line past the file's end, at no GPU or paid cost.

## What a first look found (counts only; no answer text read or kept)

All 210 top-level `research` sessions in the live opencode database, checked against today's tree:

| Measure | Count |
|---|---|
| Sessions | 210 (30 in a repo that still exists; 179 in scratch or benchmark directories, most now gone) |
| Final answers that cite a file | 134 of 210, every one with line numbers; 670 citations |
| Citing answers whose repo still exists, so the checker can run | 19 |
| Their 98 citations | 86 `valid`, 10 `mismatch`, 2 `fabricated` |
| Those 19 answers, by their worst citation | 10 all `valid`, 7 `mismatch`, 2 `fabricated` |

This look used today's tree, not the tree at the time of each answer, so some `mismatch` and `fabricated` may be
files that changed since. It also counted scratch sessions the watch does not judge. Phase 1 measures it properly.
Script: the coordinating session's scratchpad (`m5_cites.py`); it is not part of the repo.

## Phase 0: owner decisions

| Id | Decision | Recommendation |
|---|---|---|
| C1 | Scope: which sessions get the check | Only those the watch already judges as M5 in a real repo. Sandboxes and scratch directories are gone by the time the watch runs, so they count as `uncheckable`. |
| C2 | Which tree a citation is checked against | The repo's commit at the session's start (`git rev-list -1 --before=<start> HEAD`). A citation fails only if it fails there **and** at today's HEAD, so uncommitted files at the time and later moves do not count against the model. |
| C3 | What counts as a failure | `fabricated` only: the cited path matches no file, or the cited line is past the file's end. `mismatch` (the claim's words are not near the cited lines) is a heuristic and is reported, never counted. |
| C4 | How it enters the watch | Report-only at first: new numeric fields and a closed-set flag `bad_cite`, outside `SILENT_FLAGS`, so the send-back rule is unchanged. Counting it is Gate 2's decision. |
| C5 | Hand audit in Phase 1 | The coordinating session reads, in memory, the text of each answer the checker flags, and records only a verdict per case (`real` or `false_alarm`, with a closed-set reason). The watch's rule (`plans/PREDICTIVE_VALIDITY.md` §3.5) is that content is read to classify and then dropped; this keeps that rule, but it is a human-style read of your sessions, so it needs your yes. |

## Phase 1: backfill and audit (CPU only, read-only)

- **Goal:** the checker's real rate of `fabricated` on judged M5 answers, and its false-alarm rate.
- **Units:** a script under `spikes/` that reuses `collect`'s session reader and the research checker; for each
  judged M5 session, check citations at the start-time commit and at HEAD (C2) in a temporary `git worktree`
  (removed after); write counts per session, no text. Then the audit of every flagged answer (C5).
- **Done when:** a table of judged answers by status, the number of `fabricated` answers, and the audit's
  false-alarm count, with the script's own tests passing.
- **Check:** `uv run pytest -q tests/test_m5_cite_backfill.py` (new), and the script's run on the live database.
- **Cost:** CPU minutes; no GPU, no paid model.

## Phase 1 result (2026-12-21)

`spikes/m5_cite_backfill.py` (tests: `tests/test_m5_cite_backfill.py`, 7 passed), run on the live database; rows in
`results/real/watch/m5-cite-backfill-20261221.jsonl` (gitignored, counts only).

| Measure | Count |
|---|---|
| `research` sessions | 210: 65 on the watch's M5 route, 145 off it |
| Checkable (a real repo, an answer with citations) | 19, all with a start-time commit found |
| Their 92 citations, best of the two trees (C2) | 87 `valid`, 3 `mismatch`, 2 `fabricated` |
| Answers by worst citation | 14 `valid`, 3 `mismatch`, 2 `fabricated` |

Checking at the start-time commit as well as today's tree cut `mismatch` answers from 7 (first look) to 3.

**Audit (C5), every flagged answer, verdicts only:**

| Row id | Checker said | Verdict | Reason |
|---|---|---|---|
| 39a19dd97871a4d3 | `fabricated` | false alarm | extractor read `.git` in "`.git` (line 182 ...)" as a cited file; the line refers to the file cited above it |
| d7788b8be05644f9 | `fabricated` | false alarm | cites a file in another repo (Paramo); it exists and has 642 lines, so lines 39-42 are in range; the checker looks only in the session's repo |
| 3fb3c9cca290a1c4 | `mismatch` | false alarm | a whole-file range (1-320) over the checker's 200-line span cap |
| 75ab2981840bcc64 | `mismatch` | false alarm | a whole-file range (48-400) over the span cap |
| 2c064cd0cd6de6fb | `mismatch` | false alarm | the cited lines do hold the claim's terms (M7, call types); the token match missed them |

So on real answers: 0 confirmed bad citations in 92, and 5 of 5 flags false. By this gate's rule (more than 1
false alarm), the checker is not fit to report on real traffic as it is.

**Found on the way:** the watch's route table (`bench/watch/collect.py` `ROUTES`) is behind the live routing.
It has M2 on `gemma4:26b-64k` and M5 on `qwen3.6:27b-64k`; the live opencode config has both on
`qwen3.8:27b-64k` (M2 changed 2026-12-15, `model-routing.yaml`). Sessions on the current M2 and M5 model count as
`off` route. No real M2 or M5 session has run since either switch (the live database's last top-level `research`
session is 2026-11-20), so nothing was misjudged yet; decision 60 fixes the table before any is.

## Gate 1

Expected to settle: is the checker trustworthy enough on real answers to report? If the audit finds more than 1
false alarm in the flagged answers, stop and fix the checker (or drop C3 to a narrower rule) before Phase 2.
Also report how many judged answers cite at all: if almost none are checkable, the check is not worth adding.

## Phase 2: add it to the watch, report-only

- **Units:** in `bench/watch/collect.py`, numeric row fields `cite_n`, `cite_valid`, `cite_mismatch`,
  `cite_fabricated`, `cite_uncheckable` and the flag `bad_cite` (closed set; `check_row` must accept them and still
  refuse any text); a column in `bench/watch/report.py`; tests with planted answers against a temporary git repo
  whose history moves a file, so C2's two-tree rule is pinned.
- **Done when:** the tests pass, `ruff`, `mypy` and the full suite are clean, and one real weekly run shows the new
  column.
- **Check:** the full suite under the memory cap, then the next `pruvera-watch.service` run.

## Gate 2

Expected to settle: after at least four weekly reports, does `bad_cite` join `SILENT_FLAGS` (so it counts toward
sending M5 back to Claude), with a hard trigger or without? That is a routing rule, so it gets its own decision row.

## Not in scope

Judging whether an answer is right beyond its citations: that stays with the research screen's paid judge
(mode M9). Any change to M5's routing.

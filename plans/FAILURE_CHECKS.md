# Failure discovery, then checks, for the routed local modes (plan, 2026-12-17)

**Status: draft for the owner. Nothing run.** Untracked like the other plans. Exploratory only: no holdout or final
set is read or planned here (excluded: every study registered with `holdout_gens`, i.e. `sweep-fix-tested-{final,h2,h3}-*`,
`sweep-commit-h3-*`, `sweep-tested-edit-wide-final-*`, `g3-known-bad-holdout3-*`, `results/gate/shared-tree-rule-holdout*`).

Owner's goal (2026-12-17): "there are failure modes we don't know about that we need to know, covering as much ground as
feasible and efficient". So the primary target is **discovery**, with coverage measured; checks come second (phase 2).

**Split of work.** Five per-mode agents (launched 2026-12-17) do the free steps now: re-coding recorded failures and
mining real use, into `results/failure-discovery/M<n>/` (`failures.jsonl`, `taxonomy.md`, `summary.json` with f1/n and
Chao1). This plan owns the cross-mode parts: the stopping rule, the sampling frame, inter-coder agreement, the GPU
phase and phase 2. It never writes in that directory.

Routed modes (checked against `~/.config/opencode/opencode.json` today): M1 `edit` granite4.1:8b, M2 `tested-edit`
qwen3.8:27b-64k, M3 `build`/default laguna-xs-2.1:q4_K_M-64k, M4 `git` gemma4:12b, M5 `research` qwen3.8:27b-64k.

## 1. The target: a coverage stopping rule

**Unit.** A *failure class* is a distinct mechanism that would need a different check (so discovery feeds phase 2
directly), coded from the trial's transcript and diff, not from the scorer's outcome field. Counting failed trials
instead would only measure the failure rate, which pruvera already does.

**Rule (recommended), per mode:**

1. **Good-Turing unseen share** `U = f1 / n` (f1 = classes seen exactly once, n = failures coded) is at most **0.05**,
   computed on the mode's pooled failures (routed model plus other models run on the same tasks), and
2. **every routed-model failure maps into an existing class** (pooling is only valid if the routed model's mechanisms
   are a subset of the pool's), and
3. **every stratum of the frame (section 2) with real-demand weight of at least 5%** has either at least 20 coded
   failures, or at least 60 routed trials with 0 failures (rule of three: per-trial failure rate below 0.05, so an
   unseen class there costs at most that).

Also report Chao1 (`S + f1²/(2 f2)`) and the per-trial unknown-failure rate, `U` times the Wilson upper bound of the
routed failure rate. Where the routed model almost never fails (M3, M5, and M2 after decision 50's recount), that
per-trial rate is the operative number; recommended escape: **a mode also stops when it is at most 0.01**.

**Arithmetic.** `U ≤ 0.05` needs n ≥ 20·f1: with 3 singletons, 60 coded failures. A routed model failing 3% of trials
would need about 2,000 trials to produce 60 failures, which is why the rule pools models and adds the per-trial escape.

**The assumption it rests on:** failures are sampled from the task distribution that matters. Good-Turing says nothing
about strata never sampled; condition 3 is what guards that. Class granularity is frozen per round (a split adds a
row, never re-counts the old round).

Alternatives (owner question Q1): Chao-Jost sample coverage `1 − (f1/n)·((n−1)f1/((n−1)f1+2f2))` at least 0.95;
S_obs/Chao1 at least 0.9; "the last 20 coded failures added no class".

## 2. The sampling frame and what it does not cover

Frame cells: **mode × task type × size (files touched / context tokens) × repo (and language)**. Demand weights come
from what Claude actually does, not from what was delegated, because delegation is nearly zero since routing:

| source (read-only) | what it holds (counted 2026-12-17) |
|---|---|
| `~/.local/share/opencode/opencode.db`, `session` table | 1,736 top-level sessions since 2026-07-24. On the routed models since 2026-12-10: `edit` 2 (tmp), `git` 1 (tmp), `build` laguna 1 (repo), `tested-edit` 0, `research` qwen3.8 0. Earlier real use: `build` about 210 (devstral, qwen3-coder), `research` qwen3.6 about 210, `git` 33 |
| `results/real/watch/delegations.jsonl` (the `pruvera-watch` timer, next run 2026-12-21) | 209 delegations, W44 to W50: M5 201 (on-route 65, 3 failed: empty, stalled), M3 6 (all failed: empty + test_red), M1 2, M4 1 |
| pastore gateway journal, last 30 days | `coding source=opencode` 386 requests, `coding source=claude` 26; corsu 12,036; routine 559 |
| `~/.claude/projects/` transcripts and bilancia `sessions.csv` (1,493 sessions, edits and bash per session) | the demand side: what Opus edited or ran itself that a mode could have taken. 311 transcript files contain an `opencode run ... --agent` line (git 193, research 120, build 32, edit 1); many are docs or benchmarks, so the per-mode agents confirm real calls |

Every pruvera set is the **Paramo fixture, Python, one repo**. Covered strata, by mode: M1 single-file literal `lit-`
edits; M2 feature, refactor, multi-file, bug on Paramo with its suite; M3 test-caught `fix-`/`mut-` fixes (6 exploratory
issues; no 12-issue exploratory set, decision 52); M4 shared-tree commit scenarios (`hand-scope-*`, `up-scope-*`); M5
template lookups on Paramo.

**Uncovered strata (from the demand sources above; the per-mode agents confirm weights):**

- **Other repos**: pastore, pruvera, torra, system-library, the site and one more. Transcripts with agent calls come mostly
  from pruvera, torra, system-library, Paramo and that one.
- **Non-Python files**: YAML, TOML, JSON config, shell, systemd units, Markdown (M8 is closed, but Markdown edits ride
  inside M1/M2 tasks).
- **Size**: tasks above about 30k tokens of context (M9's overflow class), and edits over 3 files.
- **Real git states (M4)**: hooks that refuse, a dirty index from a peer session, rebases, untracked peer plans (this
  checkout has three).
- **Prompt shape**: real delegator phrasing (terse, partial paths, "see above") against the planted sets' clean specs.
- **M3 "build" as the default agent**: in real use it gets whatever is not routed elsewhere, a frame with no bound.
  Recommended: restrict M3 discovery to fixes plus the task types the transcripts show reaching `build`.

## 3. Coding and inter-coder agreement

- **Code book** seeded with the known classes: `silent_wrong` (passes the delegator's check, wrong), `swept`,
  `peer_lost`, silent stall (`no_commit`), empty answer / `tool_json`, byte-exact miss, edited tests, collateral file,
  new suite reds, structural refactor miss, gamed detector, M5 wrong / no answer line / wrote files, M8 invented token
  and missing fact, M9 citation unsupported, context overflow, hang. New classes are added as found, each with a
  definition, 1 to 3 example trial ids, and **visible without the answer key: yes / no / partial**.
- **Second coder.** A fresh-context agent, handed the code book and the raw trial records but not the first coder's
  labels, codes a stratified 25% sample (at least 30 failures per mode, all singletons included, since singletons drive
  `U`). Target Cohen's kappa at least 0.70. Below that, the disagreeing classes are merged or redefined, and the mode's
  `U` is recomputed before any GPU is spent on it. Disagreements are adjudicated by a third read, recorded as a row.
- The per-mode agents use one shared code book file; a class id must mean the same thing in every mode.

## 4. Methods ordered by new classes per GPU hour

| order | method | GPU | why there |
|---|---|---|---|
| 1 | Re-code recorded failures (per-mode agents, running) | 0 | about 1,000 failed trials already on disk; a mechanical pre-pass on scorer fields found 24 codes and 13 singletons in M3's mixed pool alone |
| 2 | Mine real use: opencode.db messages, the watch's rows, transcripts where Opus redid a delegate's work | 0 | only source of real-distribution failures. Reading `message`/`part` goes beyond PV-1's session-only read: Q4 |
| 3 | **Perturbed variants** of existing exploratory tasks: same fixture, terse or ambiguous prompt, extra peer state, larger context, a second file, a renamed symbol | yes, no new fixture | fills the size and prompt-shape strata cheaply, reuses graders |
| 4 | **Fresh trials in uncovered strata**: a new fixture per repo (pastore first: small, Python, its own suite), task sets per mode | yes, plus a fixture build | the only way to cover other repos; widening a fixture or its denylist is ask-first |

Each GPU batch is a pre-registered exploratory study (`experiments/` spec, `bench.experiment register` then `run`),
new ids join `split.EARLIER` and stay out of `full` and `kind-*` (`seed.HAND_OVER`), and nothing runs while an M2-wide
or bilancia `newrepo` study holds the card.

**Arms per batch:** the routed model plus two neighbours that fail more often on the same tasks (decision 54's and the
tournament tables' near-misses), so classes surface faster; condition 2 of the rule then checks that the routed
model's failures fall inside the pool.

**GPU estimate per round** (4 uncovered strata × 12 tasks × 2 repeats × 3 models = 288 trials per mode; seconds per
trial with load and the agent run, from the recorded medians):

| mode | s/trial | GPU h per round | note |
|---|---|---|---|
| M2 | 150 | 12 | whole-suite grading is CPU, about 5 min per trial, under `MemoryMax=8G` |
| M4 | 120 | 10 | cheapest place for the severe classes (`peer_lost`) |
| M1 | 120 | 10 | |
| M5 | 40 | 3 | lookups; real failures in the watch are stalls and empties |
| M3 | 300 | 24 | only once the frame is bounded (section 2) |
| **total** | | **about 59 per round** | 1 to 3 rounds until the rule holds: **60 to 180 GPU hours** |

Paid (notional, at bilancia's measured $1 to $4 per Opus session): this planning session about $8; perturbation
generator and specs $15 to 30; a pastore fixture and per-mode task sets $30 to 60; second-coder passes $10 to 20;
per-round coding of new failures $10 to 25 per round. **Total about $80 to 200** for phase 1, before phase 2.

## 5. Phase 2: checks, once a mode's taxonomy reaches coverage

Per class, a deterministic check first: diff non-empty; byte-exact match against the stated edit; the named tests plus
the whole suite against a clean tree (decision 50's confirm-alone rule); staged paths within the requested paths and
peer files untouched; cited `file:line` exists and contains the quote; every flag appears in `--help`; output length
and context-overflow detection. A model-based check only where no deterministic one can see the class. `silent_wrong` is
the hard class by definition: the candidates are delegator-written extra tests and property checks, scored like any
other check.

**Catch-rate rule:** the suite flags at least 95% of a mode's failed trials, judged by the Wilson lower bound (0 misses
needs 73 failures), with a false-flag ceiling on correct trials of **0.10**. Above that, Opus re-reads most correct
work and the saving bilancia looks for disappears. Checks are developed on half of the recorded failures and confirmed
on the other half, or on a fresh exploratory batch, with the rule pre-registered before the confirmation look.

**A mode that cannot reach coverage or the catch rate** keeps only its covered strata (scope narrowed in routing and in
the skills); the rest stays with Opus. This is recommended over sending the whole mode back.

**How this connects to `bilancia/permode/PLAN.md`** (a peer's, not edited here): that plan prices per-mode
delegation. Its re-check cost depends on two numbers this plan produces per mode, the checks' catch rate and their
false-flag rate. Coverage from phase 1 says how far those numbers can be trusted outside the strata they were
measured on.

**Mode order:** M2 (whole-suite check exists, real demand) → M4 (severe classes, cheap trials) → M1 → M5 (cheap,
real-use failures already logged) → M3 (no exploratory 12-issue set; unbounded default-agent frame).

## 6. Phase 0: owner questions (recommended answers)

- **Q1 Stopping rule:** Good-Turing `U ≤ 0.05` on pooled coded classes, plus routed-subset and stratum conditions, with
  the per-trial escape at 0.01. (Alt: Chao-Jost coverage at least 0.95.)
- **Q2 Unit:** mechanism classes (one class = one distinct check), not failed trials. Yes.
- **Q3 Pool other models' failures toward `U`:** yes, under condition 2.
- **Q4 Read opencode.db `message`/`part` and Claude transcripts' tool results to mine real failures** (beyond PV-1's
  session-only read): yes, read-only, counts and class labels only in results.
- **Q5 Second coder:** a fresh-context Opus agent on 25% (at least 30 per mode), kappa at least 0.70. Yes.
- **Q6 First new fixture:** pastore (small, Python, own suite, ask-first build). Yes; torra second.
- **Q7 GPU budget:** one round (about 59 GPU h) approved, then a gate on `U` before rounds 2 and 3.
- **Q8 A mode short of the rule:** narrow its scope to covered strata, rest to Opus.

### Owner answers (2026-12-18)

Answered in chat after the decision brief that checked each recommendation against the 2026-12-17/18 results
(discovery GPU so far 3.3 h: M4 plain-git 0.38, M4 pathspec 1.63, M5 screen 1.28).

| Q | Answer |
|---|---|
| Q1 | As written: pooled `U ≤ 0.05` plus conditions 2 and 3, escape 0.01. Pooled `U` already passes on test data in M1 (0.029), M3 (0.035), M4 (0.011) and M5 (0.006), while 39-50% of real-use failures fall in classes the tests never produced, so condition 3 is what blocks a false "covered". |
| Q2 | Yes, mechanism classes. |
| Q3 | Yes, under condition 2; every report also gives `U` on routed trials and on real use beside the pooled figure. |
| Q4 | Narrowed: weight strata from bilancia's session log and the production watch first; read Claude transcripts (counts and labels only) only if those cannot weight the strata. The 2026-12-17 opencode.db reads stand as done. |
| Q5 | Yes, and before any GPU round: a fresh-context Opus coder on 25% (at least 30 per mode), kappa at least 0.70, M3 and M5 first (M3's pooled `U` sits at 0.051 on one count). |
| Q6 | pastore first, but the M4 scratch-git and M5 out-of-root strata come before it. |
| Q7 | One round, in the order M4, M5, M2, M1, with M3 held; the gate before rounds 2 and 3 also checks the real-use share in known classes. |
| Q8 | Yes. |
| Q9 (new) | Routine agents: not golden (`golden-full-check` makes no model call since 2026-10-08 and its timer is disabled). Live model-calling routines run gpt-oss:20b-64k, not M1-M5. Re-coding `plans/ROUTINE_TRIALS.md` failures as mode M-R (0 GPU) is optional, not scheduled. |
| Q10 (new) | The routed models have almost no real use (M1 0 sessions, M2 0, M3 1, M4 1 probe, M5 0). So condition 2 comes from routed trials in demand-weighted strata; condition 3's weights come from Claude-side demand (Q4); the 0.01 escape counts only routed trials in demand strata; and phase 2 (checks) waits until bilancia shows a mode will be used. |

## Amendment 2026-12-18: the M5 screen's judging runs under an $11 cap (decision 55)

Spec dcb218b (`fd-m5-m9-screen-qwen3-8-27b-64k`) judged only if the judges fit inside the M9 ledger's $10 O4 cap; they
did not, so judging was skipped. The owner raised the cap to $11 (2026-12-18, `judge_budget.CAP_USD`) for this study's
judging, and both judges ran on all 37 answers as the spec states otherwise. Nothing else in the spec changes.

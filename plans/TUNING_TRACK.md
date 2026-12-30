# The config tuning track (plan, 2026-11-03)

**Status 2026-11-30: Phases 1 and 2 ran; Gates B and C are closed. No replacement for the four over-budget issues could
be made (Gate C follow-up below), so round 1 runs M2 on 10 issues and M3 on 6 under `MODEL_TOURNAMENT.md`. Phase 3
starts after M2's tournament final, at Gate D.**

## Goal

The tournament (`MODEL_TOURNAMENT.md`) answers "which model?". This track answers "which config for that model?", so a
config fault doesn't pass for a weak model and a winner runs at its best setup. Pruvera informs; the owner changes any
live config.

## Decisions

| Decision | Why |
|---|---|
| Tune after the tournament, not inside it | Crossing 17 models, 8 modes and several configs isn't affordable |
| A config floor comes before round 1 | A default `num_ctx` silently lost the user's question (`SUBAGENT_CALL_PRIORITY.md`); no model should be judged through that |
| Tune the mode's winner; if none clears the bar, the best scorer | A narrow miss can be a config fault. The tuned model must still clear the bar on the fresh set |
| First-version levers: `num_ctx`, temperature, prompt rules, one change at a time | Cheap and needs no new runner. Later: composition (likely next track), task shaping, tool surface, quantization, serving |
| Pruvera only: no pastore code and no hearth | Hearth jobs can't write into a repo, wait behind every other source, and could land on hosts with incomparable timings. Pastore's part is its journal lines (`pastore/docs/DESIGN.md` R32), read with `journalctl` |
| M5 is a controls-only pilot; M2 is the first real target | M5 is cheap and has a winner, but has little left to tune (see Phase 1). M2 is 25.8% of subagent cost |

## Promotion rule

All comparisons pair both arms on the same fresh issues, not used to design the change. Issues are the unit of evidence,
not repeats: at temperature 0, 21 of 35 questions gave identical text across repeats.

**Every promotion needs:** no added `silent_wrong` results, and a person checks every changed outcome. M5 has no such
label, so its `wrong` counts as `silent_wrong` and `no_answer` as a visible failure.

**Then either route:**

| Route | Requires |
|---|---|
| Efficiency | Efficiency ratio at least 1.10, the median issue at least 1.10 times as fast, faster on clearly most issues (two-sided sign test p under 0.10), and the quality rule below. The case-by-case part is decision 68 (2026-12-30) |
| Quality | Net gain of at least 2 issues, and median paired agent time no more than 10% slower |

| Modes | Fresh issues | Quality rule | Can miss (rough 95% bound) |
|---|---|---|---|
| Generated (M5, M9) | At least 30 | At most 1 net loss | A loss rate up to about 15% |
| Authored (M1 to M4), labelled weak in the verdict | At least 12 | No net loss | A loss rate up to about 22% |

A gain of 2 issues is not statistically significant. It is accepted because a config change is cheap to undo and each
changed outcome is hand-checked. A/A calibrates it (Phase 1).

**Measures.**
- **Agent time:** `phases.agent`, which leaves out harness startup and includes tool time: the time the model holds the card.
- **Efficiency:** correct rate divided by median agent time. The ratio is candidate over baseline.
- **Memory:** reported per config, never scored.

**Clean trials.** A trial window comes from its transcript timestamps. A trial overlapping a gateway request from another
source is rerun, and the check stops loudly on a journal line it can't parse. The journal is short-lived (it reached back
to 2026-10-30 when checked), so the check runs right after each run and saves what it read.

## Config floor

| Check | When | Basis |
|---|---|---|
| Fit: the tag loads fully on GPU | Before round 1 | `MODEL_SWEEP.md` step 6 fit probe, extended to every tag under test |
| Context estimate: largest file + test + prompt + 10k base under 28k at the served 32768, scaled to the tag's context | Before round 1 | `MODEL_SWEEP.md` step 4, extended from M2 to each mode |
| Overflow flag | After each trial | New. Request body grows (`ollama_trace.jsonl` `body_len`) while `step_finish` input tokens fall. Compaction also drops tokens, so U1 must tell the two apart |

**In the tournament:** a flagged trial is labelled `context_overflow`, not `wrong`. That model reruns the mode once on a
64k tag if one fits. A second overflow, or no tag that fits, counts as a failure, because the live agent would hit the same.

**In a tuning comparison:** an overflow counts as a non-correct result for that arm, with no rerun, since the arm's config
is what's under test.

## Phases and gates

### Phase 0: build the track (no GPU)

| Unit | Files | Done when | Check |
|---|---|---|---|
| U1 overflow flag | `bench/tuning/overflow.py`, `tests/test_tuning_overflow.py` | Flags a saved overflow, passes a saved clean trial and a compaction | `uv run pytest -q tests/test_tuning_overflow.py` |
| U2 clean check | `bench/tuning/clean.py`, `tests/test_tuning_clean.py` | A saved journal sample with a foreign request flags the trial; an unparseable line stops it | `uv run pytest -q tests/test_tuning_clean.py` |
| U3 verdict | `bench/tuning/verdict.py`, `tests/test_tuning_verdict.py` | Synthetic rows reach every outcome of the promotion rule and refuse unequal question files | `uv run pytest -q tests/test_tuning_verdict.py` |
| U4 floor | `bench/tuning/floor.py`, `tests/test_tuning_floor.py` | The context estimate covers each mode with an issue set; the fit probe is listed, not run | `uv run pytest -q tests/test_tuning_floor.py` |
| U5 pilot specs | `experiments/tune-m5-*.toml`, new `variants/` entry if needed | Specs validate; a fresh seed is chosen; whether `screen run` can reorder questions for A/A is settled | `uv run pytest -q`, not yet registered |
| U6 docs | `bench/README.md`, `docs/STATUS.md`, `docs/DECISIONS.md`, a pointer in `plans/MODEL_TOURNAMENT.md` | The track is reachable from the map | `uv run ruff check . && uv run ruff format --check . && uv run mypy` |

U1 to U4 can run in parallel. U5 and U6 follow.

**Gate A, expected decisions:** approve creating the known-bad tag (it changes the model store) and its value; commit and
register the specs; pick a GPU window clear of M9 and of the context-limit tests in `SUBAGENT_CALL_PRIORITY.md`, whose
limit and compaction settings this pilot doesn't repeat.

**Gate A answers (owner, 2026-11-11, as recommended):**
- Known-bad tag `qwen3.6:27b-8k`: `FROM qwen3.6:27b-64k`, `PARAMETER num_ctx 8192` (13 of 35 real M5 64k trials peak above
  8192).
- Land `tuning-phase0` on `main` once `m9-screen` has finished (landing changes `HEAD:bench`, so a live registered run's
  resume would refuse), then commit this plan and the specs, and register them.
- GPU window: 257 trials, 220 as planned plus 37 for the temperature-1 A/A below, run after `m9-screen`.
- A/A in a new order: `tune-m5-aa-2` runs 2 repeats; its repeat 2 (all 35 positions moved) is compared with `tune-m5-aa-1`
  repeat 1. Repeat 1 against repeat 1 is reported as same-order noise.
- Known-bad passes on `reject_quality`, or on `reject_silent_wrong` with `Quality rule: fails` (an M5 `wrong` counts as
  `silent_wrong`).
- Fresh, for a generated mode: a fresh seed with no question behind the change's design. Seed 20261147: 26 of 35 unseen.
- Added: a temperature-1 A/A, `tune-m5-aa-t1` (`clean` again, against `tune-m5-good-base`): the `ported-prompt` arms run at
  temperature 0, so the A/A above cannot size noise for temperature-1 arms.
- An efficiency-only promote with no changed outcome goes to Gate B's question whether M5 can test efficiency.

### Phase 1: M5 pilot (about an hour of GPU)

M5 can't promote anything here. Temperature and the prompt rules are already tuned; its prompts stay far below 32k, so it
can't show a lower `num_ctx` is safe for longer research questions; and the 1,752-character prompt is by estimate about
450 of the roughly 6,700 tokens per step.

Every arm uses one fresh seed, 35 questions and n = 1, under a live registration.

| Control | Arms | Must end as |
|---|---|---|
| A/A | `clean+research-ported-prompt` twice, on `qwen3.6:27b-64k`, in a new order if U5 allows | Not promoted |
| Known-bad | Same profile on a very low `num_ctx` tag, such as 8192 | Rejected by quality, however fast. The overflow flag should fire too |
| Known-good | `clean` vs `clean+research-t0-rule`, both on `qwen3.6:27b-64k` | Candidate wins by the quality route. A miss goes to the owner for review: the original gain was only 3 of 35 questions |
| Clean check | Covered by U2's saved sample | Trial flagged |

**Done when:** all arms are complete, clean-checked and graded, and each control has a verdict. Check: the verdict report
over the registered results.

**Gate B, expected decisions:**
- Did the track pass? A/A promoted or known-bad surviving means fix it before M2.
- Does the 2-issue bar stand? If A/A shows a net swing of 2 or more, it goes up.
- Can M5 test efficiency? Median agent time is about 4.0 s, so 10% is about 0.4 s. If A/A noise exceeds that, the
  efficiency route waits for M2's longer trials.

**Phase 1 result (2026-11-18):** all six arms on seed 20261147 ran (257 trials, warm-ups included), every trial was
clean on the first check, and the 8k tag was created as approved. A/A (aa-1 r1 vs aa-2 r2) and the temperature-1 A/A:
`no_promotion`, net 0. Known-bad: `reject_quality`, net -13 (21 vs 34 of 35 correct), overflow flagged on 10 of its 13
losses. Known-good: `no_promotion`, both arms 35/35, a ceiling effect: excluding every question the model had missed
also removed the questions a prompt rule can help. The same-order A/A (does not decide) would have promoted by
efficiency alone (ratio 1.149, no changed outcome), and the 64k arm medians ranged 3.02 to 3.76 s. Report and evidence:
`results/research/tune-m5-pilot/GATE_B_REPORT.md` (local only).

**Gate B answers (owner, 2026-11-18, "Accept, go to M2"):**
- The track passed on the guards against a false promotion; the known-good miss is accepted as a ceiling effect, so
  whether the track detects a real gain is still unshown, and M2 is where it gets tested.
- The 2-issue bar stands. The A/A swing was 0, but near the ceiling, so an A/A on M2 comes before trusting a +2.
- M5 cannot test efficiency (arm-median noise 0.74 s against the 0.4 s that 10% allows); the efficiency route waits for M2.
- Left open then: the efficiency ratio uses the two arms' unpaired medians, while the paired time ratio stayed at 1.000 in
  the same-order A/A. Settled 2026-12-30 (decision 68): the route also needs the speed-up case by case.

### Phase 2: floor for the tournament

Run the fit probe and context estimate on every tag in round 1. Report which tags and issues fail.

**Gate C, expected decisions:** the 3 M2 issues over the context budget (`results/sweep/tested_edit-context-check.md`);
any new 64k tags. The tournament then runs under its own plan, and the owner judges round 1 there.

**Phase 2 result (2026-11-19):** 21 tags (the 17 round-1 models and the four other `-64k` tags). Fit probe: 20 load
100% on GPU; `qwen3:32b` spills at 32768 (10%/90% CPU/GPU), so it is out for routing under `MODEL_SWEEP.md` step 6.
Context estimate, 32k tags: M1 7/7, M2 9/12, M3 6/8, M4 4/4; 64k tags: M2 11/12, M3 6/8. New beyond the expected
decisions: two M3 issues (fix-644af882, fix-da57436b, about 70k and 75k tokens) are over budget even at 64k. Five model
families have a 64k tag that fits; the other 11 have none (10 could, by native context; magistral:24b cannot). Report
and evidence: `results/tuning-floor/PHASE2_REPORT.md` (local only).

**Gate C answers (owner, 2026-11-30, all four as recommended):**
- **M2:** keep te-feat-local-246 (1.5% over a rough estimate; the overflow flag catches a real overflow). Replace
  te-ref-console-_other_declared_hosts and te-ref-control_dispatch-_build_targets_payload through the same seeded walk:
  they test context capacity, not editing.
- **M3:** replace fix-644af882 and fix-da57436b the same way; no served tag holds them.
- **qwen3:32b** is out of round 1, leaving 16 models.
- **No new 64k tags now.** One is created only for a model that overflows in round 1 and still makes the top 6, with
  its own fit probe.

**Gate C follow-up (2026-11-30): the replacements could not be made; the owner's answers.**
- **M3 has no seeded walk to repeat.** Its set is the frozen `dev` profile's test-caught issues (8 of 23). `dev` is
  every issue that no holdout holds out, and every other test-caught issue in the catalogue sits in `holdout`,
  `holdout2` or `holdout3`. The reverted fixes came from the miner and the mutations from `seed.py`; neither was a
  walk. Owner: **run M3 on the 6 that fit** (N = 6, floor 5).
- **M2's walk could not be continued.** Its scripts (`tested_edit_build/`) no longer exist. Rebuilt from
  `TESTED_EDIT_SCREEN.md`'s rules, the 2026-10-25 module pool matches the record: 302 modules, 693 test files, 80
  planted files. The candidate pools do not: 990 features and 67 refactors against 676 and 108. So the shuffled order
  could not be reproduced.
- **The owner chose a new walk, which kept nothing.** It used seed 20261130, renames only (to keep the owner's scope
  line), the plan's rules and proofs, the 10 kept issues as the kept set, and "passes `bench.tuning.floor` at 32k" as
  an extra keep condition. Of 124 candidates, none passed:
  - 54 rename across a file that another catalogue issue plants, which `tests/test_tested_edit_issues.py` forbids;
  - 33 have only one detecting test;
  - 19 mix collection errors with test failures;
  - 10 are Kelly-sizing or risk-cap code (ask-first in the fixture);
  - 5 are not detected;
  - 3 have a planted file no test sees alone.

  No candidate reached the floor check. A first pass (27 candidates, all skipped) used rules stricter than the plan's
  and is void: a substring test for string literals, and a "risk" filter that also caught reporting code. The
  scripts and both logs are local only, in the session's scratchpad.
- Owner: **run M2 on the 10 remaining issues** (N = 10, floor 8; 6 features, 4 refactors), with `--only`. The
  `tested-edit` profile is unchanged.
- **M4 set (owner).** The first answer was all 4 issues of the commit-tool bake-off on `tune+commit-handoff-3`. The
  registry refused it: `tune` plants two `holdout2` issues, and only a confirmatory study may. The owner's second answer
  runs the two shared-tree issues that no holdout holds (`hand-scope-quiet-peer-staged` and
  `hand-scope-quiet-peer-untracked`) on `dev+commit-handoff-3` at 2 repeats. Each of the 4 trials is its own cell:
  N = 4, floor 3.

### Phase 3: M2 tuning

Starts only after M2's tournament final. Candidates are written before the fresh set is seen: `num_ctx`, temperature, then
prompt rules drawn from misses in earlier rounds.

**Gate D (pilot passed, M2 final done), expected decisions:** which model to tune; approve the paid authoring of a second
fresh set of at least 12 issues, disjoint from every tournament set.

**Gate E (fresh set built), expected decision:** the go-ahead to run, with the candidates and the GPU estimate.

**Done when:** each candidate has a verdict under the promotion rule. The tuned model is compared with D22's bar only on
this fresh set.

**Gate F, expected decisions:** adopt any promoted config (the owner makes the change); whether composition is the next track.

## Open before Phase 1

The first `m9-dev` trial (`qwen3.5:27b-64k`) overlapped a stray research-agent call on 2026-11-02. It is the slowest of 12
for its model (297.6 s, median 98.9 s). The answer is unreviewed; rerunning it is the owner's call. Plain evidence for the
clean check.

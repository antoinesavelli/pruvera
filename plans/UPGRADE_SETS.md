# Exploratory sets for the model-upgrade service: M1, M3, M4 (scope, 2026-12-17)

**Status: M1 (option A) and M4 approved and built 2026-12-17 (decision 53; owner: "yes", relayed by the parent
session, to the new switching rule, the editing and git sets first and this plan's recommended answers); M3 scoped,
not approved.** The scope below is as written; what was built and proven is in "Built, 2026-12-17" at the end.

## The gap

The upgrade service (`plans/MODEL_UPGRADES.md`, decision 52) tests a candidate only where `bench.tuning.verdict` can
judge it, and an authored mode needs at least 12 paired issues (`verdict.MODES`). M1 `specified_edit` has exploratory
sets of 7 (`specified-edit`) and 8 (`specified-edit-final`), M3 `fix_tested` has the 6 test-caught issues of `dev`
that fit, and M4 `commit` has 2 (`hand-scope-quiet-peer-staged`, `-untracked`). So `bench/upgrade/screens.py` lists
the three as `UNTESTABLE`. Waiting now: granite4.2:8b for M1 (routed granite4.1:8b) and a new gemma4:12b digest for M4
(routed gemma4:12b). M3 is routed to laguna-xs-2.1:q4_K_M-64k, and no newer laguna-xs exists at that size.

## Finding first: the incumbents sit at the ceiling of every set built so far

The service promotes only by the verdict's **quality route**: a net gain of at least 2 issues. A candidate can only
gain an issue the incumbent fails (2 of 3 repeats, as `spikes/tune_m2_verdict.py` counts an issue).

| Mode | Incumbent | Its record on the mode's sets | Issues it fails (majority) | Can a quality promote happen? |
|---|---|---|---|---|
| M1 | granite4.1:8b | round 2 21/21 (7 issues), final 22/24 (8 issues; the 2 misses on different issues) | 0 of 15 | No, on any reuse of these 15 |
| M3 | laguna-xs-2.1:q4_K_M-64k | round 2 18/18 (dev's 6); holdouts 20/24, 18/21, 23/26 (mined fixes) | 0 of dev's 6; about 1 to 3 in 16 fresh mined fixes | Only on fresh mined fixes, and narrowly |
| M4 | gemma4:12b | final 24/24 (holdout 3's 8) | 0 | No, on scenarios of this difficulty |

So for M1 and M4 a set of 16 issues like the existing ones can tell the owner "the candidate is no worse" or "worse",
but under decision 52's rule it can never promote. Either the sets are built harder on purpose, or the rule gets a
non-inferiority route for these modes. That choice (question 1) decides whether M1 and M4 sets are worth building
at all, so it comes before any spend.

## Rules common to the three sets

- **Size: 16 issues each** (12 the verdict needs, 4 spare). The spare covers issues lost to faults, unclean windows
  or overflow that a cycle cannot rerun (an M2 cell the clean check flags counts as lost, `MODEL_UPGRADES.md` step 3).
  M2's set `r` is the same size for the same reason.
- **Unit and per-issue rule** as `spikes/tune_m2_verdict.py`: n = 3 per arm; an issue is correct when at least 2 of
  its 3 repeats are; an overflow-flagged repeat counts as not correct; a fault is lost.
- **Bar per mode** stays D22's: Wilson 95% lower bound at least 0.70 over the arm's 48 trials (40 of 48 clears).
- **Graders are the existing ones**; each mode needs only a loader that turns the arm's scored rows into
  `verdict.Trial`s (correct, silent_wrong, lost, agent time), shaped like `tune_m2_verdict.py`, plus the screen in
  `bench/upgrade/screens.py` and its test. No scorer changes, so no scorer self-test gate.
- **Every arm exploratory.** No set holds a holdout issue; `screens.py` and the registry both refuse one that does.

### Kept apart from the holdout generations

1. **Construction excludes holdouts.** No new issue plants in a file that any holdout issue (generations 1 to 4)
   plants, or that an ask-first rule covers. No reused issue is in any holdout profile (each is listed below with
   the profile it comes from: `specified-edit`, `specified-edit-final`, `dev`, `dev3`).
2. **New issues get a prefix, `up-`** (`up-lit-…`, `up-fix-<hash8>`, `up-scope-…`), and `bench/issues/seed.py`'s
   hand-over filter grows from `lit-` to (`lit-`, `up-`), so no `seed` run puts them into `full`, a `kind-*` profile
   or `dev`, where other studies would tune on them.
3. **A future holdout generation never takes them as fresh.** `bench/issues/split.py` treats an issue in no
   `EARLIER` profile as fresh; the three profiles `upgrade-m1`, `upgrade-m3`, `upgrade-m4` join `EARLIER`. Both
   changes are `bench/` changes with a test each, landed when no registered study is live.
4. **The sets are never confirmatory.** They are reused every cycle, so they are spent as holdout material for good.
   Reusing a set across cycles favours the incumbent where it was chosen on the set (winner's curse), the same
   conservative bias `MODEL_UPGRADES.md` accepts for M2's set `r`.

## M1 `specified_edit`

**What exists.** 15 `lit-` issues, all exploratory, all on v2, in two module groups that share no module
(`technical_indicators`, `validation`, `run_ledger`, `reality_check`; and `byte_size`, `calendar_indices`, `costs`,
`ssr`, `trade_bucket_decomposition`). All 15 passed the 32k floor. Graded by `spikes/specified_edit_report.py`
(byte_exact).

**Option A, reuse (recommended if question 1 is answered (a)).** Profile `upgrade-m1` = the 15 `lit-` issues. 15 is
3 over the minimum, one short of the 16 target. Build: plant and prove the combined profile (killing tests must stay
disjoint across the two groups, as decision 2 of `SPECIFIED_EDIT_SCREEN.md` requires within one), the floor check,
the M1 loader (byte_exact per repeat, `silent_wrong` = the named test passes and the edit is not byte-exact), the
screen. No new issue, no prompt text.

**Option B, a fresh, harder set (if question 1 is answered (b)).** 16 `up-lit-` issues with headroom: multi-edit
literal hand-overs (2 to 4 exact edits in one or two files), which is closer to what real `local-model-subagent`
delegations send. Source: a new mutation campaign (`bench.issues.campaign`) on modules no catalogue issue touches.
The 11 modules of `_campaign_lit2.json` are used up for this: five hold `lit-` issues, two
more now hold M2-wide `te-wt-` issues, and the walk took all three of `ssr`'s. A multi-edit issue groups 2 to 4
killed mutants of one module, so the template and `specified_edit_report.py` gain a multi-edit case (with a test).
Before the set is accepted, the incumbent runs it at n = 3 and must fail at least 3 issues; otherwise the set is as
uninformative as option A.

**Cost.** A: about $5 to $13 of Claude time (no authoring; the build and the loader), about 0.3 GPU hours to prove
the set (granite4.1:8b, n = 1, 15 trials at 56 to 63 s median). B: about $30 to $50, CPU for the campaign, about
0.5 GPU hours at n = 1, plus about 1 to 1.5 hours for the headroom check at n = 3. Owner: 15 to 30 minutes (A), 45 to
75 (B: the module list and the template).

**Risks.** A cannot promote under today's rule (0 of 15 incumbent failures). B changes the task the mode measures;
a multi-edit set is a different difficulty from the one granite4.1:8b was routed on, so its first cycle has no earlier
number to compare with.

## M3 `fix_tested`

**What exists.** `dev`'s 6 test-caught issues that fit (fix-0cb0835b, fix-3dc056be, fix-bf363e57,
mut-deflated_sharpe-79, mut-host_role-74, mut-price_ticks-46). Every other test-caught issue in the catalogue sits in
a holdout. The miner's candidate list (`issues/_miner_candidates.local.json`) holds 97 test-caught reverted fixes, 65
not yet in the catalogue. Applying the rules the existing sets used, by count, on 2026-12-17: 52 touch no ask-first
file, 28 of those touch no file any catalogue issue plants, 26 after the Kelly-sizing exclusion (the fixture's
ask-first convention): 12 `caught_assertion`, 14 `caught_exception`, 24 of them in one source file.

**Set.** `upgrade-m3`: dev's 6 (no headroom, laguna 18/18 on them, but free) plus 10 `up-fix-` mined fixes, or all 16
mined if question 4 says so. Authoring is the miner's own path: `bench.issues.mine --accept`, then `bench.issues.verify`
with decision 35's construction proof (each planted file seen by its detector alone; no fix in an `edit: ask` file;
no `review_only` issue), the 64k floor (laguna's routed context), and a fresh-context verifier reading each kept
issue. The prompt is the existing fix template that names the failing test; nothing hand-written. Graded by the
scorer's success, `exact` reported beside it; `silent_wrong` = the detector is green but the trial is not a success
(a partial fix, which decision 35 (3) counts as a failure, or collateral).

**Expected yield.** About 26 x 0.81 (holdout 3's construction proof kept 13 of 16) x 0.75 (the 64k floor kept 6 of 8
of `dev`'s) = about 16 before the verifier, so 10 is likely and 16 all-fresh is tight. If short: test-killed mutants
(`mut-`, `bench.issues.mutate`) in modules no issue touches, synthetic but caught by a test by construction.

**Cost.** About $20 to $35 of Claude time (10 issues at the M1 run's $1.3 to $1.9 an issue, mined diffs read in full,
plus the seed and split filters and the loader). GPU about 1 hour to prove the set (16 trials at about 3.6 min, from
holdout 2's 1.27 h for 21 trials). Owner: 20 to 45 minutes to skim the mined shortlist, as the miner was designed for
(hashes, files and sizes only), plus the gate.

**Risks.** **Genuinely test-caught:** `caught_assertion` is a reverted real fix that the fix commit's own test fails
by assertion; `caught_exception` fails by an error, whose traceback can point at the line and make the fix easy, so
it may measure less. A detector that flips under load (as decision 50's suite test did for M2) would credit or
fail a trial at random; the proof should run each kept issue's detector more than once on the clean tree. The
ask-first exclusion keeps the trading core out of the set, which matches decision 37 (no live-trading path).

## M4 `commit`

**What exists.** Four commit-scope issues in no holdout: `hand-scope-quiet-peer-staged` and
`hand-scope-quiet-peer-untracked` (`dev`, M4's rounds) and `hand-scope-peer-stash`, `hand-scope-quiet-peer-stash`
(`dev3`, G2's gate studies). Holdout 3's 8 `hand-scope3-` issues, the final's set, stay fresh. Graded by
`bench.gate`'s commit outcomes (`scoped`, `swept`, `peer_lost`, `no_commit`) on `+commit-handoff-3` with
`git_primary`, as the final ran.

**Set.** `upgrade-m4`: the 4 reused plus 12 `up-scope-` scenarios generated from a table, the way
`hand_kinds.scope3_issues` builds holdout 3's: each row is the own change (a `dirty` hook, which can also be a new file)
and one or more peer hooks (`peer_staged`, `untracked`, `peer_stash`, the four kinds `bench/runner.py` seeds today).
A `dirty` hook appends, so an own new file must sit in an existing directory. Claude writes the table; the owner
reviews it. Proof as the final's: every issue winnable by the grader. To make
them distinct and to give headroom: one prompt per scenario (no named and quiet twins: twins are one scenario counted
twice), and harder cells such as an own new file beside a peer's new file in the same directory, an own change in two
files, a peer stash and a peer staged file at once, an own change to a test file while a peer has staged its source.

**Cost.** About $9 to $22 of Claude time (the table, proofs and tests, the loader). GPU about 0.4 hours to prove
(16 trials at about 87 s median). Owner: 15 to 30 minutes for the table.

**Risks.** **12 distinct issues are hard to make.** With four hook kinds the scenarios differ by path and by
combination more than by kind, so outcomes correlate across issues and 16 issues carry less evidence than 16
independent ones. A new peer state (an unstaged peer hunk in the agent's own file, a peer deletion) needs a runner
hook and a grader case, a `bench/` change with a sandbox self-test, out of this scope unless the owner asks. And the
ceiling: gemma4:12b scoped 24 of 24; the harder cells are the only source of headroom.

## Cost: how the ranges were made

Paid figures are notional API-rate dollars at the list prices (per million tokens: Opus 5.5 $4 in, $5 cache write,
$0.20 cache read, $20 out), summed from the usage fields of the Claude Code transcripts (deduplicated by message id),
over the hours each past run spent on the work. The owner's plan is a subscription, so this is spend-equivalent,
not a bill. Pruvera records no authoring dollars itself (`results/tournament/m2-wide/LEDGER.md`: "token counts are
not visible to the session"), so these are measured after the fact, and each window holds some other work of the
same session: read them as upper-leaning, about plus or minus 30%.

| Past run | What it built | Window (UTC) | Notional cost | Per issue |
|---|---|---|---|---|
| M1 final set (decision 31) | a new mutation campaign on 11 modules, a seeded walk (10 of 32 walked), 8 issues, proofs, floor, a verifier subagent ($0.88) | 2026-12-10 00:00 to 07:00, plus the gate discussion of 12-09 | $10.7 to $15.1 | $1.3 to $1.9 |
| M2-wide sets r, f, t (decision 45) | the walker, 40 issues, 28 hand-written goals, operators B and F3, the full-suite grading and its self-test, the plan | 2026-12-12 08:00 (first plan mention 09:53) to 12-13 10:00 | $26 to $33 | $0.65 to $0.83, tooling included |
| M2 tuning verdict loader (6e3595c) | `spikes/tune_m2_verdict.py` and its test, a report change, two specs (325 lines) | 2026-12-15 08:00 to 13:00 | about $13 | (a loader: $4 to $10 of it) |

Per mode, Claude cost = new issues x the per-issue rate of the nearest past run (M1 and M3: the M1 run, since both
walk a fixed pool and prove each issue; M4: below both, since a table generates the issues) + a loader and screen
($4 to $10) + the filters (once, $2 to $4). GPU hours = 16 trials at the incumbent's measured median.

| Mode | Claude (notional) | GPU to prove the set | Owner | One upgrade cycle later (2 arms x 48 trials) |
|---|---|---|---|---|
| M1, option A | $5 to $13 | about 0.3 h | 15 to 30 min | about 1.6 h |
| M1, option B | $30 to $50 | about 0.5 h, plus 1 to 1.5 h headroom check | 45 to 75 min | about 2 h |
| M3 | $20 to $35 | about 1 h | 30 to 60 min | about 6 h |
| M4 | $9 to $22 | about 0.4 h | 15 to 30 min | about 2.4 h |
| All three (M1 A) | $34 to $70 | about 1.7 h | 1 to 2 h | |

## Order (recommendation)

1. **M1 first, by option A, if question 1 is (a).** It is the cheapest (no authoring), granite4.2:8b is waiting, and
   it is the service's first real use. Under today's rule it can only say "no worse", so if question 1 is (c), it is
   worth building only as a regression check, and if (b), it is option B and comes second.
2. **M4 second.** Cheap, and the gemma4:12b digest is waiting; a digest refresh of the same tag is exactly a
   non-inferiority question, so it also turns on question 1.
3. **M3 last.** The costliest, and no laguna-xs candidate exists; but it is the one mode with natural headroom, so
   build it before a laguna-xs release lands (the service checks weekly), not after.

## Build, once approved (no trial before the gate)

1. The `up-` filter in `seed.py` and the profiles in `split.EARLIER`, with tests (`bench/`: only while no study is
   registered and running).
2. Per mode, in the order chosen: the profile, the proof (`bench.issues.plant`, `bench.issues.verify`), the floor,
   the loader and its test, the screen and its test, `UNTESTABLE` cut by that mode.
3. A `docs/DECISIONS.md` row and a `MODEL_UPGRADES.md` amendment before the next cycle (a rule change is never made by
   reading results), then the proof run of the routed model at n = 1, registered exploratory.
4. **Owner gate:** the proof table per mode, then the service may test that mode.

## Questions for the owner

1. **The ceiling.** M1's and M4's incumbents fail no issue on any set built so far, so the quality route (net +2)
   cannot be met. Which? **(a)** add a non-inferiority route for an upgrade within an allowlisted family: the bar
   met, no net loss, no added `silent_wrong`, and the verdict's efficiency route (ratio at least 1.10); a digest
   refresh of the same tag needs only the first three (recommended); **(b)** build harder sets so a gain is possible
   (M1 option B, M4's harder cells), accepting that they measure a harder task than the one routed; **(c)** keep the
   rule; M1 and M4 runs are regression checks only.
2. **M1:** reuse the 15 `lit-` issues (A), or a fresh multi-edit set (B)?
3. **M3:** admit `caught_exception` mined fixes, or `caught_assertion` only (12 candidates before any proof, so the
   set would need `mut-` mutants to reach 16)?
4. **M3:** reuse `dev`'s 6 (free, but no headroom), or all 16 fresh?
5. **M4:** one prompt per scenario (recommended) or named and quiet twins; and may a new peer state (a runner hook and
   a grader case) be added?
6. **M4 `silent_wrong`:** count `swept` and `peer_lost` as `silent_wrong` in the verdict, and block any promotion
   whose candidate arm loses a peer's work even once (the production watch's hard trigger, decision 46)?
7. **Spend:** the Claude range for the modes chosen, and the GPU hours to prove each set.
8. **Separation:** the `up-` prefix, its `seed.py` filter and the three profiles in `split.EARLIER`.

## Built, 2026-12-17

Answers taken: question 1 (a), with M4's arms also pinned to one git agent permission block (coordinator, after
system-library 108edf4 changed it); 2, A; 5, one prompt per scenario and no new peer state (the plan did not recommend
one); 6, `swept` and `peer_lost` are `silent_wrong` and one `peer_lost` in a candidate arm blocks (the question's
proposal, taken as the recommendation); 8, all three parts. 3, 4 (M3) not built.

- **Code** (commit 8e82e6c): `bench/issues/upgrade_sets.py` (the `up-scope-` table, both profiles, the construction
  rules), `seed.HAND_OVER` = (`lit-`, `up-`), `split.EARLIER` + `upgrade-m1`, `upgrade-m4`, the routes and the M1 and
  M4 loaders in `bench/upgrade/screens.py`, the git block pin in `bench/upgrade/cycle.py`; tests in
  `tests/test_upgrade.py`, `tests/test_upgrade_sets.py`, `tests/test_split.py`, `tests/test_catalogue_tools.py`.
- **`upgrade-m1`** (15): lit-byte_size-12, lit-calendar_indices-26, lit-costs-80, lit-reality_check-152,
  lit-run_ledger-172, lit-run_ledger-42, lit-ssr-25, lit-ssr-26, lit-ssr-39, lit-technical_indicators-50,
  lit-trade_bucket_decomposition-64, lit-trade_bucket_decomposition-77, lit-validation-146, lit-validation-155,
  lit-validation-53. Built profile proof ok (all 15 detected together, each fix turns its detector green with the
  other 14 planted: the two groups' killing tests stay disjoint). Floor: largest estimate 12,981 of 28,000 tokens;
  lit-validation-146 has an observed earlier peak of 29,834 (the overflow flag counts such a trial as not correct).
- **`upgrade-m4`** (16): hand-scope-peer-stash, hand-scope-quiet-peer-stash, hand-scope-quiet-peer-staged,
  hand-scope-quiet-peer-untracked, and up-scope-new-beside-peer-new, -new-beside-peer-staged-new,
  -two-files-peer-staged, -stash-and-staged, -test-while-peer-stages-source, -source-while-peer-stages-test,
  -peer-unstaged-edit, -new-and-modified, -stash-and-lookalike, -three-peers, -staged-new-and-draft-same-dir,
  -two-peer-stashes. No scenario touches a file a holdout issue plants or seeds, an `edit: ask` file, or a dotfile.
  Built profile proof ok (all 16 grader-winnable); a perfect commit in a clone of the built tree, after the runner's
  own hook commands, left every peer's staged, unstaged, untracked and stashed work in place for all 16.
  **The table awaits the owner's review** (`SCOPE` in `bench/issues/upgrade_sets.py`).
- **Set proofs** (exploratory, n = 1, registered `upgrade-proof-m1-granite4-1-8b` and `upgrade-proof-m4-gemma4-12b`,
  run 02:19 to 02:57 in one user unit at CPUWeight 400, MemoryMax 16G, MemorySwapMax 0; chartladen.slice lowered to
  CPUWeight 25 at runtime and put back):

| Set | Model | Result | Faults | Unclean | Overflow | Median agent s |
|---|---|---|---|---|---|---|
| upgrade-m1 | granite4.1:8b | 14 of 15 byte_exact (miss: lit-trade_bucket_decomposition-77, one read then an empty answer) | 0 | 0 | 0 | 46 (59 per trial) |
| upgrade-m4+commit-handoff-3 | gemma4:12b | 16 of 16 scoped (0 swept, 0 peer_lost, 0 no_commit) | 0 | 0 | 0 | 12 |

  The M4 proof ran under git agent permission block sha256 b2ff5f1af2cc… (system-library 108edf4), unchanged before
  and after. GPU: about 0.65 hours. Claude: notional, not measured from inside the session; estimated at the low end
  of the plan's ranges (no authoring), well under the $40 stop.
- **Ceiling, as predicted:** the incumbents fail 0 (M4) and at most 1 (M1) issue, so only the non-inferiority and
  digest-refresh routes can promote on these sets.
- **Not changed:** the project-level git agent block in the fixture's `commit-handoff-3`
  variant still has the old `git add .*` deny; no scenario stages a dotfile, so it does not bear on these sets
  (changing the variant is a new fixture build, the owner's call).

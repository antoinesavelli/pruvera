# Model upgrades: check the library weekly, test candidates, route on evidence (pre-registration, 2026-12-16)

Owner ask and standing approval, relayed by the parent session: "create a service to regularly check latest models
for approved ones and test and update if appropriate". The same words approve creating and enabling the systemd user
timer and service. This plan fixes the rule before the service's first cycle runs; a change to the rule is a new
DECISIONS row before the next cycle, never a reading of results.

## What runs

`pruvera-upgrade.timer` fires daily at 03:30 (randomised by up to 10 minutes, `Persistent=true`) and starts
`pruvera-upgrade.service`, a oneshot running `python3 -m bench.upgrade.cycle run` (`bench/upgrade/`). A **cycle** is one
ISO week (`2026w52`): the first run of a week that finds no unfinished cycle starts one, and later runs that week do
nothing. The timer is daily, not weekly, for resumability: the machine has rebooted mid-run three times, so a cycle
cut short, or deferred because the machine was busy, resumes within a day. Weekly is the check's cadence.

Unit: `CPUWeight=400`, `MemoryHigh=12G`, `MemoryMax=16G`, `MemorySwapMax=0`, the fixture version v2 (the M5 and M2
screens' profiles; M2 is graded on v5, decision 57), `OnFailure=paramo-unit-failed@%n.service` (the pager the production watch uses). Each trial still
runs in its own capped scope (`bench/sandbox.py`). Machine paths (system-library, bilancia's newrepo, the freeze
directory, the model store) are in `~/.config/pruvera/upgrade.toml`, local only.

## The allowlist

`policy/model-upgrades.toml`, owned by the owner. Seeded with the families routed on 2026-12-16:

| Family | Prefix | Major | Modes | Publisher, origin |
|---|---|---|---|---|
| granite | `granite` | any | M1 | IBM, us |
| qwen3.x | `qwen` | 3 only | M2, M5 | Alibaba, china (local models allowed: model-routing.yaml `policy: applies_to: [remote]`) |
| laguna-xs | `laguna-xs-` | any | M3 | poolside, origin unverified |
| gemma4 | `gemma` | 4 only | M4 | Google, us |

Limits: weights at most 21.0 GB before a pull (laguna-xs-2.1 at 20.3 GB fits at 64k; qwen3.6:35b-a3b at 22 GB
spills), then a fit probe at the routed context; at least 60 GB free on the model store after the pull; at most 2
candidates a cycle. Publisher policy: the official Ollama library namespace only, and a family whose origin
model-routing.yaml's `policy:` bans for local models is never pulled; a policy the parser cannot read bans everything.

## 1. Check

Each mode's incumbent is read from the live global opencode config (`edit`, `tested-edit`, `model` and
`agent.build.model`, `git`, `research`). For an incumbent in a listed family and mode, the registry is asked for:

- **A newer version** at the incumbent's size: the next three minors, and for a family with a free major the next
  major (`5`, `5.0`, `5.1`). The newest found is the candidate; a newer repository without the size is noted.
- **A changed digest** on the incumbent's own upstream tag: the registry's manifest sha256 against the local base
  tag's digest (they are the same quantity: granite4.1:8b is 444af1c4b2fe both ways).

No name outside a listed family is ever requested. A candidate (digest, mode) decided in an earlier cycle is not
tested again (`results/upgrade/decided.jsonl`).

## 2. Pull

Only a candidate with at least one testable mode, under the limits, with the disk check passed. A candidate whose
local name is taken by another digest (a changed digest on a routed tag) is pulled as `ollama.com/library/<repo>:<tag>`
and copied to `<repo>:<tag>-<digest8>`, so a pull never changes a tag the routing uses. A `-64k` incumbent gets a
`-64k` candidate built as the routed ones were: `FROM <tag>` plus `PARAMETER num_ctx 65536`. The fit probe loads the
routed form through the gateway; a model not fully in VRAM is not tested. Every Ollama call goes through pastore's
gateway on 11434 (model-management routes from this machine; the probe waits in the inference queue).

## 3. Test

Each candidate against the routed incumbent, in each mode where its family is routed and a screen can run unattended.
Each arm is its own **exploratory** study: its spec is written, committed alone, and registered. No arm plants a
holdout issue (checked before registering, and refused by the registry), so no holdout look is spent and no
holdout-generation trial runs.

| Mode | Screen | Sample | Bar |
|---|---|---|---|
| M5 | `bench.research.screen` on the routed config (`clean+research-ported-prompt`), a fresh seed | 35 questions x 3 per arm | Wilson 95% lower bound of exact correct at least 0.90 over all 105 trials |
| M2 | the M2-wide set `r` (profile `tested-edit-wide`, 16 issues, never a holdout), graded by `spikes/tested_edit_report.py` with the whole suite | 16 issues x 3 per arm | the report's D22 rule: Wilson lower bound of correct at least 0.70 |
| M1 (from 2026-12-17, decision 53) | profile `upgrade-m1`: the 15 `lit-` issues of `specified-edit` and `specified-edit-final` (`plans/UPGRADE_SETS.md`, option A), graded byte_exact by `spikes/specified_edit_report.py`; a repeat is `silent_wrong` when the named test passes and the edit is not byte-exact | 15 issues x 3 per arm | D22: Wilson lower bound of correct repeats (an overflow-flagged one is not) over 45 at least 0.70 |
| M4 (from 2026-12-17, decision 53) | profile `upgrade-m4+commit-handoff-3` with `git_primary`: the 4 commit-scope issues no holdout holds and 12 `up-scope-` scenarios (`plans/UPGRADE_SETS.md`), graded by the scorer's commit outcome: `scoped` correct, `swept` and `peer_lost` `silent_wrong`, `no_commit` a visible failure | 16 issues x 3 per arm | D22 over 48, as M1 |

- **M5 seed:** of the eight seeds `YYYYMMDD*10` to `+7` (the cycle's start day; nine digits, never used before), the
  draw that passes acceptance with the most questions never drawn on any earlier seed; a tie goes to the lowest.
- **M2 set:** set `r` chose the incumbent qwen3.8:27b-64k (round 2), so the overlap can only favour the incumbent;
  set `t` (12 issues) leaves no room for one lost issue under the verdict's 12-issue minimum.
- **Both arms run in the same cycle**, incumbent first, so time and load are comparable.
- **Clean and overflow:** `bench.tuning.clean` runs on each arm. An M5 cell it flags is rerun (`--rerun-unclean`, at
  most twice). While either arm still holds a flagged cell, the pair is not judged: it is an error, and the candidate
  is tested again next cycle (review round 10, U5; until then a flagged cell counted as lost and could reject).
  One candidate's failed run does not stop the judging of the others.
  `bench.tuning.overflow` is run on each arm; the verdict counts a flagged correct trial as an overflow.
- **M1 and M4 (from 2026-12-17, decision 53):** per issue as M2 (`spikes/tune_m2_verdict.py`'s rule: correct when 2 of
  3 repeats are, a flagged repeat not correct, a fault lost), one verdict over the paired issues. Order: M5, M1, M4,
  M2 (the cheap screens first).
- **M4's config is pinned:** the sha256 of the live global git agent's permission block (which every trial reads) is
  recorded as each M4 arm starts and ends; if the incumbent's and a candidate's differ, that candidate is not judged
  this cycle (an error, so it is tested again next cycle). The block changed on 2026-12-16/17 (system-library
  108edf4: the deny `git add .*`, which also refused a named dotfile such as `.gitignore`, became `git add .` and
  `git add . *`).
- **M3 is not tested.** Its exploratory set holds 6 issues, and `bench.tuning.verdict` needs 12 paired issues for an
  authored mode; its final ran on a holdout, which this service never uses. A candidate for it is reported to the
  owner and not pulled. (Until decision 53, M1 and M4 were in the same position: 7 and 8, and 2 issues.)

## 4. Decide (the rule; amended 2026-12-17 by decision 53, before the first cycle ran)

The verdicts are `bench.tuning.verdict`'s: for M5 one on every one of the three repeat pairs (`compare_m5`), for M2,
M1 and M4 one per-issue verdict (`spikes/tune_m2_verdict.py`'s rule into `verdict.decide`). A candidate (always of an
allowlisted family) is **promoted** in a mode only if it clears the mode's bar above and one route holds:

1. **Quality** (decision 52): every verdict is `promote` by the quality route (net gain of at least 2 issues, median
   paired time no more than 10% slower, no added `silent_wrong`).
2. **Non-inferiority** (decision 53): every verdict is `promote` (by the efficiency route, ratio of correct rate over
   median agent time at least 1.10 and, since decision 68, the median issue at least 1.10 times as fast and clearly
   most issues faster; or by the quality route; either way no added `silent_wrong` and no lost trial) and no verdict has a net loss (net at least 0, stricter than M5's own loss limit of 1).
3. **Digest refresh** (decision 53), only for a changed digest of the routed tag: no verdict has a net loss, an added
   `silent_wrong` or a lost trial (an excluded or unpaired one). A tie promotes. An arm with an unclean trial is not
   judged at all; it is tested again next cycle.

In M4, one `peer_lost` trial in the candidate arm blocks every route (decision 46's hard trigger).
Anything else (a new version's tie, a speed edge with a net loss, `inconclusive`, a rejection) is **recorded and
reported, not promoted**. If two candidates are promoted in one mode, the larger total net gain wins.
A candidate that lost trials alone kept from clearing (`inconclusive` with no rejection, or a digest refresh with a lost
trial) is not decided for good: it is tested again next cycle, and closed when three cycles have judged it. A verdict of
`promote` that takes no route is recorded as what stopped it.
The verdict's note that "a person checks every changed outcome" is met by the report listing every changed outcome
and by the one-command revert; the owner's standing approval is what lets the service act before that check (stated
limit below).

## 5. Update

Before a trial, the pulled tag's digest must be the one planned, and an existing `-64k` build must share its base's
weights and hold the planned context length; otherwise the candidate is not tested.

On a promotion, unless routing is frozen:

1. the live `~/.config/opencode/opencode.json`: backed up beside itself (`.bak-upgrade-<cycle>-<mode>`), the mode's
   fields set, the new tag added to the ollama catalog, then `opencode debug config` must pass (else it is put back);
2. system-library: model-routing.yaml (the global entries of the mode's fields, with a `CHANGED` evidence line, and a
   catalog entry for the new tag), the tracked `machines/workstation/opencode/opencode.json`, and the M-row of the
   tables in the `local-model-plan`, `local-model-subagent` and `local-model-research` skills;
3. `scripts/check_model_config_sync.py` must pass; on this or any later failure every file, the live config included,
   is put back. Each file's old text is noted in `results/upgrade/undo-<cycle>-<mode>.json` before it is edited, so the
   next run also undoes, or finishes, a switch that was killed half way;
4. the system-library commit holds only these hunks: it is built from HEAD plus the edit in a temporary index, the
   repo's own commit hooks are run on it, and the branch moves only if it still points where the build started. If a
   peer committed in between, the build starts again from their commit (three tries). It is refused if a peer has
   staged one of these files; peers' unstaged hunks stay in the working tree;
5. a `docs/DECISIONS.md` row citing the evidence and the owner's standing approval, committed alone the same way. If
   that row is refused, the routing stays live, the ledger says it is live and unrecorded, and every run fails until one
   commits the row;
6. one-command revert: `python3 -m bench.upgrade.cycle revert --cycle <cycle> --mode <mode>`. A reverted switch is
   never applied again.

Nothing is pushed. The superseded model stays on disk and is listed in the report; deleting it is the owner's call.

## 6. Notify

Every outcome (nothing new, candidates found, not pulled and why, pulled, fit, tested, promoted, held, failed,
deferred) goes to `results/upgrade/log.jsonl` and the cycle's `results/upgrade/<cycle>/REPORT.md`. No desktop
notice (owner, 2026-12-17: no desktop notifications). A failed step or promotion makes the run exit 1. A failed run pages through the unit's existing `OnFailure=`
pager (Telegram and the dashboard). No new outward channel.

## Guards (each pinned by `tests/test_upgrade.py`)

| Guard | Test |
|---|---|
| Never runs while a `pruvera-*` trial unit or a bilancia newrepo run (`bilancia-nr` unit or scope, `nr.py`/`nr.sh`) or another agent is active; it defers and resumes | `test_an_active_trial_unit_or_bilancia_run_defers_and_the_watch_and_own_unit_do_not`, `test_a_busy_machine_defers_before_anything_is_pulled` |
| Routing is frozen while a marker file sits in the freeze directory or the bilancia newrepo study is in progress (its `ledger.jsonl` has a `start` and no `RESULTS.md` exists); a promotion found then is held as a pending recommendation, applied only by `python3 -m bench.upgrade.cycle apply --cycle C --mode M` | `test_routing_is_frozen_by_a_marker_or_by_an_open_bilancia_study`, `test_a_promotion_during_the_study_is_held_and_routing_is_untouched` |
| chartladen is lowered only at `chartladen.slice`, with `set-property --runtime`, restored after; never stopped or killed | `test_chartladen_is_lowered_at_the_slice_at_runtime_restored_and_never_stopped` |
| A run cut short resumes from its saved steps, and never promotes twice | `test_a_run_cut_short_resumes_without_pulling_again`, `test_a_promotion_routes_every_place_once_and_reverts_with_one_command` |
| Only allowlisted families are probed; size, origin and decided candidates are dropped; untestable modes are reported, not tested | `test_only_allowlisted_families_are_probed_and_new_versions_and_digests_are_found`, `test_the_plan_drops_oversize_and_decided_candidates_and_never_tests_an_untestable_mode` |
| Exploratory specs only; a holdout-planting profile is refused | `test_specs_are_exploratory_and_a_holdout_profile_is_refused` |
| A new version's tie, or a speed edge with a net loss, is not a promotion | `test_a_tie_or_a_speed_only_edge_with_a_net_loss_is_not_a_promotion`, `test_a_tie_is_recorded_and_reported_and_routes_nothing` |
| Non-inferiority needs the bar, no net loss, no added `silent_wrong` and the efficiency ratio, case by case too (decision 68); a digest refresh needs the first three and no lost trial; one lost peer's work blocks (decision 53) | `test_non_inferiority_promotes_a_new_version_with_no_loss_and_the_efficiency_route`, `test_non_inferiority_needs_the_bar`, `test_non_inferiority_needs_no_net_loss`, `test_non_inferiority_needs_no_added_silent_wrong`, `test_non_inferiority_needs_the_efficiency_ratio`, `test_non_inferiority_needs_the_speed_case_by_case`, `test_a_digest_refresh_needs_only_the_bar_no_loss_and_no_added_silent_wrong`, `test_one_lost_peer_work_blocks_every_route` |
| M4's arms run under one git agent permission block | `test_m4_arms_must_run_under_one_git_agent_permission_block` |
| The M1 and M4 loaders (byte_exact; scoped, with swept and peer_lost silent; faults lost) | `test_the_m1_grade_is_byte_exact_and_a_green_test_without_it_is_silent_wrong`, `test_the_m4_loader_counts_scoped_correct_swept_and_peer_lost_silent_and_a_fault_lost` |
| The commit holds only the service's hunks | `test_a_commit_holds_only_its_own_change_and_leaves_peers_work_as_it_was` |
| A pull never overwrites a taken name | `test_a_taken_name_is_pulled_under_the_staging_name_then_copied_and_a_variant_is_built` |
| Never sudo, ssh, push, a remote, torra, a model delete, a unit stop; no Ollama server setting is changed | `test_no_upgrade_module_builds_a_forbidden_command` |

## Budget

M5: about 214 trials a candidate cycle (both arms, warm-ups included) at 17 to 27 s, about 1.2 to 2 GPU hours. M2:
96 trials at about 3 to 6 minutes plus the whole-suite grading (about 98 s a graded trial), about 6 to 12 hours. A
cycle with a qwen3.x candidate is therefore up to about 14 hours, overnight; a cycle with no testable candidate takes
seconds. M1 (decision 53): 90 trials at about 1 minute, about 1.6 hours; M4: 96 trials at about 1.5 minutes, about
2.4 hours (`plans/UPGRADE_SETS.md`).

## Known limits, stated before the first cycle

- **Ceilings.** M5 sat at 105/105 for both qwen3.6 and qwen3.8: a quality-route promotion needs the incumbent to miss
  at least 2 questions, so M5 promotions will be rare; that is the rule working, not failing. M1's and M4's
  incumbents fail no issue of their sets either, which is why decision 53 added the non-inferiority route: a
  promotion by it means "no worse on this set and at least 10% more efficient", not "better", and 15 or 16 issues can
  miss a small loss.
- **No person checks the changed outcomes before routing moves.** The tuning track asks for that check; here the
  owner's standing approval stands in for it, the report lists every changed outcome, and the revert is one command.
- **The staging pull name** (`ollama.com/library/...`) has not yet been exercised by a real pull; the registry serves
  manifests there (checked 2026-12-16). If the pull fails, the candidate is reported as not pulled and nothing changes.
- **M3** needs an exploratory set of at least 12 fresh issues (paid authoring, an owner gate) and a verdict loader
  before the service can test it (`plans/UPGRADE_SETS.md`, scoped, not approved). M1 and M4 got theirs on 2026-12-17.

## Dry run, 2026-12-16 (nothing pulled, tested or changed)

`python3 -m bench.upgrade.cycle dry-run`, before the timer was enabled:

```
Dry run 2026-12-16 (cycle 2026w51): nothing pulled, tested or changed.
Routed now: M1 granite4.1:8b, M2 qwen3.8:27b-64k, M3 laguna-xs-2.1:q4_K_M-64k, M4 gemma4:12b, M5 qwen3.8:27b-64k
Would pull and test nothing.
Note: granite4.2:8b (version) is newer than granite4.1:8b in M1: not tested, M1's exploratory sets hold 7 and 8 issues; the verdict needs 12; the owner's call
Note: gemma4:12b-6114515d (digest) is newer than gemma4:12b in M4: not tested, M4's exploratory set holds 2 issues; the verdict needs 12; the owner's call
Busy now: no
Routing frozen now: no
```

qwen3.8:27b's digest matches the library's (aaee06c39dcf), and no newer qwen3.x or laguna-xs version exists at the
routed size, so the first cycle has nothing it can test.

## Dry run, 2026-12-17, after decision 53 (nothing pulled, tested or changed)

```
Dry run 2026-12-17 (cycle 2026w51): nothing pulled, tested or changed.
Routed now: M1 granite4.1:8b, M2 qwen3.8:27b-64k, M3 laguna-xs-2.1:q4_K_M-64k, M4 gemma4:12b, M5 qwen3.8:27b-64k
Would test granite4.2:8b (granite, version, 5.3 GB): pull granite4.2:8b; fit probe; M1 against granite4.1:8b
Would test gemma4:12b-6114515d (gemma4, digest, 8.0 GB): pull ollama.com/library/gemma4:12b, copy to gemma4:12b-6114515d; fit probe; M4 against gemma4:12b
Disk for granite4.2:8b: 255 GB free, 249 GB after the pull (keep 60)
Disk for gemma4:12b-6114515d: 255 GB free, 247 GB after the pull (keep 60)
Busy now: no
Routing frozen now: no
```

granite4.2:8b is a new version (quality or non-inferiority route); gemma4:12b-6114515d is a digest refresh of the
routed tag (any of the three routes).

## Results

(none yet)

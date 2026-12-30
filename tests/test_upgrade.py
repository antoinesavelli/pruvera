"""The model upgrade service (bench/upgrade, plans/MODEL_UPGRADES.md): its rule and every guard.

Nothing here touches the network, Ollama, the GPU, systemd or a real repo: the registry, the CLI,
systemctl, /proc and both repos are fakes or temporary git repos.
Depends on: bench.upgrade.{allowlist,cycle,gitcommit,guards,library,models,plan,record,routing,
screens}, pytest.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from bench.upgrade import (
    allowlist,
    cycle,
    gitcommit,
    guards,
    library,
    models,
    plan,
    record,
    routing,
    screens,
)

ROOT = Path(__file__).resolve().parents[1]
POLICY = "policy:\n  banned_origins: [china]\n  applies_to: [remote]\n\nentries:\n"
GF = "    file: ~/.config/opencode/opencode.json"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@example.invalid")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "core.hooksPath", "/dev/null")
    for rel, text in files.items():
        (path / rel).parent.mkdir(parents=True, exist_ok=True)
        (path / rel).write_text(text)
    _git(path, "add", *files)
    _git(path, "commit", "-q", "-m", "init")
    return path


def _manifest(size: int, salt: str = "") -> bytes:
    return json.dumps({"layers": [{"size": size, "salt": salt}]}).encode()


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class Fetch:
    """A fake registry: a dict of `repo:tag` -> manifest bytes; it records every name asked."""

    def __init__(self, have: dict[str, bytes]) -> None:
        self.have, self.asked = have, []  # type: list[str]

    def __call__(self, url: str) -> bytes | None:
        repo, tag = url.split("/library/", 1)[1].split("/manifests/")
        self.asked.append(f"{repo}:{tag}")
        return self.have.get(f"{repo}:{tag}")


def _yaml(slug: str = "qwen3.8:27b-64k") -> str:
    return POLICY + "\n".join([
        "  - tool: opencode", GF, "    purpose: research", "    field: agent.research.model",
        f"    slug: ollama/{slug}", '    verified_via: "old evidence"', "",
        "  - tool: opencode", GF, "    purpose: local Ollama model catalog",
        "    field: provider.ollama.models", f"    slug: {slug}", '    verified_via: "x"', "",
    ])  # fmt: skip


def _live(model: str = "ollama/qwen3.8:27b-64k", note: str = "a") -> str:
    doc = {
        "agent": {"research": {"description": note, "model": model}},
        "provider": {"ollama": {"models": {model[7:]: {"name": model[7:]}}}},
    }
    return json.dumps(doc, indent=2) + "\n"


SKILL = "| M5 lookup | q | `research` | `ollama/qwen3.8:27b-64k` | 51 | verify |\n"
DECISIONS = (
    "# d\n\n| ID | Date | Decision | Why | Status |\n|---|---|---|---|---|\n"
    "| 51 | x | y | z | in force |\n\n## Parked\n"
)


# ---- allowlist and library ---------------------------------------------------------------------


def test_the_seeded_allowlist_holds_the_four_routed_families_and_their_modes() -> None:
    a = allowlist.load()
    assert {f.name: f.modes for f in a.families} == {
        "granite": ("M1",), "qwen3.x": ("M2", "M5"), "laguna-xs": ("M3",), "gemma4": ("M4",),
    }  # fmt: skip
    assert allowlist.family_of(a, "qwen3.9")[0].name == "qwen3.x"  # type: ignore[index]
    assert allowlist.family_of(a, "qwen4") is None  # another family
    assert allowlist.family_of(a, "gemma3") is None
    assert allowlist.family_of(a, "mistral3.1") is None


def test_newer_versions_are_minors_then_the_next_major_only_where_the_major_is_free() -> None:
    a = allowlist.load()
    granite, qwen = a.families[0], a.families[1]
    assert allowlist.newer_versions(granite, "4.1") == ["4.2", "4.3", "4.4", "5", "5.0", "5.1"]
    assert allowlist.newer_versions(qwen, "3.8") == ["3.9", "3.10", "3.11"]


def test_the_publisher_policy_bans_only_what_applies_to_local_models_and_fails_closed() -> None:
    assert not allowlist.origin_banned(POLICY, "china")  # applies_to: [remote]
    assert allowlist.origin_banned(POLICY.replace("[remote]", "[remote, local]"), "china")
    with pytest.raises(allowlist.AllowlistError):
        allowlist.origin_banned("entries:\n", "us")


def test_only_allowlisted_families_are_probed_and_new_versions_and_digests_are_found() -> None:
    m38, m39, g_new = _manifest(17), _manifest(17, "new"), _manifest(7, "new")
    fetch = Fetch({"qwen3.8:27b": m38, "qwen3.9:27b": m39, "gemma4:12b": g_new})
    routed = {
        "M5": "ollama/qwen3.8:27b-64k", "M4": "ollama/gemma4:12b",
        "M2": "ollama/mistral-small3.2:24b",  # no listed family: never probed
    }  # fmt: skip
    local = {"qwen3.8:27b": _sha(m38), "gemma4:12b": _sha(_manifest(7))}
    found = library.discover(allowlist.load(), routed, fetch, local)
    assert all(n.split(":")[0].startswith(("qwen3.", "gemma4")) for n in fetch.asked), fetch.asked
    by_tag = {c.tag: c for c in found.candidates}
    assert (
        by_tag["qwen3.9:27b-64k"].kind == "version"
        and by_tag["qwen3.9:27b-64k"].pull == "qwen3.9:27b"
    )
    gem = by_tag[f"gemma4:12b-{_sha(g_new)[:8]}"]
    assert (
        gem.kind == "digest" and gem.pull == "ollama.com/library/gemma4:12b"
    )  # never the routed name
    assert any("mistral" in n for n in found.notes)


def test_the_plan_drops_oversize_and_decided_candidates_and_never_tests_an_untestable_mode() -> (
    None
):
    big, l_new, m38 = _manifest(30 * 10**9, "big"), _manifest(7, "new"), _manifest(17)
    fetch = Fetch({"qwen3.8:27b": m38, "qwen3.9:27b": big, "laguna-xs-2.1:q4_K_M": l_new})
    laguna = "ollama/laguna-xs-2.1:q4_K_M-64k"
    agents = {"research": {"model": "ollama/qwen3.8:27b-64k"}, "build": {"model": laguna}}
    live = json.dumps({"model": laguna, "agent": agents}, indent=2)
    local = {"qwen3.8:27b": _sha(m38), "laguna-xs-2.1:q4_K_M": "old"}
    p = plan.make(allowlist.load(), live, POLICY, fetch, local, {})
    assert p.test == []
    assert any("over 21.0 GB" in n for n in p.notes)
    assert any("M3" in n and "not tested" in n for n in p.notes)
    fetch.have["qwen3.9:27b"] = _manifest(17, "ok")
    first = plan.make(allowlist.load(), live, POLICY, fetch, local, {})
    assert [c.tag for c in first.test] == ["qwen3.9:27b-64k"]
    again = plan.make(allowlist.load(), live, POLICY, fetch, local,
                      {(first.test[0].digest, "M5"): "2026w51: no_promotion"})  # fmt: skip
    assert again.test == [] and any("already decided" in n for n in again.notes)


def test_m1_and_m4_candidates_are_tested_since_decision_53() -> None:
    g_new, gr41, gr42 = _manifest(7, "new"), _manifest(5, "41"), _manifest(5, "42")
    fetch = Fetch({"gemma4:12b": g_new, "granite4.1:8b": gr41, "granite4.2:8b": gr42})
    live = json.dumps({"agent": {"git": {"model": "ollama/gemma4:12b"},
                                 "edit": {"model": "ollama/granite4.1:8b"}}}, indent=2)  # fmt: skip
    local = {"gemma4:12b": "old", "granite4.1:8b": _sha(gr41)}
    p = plan.make(allowlist.load(), live, POLICY, fetch, local, {})
    assert {(c.tag, c.kind, c.modes) for c in p.test} == {
        ("gemma4:12b-" + _sha(g_new)[:8], "digest", ("M4",)),
        ("granite4.2:8b", "version", ("M1",)),
    }


# ---- guards ------------------------------------------------------------------------------------


def _ctl(units: str) -> Any:
    calls: list[list[str]] = []

    def ctl(args: Sequence[str]) -> str:
        calls.append(list(args))
        return units if args[0] == "list-units" else "100\n" if args[0] == "show" else ""

    ctl.calls = calls  # type: ignore[attr-defined]
    return ctl


def test_an_active_trial_unit_or_bilancia_run_defers_and_the_watch_and_own_unit_do_not(
    tmp_path: Path,
) -> None:
    assert guards.busy(_ctl("pruvera-watch.service x\npruvera-upgrade.service x\n"), tmp_path) == []
    assert guards.busy(_ctl("pruvera-campaign@g3.service loaded active\n"), tmp_path)
    assert guards.busy(_ctl("bilancia-nr.service loaded active\n"), tmp_path)
    (tmp_path / "4242").mkdir()
    (tmp_path / "4242" / "cmdline").write_bytes(b"python3\0/x/bilancia/newrepo/nr.py\0run\0")
    assert any("bilancia" in r for r in guards.busy(_ctl(""), tmp_path))


def test_routing_is_frozen_by_a_marker_or_by_an_open_bilancia_study(tmp_path: Path) -> None:
    freeze, newrepo = tmp_path / "freeze", tmp_path / "newrepo"
    freeze.mkdir()
    newrepo.mkdir()
    assert guards.frozen(freeze, newrepo) == []
    (newrepo / "ledger.jsonl").write_text(json.dumps({"event": "start"}) + "\n")
    assert guards.frozen(freeze, newrepo)
    (newrepo / "RESULTS.md").write_text("done")
    assert guards.frozen(freeze, newrepo) == []
    (freeze / "study").write_text("owner: hold routing")
    assert "owner: hold routing" in guards.frozen(freeze, newrepo)[0]


def test_chartladen_is_lowered_at_the_slice_at_runtime_restored_and_never_stopped() -> None:
    ctl = _ctl("")
    with guards.chartladen_lowered(ctl, log=lambda _: None):
        pass
    calls = ctl.calls
    assert ["set-property", "--runtime", "chartladen.slice", "CPUWeight=25"] in calls
    assert ["set-property", "--runtime", "chartladen.slice", "CPUWeight=100"] == calls[-1]
    assert not any(a in c for c in calls for a in ("stop", "kill", "disable", "mask"))


def test_no_upgrade_module_builds_a_forbidden_command() -> None:
    """Never sudo, ssh, push, a remote, torra, a model delete or a unit stop, in any argv string."""
    banned = {"sudo", "pkexec", "ssh", "push", "remote", "torra", "rm", "delete", "kill", "pkill",
              "stop", "disable", "mask", "/api/delete", "11436"}  # fmt: skip
    for path in (ROOT / "bench" / "upgrade").glob("*.py"):
        strings = {
            n.value for n in ast.walk(ast.parse(path.read_text()))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        }  # fmt: skip
        assert not strings & banned, (path.name, strings & banned)


# ---- commits in a shared tree ------------------------------------------------------------------


def test_a_commit_holds_only_its_own_change_and_leaves_peers_work_as_it_was(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r", {"a.txt": "one\ntwo\n", "b.txt": "b\n"})
    (repo / "a.txt").write_text("one\ntwo\npeer line\n")  # a peer's unstaged hunk
    (repo / "b.txt").write_text("b peer\n")
    _git(repo, "add", "b.txt")  # a peer's staged file
    gitcommit.commit(repo, {"a.txt": "ONE\ntwo\n"}, "mine")
    assert _git(repo, "show", "HEAD:a.txt") == "ONE\ntwo"
    assert _git(repo, "show", "--stat", "--format=", "HEAD").split()[0] == "a.txt"
    assert _git(repo, "diff", "--cached", "--name-only") == "b.txt"  # still staged for the peer
    assert "+peer line" in _git(repo, "diff", "a.txt")  # still unstaged for the peer
    with pytest.raises(gitcommit.CommitRefused):
        gitcommit.commit(repo, {"b.txt": "mine\n"}, "would take the peer's staged file")


# ---- routing edits -----------------------------------------------------------------------------

CH = routing.Change(
    "M5", "qwen3.8:27b-64k", "qwen3.9:27b-64k", "2026-12-21 (a -> b), e.", "upgrade x", "x"
)


def test_each_routing_edit_is_idempotent_and_refuses_an_unexpected_old_value() -> None:
    for edit, text in ((routing.edit_json, _live()), (routing.edit_yaml, _yaml()),
                       (routing.edit_skill, SKILL)):  # fmt: skip
        once = edit(text, CH)
        assert once != text and edit(once, CH) == once
        assert "qwen3.9:27b-64k" in once
    assert "CHANGED 2026-12-21" in routing.edit_yaml(_yaml(), CH)
    assert "    slug: qwen3.9:27b-64k" in routing.edit_yaml(_yaml(), CH)  # the catalog entry
    with pytest.raises(routing.RoutingError):
        routing.edit_json(_live("ollama/other:1b"), CH)
    with pytest.raises(routing.RoutingError):
        routing.edit_yaml(_yaml("other:1b"), CH)


# ---- screens -----------------------------------------------------------------------------------


def test_specs_are_exploratory_and_a_holdout_profile_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for mode in ("M5", "M2", "M1", "M4"):
        text = screens.spec_text(screens.arm(mode, "2026w52", "qwen3.9:27b-64k", 1), "2026w52")
        assert 'kind = "exploratory"' in text and "holdout" not in text.split("decision_rule")[0]
        assert f'"{screens.PROFILES[mode]}"' in text
        assert ("git_primary = true" in text) == (mode == "M4")
    monkeypatch.setattr(
        screens.registry,
        "registered",
        lambda *a: (_ for _ in ()).throw(screens.registry.RegistryError("no")),
    )
    monkeypatch.setattr(screens.registry, "profile_gens", lambda root, profile: {"4"})
    with pytest.raises(screens.ScreenError, match="holdout"):
        screens.register(screens.arm("M2", "2026w52", "x:1b"), "2026w52")


def test_a_tie_or_a_speed_only_edge_with_a_net_loss_is_not_a_promotion() -> None:
    def j(
        bar: bool, decisions: tuple[str, ...], routes: tuple[tuple[str, ...], ...], net: int = 0
    ) -> screens.Judgement:
        return screens.Judgement("M5", "t", bar, decisions, routes, (net,) * len(decisions), "")

    assert not j(True, ("no_promotion",), ((),)).promote  # a tie of a new version
    assert not j(True, ("promote",), (("efficiency",),), -1).promote  # faster, one fewer right
    assert not j(False, ("promote",), (("quality",),)).promote  # misses the bar
    assert not j(True, ("promote", "no_promotion"), (("quality",), ())).promote
    assert j(True, ("promote", "promote"), (("quality",), ("quality", "efficiency")), 2).promote


# The rule of decision 53, one condition at a time, on real verdicts of 12 paired M1 issues.


def _verdict_judgement(
    base: list[tuple[str, float]],
    cand: list[tuple[str, float]],
    *,
    bar: bool = True,
    kind: str = "version",
    lost: int = 0,
    peer_lost: int = 0,
) -> screens.Judgement:
    """A judgement built the way `screens.judge_authored` builds one."""
    from bench.tuning import verdict

    def arm(rows: list[tuple[str, float]]) -> list[verdict.Trial]:
        return [verdict.Trial(f"i{n:02d}", r, s) for n, (r, s) in enumerate(rows)]

    excluded = [("candidate", f"i{n:02d}", "fault") for n in range(lost)]
    v = verdict.decide(arm(base), arm(cand), "M1", excluded=excluded)
    return screens.Judgement(
        "M1", "granite4.2:8b", bar, (v.decision,), (v.routes,), (v.net,), "", kind=kind,
        added=(len(v.added),), lost=(v.lost,), peer_lost=peer_lost,
    )  # fmt: skip


ALL_RIGHT = [("correct", 60.0)] * 12
FASTER = [("correct", 50.0)] * 12  # efficiency ratio 1.2
ONE_WRONG_FASTER = [("visible_failure", 40.0)] + [("correct", 40.0)] * 11
SILENT_FASTER = [("silent_wrong", 40.0)] + [("correct", 40.0)] * 11


def test_non_inferiority_promotes_a_new_version_with_no_loss_and_the_efficiency_route() -> None:
    j = _verdict_judgement(ALL_RIGHT, FASTER)
    assert j.decisions == ("promote",) and j.route == "non-inferiority" and j.promote


def test_non_inferiority_needs_the_bar() -> None:
    assert not _verdict_judgement(ALL_RIGHT, FASTER, bar=False).promote


def test_non_inferiority_needs_no_net_loss() -> None:
    j = _verdict_judgement(ALL_RIGHT, ONE_WRONG_FASTER)
    assert j.net == (-1,) and not j.promote


def test_non_inferiority_needs_no_added_silent_wrong() -> None:
    j = _verdict_judgement([("visible_failure", 60.0)] + ALL_RIGHT[1:], SILENT_FASTER)
    assert j.net == (0,) and j.added == (1,) and not j.promote


def test_non_inferiority_needs_the_efficiency_ratio() -> None:
    j = _verdict_judgement(ALL_RIGHT, [("correct", 56.0)] * 12)  # ratio 1.07
    assert j.decisions == ("no_promotion",) and not j.promote


def test_non_inferiority_needs_the_speed_case_by_case() -> None:
    base = [("correct", 60.0)] * 5 + [("correct", 90.0)] * 7
    cand = [("correct", 60.0)] * 7 + [("correct", 90.0)] * 5  # ratio 1.5, 2 of 12 issues faster
    assert not _verdict_judgement(base, cand).promote


def test_a_digest_refresh_needs_only_the_bar_no_loss_and_no_added_silent_wrong() -> None:
    tie = _verdict_judgement(ALL_RIGHT, ALL_RIGHT, kind="digest")
    assert tie.decisions == ("no_promotion",) and tie.route == "digest refresh"
    assert not _verdict_judgement(ALL_RIGHT, ALL_RIGHT).promote, "a new version's tie is not"
    assert not _verdict_judgement(ALL_RIGHT, ALL_RIGHT, kind="digest", bar=False).promote
    assert not _verdict_judgement(ALL_RIGHT, ONE_WRONG_FASTER, kind="digest").promote
    silent = [("visible_failure", 60.0)] + ALL_RIGHT[1:]
    assert not _verdict_judgement(silent, SILENT_FASTER, kind="digest").promote
    assert not _verdict_judgement(ALL_RIGHT, ALL_RIGHT, kind="digest", lost=1).promote
    old = screens.Judgement("M4", "t", True, ("no_promotion",), ((),), (0,), "", kind="digest")
    assert not old.promote, "a judgement that did not count added and lost never refreshes"


def test_one_lost_peer_work_blocks_every_route() -> None:
    assert not _verdict_judgement(ALL_RIGHT, FASTER, peer_lost=1).promote
    assert not _verdict_judgement(ALL_RIGHT, ALL_RIGHT, kind="digest", peer_lost=1).promote


def test_the_m4_loader_counts_scoped_correct_swept_and_peer_lost_silent_and_a_fault_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bench.tuning import overflow

    monkeypatch.setattr(overflow, "flag", lambda art, model: overflow.OverflowFlag(False, ""))
    outcomes = {
        "a": ["scoped", "scoped", "swept"],
        "b": ["swept", "peer_lost", "scoped"],
        "c": ["no_commit", "no_commit", "scoped"],
        "d": ["scoped", "harness_error"],
    }
    raw, scored = [], []
    for issue, outs in outcomes.items():
        for n, out in enumerate(outs):
            tid = f"{issue}{n}"
            raw.append({"trial_id": tid, "artifact": str(tmp_path), "model": "m", "steps": 3,
                        "phases": {"agent": 10.0 + n}})  # fmt: skip
            scored.append({"trial_id": tid, "issue": issue, "outcome": out,
                           "trial_outcome": "completed"})  # fmt: skip
    (tmp_path / "raw.jsonl").write_text("".join(json.dumps(r) + "\n" for r in raw))
    (tmp_path / "s.jsonl").write_text("".join(json.dumps(r) + "\n" for r in scored))
    arm = screens.authored_arm(
        tmp_path / "s.jsonl", tmp_path / "raw.jsonl", "candidate", screens.m4_repeat
    )
    assert {t.issue: t.result for t in arm.trials} == {
        "a": "correct",
        "b": "silent_wrong",
        "c": "visible_failure",
        "d": "correct",
    }  # fmt: skip  (d: 1 of its 1 scored repeat; its fault is lost, which stops a promotion)
    assert arm.lost == [("candidate", "d", "fault")] and arm.correct == 5 and arm.peer_lost == 1


def test_the_m1_grade_is_byte_exact_and_a_green_test_without_it_is_silent_wrong(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    from tests.helpers import make_issue

    issue = make_issue(id="lit-x-1")
    monkeypatch.setattr(screens.layout, "version_dir", lambda v: tmp_path)
    (tmp_path / "profiles" / "upgrade-m1" / "tree" / issue.edits[0].file).parent.mkdir(parents=True)
    (tmp_path / "profiles" / "upgrade-m1" / "tree" / issue.edits[0].file).write_text("x")
    (tmp_path / "diff.patch").write_text("")
    rec = {"artifact": str(tmp_path)}
    for exact, green, want in ((True, True, (True, False)), (False, True, (False, True)),
                               (False, False, (False, False))):  # fmt: skip
        sel = SimpleNamespace(reference=lambda *a: ("", ""),
                              byte_exact=lambda *a, e=exact: e)  # fmt: skip
        row = {"issue": "lit-x-1", "detector_pass": green}
        assert screens.m1_repeat(row, rec, sel, {"lit-x-1": issue}) == want  # type: ignore[arg-type]


def test_a_taken_name_is_pulled_under_the_staging_name_then_copied_and_a_variant_is_built() -> None:
    calls: list[list[str]] = []

    def oll(args: Sequence[str]) -> int:
        calls.append(list(args))
        return 0

    c = library.Candidate(
        "gemma4", "digest", "ollama.com/library/gemma4:12b", "gemma4:12b-abcdef12", "d", 7, 65536
    )
    models.fetch(c, oll)
    models.build(c, {}, oll)
    assert [a[0] for a in calls] == ["pull", "cp", "create"]
    assert calls[1] == ["cp", "ollama.com/library/gemma4:12b", "gemma4:12b-abcdef12"]
    assert calls[2][1] == "gemma4:12b-abcdef12-64k"


# ---- the whole cycle, with fakes ---------------------------------------------------------------


def _ctx(tmp_path: Path, judged: dict[str, Any] | None = None, units: str = "") -> cycle.Ctx:
    m38, m39 = _manifest(17), _manifest(17, "new")
    syslib = _repo(tmp_path / "syslib", {
        routing.YAML: _yaml(), routing.TRACKED: _live(), **dict.fromkeys(routing.SKILLS, SKILL),
    })  # fmt: skip
    (syslib / routing.TRACKED).write_text(_live(note="peer edit"))  # a peer's unstaged hunk
    root = _repo(tmp_path / "pruvera", {
        "docs/DECISIONS.md": DECISIONS,
        "policy/model-upgrades.toml": (ROOT / "policy" / "model-upgrades.toml").read_text(),
    })  # fmt: skip
    live = tmp_path / "opencode.json"
    live.write_text(_live())
    for d in ("freeze", "newrepo", "store", "proc"):
        (tmp_path / d).mkdir()
    pulled: list[list[str]] = []
    have = {"qwen3.8:27b": _sha(m38)}

    def oll(args: Sequence[str]) -> int:
        pulled.append(list(args))
        if args[0] == "pull":
            have[args[1]] = _sha(m39)
        return 0

    def tester(ctx: cycle.Ctx, doc: dict[str, Any], mode: str, cands: list[Any]) -> None:
        for c in cands:
            j = (judged or {}).get(c.tag) or screens.Judgement(
                mode, c.tag, True, ("no_promotion",), ((),), (0,), "tie"
            )
            cycle.step(
                ctx, doc, f"judge:{mode}:{c.tag}", lambda j=j: __import__("dataclasses").asdict(j)
            )

    ctx = cycle.Ctx(
        syslib, tmp_path / "newrepo", tmp_path / "freeze", tmp_path / "store", live,
        state=tmp_path / "state", root=root, today=date(2026, 12, 21),
        fetch=Fetch({"qwen3.8:27b": m38, "qwen3.9:27b": m39}),
        installed=lambda: dict(have), ollama=oll,
        fits=lambda tag: (True, f"{tag} fits"), ctl=_ctl(units), proc=tmp_path / "proc",
        run=lambda argv: 0, tester=tester,
    )  # fmt: skip
    ctx.pulled = pulled  # type: ignore[attr-defined]
    return ctx


def _promoting() -> dict[str, Any]:
    j = screens.Judgement(
        "M5", "qwen3.9:27b-64k", True, ("promote",) * 3, (("quality",),) * 3, (2, 2, 3), "ok"
    )
    return {"qwen3.9:27b-64k": j}


def test_a_promotion_routes_every_place_once_and_reverts_with_one_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**13, 0, 10**13))  # type: ignore[attr-defined]
    ctx = _ctx(tmp_path, _promoting())
    assert cycle.run(ctx) == 0
    assert routing.json_models(ctx.live.read_text(), "M5") == ["ollama/qwen3.9:27b-64k"]
    assert list(tmp_path.glob("opencode.json.bak-upgrade-*"))
    assert "slug: ollama/qwen3.9:27b-64k" in _git(ctx.syslib, "show", f"HEAD:{routing.YAML}")
    assert "peer edit" not in _git(ctx.syslib, "show", f"HEAD:{routing.TRACKED}")
    assert "peer edit" in (ctx.syslib / routing.TRACKED).read_text()  # the peer's hunk kept
    assert "upgrade cycle 2026w52 M5" in _git(ctx.root, "show", "HEAD:docs/DECISIONS.md")
    assert cycle.run(ctx) == 0  # the cycle is done: nothing runs again
    assert cycle.apply_held(ctx, "2026w52", "M5").startswith("applied")
    applied = [r for r in record.rows(ctx.state / "promotions.jsonl") if r["event"] == "applied"]
    assert len(applied) == 1
    assert cycle.revert(ctx, "2026w52", "M5").startswith("reverted")
    assert routing.json_models(ctx.live.read_text(), "M5") == ["ollama/qwen3.8:27b-64k"]
    assert "slug: ollama/qwen3.8:27b-64k" in _git(ctx.syslib, "show", f"HEAD:{routing.YAML}")


def test_a_routing_check_past_its_limit_fails_the_promotion_and_puts_the_config_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**13, 0, 10**13))  # type: ignore[attr-defined]
    ctx = _ctx(tmp_path, _promoting())
    hang = [sys.executable, "-c", "import time; time.sleep(60)"]
    ctx.run = lambda argv: routing.run(hang, limit=0.5)  # a check that hangs, killed at its limit
    assert routing.run(hang, limit=0.5) == routing.TIMED_OUT
    assert cycle.run(ctx) == 1  # the unit fails, so the owner hears of it
    assert ctx.live.read_text() == _live()  # put back
    assert "slug: ollama/qwen3.8:27b-64k" in _git(ctx.syslib, "show", f"HEAD:{routing.YAML}")
    assert record.rows(ctx.state / "promotions.jsonl")[-1]["event"] == "failed"


def test_an_arm_runs_under_the_arm_limit_and_a_routing_check_under_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits: list[float] = []

    def fake(argv: list[str], check: bool, timeout: float) -> subprocess.CompletedProcess[str]:
        limits.append(timeout)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", fake)
    runners: list[Any] = []
    monkeypatch.setattr(screens, "run_arm", lambda a, seed, run: runners.append(run) or set())  # type: ignore[func-returns-value]
    ctx = cycle.Ctx(*(tmp_path,) * 5)
    cycle._run(screens.arm("M1", "2026w52", "granite4.2:8b"), 0, ctx)
    runners[0](["true"])
    ctx.run(["true"])
    assert limits == [cycle.ARM_LIMIT, routing.CHECK_LIMIT]
    assert cycle.ARM_LIMIT >= 105 * 300 + 1800  # the worst complete M5 arm, the longest kind


def test_a_tie_is_recorded_and_reported_and_routes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**13, 0, 10**13))  # type: ignore[attr-defined]
    ctx = _ctx(tmp_path)
    cycle.run(ctx)
    assert routing.json_models(ctx.live.read_text(), "M5") == ["ollama/qwen3.8:27b-64k"]
    assert "not promoted" in (ctx.state / "2026w52" / "REPORT.md").read_text()
    assert record.decided(ctx.state)  # never tested again


def test_a_promotion_during_the_study_is_held_and_routing_is_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**13, 0, 10**13))  # type: ignore[attr-defined]
    ctx = _ctx(tmp_path, _promoting())
    (ctx.newrepo / "ledger.jsonl").write_text(json.dumps({"event": "start"}) + "\n")
    before = _git(ctx.syslib, "rev-parse", "HEAD")
    cycle.run(ctx)
    assert routing.json_models(ctx.live.read_text(), "M5") == ["ollama/qwen3.8:27b-64k"]
    assert _git(ctx.syslib, "rev-parse", "HEAD") == before
    assert record.promotion(ctx.state, "2026w52", "M5")["event"] == "held"  # type: ignore[index]


def test_a_busy_machine_defers_before_anything_is_pulled(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, units="pruvera-campaign@g3.service loaded active running\n")
    assert cycle.run(ctx) == 0
    assert ctx.pulled == []  # type: ignore[attr-defined]
    assert any(r.get("event") == "deferred" for r in record.rows(ctx.state / "log.jsonl"))


def test_a_run_cut_short_resumes_without_pulling_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**13, 0, 10**13))  # type: ignore[attr-defined]
    ctx = _ctx(tmp_path, _promoting())
    good = ctx.tester

    def reboot(*a: Any) -> None:
        raise SystemExit("power cut")

    ctx.tester = reboot
    with pytest.raises(SystemExit):
        cycle.run(ctx)
    pulls = len(ctx.pulled)  # type: ignore[attr-defined]
    ctx.tester = good
    cycle.run(ctx)
    assert len(ctx.pulled) == pulls  # type: ignore[attr-defined]
    assert routing.json_models(ctx.live.read_text(), "M5") == ["ollama/qwen3.9:27b-64k"]


def test_m4_arms_must_run_under_one_git_agent_permission_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A git block that changes between the M4 arms voids the judgement (tested again next
    cycle); an unchanged one is judged."""
    ctx = _ctx(tmp_path)
    cand = library.Candidate("gemma4", "digest", "", "gemma4:12b-6114515d", "d", 7, 0, ("M4",),
                             ("gemma4:12b",))  # fmt: skip
    monkeypatch.setattr(cycle, "_register", lambda a, c: "registered")
    monkeypatch.setattr(cycle, "_judge", lambda *a: {"judged": True})

    def run(edit: bool) -> dict[str, Any]:
        def fake(a: screens.Arm, seed: int, c: cycle.Ctx) -> list[Any]:
            if edit and a.tag != "gemma4:12b":  # the block moves before the candidate's arm ends
                doc = json.loads(c.live.read_text())
                doc.setdefault("agent", {}).setdefault("git", {})["permission"] = {"bash": "ask"}
                c.live.write_text(json.dumps(doc))
            return []

        monkeypatch.setattr(cycle, "_run", fake)
        doc = {"cycle": f"2026w5{int(edit)}", "steps": {}, "plan": {"routed": {"M4": "gemma4:12b"}}}
        cycle.test_mode(ctx, doc, "M4", [cand])
        return dict(doc["steps"][f"judge:M4:{cand.tag}"])

    assert run(False) == {"judged": True}
    assert "permission block changed" in run(True)["error"]


# ---- review round 10 ---------------------------------------------------------------------------


@pytest.fixture
def roomy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model store with space for any pull."""
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**13, 0, 10**13))  # type: ignore[attr-defined]


def _events(ctx: cycle.Ctx) -> list[str]:
    return [r["event"] for r in record.rows(ctx.state / "promotions.jsonl")]


def test_a_note_over_several_lines_is_retargeted_and_the_rest_of_it_kept() -> None:
    """U1: M4's and M5's real entries have one, so no promotion there could be routed."""
    text = _yaml().replace('"old evidence"', '"old evidence\n      that goes on"')
    once = routing.edit_yaml(text, CH)
    assert '    verified_via: "CHANGED 2026-12-21 (a -> b), e. Previous: old evidence\n' in once
    assert '\n      that goes on"\n' in once and routing.edit_yaml(once, CH) == once
    with pytest.raises(routing.RoutingError, match="double-quoted"):
        routing.edit_yaml(_yaml().replace('"old evidence"', ">-\n      old", 1), CH)


def test_a_failed_sync_check_puts_every_file_back_and_fails_the_unit(
    tmp_path: Path, roomy: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """T1: with the guard or the rollback cut out, the suite still passed. U1: it exited 0."""
    ctx = _ctx(tmp_path, _promoting())
    before = {p: (ctx.syslib / p).read_text() for p in routing.EDITS}
    at = _git(ctx.syslib, "rev-parse", "HEAD")
    ctx.run = lambda argv: int(argv[-1].endswith(routing.CHECK))
    assert cycle.run(ctx) == 1
    assert ctx.live.read_text() == _live()
    assert {p: (ctx.syslib / p).read_text() for p in routing.EDITS} == before
    assert _git(ctx.syslib, "rev-parse", "HEAD") == at
    assert _events(ctx) == ["applying", "failed"]
    assert "cycle apply --cycle 2026w52 --mode M5" in capsys.readouterr().err
    ctx.run = lambda argv: 0
    assert cycle.apply_held(ctx, "2026w52", "M5").startswith("promoted"), "it can be applied later"


@pytest.mark.parametrize("where", ["config", "library"])
def test_a_refused_commit_or_a_check_that_cannot_start_undoes_the_edits(
    tmp_path: Path, roomy: None, where: str
) -> None:
    """The files stayed edited when the commit itself was refused, or the command was missing."""
    ctx = _ctx(tmp_path, _promoting())
    before = {p: (ctx.syslib / p).read_text() for p in routing.EDITS}
    if where == "library":
        hooks = tmp_path / "hooks"
        hooks.mkdir()
        (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
        (hooks / "pre-commit").chmod(0o755)
        _git(ctx.syslib, "config", "core.hooksPath", str(hooks))
    else:
        ctx.run = lambda argv: routing.run(["/no/such/command"])
    assert cycle.run(ctx) == 1
    assert ctx.live.read_text() == _live()
    assert {p: (ctx.syslib / p).read_text() for p in routing.EDITS} == before


def test_putting_a_file_back_leaves_a_peers_newer_edit_alone(tmp_path: Path) -> None:
    """The rollback wrote the old text over whatever was there."""
    path = tmp_path / "f"
    path.write_text("a peer's newer text")
    routing.put_back(path, "ours", "before")
    assert path.read_text() == "a peer's newer text"
    path.write_text("ours")
    routing.put_back(path, "ours", "before")
    assert path.read_text() == "before"


def test_a_live_promotion_whose_decision_row_is_refused_is_recorded_as_live(
    tmp_path: Path, roomy: None
) -> None:
    """U2: the ledger said "not routed" of a model that was live, so nothing could revert it."""
    ctx = _ctx(tmp_path, _promoting())
    (ctx.root / record.DECISIONS).write_text(DECISIONS + "peer\n")
    _git(ctx.root, "add", record.DECISIONS)  # a peer has the file staged
    assert cycle.run(ctx) == 1
    assert routing.json_models(ctx.live.read_text(), "M5") == ["ollama/qwen3.9:27b-64k"]
    last = record.promotion(ctx.state, "2026w52", "M5")
    assert last and last["event"] == "applied" and cycle.UNRECORDED in last["decisions_error"]
    _git(ctx.root, "restore", "--staged", record.DECISIONS)
    assert cycle.revert(ctx, "2026w52", "M5").startswith("reverted")


def test_one_failed_challenger_does_not_void_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    """U3: every arm's cells were unpacked, so one error raised for all of them."""
    inc, a, b = (screens.arm("M1", "2026w52", t) for t in ("i:1b", "a:1b", "b:1b"))
    j = screens.Judgement("M1", "a:1b", True, ("no_promotion",), ((),), (0,), "tie")
    monkeypatch.setattr(screens, "judge_authored", lambda inc, cand: j)
    unclean = {inc.study: [], a.study: [], b.study: {"error": "stalled"}}
    assert cycle._judge(inc, a, unclean)["detail"] == "tie"
    assert cycle._judge(inc, b, unclean) == {"error": "an arm did not run"}


def test_an_unreadable_git_block_voids_the_arm_and_does_not_stop_the_queue() -> None:
    """U3: the saved error was put in a set, which raised on this and every later day."""
    doc = {"steps": {"config:s:start": "abc", "config:s:end": {"error": "OSError: gone"}}}
    assert "could not be read" in cycle._config_moved(doc, ["s"])


def test_an_arm_that_shared_the_gpu_is_not_judged_in_any_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """U5: its trials were called lost and still counted, so they could reject a model."""
    monkeypatch.setattr(screens, "judge_authored", lambda *a: pytest.fail("judged"))
    inc, a = (screens.arm("M4", "2026w52", t) for t in ("i:1b", "a:1b"))
    cells = [("arm", "issue", 1)]
    for unclean in ({inc.study: cells, a.study: []}, {inc.study: [], a.study: cells}):
        assert "overlapped other GPU work" in cycle._judge(inc, a, unclean)["error"]


def test_a_pull_or_a_variant_that_is_not_what_was_planned_is_refused() -> None:
    """U4: the pulled digest was never read back, and a `-64k` tag was trusted by its name."""
    c = library.Candidate("q", "version", "q:9b", "q:9b", "d" * 64, 7, 65536)
    with pytest.raises(models.ModelError, match="not the planned"):
        models.check_digest(c, {"q:9b": "e" * 64})
    with pytest.raises(models.ModelError, match="not the planned"):
        models.check_digest(c, {})
    models.check_digest(c, {"q:9b": "d" * 64})
    made: list[str] = []

    def build(tags: dict[str, tuple[str, int]]) -> None:
        models.build(c, tags, lambda args: made.append(args[0]) or 0, tags.__getitem__)  # type: ignore[arg-type, func-returns-value]

    build({"q:9b": ("w", 0), "q:9b-64k": ("w", 65536)})
    for other in (("x", 65536), ("w", 32768)):
        with pytest.raises(models.ModelError, match="exists and is not"):
            build({"q:9b": ("w", 0), "q:9b-64k": other})
    assert made == []


def test_ollamas_description_gives_the_weights_and_the_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two facts a variant is checked by; a reply without them is no pass."""
    blob = "sha256-" + "a" * 64
    reply = {"modelfile": f"# x\nFROM /models/blobs/{blob}\n", "parameters": "num_ctx    65536\n"}
    monkeypatch.setattr(models.modelinfo, "post_json", lambda *a: reply)
    assert models.show("q:9b-64k") == (blob, 65536)
    reply["parameters"] = "num_ctx 32768"
    assert models.show("q:9b-64k") == (blob, 32768)
    reply["parameters"] = "stop x"
    assert models.show("q:9b") == (blob, 0)
    reply.clear()
    with pytest.raises(models.ModelError):
        models.show("q:9b-64k")


def test_a_missed_bar_is_never_written_down_as_a_promotion_and_lost_trials_decide_nothing() -> None:
    """U6: `_outcome` gave the verdict's own word. An inconclusive verdict closed a model for good
    on one lost trial, though its report says to rerun it."""

    def j(bar: bool, *decisions: str) -> screens.Judgement:
        n = len(decisions)
        return screens.Judgement("M5", "t", bar, decisions, (("quality",),) * n, (2,) * n, "")

    assert cycle._outcome(j(True, "promote")) == "promote"
    assert cycle._outcome(j(False, "promote")) == "not promoted: bar=False promote"
    assert not cycle._settled(j(True, "promote", "inconclusive"))
    assert cycle._settled(j(True, "inconclusive", "reject_quality"))
    assert cycle._settled(j(True, "no_promotion")) and cycle._settled(j(False, "promote"))


def test_a_reverted_promotion_is_not_applied_again(tmp_path: Path, roomy: None) -> None:
    """U6: `apply` after a revert routed the model the owner had taken out."""
    ctx = _ctx(tmp_path, _promoting())
    cycle.run(ctx)
    cycle.revert(ctx, "2026w52", "M5")
    assert cycle.apply_held(ctx, "2026w52", "M5").startswith("reverted")
    assert routing.json_models(ctx.live.read_text(), "M5") == ["ollama/qwen3.8:27b-64k"]


def _peer_commits_during(repo: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    """A peer's commit of `path` lands once, after the first commit was built and before it moved
    the branch."""
    real, done = gitcommit._build, []

    def build(*args: Any) -> tuple[str, str]:
        made = real(*args)
        if not done:
            done.append(1)
            (repo / path).write_text("peer\n")
            _git(repo, "add", path)
            _git(repo, "commit", "-qm", "peer")
        return made

    monkeypatch.setattr(gitcommit, "_build", build)


def test_a_peers_commit_in_between_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """U7: the tree was read from one HEAD and committed on the next, undoing the peer's commit."""
    repo = _repo(tmp_path / "r", {"a.txt": "one\n", "b.txt": "b\n"})
    _peer_commits_during(repo, monkeypatch, "b.txt")
    gitcommit.commit(repo, {"a.txt": "ONE\n"}, "mine")
    assert _git(repo, "show", "HEAD:a.txt") == "ONE" and _git(repo, "show", "HEAD:b.txt") == "peer"
    assert _git(repo, "log", "--format=%s") == "mine\npeer\ninit"
    assert _git(repo, "diff", "--cached", "--name-only") == ""


def test_what_a_peer_stages_while_the_commit_is_built_is_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 10, second look: a file staged between the check and the index update was lost."""
    repo = _repo(tmp_path / "r", {"a.txt": "one\n", "b.txt": "b\n"})
    real, stage = gitcommit._build, ["b.txt"]

    def build(*args: Any) -> tuple[str, str]:
        (repo / stage[0]).write_text("staged by a peer\n")
        _git(repo, "add", stage[0])
        return real(*args)

    monkeypatch.setattr(gitcommit, "_build", build)
    gitcommit.commit(repo, {"a.txt": "ONE\n"}, "mine")
    assert _git(repo, "diff", "--cached", "--name-only") == "b.txt", "only the peer's own"
    assert _git(repo, "show", "HEAD:b.txt") == "b"
    stage[0] = "a.txt"
    with pytest.raises(gitcommit.CommitRefused, match="a peer has staged a.txt"):
        gitcommit.commit(repo, {"a.txt": "TWO\n"}, "mine again")
    assert _git(repo, "show", "HEAD:a.txt") == "ONE"
    assert _git(repo, "show", ":a.txt") == "staged by a peer"
    assert not (repo / ".git" / "index.lock").exists()


def test_the_lock_a_peer_takes_right_after_ours_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Our lock becomes the index; what is at its path after that is a peer's, and was deleted."""
    repo = _repo(tmp_path / "r", {"a.txt": "one\n"})
    lock, real = repo / ".git" / "index.lock", gitcommit.os.replace

    def replace(src: Path, dst: Path) -> None:
        real(src, dst)
        lock.write_text("a peer's")

    monkeypatch.setattr(gitcommit.os, "replace", replace)
    gitcommit.commit(repo, {"a.txt": "ONE\n"}, "mine")
    assert lock.read_text() == "a peer's"


def test_a_held_index_refuses_the_commit_before_anything_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index update failed in silence, and a peer's next commit would have undone this one."""
    repo = _repo(tmp_path / "r", {"a.txt": "one\n"})
    monkeypatch.setattr(gitcommit, "LOCK_TRIES", 2)
    monkeypatch.setattr(gitcommit, "LOCK_WAIT", 0.0)
    (repo / ".git" / "index.lock").write_text("")
    with pytest.raises(gitcommit.CommitRefused, match="holds the index"):
        gitcommit.commit(repo, {"a.txt": "ONE\n"}, "mine")
    assert _git(repo, "log", "--format=%s") == "init"
    assert (repo / ".git" / "index.lock").exists(), "the peer's lock is theirs"


def test_a_hook_that_changes_the_commit_refuses_it(tmp_path: Path) -> None:
    """A formatting hook stages the working file, and with it a peer's unstaged text."""
    repo = _repo(tmp_path / "r", {"a.txt": "one\n"})
    (tmp_path / "hooks").mkdir()
    hook = tmp_path / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\ngit add a.txt\n")
    hook.chmod(0o755)
    _git(repo, "config", "core.hooksPath", str(hook.parent))
    (repo / "a.txt").write_text("a peer's draft\n")
    with pytest.raises(gitcommit.CommitRefused, match="a commit hook changed"):
        gitcommit.commit(repo, {"a.txt": "ONE\n"}, "mine")
    assert _git(repo, "log", "--format=%s") == "init"
    assert _git(repo, "diff", "--cached", "--name-only") == ""


@pytest.mark.parametrize("failing", ["opencode", "python3"])
def test_a_peers_edit_during_the_check_outlives_a_rollback(
    tmp_path: Path, roomy: None, failing: str
) -> None:
    """The text to undo was read back after the check, so it held the peer's edit, and undoing it
    erased that too; when the first check failed, the new model stayed routed instead."""
    ctx = _ctx(tmp_path, _promoting())

    def run(argv: Sequence[str]) -> int:
        doc = json.loads(ctx.live.read_text())
        ctx.live.write_text(routing._dump({**doc, "peer": True}))
        return int(argv[0] == failing)

    cycle.run(dataclasses.replace(ctx, run=run))
    assert _events(ctx) == ["applying", "failed"]
    assert json.loads(ctx.live.read_text())["peer"] is True
    assert routing.json_models(ctx.live.read_text(), "M5") == ["ollama/qwen3.8:27b-64k"]


def test_a_check_that_cannot_run_counts_as_failed() -> None:
    """Only a command that could not start was caught, so any other error left the edit in place."""

    def broken(_argv: Sequence[str]) -> int:
        raise subprocess.SubprocessError("no")

    assert routing._passes(broken, ["opencode"]) is False


def test_a_peers_change_to_the_same_file_refuses_the_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new text was built on the old one, so it would undo theirs."""
    repo = _repo(tmp_path / "r", {"a.txt": "one\n"})
    since = gitcommit.head(repo)
    _peer_commits_during(repo, monkeypatch, "a.txt")
    with pytest.raises(gitcommit.CommitRefused, match="just changed a.txt"):
        gitcommit.commit(repo, {"a.txt": "ONE\n"}, "mine")
    with pytest.raises(gitcommit.CommitRefused, match="just changed a.txt"):
        gitcommit.commit(repo, {"a.txt": "ONE\n"}, "mine", since)
    assert _git(repo, "show", "HEAD:a.txt") == "peer"


def test_the_repos_own_hooks_still_judge_the_commit(tmp_path: Path) -> None:
    """The commit is built by hand, so the hooks are run by hand, on its files and message."""
    repo = _repo(tmp_path / "r", {"a.txt": "one\n"})
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\n! git diff --cached | grep -q SECRET\n")
    (hooks / "commit-msg").write_text('#!/bin/sh\n! grep -q banned "$1"\n')
    for hook in hooks.iterdir():
        hook.chmod(0o755)
    _git(repo, "config", "core.hooksPath", str(hooks))
    for text, message in (("SECRET\n", "fine"), ("two\n", "banned")):
        with pytest.raises(gitcommit.CommitRefused):
            gitcommit.commit(repo, {"a.txt": text}, message)
    gitcommit.commit(repo, {"a.txt": "two\n"}, "fine")
    assert _git(repo, "log", "--format=%s") == "fine\ninit"


class Killed(BaseException):
    """What a stopped unit or a reboot is to the code: nothing after it runs."""


def _files(ctx: cycle.Ctx) -> list[str]:
    return [ctx.live.read_text(), *((ctx.syslib / p).read_text() for p in routing.EDITS)]


def _kill_in_the_library_check(ctx: cycle.Ctx, start: Callable[[], object]) -> None:
    def run(argv: Sequence[str]) -> int:
        if argv[-1].endswith(routing.CHECK):
            raise Killed
        return 0

    ctx.run = run
    before = ctx.live.read_text()
    with pytest.raises(Killed):
        start()
    assert ctx.live.read_text() != before


def test_a_switch_killed_half_way_is_undone_when_it_then_fails_or_finished_when_it_does_not(
    tmp_path: Path, roomy: None
) -> None:
    """The next run took the half-edited files for the ones to go back to."""
    ctx = _ctx(tmp_path, _promoting())
    before = _files(ctx)
    _kill_in_the_library_check(ctx, lambda: cycle.run(ctx))
    ctx.run = lambda argv: int(argv[-1].endswith(routing.CHECK))
    assert cycle.run(ctx) == 1
    assert _files(ctx) == before and _events(ctx) == ["applying", "applying", "failed"]
    ctx.run = lambda argv: 0
    assert cycle.apply_held(ctx, "2026w52", "M5").startswith("promoted")
    assert not list(ctx.state.glob("undo-*"))


def test_a_switch_killed_half_way_is_undone_when_routing_is_frozen_by_then(
    tmp_path: Path, roomy: None
) -> None:
    """It was called held, with the new model live."""
    ctx = _ctx(tmp_path, _promoting())
    before = _files(ctx)
    _kill_in_the_library_check(ctx, lambda: cycle.run(ctx))
    (ctx.freeze / "study").write_text("")
    ctx.run = lambda argv: 0
    cycle.run(ctx)
    assert _files(ctx) == before and _events(ctx) == ["applying", "held"]


def test_a_revert_killed_half_way_is_undone_when_it_then_fails(tmp_path: Path, roomy: None) -> None:
    """The same for the owner's own command."""
    ctx = _ctx(tmp_path, _promoting())
    cycle.run(ctx)
    promoted = _files(ctx)
    _kill_in_the_library_check(ctx, lambda: cycle.revert(ctx, "2026w52", "M5"))
    ctx.run = lambda argv: int(argv[-1].endswith(routing.CHECK))
    with pytest.raises(routing.RoutingError):
        cycle.revert(ctx, "2026w52", "M5")
    assert _files(ctx) == promoted
    ctx.run = lambda argv: 0
    assert cycle.revert(ctx, "2026w52", "M5").startswith("reverted")


def test_a_switch_killed_after_its_commit_is_finished_not_undone(
    tmp_path: Path, roomy: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The files must stay as the commit has them."""
    ctx = _ctx(tmp_path, _promoting())
    real = gitcommit.commit

    def commit(*args: Any) -> str:
        real(*args)
        raise Killed

    monkeypatch.setattr(gitcommit, "commit", commit)
    with pytest.raises(Killed):
        cycle.run(ctx)
    live = _files(ctx)
    monkeypatch.setattr(gitcommit, "commit", real)
    assert cycle.run(ctx) == 0
    assert _files(ctx) == live and _events(ctx) == ["applying", "applying", "applied"]


def test_a_refused_decision_row_is_committed_by_the_next_run_before_any_revert(
    tmp_path: Path, roomy: None
) -> None:
    """It stayed in the working tree, no run ever committed it, and a revert took its number."""
    ctx = _ctx(tmp_path, _promoting())
    path = ctx.root / record.DECISIONS
    path.write_text(DECISIONS + "peer\n")
    _git(ctx.root, "add", record.DECISIONS)
    assert cycle.run(ctx) == 1
    assert path.read_text() == DECISIONS + "peer\n", "not left for the peer to commit"
    assert cycle.run(ctx) == 1, "still owed, so it still pages"
    _git(ctx.root, "restore", "--staged", record.DECISIONS)
    assert cycle.revert(ctx, "2026w52", "M5").startswith("reverted")
    at_head = _git(ctx.root, "show", f"HEAD:{record.DECISIONS}")
    ids = [m.group(1) for x in at_head.split("\n") if (m := record.ROW.match(x))]
    assert len(set(ids)) == len(ids) and "2026w52 M5;" in at_head and "M5 revert;" in at_head
    assert "peer" not in at_head and cycle.run(ctx) == 0


def test_a_peers_commit_between_reading_and_committing_is_never_undone(
    tmp_path: Path, roomy: None
) -> None:
    """U7: with `since` dropped from either caller, the suite still passed."""
    ctx = _ctx(tmp_path, _promoting())
    skill = routing.SKILLS[0]

    def peer(repo: Path, path: str) -> None:
        made = gitcommit._build(repo, "HEAD", {path: (repo / path).read_text() + "peer\n"}, "peer")
        _git(repo, "update-ref", "HEAD", made[0])
        _git(repo, "reset", "-q", "--", path)

    def run(argv: Sequence[str]) -> int:
        if argv[-1].endswith(routing.CHECK):
            peer(ctx.syslib, skill)
        return 0

    ctx.run = run
    assert cycle.run(ctx) == 1
    assert _git(ctx.syslib, "show", f"HEAD:{skill}").endswith("peer")

    def row(n: int) -> str:
        peer(ctx.root, record.DECISIONS)
        return f"| {n} | x (mark; the rule) |"

    with pytest.raises(gitcommit.CommitRefused, match="just changed"):
        record.commit_decision(ctx.root, row, "mark", "m")
    assert _git(ctx.root, "show", f"HEAD:{record.DECISIONS}").endswith("peer")


def test_a_pull_of_another_digest_is_not_tested_and_fails_the_unit(
    tmp_path: Path, roomy: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """U3, U4: the check could be left out of `prepare`, or its error out of the exit code."""
    ctx = _ctx(tmp_path, _promoting())
    ctx.fetch = Fetch({"qwen3.8:27b": _manifest(17), "qwen3.9:27b": _manifest(17, "newer")})
    assert cycle.run(ctx) == 1
    assert "not the planned" in capsys.readouterr().err and not _events(ctx)


def test_a_live_config_that_cannot_be_put_back_is_said_to_hold_the_model(
    tmp_path: Path, roomy: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """U2: a peer's edit in another layout is not rewritten, so the message must not say it is."""
    ctx = _ctx(tmp_path, _promoting())

    def run(argv: Sequence[str]) -> int:
        ctx.live.write_text(json.dumps(json.loads(ctx.live.read_text())))
        return 1

    ctx.run = run
    assert cycle.run(ctx) == 1
    assert "STILL IN THE LIVE CONFIG" in capsys.readouterr().err


def test_a_candidate_kept_out_by_lost_trials_is_tested_again_but_not_for_ever(
    tmp_path: Path, roomy: None
) -> None:
    """U6: a digest refresh with one lost trial was closed for good; an unclear candidate never."""
    j = screens.Judgement("M5", "t", True, ("no_promotion",), ((),), (0,), "", "digest", (0,), (1,))
    assert not cycle._settled(j)
    for closed in ({"net": (-1,)}, {"added": (1,)}, {"bar": False}, {"lost": (0,), "net": (-1,)}):
        assert cycle._settled(dataclasses.replace(j, **closed)), closed  # type: ignore[arg-type]
    unclear = screens.Judgement(
        "M5", "qwen3.9:27b-64k", True, ("inconclusive",), (("quality",),), (2,), "rerun"
    )
    ctx = _ctx(tmp_path, {unclear.tag: unclear})
    for week in range(cycle.TESTS_MAX):
        assert not record.decided(ctx.state), week
        ctx.today = date(2026, 12, 21) + timedelta(weeks=week)
        cycle.run(ctx)
    outcomes = list(record.decided(ctx.state).values())
    assert outcomes == ["2027w01: not promoted: bar=True inconclusive"]

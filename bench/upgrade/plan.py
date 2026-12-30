"""One cycle's plan: what the library offers, what passes the allowlist, and what gets tested.

The incumbent of each mode is read from the live opencode config. A candidate is dropped (and said
why) when its family's origin is banned for local models, its weights are over the allowlist's
limit, or it was already decided for that mode in an earlier cycle (the same digest is never tested
twice). A mode with no unattended screen (`screens.UNTESTABLE`) is reported, never tested; a
candidate with no testable mode is not pulled. At most `max_candidates` go on; the rest wait.
Depends on: bench.upgrade.{allowlist,library,routing,screens}.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from bench.upgrade import allowlist, library, routing, screens
from bench.upgrade.allowlist import Allowlist
from bench.upgrade.library import Candidate, Fetch


@dataclass
class Plan:
    routed: dict[str, str]  # mode -> incumbent tag, as routed live
    test: list[Candidate] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "routed": self.routed,
            "test": [dataclasses.asdict(c) for c in self.test],
            "notes": self.notes,
        }

    @staticmethod
    def from_json(doc: Mapping[str, Any]) -> Plan:
        cands = [
            Candidate(**{**c, "modes": tuple(c["modes"]), "incumbents": tuple(c["incumbents"])})
            for c in doc["test"]
        ]
        return Plan(dict(doc["routed"]), cands, list(doc["notes"]))


def routed_live(live_config: str) -> dict[str, str]:
    """Each mode's live model (`ollama/<tag>`); a mode whose fields disagree is left out."""
    out = {}
    for mode in allowlist.MODES:
        values = set(routing.json_models(live_config, mode))
        if len(values) == 1:
            out[mode] = values.pop()
    return out


def _drop(c: Candidate, allow: Allowlist, policy_yaml: str) -> str:
    fam = next(f for f in allow.families if f.name == c.family)
    if allowlist.origin_banned(policy_yaml, fam.origin):
        return f"{c.tag}: {fam.publisher}'s origin {fam.origin} is banned for local models"
    if c.weights > allow.max_weights_gb * 1e9:
        return f"{c.tag}: {c.weights / 1e9:.1f} GB of weights, over {allow.max_weights_gb} GB"
    return ""


def _testable(c: Candidate, decided: Mapping[tuple[str, str], str], notes: list[str]) -> Candidate:
    """The candidate restricted to modes it can and still needs to be tested in."""
    keep = []
    for mode, inc in zip(c.modes, c.incumbents, strict=True):
        before = decided.get((c.digest, mode))
        if before:
            notes.append(f"{c.tag} in {mode}: already decided ({before}); not tested again")
        elif mode in screens.UNTESTABLE:
            notes.append(f"{c.tag} ({c.kind}) is newer than {inc} in {mode}: not tested, "
                         f"{screens.UNTESTABLE[mode]}; the owner's call")  # fmt: skip
        else:
            keep.append((mode, inc))
    return dataclasses.replace(
        c, modes=tuple(m for m, _ in keep), incumbents=tuple(i for _, i in keep)
    )


def make(
    allow: Allowlist,
    live_config: str,
    policy_yaml: str,
    fetch: Fetch,
    local: Mapping[str, str],
    decided: Mapping[tuple[str, str], str],
) -> Plan:
    """The cycle's plan; nothing is pulled or written."""
    routed = routed_live(live_config)
    found = library.discover(allow, routed, fetch, local)
    out = Plan({m: s.removeprefix("ollama/") for m, s in routed.items()}, notes=found.notes)
    for c in found.candidates:
        why = _drop(c, allow, policy_yaml)
        if why:
            out.notes.append(why)
            continue
        c = _testable(c, decided, out.notes)
        if c.modes:
            out.test.append(c)
    for c in out.test[allow.max_candidates :]:
        out.notes.append(f"{c.tag}: over the {allow.max_candidates} candidates a cycle; next cycle")
    out.test = out.test[: allow.max_candidates]
    return out


def describe(p: Plan) -> str:
    """The plan as text: what would be pulled, built and tested, and every note."""
    lines = ["Routed now: " + ", ".join(f"{m} {t}" for m, t in sorted(p.routed.items()))]
    for c in p.test:
        pull = (
            f"pull {c.pull}" + (f", copy to {c.base}" if c.pull != c.base else "")
            if c.pull
            else "installed"
        )
        build = f", build {c.tag} (num_ctx {c.ctx})" if c.ctx else ""
        vs = "; ".join(f"{m} against {i}" for m, i in zip(c.modes, c.incumbents, strict=True))
        lines.append(f"Would test {c.tag} ({c.family}, {c.kind}, {c.weights / 1e9:.1f} GB): "
                     f"{pull}{build}; fit probe; {vs}")  # fmt: skip
    if not p.test:
        lines.append("Would pull and test nothing.")
    lines += [f"Note: {n}" for n in p.notes]
    return "\n".join(lines)


def dumps(p: Plan) -> str:
    return json.dumps(p.to_json(), indent=1, sort_keys=True)

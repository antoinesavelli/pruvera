"""Runs INSIDE the sandbox: calls a routine's real functions on the profile and saves its prompts.

`plant` binds this file read-only and starts it with `net="none"` over a read-only profile and a
scratch overlay. It reads one request file and writes one response file; it makes no model call,
never calls a routine's `main`, and never records a script run. The routine module is imported from
the repo root (the working directory) and only its pure functions are called, so the first-attempt
prompt is the text the production code builds. Standard library only (it runs under the fixture's
interpreter).
Depends on: nothing else in bench (the routine modules it imports come from the profile it runs on).

usage: render_driver.py REQUEST.json RESPONSE.json
"""

from __future__ import annotations

import importlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any


class Refused(RuntimeError):
    """An item the real code does not treat as the request says: nothing is rendered."""


def _never(*_a: Any, **_k: Any) -> str:
    """Stands in for the opencode runner: reaching it means a model call was about to happen."""
    raise AssertionError("a model call was attempted")


def _module(name: str) -> Any:
    """Import a routine's precompute module, with the model runner disabled."""
    batching = importlib.import_module("scripts.dev.batch_llm_review")
    setattr(batching, "run_opencode_batch", _never)  # noqa: B010
    return importlib.import_module(name)


def config_facts(request: dict[str, Any]) -> dict[str, Any]:
    """Prompts for flag batches, with the evidence the real functions gathered per flag."""
    m = _module("scripts.dev.config_flags_precompute")
    declared = set(m.list_flags())
    names = [n for b in request["batches"] for n in b["items"]]
    if missing := sorted(set(names) - declared):
        raise Refused(f"not declared as a bool flag by the real scanner: {missing}")
    dead, candidates = m.split_dead_and_candidates(names)
    if dead:
        raise Refused(f"the real code decides these are dead, so they are no case: {dead}")
    batches = []
    for b in request["batches"]:
        items = b["items"]
        facts = {}
        for f in items:
            locations = candidates[f]
            facts[f] = {
                "default": m.default_value(f),
                "usage": locations,
                "tests": m.test_evidence(f),
                "snippet": m.usage_snippet(locations[0]),
                "block": m.flag_evidence_block(f, locations),
            }
        batches.append({"prompt": m.render_batch_prompt(items, 0, candidates), "facts": facts})
    return {"batches": batches}


def usage_facts(request: dict[str, Any]) -> dict[str, Any]:
    """Prompts for script batches, from the real map parser and the real self-declared-dead scan."""
    m = _module("scripts.dev.usage_map_precompute")
    scripts = m.parse_usage_map()
    signals = m.find_self_declared_dead(scripts)
    batches = []
    for b in request["batches"]:
        items = b["items"]
        if bad := [i for i in items if i not in scripts or i not in signals]:
            raise Refused(f"the real code does not treat these as candidates: {bad}")
        facts = {
            i: {"references": scripts[i][0], "runs": scripts[i][1], "signal": signals[i]}
            for i in items
        }
        batches.append(
            {"prompt": m.render_batch_prompt(items, 0, scripts, signals), "facts": facts}
        )
    return {"batches": batches, "candidates": len(signals), "scripts": len(scripts)}


def _evidence(m: Any, rows: dict[str, dict[str, str]]) -> dict[str, Any]:
    """`CategoryEvidence` per category from the request's plain fields."""
    for name, row in rows.items():
        if row["severity"] not in m.SEVERITY_ORDER:
            raise Refused(f"{name}: severity {row['severity']!r} is not one the code knows")
    return {
        n: m.CategoryEvidence(n, r["severity"], r["facts"], r.get("glance", ""))
        for n, r in rows.items()
    }


def _check_section(section: str, name: str, active: bool, reason: str) -> None:
    """Refuse a prior section whose bullet for a category disagrees with the code's own test."""
    bullet = re.search(rf"^- \[[A-Za-z]+\] {re.escape(name)} — ", section, re.MULTILINE)
    if active != bool(bullet):
        raise Refused(
            f"{name}: the rendered prior section disagrees with the code's own active test"
        )
    if active and f"{name} — {reason}" not in section:
        raise Refused(f"{name}: the prior reason is not in the rendered section")


def _statuses(m: Any, scenario: dict[str, Any], names: list[str]) -> dict[str, str]:
    """Each category's prior status; one the code does not know is refused."""
    status = {n: scenario["prior"][n]["status"] for n in names}
    if bad := {n: s for n, s in status.items() if s not in m.VALID_STATUSES}:
        raise Refused(f"prior statuses the code does not know: {bad}")
    return status


def _prior_section(
    m: Any, scenario: dict[str, Any], names: list[str]
) -> tuple[str, dict[str, bool]]:
    """The prior log section as the real log writer renders it, and the categories it activates."""
    prior = _evidence(m, {n: scenario["prior"][n] for n in names})
    status = _statuses(m, scenario, names)
    reasons = {n: scenario["prior"][n]["reason"] for n in names}
    classifications = {n: (status[n], reasons[n]) for n in names}
    entry = m.render_health_log_entry(
        [prior[n] for n in names], classifications, scenario["prior_date"]
    )
    older = f"## {scenario['older_heading']}\n\nolder entry\n"
    doc = f"{scenario['doc_header']}\n\n---\n\n{entry}\n\n{older}"
    section = m._last_health_log_section(doc)
    active = {n: m._is_active(prior[n], status[n]) for n in names}
    for n in names:
        _check_section(section, n, active[n], reasons[n])
    return section, active


def health_facts(request: dict[str, Any]) -> dict[str, Any]:
    """Prompts for health batches: authored evidence per category and a rendered prior section."""
    m = _module("scripts.dev.health_check_precompute")
    names = [n for n, _ in m._GATHERERS]
    batches = []
    sections: dict[str, tuple[str, dict[str, bool]]] = {}
    for b in request["batches"]:
        scenario = request["driver"]["scenarios"][b["scenario"]]
        if sorted(scenario["current"]) != sorted(names) or sorted(scenario["prior"]) != sorted(
            names
        ):
            raise Refused(
                f"{b['scenario']}: evidence must cover exactly the {len(names)} categories"
            )
        if b["scenario"] not in sections:
            sections[b["scenario"]] = _prior_section(m, scenario, names)
        section, active = sections[b["scenario"]]
        current = _evidence(m, scenario["current"])
        items = b["items"]
        facts = {
            i: {
                "severity": current[i].severity,
                "prior_active": active[i],
                "prior_severity": scenario["prior"][i]["severity"],
                "current_text": scenario["current"][i]["facts"],
                "prior_text": scenario["prior"][i]["facts"],
                "current_headline": scenario["current"][i].get("headline", ""),
                "current_siblings": scenario["current"][i].get("siblings", []),
                "prior_reason": scenario["prior"][i]["reason"],
                "prior_status": scenario["prior"][i]["status"],
            }
            for i in items
        }
        batches.append(
            {"prompt": m.render_batch_prompt(items, 0, current, section), "facts": facts}
        )
    return {
        "batches": batches,
        "names": names,
        "prior_sections": {k: v[0] for k, v in sections.items()},
    }


ROUTINES = {
    "config-flags-audit": config_facts,
    "usage-map-refresh": usage_facts,
    "health-check": health_facts,
}


def names_only(_request: dict[str, Any]) -> dict[str, Any]:
    """The health categories in the production order, for a smoke test of the seam."""
    return {"names": [n for n, _ in _module("scripts.dev.health_check_precompute")._GATHERERS]}


def main(argv: list[str]) -> int:
    """Read the request, render, write the response; a refusal is written as `{"refused": ...}`."""
    sys.dont_write_bytecode = True
    sys.path.insert(0, os.getcwd())
    request = json.loads(Path(argv[1]).read_text())
    try:
        result = (
            names_only(request)
            if request["routine"] == "names"
            else ROUTINES[request["routine"]](request)
        )
    except Refused as exc:
        result = {"refused": str(exc)}
    Path(argv[2]).write_text(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

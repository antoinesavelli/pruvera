"""The owner's allowlist of the model families the upgrade service may check.

The file is `policy/model-upgrades.toml`.

A family is a repository prefix in the official Ollama library and the routed modes it may
challenge; a version is what follows the prefix (`granite` + `4.1`). Only listed families are ever
probed. The publisher policy is model-routing.yaml's `policy:` (`banned_origins` and `applies_to`),
read with a two-key parse that fails closed: a policy it cannot read bans every family.
Depends on: bench.layout.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bench import layout

PATH = layout.ROOT / "policy" / "model-upgrades.toml"
NAMESPACE = "library"  # the official Ollama library: the only namespace a candidate may come from
MODES = {  # mode: (the opencode agent, the live config fields that route it)
    "M1": ("edit", ("agent.edit.model",)),
    "M2": ("tested-edit", ("agent.tested-edit.model",)),
    "M3": ("build", ("model", "agent.build.model")),
    "M4": ("git", ("agent.git.model",)),
    "M5": ("research", ("agent.research.model",)),
}
VERSION = re.compile(r"(\d+)(?:\.(\d+))?")
STEPS = 3  # minor versions probed past the incumbent's


class AllowlistError(ValueError):
    """The allowlist or the publisher policy cannot be read: nothing is checked."""


@dataclass(frozen=True)
class Family:
    name: str
    prefix: str
    major: int | None  # set: only this major belongs to the family
    publisher: str
    origin: str
    modes: tuple[str, ...]


@dataclass(frozen=True)
class Allowlist:
    families: tuple[Family, ...]
    max_weights_gb: float
    min_free_disk_gb: float
    max_candidates: int


def _family(raw: dict[str, Any]) -> Family:
    modes = tuple(raw["modes"])
    if not modes or any(m not in MODES for m in modes):
        raise AllowlistError(f"family {raw.get('name')}: modes {modes} not in {sorted(MODES)}")
    major = raw.get("major")
    return Family(
        str(raw["name"]), str(raw["prefix"]), None if major is None else int(major),
        str(raw["publisher"]), str(raw["origin"]), modes,
    )  # fmt: skip


def load(path: Path = PATH) -> Allowlist:
    """The allowlist; a missing key, an unknown mode or another namespace raises."""
    try:
        doc = tomllib.loads(path.read_text())
        if doc["publisher"]["namespace"] != NAMESPACE:
            raise AllowlistError(f"namespace {doc['publisher']['namespace']!r}: only {NAMESPACE}")
        limits = doc["limits"]
        families = tuple(_family(f) for f in doc["family"])
        return Allowlist(
            families, float(limits["max_weights_gb"]), float(limits["min_free_disk_gb"]),
            int(limits["max_candidates"]),
        )  # fmt: skip
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, AllowlistError):
            raise
        raise AllowlistError(f"{path}: {exc!r}") from exc


def version_key(version: str) -> tuple[int, int]:
    """(major, minor) of `4.1` or `4` (minor -1, so 5 sorts before 5.0)."""
    m = VERSION.fullmatch(version)
    if not m:
        raise ValueError(f"not a version: {version!r}")
    return int(m.group(1)), int(m.group(2)) if m.group(2) is not None else -1


def family_of(allow: Allowlist, repo: str) -> tuple[Family, str] | None:
    """(family, version) of a library repository name, or None when no listed family owns it."""
    for fam in allow.families:
        version = repo[len(fam.prefix) :] if repo.startswith(fam.prefix) else ""
        if VERSION.fullmatch(version) and fam.major in (None, version_key(version)[0]):
            return fam, version
    return None


def newer_versions(fam: Family, version: str) -> list[str]:
    """The versions probed past `version`: the next STEPS minors, then the next major's."""
    major, minor = version_key(version)
    first = max(minor, 0) + 1  # 4.1 -> 4.2; 4 -> 4.1
    found = [f"{major}.{m}" for m in range(first, first + STEPS)]
    if fam.major is None:
        found += [f"{major + 1}", f"{major + 1}.0", f"{major + 1}.1"]
    return found


def _listed(policy: str, key: str) -> set[str]:
    m = re.search(rf"^\s+{key}:\s*\[([^\]]*)\]", policy, re.M)
    if not m:
        raise AllowlistError(f"model-routing.yaml policy: no {key} list")
    return {w.strip().strip("'\"").lower() for w in m.group(1).split(",") if w.strip()}


def origin_banned(routing_yaml: str, origin: str) -> bool:
    """True when model-routing.yaml's policy bans this origin for local models; unreadable bans."""
    m = re.search(r"^policy:\n(.*?)(?=^\S|\Z)", routing_yaml, re.M | re.S)
    if not m:
        raise AllowlistError("model-routing.yaml has no policy: section")
    policy = m.group(1)
    banned, applies = _listed(policy, "banned_origins"), _listed(policy, "applies_to")
    return origin.lower() in banned and bool({"local", "all"} & applies)

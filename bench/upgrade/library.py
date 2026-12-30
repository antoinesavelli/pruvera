"""What the Ollama library holds that is newer than a routed model, for allowlisted families only.

New means a newer version of the incumbent's family at the incumbent's size (granite4.2:8b for
granite4.1:8b), or a changed digest on the incumbent's own upstream tag. The registry's manifest
digest is the sha256 of the manifest bytes, which is also the digest Ollama shows for a local model
(2026-12-16: granite4.1:8b is 444af1c4b2fe both ways). Only names built from an allowlisted family
and its modes are asked for. A candidate whose local name is already taken by another digest is
pulled under the registry host's own name (`ollama.com/library/...`) and copied to a tag pinned by
its digest (`gemma4:12b-6114515d`), so a pull never changes a tag that routing or anything else
uses.
Depends on: bench.upgrade.allowlist.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace

from bench.upgrade import allowlist
from bench.upgrade.allowlist import Allowlist, Family

REGISTRY = f"https://registry.ollama.ai/v2/{allowlist.NAMESPACE}"
STAGING = f"ollama.com/{allowlist.NAMESPACE}"  # the pull name of a candidate whose name is taken
ACCEPT = "application/vnd.docker.distribution.manifest.v2+json"
TAG = re.compile(r"(?P<size>.+?)(?:-(?P<pin>[0-9a-f]{8}))?(?:-(?P<ctx>\d+)k)?")
Fetch = Callable[
    [str], bytes | None
]  # a manifest's bytes, or None when the registry has no such tag


def http_fetch(url: str) -> bytes | None:
    """GET a registry manifest; None on 404, any other failure raises."""
    req = urllib.request.Request(url, headers={"Accept": ACCEPT})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body: bytes = resp.read()
            return body
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


@dataclass(frozen=True)
class Remote:
    name: str  # repo:tag
    digest: str  # sha256 of the manifest
    weights: int  # bytes of every layer


def remote(repo: str, tag: str, fetch: Fetch) -> Remote | None:
    """The registry's repo:tag, or None when it has none."""
    body = fetch(f"{REGISTRY}/{repo}/manifests/{tag}")
    if body is None:
        return None
    weights = sum(int(layer["size"]) for layer in json.loads(body)["layers"])
    return Remote(f"{repo}:{tag}", hashlib.sha256(body).hexdigest(), weights)


@dataclass(frozen=True)
class Routed:
    """A mode's incumbent as routed (`qwen3.8:27b-64k`), parsed."""

    mode: str
    model: str
    repo: str
    size: str
    pin: str  # the 8-hex digest of a pinned tag, or ""
    ctx: int  # num_ctx of a `-<N>k` variant, or 0

    @property
    def base(self) -> str:
        """The local tag the routed one is built from (itself when it is no -<N>k variant)."""
        return f"{self.repo}:{self.size}" + (f"-{self.pin}" if self.pin else "")


def parse_routed(mode: str, slug: str) -> Routed:
    """`ollama/qwen3.8:27b-64k` -> repo qwen3.8, size 27b, ctx 65536; ValueError otherwise."""
    model = slug.removeprefix("ollama/")
    repo, _, tag = model.partition(":")
    m = TAG.fullmatch(tag)
    if not slug.startswith("ollama/") or not repo or not m:
        raise ValueError(f"{mode}: {slug!r} is not a local ollama model")
    ctx = int(m["ctx"]) * 1024 if m["ctx"] else 0
    return Routed(mode, model, repo, m["size"], m["pin"] or "", ctx)


@dataclass(frozen=True)
class Candidate:
    family: str
    kind: str  # version | digest
    pull: str  # the name `ollama pull` fetches; "" when it is installed already
    base: str  # its local tag once pulled (and copied)
    digest: str
    weights: int
    ctx: int  # num_ctx of the routed form; 0 for a plain tag
    modes: tuple[str, ...] = ()
    incumbents: tuple[str, ...] = ()  # each mode's routed model, same order

    @property
    def tag(self) -> str:
        """The tag a trial and the routing use: the -<N>k variant when the incumbent is one."""
        return f"{self.base}-{self.ctx // 1024}k" if self.ctx else self.base


@dataclass
class Findings:
    candidates: list[Candidate] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def local_name(name: str, digest: str, local: Mapping[str, str]) -> tuple[str, str]:
    """(pull name, local base tag) of the upstream `name` at `digest`."""
    have = local.get(name)
    if have is None:
        return name, name
    if have == digest:
        return "", name
    pinned = f"{name}-{digest[:8]}"
    return ("" if local.get(pinned) == digest else f"{STAGING}/{name}"), pinned


def _candidate(
    fam: Family, kind: str, up: Remote, r: Routed, local: Mapping[str, str]
) -> Candidate:
    pull, base = local_name(up.name, up.digest, local)
    return Candidate(
        fam.name, kind, pull, base, up.digest, up.weights, r.ctx, (r.mode,), (r.model,)
    )


def _by_digest(fam: Family, r: Routed, fetch: Fetch, local: Mapping[str, str]) -> Candidate | str:
    up = remote(r.repo, r.size, fetch)
    if up is None:
        return f"{r.mode}: the library no longer has {r.repo}:{r.size}"
    mine = r.pin or local.get(r.base, "")
    if not mine:
        return f"{r.mode}: {r.base} is not installed, so its digest cannot be compared"
    if up.digest.startswith(mine):
        return ""
    return _candidate(fam, "digest", up, r, local)


def _by_version(
    fam: Family, version: str, r: Routed, fetch: Fetch, local: Mapping[str, str]
) -> Candidate | str:
    found, sizeless = [], []
    for v in allowlist.newer_versions(fam, version):
        up = remote(fam.prefix + v, r.size, fetch)
        if up is not None:
            found.append((allowlist.version_key(v), up))
        elif remote(fam.prefix + v, "latest", fetch) is not None:
            sizeless.append(fam.prefix + v)
    note = f"{r.mode}: newer {', '.join(sizeless)} has no {r.size} tag" if sizeless else ""
    if not found:
        return note
    return _candidate(fam, "version", max(found, key=lambda kv: kv[0])[1], r, local)


def _merge(found: dict[str, Candidate], cand: Candidate) -> None:
    """One candidate per tag; a second mode that routes the same family joins it."""
    have = found.get(cand.tag)
    if have is None:
        found[cand.tag] = cand
    else:
        found[cand.tag] = replace(
            have, modes=have.modes + cand.modes, incumbents=have.incumbents + cand.incumbents
        )


def discover(
    allow: Allowlist, routed: Mapping[str, str], fetch: Fetch, local: Mapping[str, str]
) -> Findings:
    """The candidates newer than each routed mode's incumbent, for allowlisted families only."""
    out, found = Findings(), dict[str, Candidate]()
    for mode, slug in sorted(routed.items()):
        try:
            r = parse_routed(mode, slug)
        except ValueError as exc:
            out.notes.append(str(exc))
            continue
        owned = allowlist.family_of(allow, r.repo)
        if owned is None or mode not in owned[0].modes:
            out.notes.append(
                f"{mode}: {r.model} is in no allowlisted family for {mode}; not checked"
            )
            continue
        for got in (_by_digest(owned[0], r, fetch, local), _by_version(*owned, r, fetch, local)):
            if isinstance(got, Candidate):
                _merge(found, got)
            elif got:
                out.notes.append(got)
    out.candidates = list(found.values())
    return out

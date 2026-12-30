"""Pull, copy, build and fit-check a candidate, all through the local Ollama front door.

Every call goes to 127.0.0.1:11434, pastore's gateway: pulls, copies and creates are
model-management routes it allows from this machine, and the fit probe is an inference call that
waits in its queue like any trial. Disk is checked before a pull: the store must keep
`min_free_disk_gb` free after the candidate's weights. What was pulled must have the digest the plan
named. A `-<N>k` variant is built the way the routed ones were (`FROM <tag>` plus `PARAMETER num_ctx
<N*1024>`); one that exists already must be those weights at that context. The fit probe loads the
routed form and passes only when Ollama holds all of it in VRAM (`/api/ps` size_vram equals size).
Nothing here deletes a model or touches the server's configuration.
Depends on: bench.modelinfo, bench.upgrade.library.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from bench import modelinfo
from bench.upgrade.library import Candidate

GATEWAY = "http://127.0.0.1:11434"
Ollama = Callable[[Sequence[str]], int]  # `ollama <args>` and its exit status


class ModelError(RuntimeError):
    """A pull, build or fit step failed: the candidate is not tested."""


def ollama(args: Sequence[str]) -> int:
    """The ollama CLI against the gateway."""
    env = {**os.environ, "OLLAMA_HOST": "127.0.0.1:11434"}
    return subprocess.run(["ollama", *args], env=env, check=False, timeout=6 * 3600).returncode


def installed() -> dict[str, str]:
    """Every local model's name and full digest (`/api/tags`)."""
    with urllib.request.urlopen(f"{GATEWAY}/api/tags", timeout=30) as resp:
        doc = json.load(resp)
    return {m["name"]: m["digest"] for m in doc["models"]}


def disk_ok(store: Path, need_bytes: int, keep_gb: float) -> tuple[bool, str]:
    """Whether the store keeps `keep_gb` free after `need_bytes` more."""
    free = shutil.disk_usage(store).free
    left = (free - need_bytes) / 1e9
    return (
        left >= keep_gb,
        f"{free / 1e9:.0f} GB free, {left:.0f} GB after the pull (keep {keep_gb:.0f})",
    )


def fetch(c: Candidate, run: Ollama = ollama) -> None:
    """Pull the candidate (under its staging name when its name is taken), copy it to its base."""
    if not c.pull:
        return
    if run(["pull", c.pull]) != 0:
        raise ModelError(f"ollama pull {c.pull} failed")
    if c.pull != c.base and run(["cp", c.pull, c.base]) != 0:
        raise ModelError(f"ollama cp {c.pull} {c.base} failed")


def check_digest(c: Candidate, have: Mapping[str, str]) -> None:
    """Refuse a base that is not the digest the plan named: the tag moved, or the name was taken."""
    if have.get(c.base) != c.digest:
        got = have.get(c.base, "nothing")[:12]
        raise ModelError(f"{c.base} is {got}, not the planned {c.digest[:12]}")


Show = Callable[[str], tuple[str, int]]


def show(tag: str) -> tuple[str, int]:
    """(the weights blob a local tag is made of, its num_ctx or 0), from `/api/show`."""
    reply = modelinfo.post_json("/api/show", {"model": tag}, 30)
    blob = re.search(r"^FROM \S*(sha256[-:][0-9a-f]{64})", str(reply.get("modelfile", "")), re.M)
    ctx = re.search(r"^num_ctx\s+(\d+)", str(reply.get("parameters", "")), re.M)
    if not blob:
        raise ModelError(f"{tag}: Ollama does not say which weights it is made of")
    return blob[1], int(ctx[1]) if ctx else 0


def build(c: Candidate, have: Mapping[str, str], run: Ollama = ollama, look: Show = show) -> None:
    """Create the `-<N>k` variant when the incumbent is one; one that exists already must be this
    base's weights at this context, whatever its name says."""
    if not c.ctx:
        return
    if c.tag in have:
        if look(c.tag) != (look(c.base)[0], c.ctx):
            raise ModelError(f"{c.tag} exists and is not {c.base} at num_ctx {c.ctx}")
        return
    with tempfile.TemporaryDirectory() as tmp:
        modelfile = Path(tmp) / "Modelfile"
        modelfile.write_text(f"FROM {c.base}\nPARAMETER num_ctx {c.ctx}\n")
        if run(["create", c.tag, "-f", str(modelfile)]) != 0:
            raise ModelError(f"ollama create {c.tag} failed")


def fits(
    tag: str, post: Callable[..., dict[str, object]] = modelinfo.post_json
) -> tuple[bool, str]:
    """Load the tag through the gateway and read whether it sits fully in VRAM."""
    body = {"model": tag, "prompt": "ok", "stream": False, "options": {"num_predict": 1}}
    post("/api/generate", body, 1800)
    with urllib.request.urlopen(f"{GATEWAY}/api/ps", timeout=30) as resp:
        loaded = {m["name"]: m for m in json.load(resp)["models"]}
    m = loaded.get(tag)
    if m is None:
        return False, f"{tag} is not loaded after the probe"
    size, vram = int(m["size"]), int(m["size_vram"])
    return vram >= size, f"{tag}: {vram / 1e9:.1f} of {size / 1e9:.1f} GB in VRAM"

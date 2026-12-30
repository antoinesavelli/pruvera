"""Tests for bench.agentconfig: assembly, deviations, parity, and opencode's resolved view."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from bench import agentconfig, sandbox
from bench.agentconfig import ParityError
from tests.helpers import bwrap_works as _bwrap_works
from tests.helpers import needs_fixture_files
from tests.helpers import sh as _sh

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures/paramo"
OPENCODE = Path.home() / ".opencode" / "bin" / "opencode"

REAL = {
    "model": "ollama/a",
    "provider": {
        "ollama": {"options": {"baseURL": "http://localhost:11434/v1"}, "models": {}},
        "openrouter": {"options": {"apiKey": "{env:K}"}},
    },
    "mcp": {"m": {"type": "local"}},
    "agent": {"plan": {"model": "openrouter/x"}, "git": {"model": "ollama/a"}},
}


def _write_real(tmp_path: Path) -> Path:
    """Writes the sample real config as opencode.json under tmp_path and returns its path."""
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps(REAL))
    return path


def test_diff_pointers() -> None:
    """Lists changed, added and removed JSON pointers between two config dicts, in order."""
    other = {"a": 1, "b": {"c": 2}, "d": 4}
    real = {"a": 1, "b": {"c": 3}, "e": 5}
    assert agentconfig.diff_pointers(real, other) == [
        ("/b/c", "changed"),
        ("/d", "added"),
        ("/e", "removed"),
    ]


def test_assemble_removes_remote_parts_and_records_every_change(tmp_path: Path) -> None:
    """Assembly drops the remote provider and MCP, retargets models and records every change."""
    asm = agentconfig.assemble("git", "gpt-oss:20b", _write_real(tmp_path))
    assert "openrouter" not in asm.config["provider"] and "mcp" not in asm.config
    assert asm.config["agent"]["plan"]["model"] == "ollama/gpt-oss:20b"
    assert asm.inline == {"agent": {"git": {"model": "ollama/gpt-oss:20b"}}}
    assert json.loads(asm.env()["OPENCODE_CONFIG_CONTENT"]) == asm.inline
    assert {d.pointer for d in asm.deviations} == {
        "/provider/openrouter",
        "/mcp",
        "/agent/plan/model",
        "/provider/ollama/models/gpt-oss:20b",
    }
    agentconfig.check_parity(REAL, asm.config, asm.deviations)
    assert REAL["mcp"], "the real config object must not be mutated"


def test_assemble_lists_an_unlisted_model_and_leaves_a_listed_one(tmp_path: Path) -> None:
    """An unlisted model is added to the Ollama list as a recorded change; a listed one is not."""
    real = {**REAL, "provider": {"ollama": {"models": {"a": {"name": "a"}}}}}
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps(real))
    listed = agentconfig.assemble("git", "a", path)
    assert not any(d.pointer.startswith("/provider/ollama/models") for d in listed.deviations)
    added = agentconfig.assemble("git", "hf.co/x/y:Q4", path)
    assert added.config["provider"]["ollama"]["models"]["hf.co/x/y:Q4"] == {"name": "hf.co/x/y:Q4"}
    agentconfig.check_parity(real, added.config, added.deviations)


def test_parity_fails_on_an_unexplained_difference(tmp_path: Path) -> None:
    """Parity fails on a change no deviation explains, and when the deviation list is empty."""
    asm = agentconfig.assemble("git", "gpt-oss:20b", _write_real(tmp_path))
    tampered = json.loads(json.dumps(asm.config))
    tampered["agent"]["git"]["model"] = "ollama/other"
    with pytest.raises(ParityError, match="/agent/git/model"):
        agentconfig.check_parity(REAL, tampered, asm.deviations)
    with pytest.raises(ParityError):
        agentconfig.check_parity(REAL, asm.config, ())


@needs_fixture_files
def test_deviations_toml_matches_the_code(tmp_path: Path) -> None:
    """Every deviation that assembly can record is described in the fixture's deviations.toml."""
    doc = tomllib.loads((FIXTURE / "deviations.toml").read_text())
    listed = " ".join(d["how"] for d in doc["deviation"])
    asm = agentconfig.assemble("git", "gpt-oss:20b", _write_real(tmp_path))
    for dev in asm.deviations:
        head = dev.pointer
        if head.startswith("/agent/"):
            head = "/agent/<name>/model"
        elif head.startswith("/provider/ollama/models/"):
            head = "/provider/ollama/models/<model>"
        assert head in listed, f"{dev.pointer} is a deviation in code but not in deviations.toml"


def test_write_puts_the_global_config_under_xdg(tmp_path: Path) -> None:
    """Writing an assembled config puts its JSON at opencode/opencode.json under the config dir."""
    asm = agentconfig.assemble("git", "m", _write_real(tmp_path))
    target = agentconfig.write(asm, tmp_path / "config")
    assert target == tmp_path / "config/opencode/opencode.json"
    assert json.loads(target.read_text()) == asm.config


def test_write_keeps_permission_rules_in_config_order(tmp_path: Path) -> None:
    """A deny after an allow survives the write in config order (opencode: last match wins)."""
    real = json.loads(json.dumps(REAL))
    bash = {
        "*": "allow",
        "*commit*": "deny",
        "git commit * -- *": "allow",
        "git *commit* -n*": "deny",
    }
    real["agent"]["git"]["permission"] = {"bash": bash}
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps(real))
    target = agentconfig.write(agentconfig.assemble("git", "m", path), tmp_path / "config")
    written = json.loads(target.read_text())["agent"]["git"]["permission"]["bash"]
    assert list(written.items()) == list(bash.items())


def _real_available() -> bool:
    """True when the real global config, opencode binary, fixture venv and fixture tree exist."""
    return (
        agentconfig.REAL_GLOBAL.exists()
        and OPENCODE.exists()
        and (ROOT / "fixtures/paramo/venv/v2").exists()
        and (ROOT / "fixtures/paramo/versions/v2/tree").exists()
    )


@pytest.mark.skipif(
    not _bwrap_works() or not _real_available(), reason="needs bwrap and the fixture"
)
def test_opencode_resolves_the_trial_config_as_designed(tmp_path: Path) -> None:
    """In the sandbox, opencode resolves Ollama only, the chosen model, real prompt and no key."""
    base = ROOT / "fixtures/paramo/versions/v2/tree"
    dirs = {n: tmp_path / n for n in ("upper", "work")}
    for d in dirs.values():
        d.mkdir()
    for sub in ("config", "data", "state"):
        (tmp_path / "xdg" / sub).mkdir(parents=True)
    asm = agentconfig.assemble("git", "gpt-oss:20b")
    agentconfig.write(asm, tmp_path / "xdg" / "config")
    spec = sandbox.Spec(
        base=base,
        upper=dirs["upper"],
        work=dirs["work"],
        xdg=tmp_path / "xdg",
        net="none",
        ro_binds=((OPENCODE.resolve(), "/opt/bin/opencode"),),
        env={"PATH": "/opt/bin:/usr/bin:/bin", **asm.env()},
    )
    try:
        # Written to a file first: opencode truncates large output when stdout is a pipe.
        cmd = "opencode debug config >/tmp/r.json 2>/dev/null; cat /tmp/r.json"
        script = f"cd {sandbox.WORKDIR} && {cmd}"
        out = _sh(spec, script, timeout=120).stdout
        resolved = json.loads(out)
    finally:
        sandbox.remove_trial_dirs(dirs["upper"], dirs["work"])
    assert sorted(resolved["provider"]) == ["ollama"] and not resolved.get("mcp")
    assert resolved["agent"]["git"]["model"] == "ollama/gpt-oss:20b"
    assert resolved["agent"]["plan"]["model"] == "ollama/gpt-oss:20b"
    assert "git agent for Paramo" in resolved["agent"]["git"]["prompt"], "the real prompt loads"
    options = [p.get("options", {}) for p in resolved["provider"].values()]
    assert not any("apiKey" in o for o in options), "no provider may carry an API key"


def test_every_provider_but_ollama_is_removed_and_a_literal_credential_is_refused(
    tmp_path: Path,
) -> None:
    """Other providers are removed and recorded; a literal API key is refused, an env ref passes."""
    real = {
        "provider": {
            "ollama": {"options": {"baseURL": "http://localhost:11434/v1"}, "models": {}},
            "other": {"options": {"apiKey": "sk-literal-value"}},
        },
        "agent": {"coder": {"model": "ollama/x"}},
    }
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps(real))
    asm = agentconfig.assemble("coder", "x", path)
    assert set(asm.config["provider"]) == {"ollama"}
    assert any(d.pointer == "/provider/other" and d.action == "removed" for d in asm.deviations)
    real["provider"]["ollama"]["options"]["apiKey"] = "sk-literal-value"  # type: ignore[index]
    path.write_text(json.dumps(real))
    with pytest.raises(agentconfig.ParityError, match="literal credential"):
        agentconfig.assemble("coder", "x", path)
    real["provider"]["ollama"]["options"]["apiKey"] = "{env:OLLAMA_KEY}"  # type: ignore[index]
    path.write_text(json.dumps(real))
    assert agentconfig.assemble("coder", "x", path)

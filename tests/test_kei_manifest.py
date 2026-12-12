"""pedro-bots' kei.tool-manifest/v4 export (core.kei.manifest)."""

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from core.kei.manifest import (
    EXECUTOR,
    SCHEMA,
    ManifestError,
    ManifestRegistry,
    build_manifest,
    deepagents_builtins,
    manifest_json,
    validate_manifest,
    write_manifest,
)

RESEARCH = {
    "reddit.search": "read",
    "reddit.thread": "read",
    "research.record_evidence": "write",
    "research.coverage": "read",
    "research.summary": "read",
    "research.query": "read",
}

needs_deepagents = pytest.mark.skipif(
    deepagents_builtins() is None,
    reason="agentware without integrations.deepagents",
)


def _classes(manifest):
    return {t["name"]: t["operation_class"] for t in manifest["tools"]}


def test_manifest_shape():
    m = build_manifest()
    assert m["schema"] == SCHEMA == "kei.tool-manifest/v4"
    assert m["sync_mode"] in ("replace", "merge")
    names = [t["name"] for t in m["tools"]]
    assert names == sorted(names)
    assert len(names) == len(set(names))
    for t in m["tools"]:
        assert set(t) == {"name", "service", "source", "operation_class", "description", "route"}
        assert t["route"] == {
            "harness_executor": {"executor": EXECUTOR, "registration": t["name"]}
        }
        if "." in t["name"]:
            assert t["name"].split(".", 1)[0] == t["service"]


def test_classify_and_research_tools():
    classes = _classes(build_manifest())
    assert classes["llm.classify"] == "read"
    for name, op in RESEARCH.items():
        assert classes[name] == op


@needs_deepagents
def test_deepagents_builtins_come_from_agentware():
    classes = _classes(build_manifest())
    builtins = deepagents_builtins()
    assert len(builtins) == 10
    for name, b in builtins.items():
        assert classes[f"deepagents.{name}"] == b.operation_class
    for name in ("write_file", "edit_file", "delete", "execute"):
        assert classes[f"deepagents.{name}"] == "write"
    for name in ("ls", "read_file", "glob", "grep"):
        assert classes[f"deepagents.{name}"] == "read"
    assert len(classes) == 20


SUGGESTION = {
    "get_interesting_posts": ("supabase", "read"),
    "get_trending_subreddits": ("reddit", "read"),
    "send_discord_message": ("discord", "write"),
}


def test_suggestion_tools():
    tools = {t["name"]: t for t in build_manifest()["tools"]}
    for name, (service, op) in SUGGESTION.items():
        assert (tools[name]["service"], tools[name]["operation_class"]) == (service, op)
        assert tools[name]["route"]["harness_executor"]["registration"] == name


def test_suggestion_manifest_names_match_agent_tools(monkeypatch):
    """The manifest declares exactly the tool names the suggestion agent registers."""
    import core.agents.suggestion as suggestion

    captured = {}
    monkeypatch.setattr(suggestion, "get_llm", lambda: object())
    monkeypatch.setattr(
        suggestion,
        "create_react_agent",
        lambda model, tools, prompt: captured.setdefault("tools", tools),
    )
    suggestion.build_suggestion_agent()
    agent_names = {t.name for t in captured["tools"]}
    assert agent_names == set(SUGGESTION)
    assert all(ManifestRegistry().registered_action(n) for n in agent_names)


def test_json_round_trip(tmp_path: Path):
    out = tmp_path / "nested" / "tools.json"
    m = write_manifest(out)
    text = out.read_text()
    assert text == manifest_json(m)
    loaded = json.loads(text)
    assert loaded == m
    validate_manifest(loaded)
    assert manifest_json(loaded) == text  # deterministic


def _broken(mutate):
    m = copy.deepcopy(build_manifest())
    mutate(m)
    return m


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda m: m.update(schema="kei.tool-manifest/v3"), "schema"),
        (lambda m: m.update(sync_mode="upsert"), "sync_mode"),
        (lambda m: m.update(tools=[]), "non-empty"),
        (lambda m: m.update(extra=1), "unknown manifest fields"),
        (lambda m: m["tools"].append(copy.deepcopy(m["tools"][0])), "duplicate"),
        (lambda m: m["tools"][0].update(name="Bad-Name"), "invalid name"),
        (
            lambda m: next(t for t in m["tools"] if "." in t["name"]).update(service="other"),
            "must start with its service",
        ),
        (lambda m: m["tools"][0].update(source="pedro-bots"), "invalid source"),
        (lambda m: m["tools"][0].update(operation_class="execute"), "operation_class"),
        (lambda m: m["tools"][0].update(description="x" * 1025), "description"),
        (lambda m: m["tools"][0].update(plan={}), "unknown fields"),
        (lambda m: m["tools"][0].update(required_capabilities=["a"]), "unknown fields"),
        (
            lambda m: m["tools"][0].update(route={"connector_binding": {"connector_id": "c"}}),
            "harness_executor",
        ),
        (
            lambda m: m["tools"][0]["route"]["harness_executor"].update(executor=" "),
            "executor and registration",
        ),
    ],
)
def test_validation_rejects(mutate, message):
    with pytest.raises(ManifestError, match=message):
        validate_manifest(_broken(mutate))


@needs_deepagents
def test_deepagents_prefix_is_reserved():
    def add_fake(m):
        m["tools"].append(
            {
                "name": "deepagents.my_tool",
                "service": "deepagents",
                "source": "pedro_bots",
                "operation_class": "read",
                "description": "",
                "route": {
                    "harness_executor": {"executor": EXECUTOR, "registration": "x"}
                },
            }
        )

    with pytest.raises(ManifestError, match="reserved"):
        validate_manifest(_broken(add_fake))


def test_registry_maps_names_to_operation_class():
    reg = ManifestRegistry()
    assert reg.registered_action("llm.classify") == "read"
    assert reg.registered_action("research.record_evidence") == "write"
    assert reg.registered_action("send_discord_message") == "write"
    assert reg.registered_action("not_a_tool") is None


def test_cli_writes_manifest(tmp_path: Path):
    out = tmp_path / "tools.json"
    src = Path(__file__).resolve().parents[1] / "src"
    proc = subprocess.run(
        [sys.executable, "-m", "main", "kei", "manifest", "--out", str(out)],
        cwd=src,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(out.read_text()) == build_manifest()

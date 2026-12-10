"""Tagger tests — rules tagging, schema validation, governed LLM path with a
fake backend. No network, no real model: the LLM path uses a stub Backend and
the real haikeilabs.agentware middleware stack (audit + policy seam).
"""

from __future__ import annotations

import json

import pytest

from research.tagger import (
    AgentwareTagger,
    EvidenceItem,
    RulesTagger,
    TagSchemaError,
    rules_tag,
    validate_tag_payload,
)


# ---- rules tagging ----------------------------------------------------------


def test_rules_detects_firsthand_incident():
    text = "My agent keeps retrying the same tool call forever and never stops. We had to kill it."
    result = rules_tag(text)
    assert result.evidence_type == "firsthand_incident"
    assert result.symptom == "infinite_loop"


def test_rules_detects_wrong_tool():
    text = "The agent picked the wrong tool every time — called send_email when it should have searched."
    result = rules_tag(text)
    assert result.evidence_type == "firsthand_incident"
    assert result.symptom == "wrong_tool_selection"


def test_rules_detects_duplicate_send():
    text = "Our alerting agent sent the same notification twice. Duplicate messages to the whole channel."
    result = rules_tag(text)
    assert result.evidence_type == "firsthand_incident"
    assert result.symptom == "duplicate_output"


def test_rules_detects_vendor_promotion():
    text = "We built a dashboard for agent traces — free tier available, sign up today!"
    result = rules_tag(text)
    assert result.evidence_type == "vendor_promotion"


def test_rules_detects_retelling():
    text = "Saw someone say their LangSmith trace showed the agent looping. Apparently it's common."
    result = rules_tag(text)
    assert result.evidence_type == "retelling"


def test_rules_detects_rollout_rollback():
    text = "We pulled it from prod after the incident — rolled back to manual review."
    result = rules_tag(text)
    assert result.rollout_stage == "rolled_back"


def test_rules_detects_blocked_rollout():
    text = "Can't roll out to more teams until we fix the permissions issue. Security said no for now."
    result = rules_tag(text)
    assert result.rollout_stage == "blocked"


def test_rules_detects_location_london():
    text = "Our London office team hit this bug with the agent last week."
    result = rules_tag(text)
    assert result.location == "london"


def test_rules_unknown_when_no_signals():
    text = "Hello everyone, new here. What's a good way to learn about agents?"
    result = rules_tag(text)
    assert result.evidence_type == "other"
    assert result.rollout_stage == "unknown"
    assert result.location == "unknown"


def test_rules_never_returns_author_data():
    text = "user123 says their agent failed. Contact me at bob@example.com."
    result = rules_tag(text)
    # TagResult has no author field at all
    assert not hasattr(result, "author")
    assert "bob@example.com" not in json.dumps(result.__dict__)


# ---- schema validation ------------------------------------------------------


def test_validate_accepts_good_payload():
    payload = {
        "evidence_type": "firsthand_incident",
        "workflow": "support_agent",
        "rollout_stage": "piloting",
        "symptom": "infinite_loop",
        "operational_impact": "team had to intervene manually",
        "workaround": "killed the loop by hand",
        "topic": "reliability",
        "location": "uk_other",
    }
    out = validate_tag_payload(payload)
    assert out["evidence_type"] == "firsthand_incident"


def test_validate_rejects_bad_evidence_type():
    with pytest.raises(TagSchemaError):
        validate_tag_payload({"evidence_type": "made_up"})


def test_validate_rejects_bad_rollout_stage():
    with pytest.raises(TagSchemaError):
        validate_tag_payload({"evidence_type": "other", "rollout_stage": "somewhere"})


def test_validate_rejects_non_object():
    with pytest.raises(TagSchemaError):
        validate_tag_payload(["not", "an", "object"])


# ---- governed LLM tagger ----------------------------------------------------


class FakeBackend:
    """Stub Backend returning canned responses; counts calls."""

    def __init__(self, responses: list[str | Exception]) -> None:
        self.responses = list(responses)
        self.calls = 0

    def complete(self, messages, tools=None):
        from haikeilabs.agentware.llm.response import Response

        self.calls += 1
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return Response(content=item, tool_calls=[])


def _item(iid: str = "i1") -> EvidenceItem:
    return EvidenceItem(
        incident_id=iid,
        thread_id="t1",
        comment_id=None,
        text="My agent keeps failing in production.",
        search_term="my agent keeps failing",
    )


def test_agentware_tagger_validates_and_tags():
    backend = FakeBackend(
        [
            json.dumps(
                {
                    "evidence_type": "firsthand_incident",
                    "workflow": "support_agent",
                    "rollout_stage": "production",
                    "symptom": "no_observability",
                    "topic": "observability",
                    "location": "unknown",
                }
            )
        ]
    )
    tagger = AgentwareTagger(backend)
    out = tagger.tag([_item()])
    assert backend.calls == 1
    result = out["i1"]
    assert result.evidence_type == "firsthand_incident"
    assert result.rollout_stage == "production"
    assert result.tagged_by == "llm"


def test_agentware_tagger_falls_back_on_invalid_json():
    backend = FakeBackend(["this is not json at all"])
    tagger = AgentwareTagger(backend)
    out = tagger.tag([_item()])
    # fallback to rules — pipeline never blocks on a bad model response
    assert out["i1"].tagged_by == "rules"


def test_agentware_tagger_falls_back_on_schema_violation():
    backend = FakeBackend([json.dumps({"evidence_type": "bogus"})])
    tagger = AgentwareTagger(backend)
    out = tagger.tag([_item()])
    assert out["i1"].tagged_by == "rules"


def test_agentware_tagger_falls_back_on_backend_error():
    backend = FakeBackend([RuntimeError("model server down")])
    tagger = AgentwareTagger(backend)
    out = tagger.tag([_item()])
    assert out["i1"].tagged_by == "rules"


def test_rules_tagger_interface_parity():
    """Both taggers return the same shape for the same input."""
    items = [_item("a"), _item("b")]
    r1 = RulesTagger().tag(items)
    backend = FakeBackend([json.dumps({"evidence_type": "other"}), json.dumps({"evidence_type": "other"})])
    r2 = AgentwareTagger(backend).tag(items)
    assert set(r1.keys()) == set(r2.keys()) == {"a", "b"}
    for key in r1:
        assert set(vars(r1[key])) == set(vars(r2[key]))
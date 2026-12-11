"""Tagging for the HAI-1297 research pipeline.

Two implementations behind one Tagger interface:

- RulesTagger: deterministic keyword/regex tagging. Works with --no-llm.
- AgentwareTagger: the LLM path. The model call goes through
  haikeilabs.agentware (audit + response validation of the tag JSON), the
  same way pb wires monitor.py. Model output is validated against a strict
  schema; anything invalid falls back to rules.

Values stored are paraphrases or local review tags, not raw copied comments
(unless --keep-quotes, handled at export time). Author names are never read.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

logger = logging.getLogger(__name__)

EVIDENCE_TYPES = (
    "firsthand_incident",
    "retelling",
    "advice",
    "vendor_promotion",
    "other",
)

ROLLOUT_STAGES = (
    "exploring",
    "prototyping",
    "piloting",
    "production",
    "rolled_back",
    "blocked",
    "unknown",
)

LOCATIONS = ("london", "uk_other", "europe_other", "us", "unknown")

# ---- rules -----------------------------------------------------------------

_EVIDENCE_PATTERNS: list[tuple[str, str]] = [
    ("vendor_promotion", r"(?i)\b(free tier|try it free|our saas|we built .*dashboard|sign up|promo|discount|launching today)\b"),
    ("retelling", r"(?i)\b(saw someone (say|post)|someone said|heard that|i read (that|a post)|apparently|a thread i saw|someone else's)\b"),
    ("advice", r"(?i)\b(you should|try adding|just use|i recommend|what worked for me is|the fix was to)\b"),
]

_INCIDENT_PATTERNS: list[str] = [
    r"(?i)\b(keeps failing|wrong tool|sent (it |them )?twice|duplicate|won't stop|loop(ed)? forever|retr(y|ies) forever|crashed|broke (prod|production)|pulled it from prod|rolled back|rebooted the wrong|unexpected cost|bill(ed)? .*\$)\b",
    r"(?i)\b(our agent|my agent|we had an incident|it did the wrong thing|human handoff failed)\b",
]

_ROLLOUT_PATTERNS: list[tuple[str, str]] = [
    ("rolled_back", r"(?i)\b(pulled it from prod|rolled (it |this )?back|took it down|removed from production|killed the project)\b"),
    ("blocked", r"(?i)\b(can't roll out|cannot roll out|blocked (the )?rollout|stuck in review|never shipped|legal said no|security said no)\b"),
    ("production", r"(?i)\b(in prod(uction)?\b|running in production|live for (our|the) team|serving real users)\b"),
    ("piloting", r"(?i)\b(piloting|pilot(ing)? (phase|program)|trial(ing)? (it )?(with|on)|beta test)\b"),
    ("prototyping", r"(?i)\b(prototyp(e|ing)|proof of concept|\bpoc\b|hack(ed)? together|weekend project)\b"),
    ("exploring", r"(?i)\b(explor(e|ing)|evaluating|looking at|considering|researching)\b"),
]

_SYMPTOM_PATTERNS: list[tuple[str, str]] = [
    ("wrong_tool_selection", r"(?i)\b(wrong tool|picked the wrong|chose the wrong|calls the wrong)\b"),
    ("infinite_loop", r"(?i)\b(keeps (retrying|looping)|retr(y|ies) forever|loop(ed)? forever|won't stop|stuck in a loop)\b"),
    ("duplicate_output", r"(?i)\b(sent twice|sent .*(twice|duplicate)|duplicate (alert|message|notification)|double-send)\b"),
    ("no_observability", r"(?i)\b(no trace|can't figure out what happened|no idea why|opaque|black box|no logs)\b"),
    ("cost_runaway", r"(?i)\b(unexpected cost|bill(ed)? .*\$|token (spend|cost)|runaway cost|surprise bill)\b"),
    ("permission_failure", r"(?i)\b(permissions?|auth(z|oriz)ation|access denied|403|scope)\b"),
    ("handoff_failure", r"(?i)\b(human handoff|hand(off|ing) to (a )?(human|person)|escalat(e|ion) failed)\b"),
]

_WORKFLOW_PATTERNS: list[tuple[str, str]] = [
    ("support_agent", r"(?i)\b(support (agent|bot|ticket)|customer (service|support))\b"),
    ("devops_automation", r"(?i)\b(sysadmin|devops|runbook|server|infra( structure)?|reboot|deployment automation)\b"),
    ("data_pipeline", r"(?i)\b(pipeline|etl|ingest|data (job|workflow))\b"),
    ("notification_bot", r"(?i)\b(alert|notification|digest|slack bot|discord bot)\b"),
]

_TOPIC_PATTERNS: list[tuple[str, str]] = [
    ("observability", r"(?i)\b(trace|tracing|observability|logs?|monitoring|langsmith|langfuse)\b"),
    ("cost", r"(?i)\b(cost|price|billing|tokens? per|spend)\b"),
    ("permissions", r"(?i)\b(permission|auth|access control|api key|credentials?)\b"),
    ("reliability", r"(?i)\b(fail(ure|ing)?|crash|error|retry|loop)\b"),
    ("rollout", r"(?i)\b(roll ?out|deploy|ship|pilot|production)\b"),
]

_LOCATION_PATTERNS: list[tuple[str, str]] = [
    ("london", r"(?i)\b(london)\b"),
    ("uk_other", r"(?i)\b(england|scotland|wales|manchester|birmingham|edinburgh|leeds|bristol|\buk\b|united kingdom)\b"),
    ("europe_other", r"(?i)\b(europe|germany|france|netherlands|spain|italy|poland|sweden|berlin|paris|amsterdam)\b"),
    ("us", r"(?i)\b(united states|\bus\b|america|california|new york|texas|seattle|austin)\b"),
]

# Phrases from the spec that signal an agent-behavior failure report.
_SPEC_PHRASES = [
    "my agent keeps failing",
    "wrong tool",
    "sent twice",
    "won't stop",
    "human handoff",
    "can't figure out what happened",
    "trace",
    "unexpected cost",
    "permissions",
    "can't roll out",
]


@dataclass
class TagResult:
    """Tags for one evidence item. All values are paraphrases or local tags."""

    workflow: str = "unknown"
    rollout_stage: str = "unknown"
    symptom: str = ""
    operational_impact: str = ""
    workaround: str = ""
    topic: str = ""
    evidence_type: str = "other"
    location: str = "unknown"
    tagged_by: str = "rules"


def _first_match(patterns: list[tuple[str, str]], text: str) -> str:
    for tag, pattern in patterns:
        if re.search(pattern, text):
            return tag
    return ""


def classify_evidence_type(text: str) -> str:
    """Rules-based evidence_type classification."""
    t = _first_match(_EVIDENCE_PATTERNS, text)
    if t:
        return t
    for pattern in _INCIDENT_PATTERNS:
        if re.search(pattern, text):
            return "firsthand_incident"
    return "other"


def rules_tag(text: str) -> TagResult:
    """Deterministic tagging from a post/comment body."""
    result = TagResult(tagged_by="rules")
    result.evidence_type = classify_evidence_type(text)
    result.rollout_stage = _first_match(_ROLLOUT_PATTERNS, text) or "unknown"
    result.symptom = _first_match(_SYMPTOM_PATTERNS, text)
    result.workflow = _first_match(_WORKFLOW_PATTERNS, text) or "unknown"
    result.topic = _first_match(_TOPIC_PATTERNS, text)
    # location only when explicitly stated and relevant
    result.location = _first_match(_LOCATION_PATTERNS, text) or "unknown"
    return result


# ---- Tagger interface -------------------------------------------------------


@dataclass
class EvidenceItem:
    """One item to tag: a thread body or a comment body with context."""

    incident_id: str
    thread_id: str
    comment_id: str | None
    text: str
    search_term: str = ""
    subreddit: str = ""


class Tagger(Protocol):
    """Tagging seam: rules-only and governed-LLM plug in the same way."""

    def tag(self, items: list[EvidenceItem]) -> dict[str, TagResult]:
        """Return incident_id -> TagResult for every item."""
        ...


class RulesTagger:
    """Deterministic tagging; used with --no-llm and as LLM fallback."""

    def tag(self, items: list[EvidenceItem]) -> dict[str, TagResult]:
        return {item.incident_id: rules_tag(item.text) for item in items}


# ---- governed LLM tagger ----------------------------------------------------

TAG_TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "evidence_type": {"type": "string", "enum": list(EVIDENCE_TYPES)},
        "workflow": {"type": "string"},
        "rollout_stage": {"type": "string", "enum": list(ROLLOUT_STAGES)},
        "symptom": {"type": "string"},
        "operational_impact": {"type": "string"},
        "workaround": {"type": "string"},
        "topic": {"type": "string"},
        "location": {"type": "string", "enum": list(LOCATIONS)},
    },
    "required": ["evidence_type"],
}

_SYSTEM_PROMPT = (
    "You tag Reddit posts about AI agent failures for a research study. "
    "Read the post and reply with ONLY a JSON object tagging it. Fields: "
    "evidence_type (one of firsthand_incident, retelling, advice, "
    "vendor_promotion, other), workflow, rollout_stage (exploring, "
    "prototyping, piloting, production, rolled_back, blocked, unknown), "
    "symptom, operational_impact, workaround, topic, location (london, "
    "uk_other, europe_other, us, unknown — only when explicitly stated). "
    "Write short paraphrases, never copy the post text. Never include or "
    "infer usernames or author identities."
)


class TagSchemaError(Exception):
    """Raised when model output fails schema validation."""


def validate_tag_payload(payload: Any) -> dict[str, str]:
    """Validate a tag JSON payload against the strict schema. Fails closed."""
    if not isinstance(payload, dict):
        raise TagSchemaError("tag payload is not a JSON object")
    out: dict[str, str] = {}
    etype = payload.get("evidence_type")
    if etype not in EVIDENCE_TYPES:
        raise TagSchemaError(f"invalid evidence_type: {etype!r}")
    out["evidence_type"] = etype
    stage = payload.get("rollout_stage", "unknown")
    if stage not in ROLLOUT_STAGES:
        raise TagSchemaError(f"invalid rollout_stage: {stage!r}")
    out["rollout_stage"] = stage
    loc = payload.get("location", "unknown")
    if loc not in LOCATIONS:
        raise TagSchemaError(f"invalid location: {loc!r}")
    out["location"] = loc
    for key in ("workflow", "symptom", "operational_impact", "workaround", "topic"):
        value = payload.get(key, "")
        if not isinstance(value, str):
            raise TagSchemaError(f"{key} is not a string")
        out[key] = value.strip()[:200]
    return out


def _extract_json(text: str) -> dict[str, Any]:
    """Pull the first JSON object out of a model response."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise TagSchemaError("no JSON object in model response")
    try:
        return json.loads(match.group(0))
    except ValueError as e:
        raise TagSchemaError(f"model response is not valid JSON: {e}") from e


_ERROR_DETAIL_MAX = 300
_ECHO_WINDOW = 24


def _server_error_message(response: Any) -> str:
    """The error message an OpenAI-compatible server put in its body."""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - not JSON: use the raw text
        return response.text or ""
    error = body.get("error", body) if isinstance(body, dict) else body
    if isinstance(error, dict):
        return str(error.get("message") or error)
    return str(error)


def _echoes(detail: str, text: str) -> bool:
    """True if ``detail`` repeats any _ECHO_WINDOW-char run of the input text."""
    return any(
        detail[i : i + _ECHO_WINDOW] in text
        for i in range(len(detail) - _ECHO_WINDOW + 1)
    )


def describe_llm_error(exc: BaseException, text: str = "") -> str:
    """A log-safe description of a failed tagging call.

    For HTTP errors it includes the status and the server's error message,
    so the log says why the server refused (e.g. a 400). The message is
    truncated, and omitted entirely if it echoes the post text: Reddit
    content never goes to the log.
    """
    import httpx

    if isinstance(exc, httpx.HTTPStatusError):
        detail = " ".join(_server_error_message(exc.response).split())[:_ERROR_DETAIL_MAX]
        if text and _echoes(detail, text):
            detail = "[server message omitted: it echoes the post text]"
        return f"HTTP {exc.response.status_code}: {detail or '(empty body)'}"
    if isinstance(exc, httpx.TimeoutException):
        return f"timed out ({type(exc).__name__}); raise llm_timeout_seconds / --llm-timeout"
    message = " ".join(str(exc).split())[:_ERROR_DETAIL_MAX]
    if text and _echoes(message, text):
        message = "[message omitted: it echoes the post text]"
    return f"{type(exc).__name__}: {message}"


# The Kei tool a tagging call is authorized as: it is an LLM classification
# call, the same registered tool as the monitor's (core.kei.manifest).
GOVERNED_TOOL_NAME = "llm.classify"


class AgentwareTagger:
    """LLM tagging routed through haikeilabs.agentware.

    The model call is wrapped in AuditedToolClient.Execute so every tagging
    call is policy-evaluated and audited; the response is validated with
    ResponseValidator-style schema checks before use. Invalid or failed
    output falls back to RulesTagger — tagging never blocks the pipeline.
    """

    def __init__(
        self,
        backend: Any,
        evaluator: Any | None = None,
        auditor: Any | None = None,
        fallback: Tagger | None = None,
        source: str = "redditwatch-research",
    ) -> None:
        from haikeilabs.agentware.llm.request import Message, Role

        self._backend = backend
        self._fallback = fallback or RulesTagger()
        self._Message = Message
        self._Role = Role

        from haikeilabs.agentware.middleware.tool_client import AuditedToolClient

        from core.kei.policy import load_policy_evaluator, service_principal_name

        # kei-proxy decides every tagging call (fail-closed): no evaluator given
        # means the kei-proxy evaluator, never AuditedToolClient's allow-all default.
        if evaluator is None:
            evaluator = load_policy_evaluator()
        self._subject = service_principal_name()
        self._client = AuditedToolClient(source=source, evaluator=evaluator, auditor=auditor)

    def _call_model(self, item: EvidenceItem) -> str:
        """One governed model call via AuditedToolClient.Execute."""
        from haikeilabs.agentware.llm.request import ToolDefinition

        messages = [
            self._Message(role=self._Role.SYSTEM, content=_SYSTEM_PROMPT),
            self._Message(
                role=self._Role.USER,
                content=f"Tag this Reddit post (search term: {item.search_term!r}):\n\n{item.text[:4000]}",
            ),
        ]

        def _complete(**_kwargs: Any) -> str:
            response = self._backend.complete(
                messages,
                tools=[
                    ToolDefinition(
                        name="tag_evidence",
                        description="Tag one Reddit evidence item.",
                        input_schema=TAG_TOOL_SCHEMA,
                    )
                ],
            )
            if response.tool_calls:
                # native tool call: arguments are the tag JSON
                return json.dumps(response.tool_calls[0].arguments)
            return response.content

        result = self._run_sync(
            self._client.Execute(
                tool_name=GOVERNED_TOOL_NAME,
                tool_args={"text": item.text[:4000]},
                user_id=self._subject,
                channel_id=item.incident_id,
                guild_id=None,
                func=_complete,
            )
        )
        return result if isinstance(result, str) else str(result)

    @staticmethod
    def _run_sync(coro: Any) -> Any:
        """Execute an agentware coroutine synchronously."""
        import asyncio

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            return asyncio.run(coro)
        # inside a running loop (e.g. pytest-asyncio): run in a thread
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()

    def tag(self, items: list[EvidenceItem]) -> dict[str, TagResult]:
        out: dict[str, TagResult] = {}
        for item in items:
            try:
                raw = self._call_model(item)
                payload = validate_tag_payload(_extract_json(raw))
                result = TagResult(
                    workflow=payload.get("workflow") or "unknown",
                    rollout_stage=payload["rollout_stage"],
                    symptom=payload.get("symptom", ""),
                    operational_impact=payload.get("operational_impact", ""),
                    workaround=payload.get("workaround", ""),
                    topic=payload.get("topic", ""),
                    evidence_type=payload["evidence_type"],
                    location=payload["location"],
                    tagged_by="llm",
                )
            except (TagSchemaError, Exception) as e:  # noqa: BLE001
                logger.warning(
                    "LLM tagging failed for %s (%s); falling back to rules",
                    item.incident_id,
                    describe_llm_error(e, item.text),
                )
                result = self._fallback.tag([item])[item.incident_id]
            out[item.incident_id] = result
        return out


# ---- incident linking -------------------------------------------------------

def link_incidents(
    items: list[EvidenceItem],
    tags: dict[str, TagResult],
) -> dict[str, str]:
    """Map each item to its incident_id.

    One incident counted once: a retelling or a follow-up reply on the same
    incident links to the originating thread's incident instead of adding a
    new one. The origin is the thread body; replies inherit the thread's
    incident id (parent_id already carries the chain).
    """
    mapping: dict[str, str] = {}
    for item in items:
        if item.comment_id is None:
            mapping[item.incident_id] = item.incident_id  # thread origin
        else:
            mapping[item.incident_id] = f"thread-{item.thread_id}"
    return mapping
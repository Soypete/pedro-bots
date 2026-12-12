"""kei-proxy decides every pedro-bots tool call (core.kei.policy), fail-closed.

Uses fake authorize clients: no kei-proxy, no network, no credentials.
"""

import json
from unittest.mock import MagicMock

import pytest
from haikeilabs.agentware.middleware import Action, AuditFilter, CallerContext

from core.kei.policy import (
    DEV_ALLOW_ALL,
    POLICY_MODE_ENV,
    DEFAULT_SERVICE_PRINCIPAL,
    SERVICE_PRINCIPAL_ENV,
    SOCKET_PATH_ENV,
    DevAllowAllEvaluator,
    KeiNotConfiguredError,
    load_policy_evaluator,
    service_caller,
)

SUBJECT = "pedro-bots-test"
ENV = {SERVICE_PRINCIPAL_ENV: SUBJECT}


class FakeAuthorizeClient:
    """Records calls; answers with ``decision`` or raises ``error``."""

    def __init__(self, decision="allow", error: Exception | None = None):
        self.decision = decision
        self.error = error
        self.calls = []

    def authorize(self, user_id, tool, action, resource, **kwargs):
        self.calls.append(
            {"user_id": user_id, "tool": tool, "action": action, "resource": resource}
        )
        if self.error is not None:
            raise self.error
        return {"decision": self.decision, "reason": "fake"}


def _caller():
    return service_caller("test", source="pytest", env=ENV)


@pytest.fixture
def kei_mode(monkeypatch):
    """Undo the suite's dev escape hatch for these tests."""
    monkeypatch.delenv(POLICY_MODE_ENV, raising=False)
    monkeypatch.delenv(SOCKET_PATH_ENV, raising=False)
    monkeypatch.setenv(SERVICE_PRINCIPAL_ENV, SUBJECT)


# --- configuration: fail closed --------------------------------------------


def test_not_configured_refuses():
    with pytest.raises(KeiNotConfiguredError, match=SOCKET_PATH_ENV) as exc:
        load_policy_evaluator(env=ENV)
    assert "kei-proxy" in str(exc.value)


def test_old_subject_env_not_required():
    """Only the socket is required: no PEDRO_BOTS_KEI_SUBJECT / _SOURCE."""
    ev = load_policy_evaluator(env={SOCKET_PATH_ENV: "/tmp/nope.sock"})
    assert type(ev._client).__name__ == "KeiProxySocketAuthorizationClient"


def test_service_principal_defaults_to_pedro_bots():
    from haikeilabs.agentware.kei import KeiProxyServicePrincipalIdentity

    ev = load_policy_evaluator(env={SOCKET_PATH_ENV: "/tmp/nope.sock"})
    assert ev._client._identity("") == KeiProxyServicePrincipalIdentity(
        name=DEFAULT_SERVICE_PRINCIPAL
    )
    caller = service_caller("t", source="pytest", env={})
    assert caller.user_id == caller.invoking_subject == "pedro-bots"


def test_service_principal_is_explicit_not_from_agentware_env():
    """PEDRO_BOTS_KEI_SERVICE_PRINCIPAL wins over agentware's own variable."""
    from haikeilabs.agentware.kei import KeiProxyServicePrincipalIdentity

    ev = load_policy_evaluator(
        env={
            SOCKET_PATH_ENV: "/tmp/nope.sock",
            SERVICE_PRINCIPAL_ENV: SUBJECT,
            "KEI_SERVICE_PRINCIPAL_NAME": "someone-else",
        }
    )
    # Every call runs as the principal, whatever user_id the caller carries.
    assert ev._client._identity("any-user") == KeiProxyServicePrincipalIdentity(name=SUBJECT)


def test_agentware_without_service_principals_refuses(monkeypatch):
    import haikeilabs.agentware.kei as kei_pkg

    monkeypatch.delattr(kei_pkg, "KeiProxyServicePrincipalIdentity")
    with pytest.raises(KeiNotConfiguredError, match="#410"):
        load_policy_evaluator(env={SOCKET_PATH_ENV: "/tmp/nope.sock"})


def test_unknown_policy_mode_refuses():
    with pytest.raises(KeiNotConfiguredError, match=POLICY_MODE_ENV):
        load_policy_evaluator(env={POLICY_MODE_ENV: "allow-all", **ENV})


def test_dev_escape_hatch_is_explicit():
    ev = load_policy_evaluator(env={POLICY_MODE_ENV: DEV_ALLOW_ALL})
    assert isinstance(ev, DevAllowAllEvaluator)
    assert ev.evaluate("anything", {}, CallerContext()).action == Action.ALLOW


def test_configured_socket_builds_socket_client():
    from haikeilabs.agentware.kei import KeiProxyEvaluator, KeiProxyServicePrincipalIdentity

    ev = load_policy_evaluator(env={SOCKET_PATH_ENV: "/tmp/nope.sock", **ENV})
    assert isinstance(ev, KeiProxyEvaluator)
    assert type(ev._client).__name__ == "KeiProxySocketAuthorizationClient"
    assert ev._client._identity("") == KeiProxyServicePrincipalIdentity(name=SUBJECT)


# --- decisions ---------------------------------------------------------------


def test_allow():
    client = FakeAuthorizeClient("allow")
    ev = load_policy_evaluator(env=ENV, client=client)
    decision = ev.evaluate("llm.classify", {"text": "x"}, _caller())
    assert decision.action == Action.ALLOW
    assert client.calls == [
        {"user_id": SUBJECT, "tool": "llm.classify", "action": "read", "resource": "llm.classify"}
    ]


def test_write_tool_authorized_as_write():
    client = FakeAuthorizeClient("allow")
    ev = load_policy_evaluator(env=ENV, client=client)
    ev.evaluate("research.record_evidence", {}, _caller())
    assert client.calls[0]["action"] == "write"


def test_deny():
    ev = load_policy_evaluator(env=ENV, client=FakeAuthorizeClient("deny"))
    assert ev.evaluate("llm.classify", {}, _caller()).action == Action.DENY


def test_unknown_decision_denies():
    ev = load_policy_evaluator(env=ENV, client=FakeAuthorizeClient("maybe"))
    assert ev.evaluate("llm.classify", {}, _caller()).action == Action.DENY


def test_kei_unreachable_denies():
    ev = load_policy_evaluator(
        env=ENV, client=FakeAuthorizeClient(error=ConnectionRefusedError("socket down"))
    )
    assert ev.evaluate("llm.classify", {}, _caller()).action == Action.DENY


def test_real_socket_client_unreachable_denies(tmp_path):
    env = {
        SOCKET_PATH_ENV: str(tmp_path / "missing.sock"),
        "KEI_RUNTIME_TOKEN": "not-a-real-token",
        **ENV,
    }
    ev = load_policy_evaluator(env=env)
    decision = ev.evaluate("llm.classify", {}, _caller())
    assert decision.action == Action.DENY
    assert "not-a-real-token" not in decision.reason


def test_unregistered_tool_denied_without_asking_kei():
    client = FakeAuthorizeClient("allow")
    ev = load_policy_evaluator(env=ENV, client=client)
    decision = ev.evaluate("not_a_tool", {}, _caller())
    assert decision.action == Action.DENY
    assert decision.reason_code == "tool_not_registered"
    assert client.calls == []


# --- every call site goes through the evaluator ------------------------------


def test_middleware_refuses_without_kei(kei_mode):
    from core.middleware_config import build_classify_middleware

    with pytest.raises(KeiNotConfiguredError):
        build_classify_middleware(MagicMock())


@pytest.mark.parametrize("decision, runs", [("allow", True), ("deny", False)])
def test_monitor_classify_goes_through_kei(kei_mode, decision, runs):
    from core.middleware_config import build_classify_middleware, classify_caller

    llm = MagicMock()
    llm.invoke.return_value = MagicMock(content="{}")
    client = FakeAuthorizeClient(decision)
    mw, auditor = build_classify_middleware(
        llm, evaluator=load_policy_evaluator(client=client)
    )
    _, success, _ = mw.execute("llm.classify", {"messages": []}, classify_caller())
    assert success is runs
    assert llm.invoke.called is runs
    assert client.calls[0]["tool"] == "llm.classify"
    assert client.calls[0]["user_id"] == SUBJECT
    assert len(auditor.query(AuditFilter())) == 1


@pytest.mark.parametrize(
    "client, ran",
    [
        (FakeAuthorizeClient("allow"), True),
        (FakeAuthorizeClient("deny"), False),
        (FakeAuthorizeClient(error=TimeoutError("kei-proxy timeout")), False),
    ],
)
def test_research_tools_go_through_kei(kei_mode, tmp_path, client, ran):
    from core.middleware_config import govern_tools
    from research.collector import Budget
    from research.store import Store
    from research.tools import ResearchSession, build_research_tools

    store = Store(str(tmp_path / "r.duckdb"))
    session = ResearchSession(
        store=store, budget=Budget(max_requests=5), client=MagicMock(), run_id="t"
    )
    tools, auditor = govern_tools(
        build_research_tools(session), evaluator=load_policy_evaluator(client=client)
    )
    coverage = next(t for t in tools if t.name == "research.coverage")
    result = coverage.invoke({})
    if ran:
        assert result["status"] == "ok"
    else:
        assert isinstance(result, str) and result.startswith("Policy denied")
    assert client.calls[0]["tool"] == "research.coverage"
    assert [e.tool_name for e in auditor.query(AuditFilter())] == ["research.coverage"]
    store.close()


def test_research_tagger_refuses_without_kei(kei_mode):
    from research.tagger import AgentwareTagger

    with pytest.raises(KeiNotConfiguredError):
        AgentwareTagger(MagicMock())


@pytest.mark.parametrize("decision, model_called", [("allow", True), ("deny", False)])
def test_research_tagger_goes_through_kei(kei_mode, decision, model_called):
    from research.tagger import AgentwareTagger, EvidenceItem

    backend = MagicMock()
    backend.complete.return_value = MagicMock(
        tool_calls=[],
        content=json.dumps(
            {"rollout_stage": "unknown", "evidence_type": "other", "location": "unknown"}
        ),
    )
    client = FakeAuthorizeClient(decision)
    tagger = AgentwareTagger(backend, evaluator=load_policy_evaluator(client=client))
    item = EvidenceItem(incident_id="i1", thread_id="t1", comment_id=None, text="agent failed", search_term="q")
    tags = tagger.tag([item])
    assert "i1" in tags  # a denied call falls back to the local rules tagger
    assert backend.complete.called is model_called
    assert client.calls[0] == {
        "user_id": SUBJECT,
        "tool": "llm.classify",
        "action": "read",
        "resource": "llm.classify",
    }

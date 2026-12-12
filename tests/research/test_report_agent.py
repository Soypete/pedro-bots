"""The governed report agent, end to end with a scripted model.

Offline only: the synthetic fixture DB, no LLM, no kei-proxy.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import pytest
from haikeilabs.agentware.middleware import AuditFilter, InMemoryAuditor
from haikeilabs.agentware.middleware.types import Action, Decision
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage

import research.report_agent as report_agent
from core.kei.manifest import ManifestRegistry
from core.kei.policy import (
    POLICY_MODE_ENV,
    SOCKET_PATH_ENV,
    KeiNotConfiguredError,
    load_policy_evaluator,
)
from research.config import ResearchConfig
from research.pipeline import run_pipeline
from research.report_agent import ReportError, build_report_agent, run_report
from research.report_tools import ReportData

REPORT = "# Agent failures\n\nthread-t100 was rolled back."
COUNT_SQL = "SELECT rollout_stage, count(*) FROM incidents GROUP BY 1"


class ScriptedModel(GenericFakeChatModel):
    """Replays turns and records the tools it was offered and the messages it saw."""

    offered: list[set[str]] = []
    seen: list[list[Any]] = []

    def __init__(self, *turns: AIMessage) -> None:
        super().__init__(messages=iter(turns))
        self.offered, self.seen = [], []

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedModel:
        self.offered.append({t["name"] if isinstance(t, dict) else t.name for t in tools})
        return self

    def _generate(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
        self.seen.append(list(messages))
        return super()._generate(messages, *args, **kwargs)

    def tool_messages(self) -> dict[str, ToolMessage]:
        """Tool results by call id, as the model saw them on its last turn."""
        return {m.tool_call_id: m for m in self.seen[-1] if isinstance(m, ToolMessage)}


class RecordingEvaluator:
    """Allows every tool but ``deny``; records what it was asked."""

    def __init__(self, *deny: str) -> None:
        self._deny = deny
        self.calls: list[str] = []
        self.subjects: set[str] = set()

    def evaluate(self, tool_name: str, args: dict[str, Any], caller: Any) -> Decision:
        self.calls.append(tool_name)
        self.subjects.add(caller.invoking_subject)
        if tool_name in self._deny:
            return Decision(action=Action.DENY, reason_code="not_permitted")
        return Decision(action=Action.ALLOW)


def _call(call_id: str, name: str, **args: Any) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


PLAN = _call("plan", "write_todos", todos=[{"content": "Count stages", "status": "in_progress"}])
SUMMARY = _call("summary", "research.summary")
QUERY = _call("query", "research.query", sql=COUNT_SQL)
WRITE = _call("write", "write_file", file_path="/report.md", content=REPORT)
DONE = AIMessage(content="The report is ready.")


@pytest.fixture()
def config(tmp_path: Path) -> ResearchConfig:
    cfg = ResearchConfig.load()
    run_pipeline(cfg, db_path=tmp_path / "research.duckdb", export_dir=tmp_path / "out")
    return cfg


@pytest.fixture()
def auditors(monkeypatch) -> list[InMemoryAuditor]:
    """The auditors run_report creates."""
    made: list[InMemoryAuditor] = []

    def make() -> InMemoryAuditor:
        made.append(InMemoryAuditor())
        return made[-1]

    monkeypatch.setattr(report_agent, "InMemoryAuditor", make)
    return made


def test_run_writes_the_report_and_audits_every_tool_call(config, auditors):
    evaluator = RecordingEvaluator()
    main = ScriptedModel(
        PLAN,
        SUMMARY,
        _call("task", "task", description="Study loops", subagent_type="general-purpose"),
        WRITE,
        _call("edit", "edit_file", file_path="/report.md", old_string="rolled", new_string="pulled"),
        DONE,
    )
    analyst = ScriptedModel(QUERY, AIMessage(content="One incident: thread-t100."))

    result = run_report(config, model=main, subagent_model=analyst, evaluator=evaluator)

    assert result.path.parent == Path(config.export_dir) / "reports"
    text = result.path.read_text()
    assert "thread-t100 was pulled back." in text
    assert "offline data" in text
    assert "not representative" in text

    expected = [
        "deepagents.write_todos",
        "research.summary",
        "deepagents.task",
        "research.query",
        "deepagents.write_file",
        "deepagents.edit_file",
    ]
    (auditor,) = auditors
    records = auditor.query(AuditFilter())
    assert [r.tool_name for r in records] == evaluator.calls == expected
    assert evaluator.subjects == {"pedro-bots"}
    assert {r.tool_name: r.delegation_depth for r in records}["research.query"] == 1
    assert REPORT not in str([r.args for r in records])  # payloads are hashed
    assert (result.tool_calls, result.denied) == (6, {})
    # kei-proxy only decides on registered tools
    assert set(expected) <= set(ManifestRegistry().names())


def test_neither_agent_is_offered_execute_or_delete(config):
    main = ScriptedModel(
        SUMMARY,
        _call("task", "task", description="Study loops", subagent_type="general-purpose"),
        WRITE,
        DONE,
    )
    analyst = ScriptedModel(AIMessage(content="Nothing."))
    with ReportData(config.db_path) as data:
        agent = build_report_agent(
            data,
            main,
            evaluator=RecordingEvaluator(),
            auditor=InMemoryAuditor(),
            session_id="s1",
            subagent_model=analyst,
        )
        agent.invoke({"messages": [("user", "go")]})
        registered = set(agent.nodes["tools"].bound.tools_by_name)

    research = {"research.summary", "research.query"}
    files = {"ls", "read_file", "write_file", "edit_file", "glob", "grep"}
    assert registered == research | files | {"write_todos", "task"}
    assert main.offered and all(o == registered for o in main.offered)
    assert analyst.offered and all(o == research | {"read_file"} for o in analyst.offered)


def test_a_denied_query_is_a_tool_error_and_the_run_goes_on(config, auditors):
    main = ScriptedModel(SUMMARY, QUERY, WRITE, DONE)
    result = run_report(config, model=main, evaluator=RecordingEvaluator("research.query"))

    denied = main.tool_messages()["query"]
    assert denied.status == "error"
    assert "denied by policy (not_permitted)" in denied.content
    assert result.denied == {"research.query": 1}
    assert result.path.exists()


def test_a_rejected_query_is_a_tool_error_the_model_can_fix(config):
    bad = _call("bad", "research.query", sql="SELECT body FROM comments")
    main = ScriptedModel(SUMMARY, bad, QUERY, WRITE, DONE)
    run_report(config, model=main, evaluator=RecordingEvaluator())

    messages = main.tool_messages()
    assert messages["bad"].status == "error"
    assert "'comments' is not allowed" in messages["bad"].content
    assert messages["query"].status == "success"


def test_no_report_before_the_data_was_read(config):
    early = _call("early", "write_file", file_path="/report.md", content="made up")
    main = ScriptedModel(early, SUMMARY, WRITE, DONE)
    result = run_report(config, model=main, evaluator=RecordingEvaluator())
    assert main.tool_messages()["early"].status == "error"
    assert "made up" not in result.path.read_text()


def test_denied_data_means_no_report(config):
    main = ScriptedModel(SUMMARY, DONE, DONE, DONE)
    with pytest.raises(ReportError, match="policy denied: research.summary"):
        run_report(config, model=main, evaluator=RecordingEvaluator("research.summary"))
    assert not (Path(config.export_dir) / "reports").exists()


def test_a_draft_at_another_path_is_not_a_report(config):
    other = _call("write", "write_file", file_path="/notes.md", content="x")
    with pytest.raises(ReportError, match="wrote no /report.md"):
        run_report(
            config, model=ScriptedModel(SUMMARY, other, DONE), evaluator=RecordingEvaluator()
        )


def test_focus_reaches_the_agent(config, tmp_path):
    main = ScriptedModel(SUMMARY, WRITE, DONE)
    result = run_report(
        config,
        model=main,
        evaluator=RecordingEvaluator(),
        focus="runaway cost",
        out_dir=tmp_path / "elsewhere",
    )
    assert "Focus on: runaway cost" in str(main.seen[0])
    assert result.path.parent == tmp_path / "elsewhere"


class AllowingClient:
    """A kei-proxy authorize client that allows everything."""

    def __init__(self) -> None:
        self.tools: list[tuple[str, str]] = []

    def authorize(self, user_id: str, tool: str, action: str, resource: str, **kw: Any) -> dict:
        self.tools.append((tool, action))
        return {"decision": "allow"}


def test_parallel_subagents_through_the_kei_evaluator(config, auditors):
    """The real evaluator and manifest registry; only kei-proxy's answer is faked."""
    client = AllowingClient()
    evaluator = load_policy_evaluator(env={POLICY_MODE_ENV: "kei"}, client=client)
    tasks = [
        {
            "name": "task",
            "args": {"description": theme, "subagent_type": "general-purpose"},
            "id": theme,
        }
        for theme in ("loops", "cost")
    ]
    main = ScriptedModel(SUMMARY, AIMessage(content="", tool_calls=tasks), WRITE, DONE)
    finding = AIMessage(content="One incident.")
    analyst = ScriptedModel(QUERY, QUERY, finding, finding)

    result = run_report(config, model=main, subagent_model=analyst, evaluator=evaluator)

    assert (result.tool_calls, result.denied) == (6, {})
    assert sorted(client.tools) == [
        ("deepagents.task", "write"),
        ("deepagents.task", "write"),
        ("deepagents.write_file", "write"),
        ("research.query", "read"),
        ("research.query", "read"),
        ("research.summary", "read"),
    ]


# ---- refusals before the model is called ------------------------------------------


def test_unconfigured_kei_refuses_to_run(config, monkeypatch):
    monkeypatch.delenv(POLICY_MODE_ENV)
    monkeypatch.delenv(SOCKET_PATH_ENV, raising=False)
    with pytest.raises(KeiNotConfiguredError):
        run_report(config, model=ScriptedModel())


def test_offline_data_is_not_reported_as_live(config):
    config.live, config.offline = True, False
    with pytest.raises(ReportError, match="refusing to report on it as live"):
        run_report(config, model=ScriptedModel(), evaluator=RecordingEvaluator())


def test_empty_db_is_an_error(tmp_path):
    from research.store import Store

    Store(tmp_path / "empty.duckdb").close()
    cfg = ResearchConfig.load()
    cfg.set_path("db_path", str(tmp_path / "empty.duckdb"))
    with pytest.raises(ReportError, match="no incidents"):
        run_report(cfg, model=ScriptedModel(), evaluator=RecordingEvaluator())


def test_model_url_is_required(monkeypatch):
    monkeypatch.delenv("LLAMA_CPP_BASE_URL", raising=False)
    with pytest.raises(ReportError, match="LLAMA_CPP_BASE_URL"):
        report_agent.report_llm()


# ---- CLI ----------------------------------------------------------------------------


def _cli(monkeypatch, *argv: str) -> None:
    import main

    monkeypatch.setattr(sys, "argv", ["main", "research", "report", *argv])
    main.cli()


def test_cli_writes_a_report(config, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(report_agent, "report_llm", lambda: ScriptedModel(SUMMARY, WRITE, DONE))
    out = tmp_path / "reports"
    _cli(monkeypatch, "--offline", "--db", str(config.db_path), "--out-dir", str(out))
    (path,) = out.glob("*.md")
    assert str(path) in capsys.readouterr().out


@pytest.mark.parametrize("flags, mode", [((), "offline"), (("--live",), "live")])
def test_cli_mode_picks_the_db_and_reports_dir(monkeypatch, flags, mode):
    seen: dict[str, Any] = {}

    def fake(config: ResearchConfig, **kwargs: Any) -> Any:
        seen.update(db=config.db_path, export=config.export_dir, **kwargs)
        return argparse.Namespace(path="p", incidents=1, tool_calls=1, denied={})

    monkeypatch.setattr(report_agent, "run_report", fake)
    _cli(monkeypatch, *flags, "--focus", "cost")
    assert seen == {
        "db": f"data/research/{mode}/research.duckdb",
        "export": f"data/research/{mode}",
        "out_dir": None,
        "focus": "cost",
    }


def test_cli_reports_a_missing_db_without_a_traceback(tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="no research DB"):
        _cli(monkeypatch, "--db", str(tmp_path / "absent.duckdb"))

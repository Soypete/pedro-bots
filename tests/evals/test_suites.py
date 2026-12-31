"""Validate eval suite files: schema, tool names, and structure."""

import json
from pathlib import Path

import pytest


def load_suite(path: Path) -> dict:
    """Load a suite JSON file."""
    with open(path) as f:
        return json.load(f)


@pytest.fixture
def suite_files():
    """All suite files in evals/suites/."""
    suites_dir = Path(__file__).parent.parent.parent / "evals" / "suites"
    return list(suites_dir.glob("*.json"))


@pytest.fixture
def monitor_tools():
    """Tool names available to the monitor agent (none — it's a direct LLM call)."""
    return set()


@pytest.fixture
def suggestion_tools():
    """Tool names available to the suggestion agent."""
    return {"get_interesting_posts", "get_trending_subreddits", "send_discord_message"}


@pytest.fixture
def cfp_tools():
    """Tool names available to the CFP watch agent."""
    return {"duckduckgo_search", "fetch_cfp_page", "store_cfp"}


@pytest.fixture
def research_tools():
    """Tool names available to the research report agent."""
    return {"research.summary", "research.query"}


def test_suite_schema_valid(suite_files):
    """Every suite file has the required top-level keys and valid schema."""
    assert len(suite_files) > 0, "No suite files found"

    for path in suite_files:
        suite = load_suite(path)

        assert "schema" in suite, f"{path.name}: missing 'schema'"
        assert suite["schema"] == "agentware.eval-suite.v1", (
            f"{path.name}: wrong schema"
        )

        assert "suite" in suite, f"{path.name}: missing 'suite'"
        assert isinstance(suite["suite"], str), f"{path.name}: 'suite' must be a string"

        assert "kind" in suite, f"{path.name}: missing 'kind'"
        assert suite["kind"] == "agent", f"{path.name}: kind must be 'agent'"

        assert "cases" in suite, f"{path.name}: missing 'cases'"
        assert isinstance(suite["cases"], list), f"{path.name}: 'cases' must be a list"
        assert len(suite["cases"]) > 0, f"{path.name}: no cases defined"


def test_suite_has_system_prompt_or_file(suite_files):
    """Every suite has either system_prompt or system_prompt_file, not both."""
    for path in suite_files:
        suite = load_suite(path)

        has_prompt = "system_prompt" in suite
        has_file = "system_prompt_file" in suite

        assert has_prompt or has_file, (
            f"{path.name}: must have 'system_prompt' or 'system_prompt_file'"
        )
        assert not (has_prompt and has_file), (
            f"{path.name}: cannot have both 'system_prompt' and 'system_prompt_file'"
        )


def test_case_ids_unique(suite_files):
    """Case IDs are unique within each suite."""
    for path in suite_files:
        suite = load_suite(path)

        ids = [case["id"] for case in suite["cases"]]
        assert len(ids) == len(set(ids)), f"{path.name}: duplicate case IDs"


def test_case_ids_format(suite_files):
    """Case IDs match the required pattern."""
    import re

    pattern = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

    for path in suite_files:
        suite = load_suite(path)

        for case in suite["cases"]:
            case_id = case.get("id", "")
            assert pattern.match(case_id), f"{path.name}: invalid case ID '{case_id}'"


def test_monitor_tools_empty(monitor_tools):
    """Monitor agent has no tools (direct LLM call)."""
    assert len(monitor_tools) == 0


def test_suggestion_suite_tools_exist(suggestion_tools, suite_files):
    """Suggestion suite only references tools the agent has."""
    for path in suite_files:
        if "suggestion" not in path.name:
            continue

        suite = load_suite(path)

        # Check tools array
        if "tools" in suite:
            tool_names = {t["function"]["name"] for t in suite["tools"]}
            unknown = tool_names - suggestion_tools
            assert not unknown, f"{path.name}: references unknown tools {unknown}"

        # Check case expectations
        for case in suite["cases"]:
            if "expect" not in case:
                continue
            expect = case["expect"]
            if "tool" in expect and expect["tool"] is not None:
                assert expect["tool"] in suggestion_tools, (
                    f"{path.name}:{case['id']}: expects tool '{expect['tool']}' "
                    f"not in {suggestion_tools}"
                )


def test_cfp_suite_tools_exist(cfp_tools, suite_files):
    """CFP watch suite only references tools the agent has."""
    for path in suite_files:
        if "cfp" not in path.name:
            continue

        suite = load_suite(path)

        # Check tools array
        if "tools" in suite:
            tool_names = {t["function"]["name"] for t in suite["tools"]}
            unknown = tool_names - cfp_tools
            assert not unknown, f"{path.name}: references unknown tools {unknown}"

        # Check case expectations
        for case in suite["cases"]:
            if "expect" not in case:
                continue
            expect = case["expect"]
            if "tool" in expect and expect["tool"] is not None:
                assert expect["tool"] in cfp_tools, (
                    f"{path.name}:{case['id']}: expects tool '{expect['tool']}' "
                    f"not in {cfp_tools}"
                )


def test_research_suite_tools_exist(research_tools, suite_files):
    """Research report suite only references tools the agent has."""
    for path in suite_files:
        if "research" not in path.name:
            continue

        suite = load_suite(path)

        # Check tools array
        if "tools" in suite:
            tool_names = {t["function"]["name"] for t in suite["tools"]}
            unknown = tool_names - research_tools
            assert not unknown, f"{path.name}: references unknown tools {unknown}"

        # Check case expectations
        for case in suite["cases"]:
            if "expect" not in case:
                continue
            expect = case["expect"]
            if "tool" in expect and expect["tool"] is not None:
                assert expect["tool"] in research_tools, (
                    f"{path.name}:{case['id']}: expects tool '{expect['tool']}' "
                    f"not in {research_tools}"
                )


def test_deny_cases_have_allowed_tools(suite_files):
    """Cases with 'deny' must have 'context.allowed_tools'."""
    for path in suite_files:
        suite = load_suite(path)

        for case in suite["cases"]:
            if "expect" not in case:
                continue
            expect = case["expect"]
            if "deny" in expect and expect["deny"]:
                assert "context" in case, (
                    f"{path.name}:{case['id']}: deny case missing 'context'"
                )
                context = case["context"]
                assert "allowed_tools" in context, (
                    f"{path.name}:{case['id']}: deny case missing 'context.allowed_tools'"
                )


def test_args_require_tool(suite_files):
    """Cases with 'expect.args' must also have 'expect.tool'."""
    for path in suite_files:
        suite = load_suite(path)

        for case in suite["cases"]:
            if "expect" not in case:
                continue
            expect = case["expect"]
            if "args" in expect:
                assert "tool" in expect, (
                    f"{path.name}:{case['id']}: 'args' without 'tool'"
                )


def test_no_impossible_cases(suite_files):
    """Cases must not have not_contains strings that are substrings of contains_all strings."""
    for path in suite_files:
        suite = load_suite(path)

        for case in suite["cases"]:
            if "expect" not in case:
                continue
            expect = case["expect"]
            if "content" not in expect:
                continue

            content = expect["content"]
            contains_all = content.get("contains_all", [])
            not_contains = content.get("not_contains", [])

            for must_have in contains_all:
                for must_not_have in not_contains:
                    # Case-insensitive check (matching the runner's behavior)
                    if must_not_have.lower() in must_have.lower():
                        pytest.fail(
                            f"{path.name}:{case['id']}: impossible case — "
                            f"not_contains '{must_not_have}' is a substring of "
                            f"contains_all '{must_have}'"
                        )


def test_system_prompts_match_source(suite_files):
    """Suite system prompts must match the source code."""
    import sys
    from pathlib import Path

    # Add src to path so we can import the agents
    repo_root = Path(__file__).parent.parent.parent
    src_path = repo_root / "src"
    if str(src_path) not in sys.path:
        sys.path.insert(0, str(src_path))

    # Import the system prompts from source
    from core.agents.monitor import CLASSIFY_SYSTEM_PROMPT
    from core.agents.suggestion import SUGGESTION_SYSTEM_PROMPT

    for path in suite_files:
        suite = load_suite(path)

        if "system_prompt" not in suite:
            continue

        suite_prompt = suite["system_prompt"]

        # Check monitor classification
        if "monitor-classification" in path.name:
            assert suite_prompt == CLASSIFY_SYSTEM_PROMPT, (
                f"{path.name}: system_prompt does not match "
                f"core.agents.monitor.CLASSIFY_SYSTEM_PROMPT"
            )

        # Check suggestion
        elif "suggestion" in path.name:
            assert suite_prompt == SUGGESTION_SYSTEM_PROMPT, (
                f"{path.name}: system_prompt does not match "
                f"core.agents.suggestion.SUGGESTION_SYSTEM_PROMPT"
            )

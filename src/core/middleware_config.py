import logging

from haikeilabs.agentware.middleware import (
    AuditFilter,
    CallerContext,
    InMemoryAuditor,
    MiddlewareImpl,
)
from langchain_core.tools import StructuredTool

from core.kei.manifest import CLASSIFY_TOOL
from core.kei.policy import load_policy_evaluator, service_caller

logger = logging.getLogger(__name__)


class _CallableExecutor:
    """Adapt a plain ``(name, args) -> (result, success, error)`` callable to
    the middleware ``ToolExecutor`` protocol."""

    def __init__(self, fn):
        self._fn = fn

    def execute(self, tool_name: str, args: dict):
        return self._fn(tool_name, args)


def _load_policy():
    """The policy evaluator for every tool call: kei-proxy, fail-closed.

    Raises ``KeiNotConfiguredError`` when Kei is not configured and the
    dev escape hatch (PEDRO_BOTS_POLICY=allow-all-dev) is not set.
    """
    return load_policy_evaluator()


def build_middleware(
    executor=None,
    evaluator=None,
) -> tuple[MiddlewareImpl, InMemoryAuditor]:
    """Return a Middleware (kei-proxy policy + audit) and its auditor.

    ``executor`` is an optional callable ``(name, args) -> (result, success,
    error)``; without one the middleware executes nothing (policy/audit only).
    ``evaluator`` defaults to the kei-proxy evaluator from ``_load_policy``.
    """
    auditor = InMemoryAuditor()
    policy = evaluator if evaluator is not None else _load_policy()

    if executor is None:
        executor = lambda name, args: (None, True, "")
    mw = MiddlewareImpl(
        executor=_CallableExecutor(executor), evaluator=policy, auditor=auditor
    )
    return mw, auditor


# Tool name used when a classification LLM call is routed through middleware
# so it shows up as its own entry in the audit trail.
CLASSIFY_TOOL_NAME = CLASSIFY_TOOL["name"]


def build_classify_middleware(
    llm, evaluator=None
) -> tuple[MiddlewareImpl, InMemoryAuditor]:
    """Middleware that routes a classification LLM call through policy + audit.

    The executor invokes ``llm.invoke`` and returns the raw response content,
    so every classification attempt is evaluated by policy and recorded in the
    auditor before the caller parses/validates the model output. Monitor stays
    a fixed pipeline: one tool, no agent loop.
    """

    def _executor(name: str, args: dict):
        try:
            response = llm.invoke(args["messages"])
            return (str(response.content), True, "")
        except Exception as e:  # fail closed: record the failure, let caller handle
            logger.warning("Classification LLM call failed: %s", e)
            return (None, False, str(e))

    return build_middleware(executor=_executor, evaluator=evaluator)


def classify_caller() -> CallerContext:
    """Caller context for monitor classification calls (the pedro-bots service principal)."""
    return service_caller("monitor", source="cronjob")


def govern_tools(
    tools: list,
    *,
    evaluator=None,
    caller: CallerContext | None = None,
) -> tuple[list[StructuredTool], InMemoryAuditor]:
    """Wrap LangChain tools so every call is decided by policy and audited.

    The wrappers keep each tool's name, description and args schema. An
    allowed call runs the original tool; a denied one returns the denial
    text to the model and never runs it. ``evaluator`` defaults to kei-proxy.
    """
    originals = {}
    for tool in tools:
        if not hasattr(tool, "name"):
            tool = StructuredTool.from_function(func=tool)
        originals[tool.name] = tool

    def _dispatch(name: str, args: dict):
        try:
            return (originals[name].invoke(args), True, "")
        except Exception as e:
            logger.warning("Tool %s failed: %s", name, e)
            return (None, False, str(e))

    mw, auditor = build_middleware(executor=_dispatch, evaluator=evaluator)
    caller = caller or service_caller("agent", source="langchain")
    return [_wrap_one(t, mw, caller) for t in originals.values()], auditor


def _wrap_one(tool, middleware: MiddlewareImpl, caller: CallerContext):
    """Wrap a single LangChain tool through middleware."""
    tool_name = tool.name
    tool_schema = getattr(tool, "args_schema", None)

    def wrapped_fn(**kwargs):
        result, success, error = middleware.execute(
            tool_name, kwargs, caller, framework="langchain"
        )
        if not success:
            logger.warning("Middleware blocked %s: %s", tool_name, error)
            return f"Policy denied: {error}"
        return result

    create_kwargs = dict(func=wrapped_fn, name=tool_name, description=tool.description)
    if tool_schema:
        create_kwargs["args_schema"] = tool_schema
    return StructuredTool.from_function(**create_kwargs)


def log_audit_summary(auditor: InMemoryAuditor) -> None:
    """Log a summary of all tool calls recorded this run."""
    entries = auditor.query(AuditFilter())
    if not entries:
        return
    logger.info("Middleware audit — %d tool calls this run:", len(entries))
    for e in entries:
        logger.info(
            "  [%s] %s → %s",
            e.timestamp.strftime("%H:%M:%S"),
            e.tool_name,
            e.decision.action.value,
        )
import logging

from haikeilabs.agentware.middleware import (
    Action,
    AuditFilter,
    CallerContext,
    Decision,
    InMemoryAuditor,
    MiddlewareImpl,
)
from langchain_core.tools import StructuredTool

logger = logging.getLogger(__name__)


class _CallableExecutor:
    """Adapt a plain ``(name, args) -> (result, success, error)`` callable to
    the middleware ``ToolExecutor`` protocol."""

    def __init__(self, fn):
        self._fn = fn

    def execute(self, tool_name: str, args: dict):
        return self._fn(tool_name, args)


class AllowAllPolicyEvaluator:
    """Policy evaluator that allows every tool call.

    Stand-in for the old ``SimplePolicyEvaluator`` (which lived in the retired
    pedro-agentware fork). Mirrors its behavior: an empty rule list with
    default-allow. Swap in a real evaluator when policies are added.
    """

    def evaluate(
        self, tool_name: str, args: dict, caller: CallerContext
    ) -> Decision:
        return Decision(action=Action.ALLOW, reason="default allow")


def _load_policy() -> AllowAllPolicyEvaluator:
    """Load default policy - allows all tools for now."""
    return AllowAllPolicyEvaluator()


def build_middleware(
    executor=None,
) -> tuple[MiddlewareImpl, InMemoryAuditor]:
    """Load policy.yaml and return a configured Middleware + auditor.

    ``executor`` is an optional callable ``(name, args) -> (result, success,
    error)``; without one the middleware executes nothing (policy/audit only).
    """
    auditor = InMemoryAuditor()
    policy = _load_policy()

    if executor is None:
        executor = lambda name, args: (None, True, "")
    mw = MiddlewareImpl(
        executor=_CallableExecutor(executor), evaluator=policy, auditor=auditor
    )
    return mw, auditor


# Tool name used when a classification LLM call is routed through middleware
# so it shows up as its own entry in the audit trail.
CLASSIFY_TOOL_NAME = "llm.classify"


def build_classify_middleware(llm) -> tuple[MiddlewareImpl, InMemoryAuditor]:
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

    return build_middleware(executor=_executor)


def classify_caller() -> CallerContext:
    """Caller context for monitor classification calls."""
    return CallerContext(
        user_id="",
        session_id="monitor",
        role="agent",
        source="cronjob",
        trusted=True,
        metadata={},
    )


def apply_middleware(tools: list, middleware: MiddlewareImpl) -> list:
    """Wrap LangChain tools with policy enforcement, preserving their schemas."""
    wrapped = []
    for tool in tools:
        wrapped.append(_wrap_one(tool, middleware))
    return wrapped


def _wrap_one(tool, middleware: MiddlewareImpl):
    """Wrap a single LangChain tool (or plain function) through middleware."""
    if not hasattr(tool, "name"):
        tool = StructuredTool.from_function(func=tool)

    tool_name = tool.name
    tool_description = tool.description
    tool_schema = getattr(tool, "args_schema", None)

    default_caller = CallerContext(
        user_id="",
        session_id="default",
        role="user",
        source="cli",
        trusted=True,
        metadata={},
    )

    def wrapped_fn(**kwargs):
        result, success, error = middleware.execute(tool_name, kwargs, default_caller)
        if not success:
            logger.warning("Middleware blocked %s: %s", tool_name, error)
            return f"Policy denied: {error}"
        return result

    create_kwargs = dict(func=wrapped_fn, name=tool_name, description=tool_description)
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
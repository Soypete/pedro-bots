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


def build_middleware() -> tuple[MiddlewareImpl, InMemoryAuditor]:
    """Load policy.yaml and return a configured Middleware + auditor."""
    auditor = InMemoryAuditor()
    policy = _load_policy()

    dummy_executor = lambda name, args: (None, True, "")
    mw = MiddlewareImpl(executor=dummy_executor, evaluator=policy, auditor=auditor)
    return mw, auditor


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
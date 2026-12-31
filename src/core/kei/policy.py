"""kei-proxy decides every pedro-bots tool call.

``load_policy_evaluator`` returns agentware's ``KeiProxyEvaluator`` over the
kei-proxy socket client (``select_authorization_client`` with
``KEI_RUNTIME_SOCKET_PATH``), authorizing against the tool manifest from
``core.kei.manifest``. The local ``kei-proxy serve`` daemon makes every
decision from the policy bundle it holds; pedro-bots never talks to the Kei
platform itself.

pedro-bots is a headless bot, so it acts as itself: every call runs in a
``kei.session/v2`` session for the Kei service principal named by
``PEDRO_BOTS_KEI_SERVICE_PRINCIPAL`` (default ``pedro-bots``), passed to the
client explicitly as a ``KeiProxyServicePrincipalIdentity``. It never relies
on agentware's ``KEI_SERVICE_PRINCIPAL_NAME`` being exported.

It is fail-closed:

- kei-proxy not configured (no ``KEI_RUNTIME_SOCKET_PATH``), or an agentware
  without service-principal sessions, raises ``KeiNotConfiguredError``: no
  evaluator, no tool calls. The only way around it is the explicit dev
  escape hatch ``PEDRO_BOTS_POLICY=allow-all-dev``.
- Once configured, only an explicit allow from kei-proxy allows; a deny,
  an unreachable or timed-out kei-proxy socket, a malformed answer, or a
  tool the manifest does not declare is a DENY (``KeiProxyEvaluator``'s
  contract).

The selector only returns the socket client here: without a configured
socket we refuse rather than fall back to the deprecated ``kei-proxy
authorize`` subprocess, which does not decide v2 policy bundles. The
runtime token (``KEI_RUNTIME_TOKEN``) is read by the socket client from the
environment and never passes through this module.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

from haikeilabs.agentware.middleware import Action, CallerContext, Decision

logger = logging.getLogger(__name__)

POLICY_MODE_ENV = "PEDRO_BOTS_POLICY"
DEV_ALLOW_ALL = "allow-all-dev"
KEI_MODE = "kei"
SOCKET_PATH_ENV = "KEI_RUNTIME_SOCKET_PATH"
SERVICE_PRINCIPAL_ENV = "PEDRO_BOTS_KEI_SERVICE_PRINCIPAL"
DEFAULT_SERVICE_PRINCIPAL = "pedro-bots"


class KeiNotConfiguredError(RuntimeError):
    """kei-proxy is not configured and the dev escape hatch is not set."""


class DevAllowAllEvaluator:
    """Allows every call. Only reachable with PEDRO_BOTS_POLICY=allow-all-dev."""

    def evaluate(self, tool_name: str, args: dict, caller: CallerContext) -> Decision:
        return Decision(
            action=Action.ALLOW,
            rule=DEV_ALLOW_ALL,
            reason=f"{POLICY_MODE_ENV}={DEV_ALLOW_ALL}: kei-proxy bypassed",
        )


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def dev_mode(env: Mapping[str, str] | None = None) -> bool:
    return _env(env).get(POLICY_MODE_ENV, "").strip() == DEV_ALLOW_ALL


def service_principal_name(env: Mapping[str, str] | None = None) -> str:
    """The Kei service principal pedro-bots acts as.

    ``PEDRO_BOTS_KEI_SERVICE_PRINCIPAL``, or ``pedro-bots`` when unset or
    blank. kei-proxy resolves the session subject from it; it is also the
    ``user_id`` pedro-bots records in its own audit entries.
    """
    return _env(env).get(SERVICE_PRINCIPAL_ENV, "").strip() or DEFAULT_SERVICE_PRINCIPAL


def _not_configured(missing: str) -> KeiNotConfiguredError:
    return KeiNotConfiguredError(
        f"kei-proxy is not configured ({missing}); refusing to run tool calls. "
        f"Run kei-proxy serve beside pedro-bots and set {SOCKET_PATH_ENV} "
        f"(and KEI_RUNTIME_TOKEN), or set {POLICY_MODE_ENV}={DEV_ALLOW_ALL} "
        "for local development only."
    )


def _service_principal_identity(name: str) -> Any:
    """agentware's ``KeiProxyServicePrincipalIdentity`` for ``name``."""
    try:
        from haikeilabs.agentware.kei import KeiProxyServicePrincipalIdentity
    except ImportError as exc:
        raise KeiNotConfiguredError(
            "pedro-bots needs haikeilabs-agentware with service-principal sessions "
            "(PR #410: KeiProxyServicePrincipalIdentity); the installed agentware "
            "lacks it, so refusing to run tool calls."
        ) from exc
    return KeiProxyServicePrincipalIdentity(name=name)


def load_policy_evaluator(
    env: Mapping[str, str] | None = None,
    *,
    client: Any | None = None,
    registry: Any | None = None,
) -> Any:
    """Return the evaluator every pedro-bots tool call goes through.

    Args:
        env: Environment to read (default ``os.environ``).
        client: An agentware ``AuthorizationClient``; tests inject a fake.
            Default: ``select_authorization_client`` over the configured
            socket, as the pedro-bots service principal.
        registry: Trusted registry with ``registered_action``; default the
            pedro-bots tool manifest.

    Raises:
        KeiNotConfiguredError: kei-proxy is not configured (no socket) or
            the installed agentware lacks service-principal sessions, and the
            dev escape hatch is not set; or PEDRO_BOTS_POLICY has an unknown
            value.
    """
    source_env = _env(env)
    mode = source_env.get(POLICY_MODE_ENV, "").strip()
    if mode == DEV_ALLOW_ALL:
        logger.warning(
            "%s=%s: kei-proxy is bypassed and every tool call is allowed. "
            "Never set this in a deployed environment.",
            POLICY_MODE_ENV,
            DEV_ALLOW_ALL,
        )
        return DevAllowAllEvaluator()
    if mode not in ("", KEI_MODE):
        raise KeiNotConfiguredError(
            f"{POLICY_MODE_ENV} must be unset, {KEI_MODE!r} or {DEV_ALLOW_ALL!r}"
        )

    if client is None:
        if not source_env.get(SOCKET_PATH_ENV, "").strip():
            raise _not_configured(f"{SOCKET_PATH_ENV} is not set")
        principal = _service_principal_identity(service_principal_name(source_env))
        from haikeilabs.agentware.kei import select_authorization_client

        # The socket path is set (checked above) and the principal is
        # explicit, so this is the socket client in a kei.session/v2
        # service-principal session; ``source`` is unused then.
        client = select_authorization_client(
            "", env=source_env, service_principal=principal
        )

    from haikeilabs.agentware.kei import KeiProxyEvaluator

    from core.kei.manifest import ManifestRegistry

    return KeiProxyEvaluator(client, registry=registry or ManifestRegistry())


def service_caller(
    session_id: str,
    *,
    source: str,
    role: str = "agent",
    env: Mapping[str, str] | None = None,
) -> CallerContext:
    """Caller context for a pedro-bots-initiated call (no human in the loop).

    ``user_id`` is the service principal's name, for pedro-bots' audit log;
    kei-proxy takes the subject from the service-principal session.
    """
    subject = service_principal_name(env)
    return CallerContext(
        user_id=subject,
        invoking_subject=subject,
        session_id=session_id,
        role=role,
        source=source,
        trusted=True,
        metadata={},
    )


class JobPolicy:
    """One evaluator and service caller per fixed-pipeline job run."""

    def __init__(self, job: str):
        self.evaluator = load_policy_evaluator()
        self.caller = service_caller(job, source="cronjob")

    def allowed(self, name: str, args: dict) -> bool:
        decision = self.evaluator.evaluate(name, args, self.caller)
        if decision.action == Action.ALLOW:
            return True
        logger.warning("Kei denied %s for %s: %s", name, self.caller.user_id, decision.reason)
        return False

    def call(self, name, function, *, denied=None, **kwargs):
        """Return the caller's safe fallback without invoking a denied tool."""
        if self.allowed(name, kwargs):
            return function(**kwargs)
        return denied

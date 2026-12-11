"""Kei decides every pedro-bots tool call.

``load_policy_evaluator`` returns agentware's ``KeiProxyEvaluator`` over the
kei-proxy socket client (``select_authorization_client`` with
``KEI_RUNTIME_SOCKET_PATH``), authorizing against the tool manifest from
``core.kei.manifest``. It is fail-closed:

- Kei not configured (no ``KEI_RUNTIME_SOCKET_PATH`` or no
  ``PEDRO_BOTS_KEI_SUBJECT``) raises ``KeiNotConfiguredError``: no evaluator,
  no tool calls. The only way around it is the explicit dev escape hatch
  ``PEDRO_BOTS_POLICY=allow-all-dev``.
- Once configured, only an explicit allow from kei-proxy allows; a deny,
  an unreachable or timed-out daemon, a malformed answer, or a tool the
  manifest does not declare is a DENY (``KeiProxyEvaluator``'s contract).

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
SUBJECT_ENV = "PEDRO_BOTS_KEI_SUBJECT"
SOURCE_ENV = "PEDRO_BOTS_KEI_SOURCE"
DEFAULT_SOURCE = "discord"
DEV_SUBJECT = "pedro-bots-dev"


class KeiNotConfiguredError(RuntimeError):
    """Kei is not configured and the dev escape hatch is not set."""


class DevAllowAllEvaluator:
    """Allows every call. Only reachable with PEDRO_BOTS_POLICY=allow-all-dev."""

    def evaluate(self, tool_name: str, args: dict, caller: CallerContext) -> Decision:
        return Decision(
            action=Action.ALLOW,
            rule=DEV_ALLOW_ALL,
            reason=f"{POLICY_MODE_ENV}={DEV_ALLOW_ALL}: Kei bypassed",
        )


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def dev_mode(env: Mapping[str, str] | None = None) -> bool:
    return _env(env).get(POLICY_MODE_ENV, "").strip() == DEV_ALLOW_ALL


def service_subject(env: Mapping[str, str] | None = None) -> str:
    """The Kei subject pedro-bots acts as (the session's external id).

    Empty when unset outside dev mode; ``load_policy_evaluator`` refuses
    to build an evaluator then, so an empty subject never reaches Kei.
    """
    subject = _env(env).get(SUBJECT_ENV, "").strip()
    if not subject and dev_mode(env):
        return DEV_SUBJECT
    return subject


def _not_configured(missing: str) -> KeiNotConfiguredError:
    return KeiNotConfiguredError(
        f"Kei policy is not configured ({missing}); refusing to run tool calls. "
        f"Run kei-proxy serve beside pedro-bots and set {SOCKET_PATH_ENV} and "
        f"{SUBJECT_ENV} (and KEI_RUNTIME_TOKEN), or set "
        f"{POLICY_MODE_ENV}={DEV_ALLOW_ALL} for local development only."
    )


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
            Default: ``select_authorization_client`` over the configured socket.
        registry: Trusted registry with ``registered_action``; default the
            pedro-bots tool manifest.

    Raises:
        KeiNotConfiguredError: Kei is not configured and the dev escape
            hatch is not set, or PEDRO_BOTS_POLICY has an unknown value.
    """
    source_env = _env(env)
    mode = source_env.get(POLICY_MODE_ENV, "").strip()
    if mode == DEV_ALLOW_ALL:
        logger.warning(
            "%s=%s: Kei is bypassed and every tool call is allowed. "
            "Never set this in a deployed environment.",
            POLICY_MODE_ENV,
            DEV_ALLOW_ALL,
        )
        return DevAllowAllEvaluator()
    if mode not in ("", KEI_MODE):
        raise KeiNotConfiguredError(
            f"{POLICY_MODE_ENV} must be unset, {KEI_MODE!r} or {DEV_ALLOW_ALL!r}"
        )

    if client is None and not source_env.get(SOCKET_PATH_ENV, "").strip():
        raise _not_configured(f"{SOCKET_PATH_ENV} is not set")
    if not service_subject(source_env):
        raise _not_configured(f"{SUBJECT_ENV} is not set")

    from haikeilabs.agentware.kei import KeiProxyEvaluator, select_authorization_client

    from core.kei.manifest import ManifestRegistry

    if client is None:
        source = source_env.get(SOURCE_ENV, "").strip() or DEFAULT_SOURCE
        # The socket path is set (checked above), so this is the socket client.
        client = select_authorization_client(source, env=source_env)
    return KeiProxyEvaluator(client, registry=registry or ManifestRegistry())


def service_caller(
    session_id: str,
    *,
    source: str,
    role: str = "agent",
    env: Mapping[str, str] | None = None,
) -> CallerContext:
    """Caller context for a pedro-bots-initiated call (no human in the loop)."""
    subject = service_subject(env)
    return CallerContext(
        user_id=subject,
        invoking_subject=subject,
        session_id=session_id,
        role=role,
        source=source,
        trusted=True,
        metadata={},
    )

"""Suite-wide test setup.

Kei policy is fail-closed: with no Kei configured, building any governed
middleware raises. Unit tests run with the explicit dev escape hatch so
tests unrelated to policy need no kei-proxy; tests/test_kei_policy.py
clears it to exercise the real evaluator with fake authorize clients.
"""

import pytest

from core.kei.policy import DEV_ALLOW_ALL, POLICY_MODE_ENV


@pytest.fixture(autouse=True)
def _dev_policy(monkeypatch):
    monkeypatch.setenv(POLICY_MODE_ENV, DEV_ALLOW_ALL)

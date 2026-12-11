"""Retag + LLM-timeout tests (HAI-1297).

Offline only: synthetic fixtures, stub backends, no network, no Reddit.
"""

from __future__ import annotations

import argparse

import pytest

from research.config import ResearchConfig
from research.pipeline import make_backend

# ---- configurable LLM timeout ------------------------------------------------


def test_config_file_sets_llm_timeout(tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("defaults:\n  llm_timeout_seconds: 240\n")
    assert ResearchConfig.load(cfg_file).llm_timeout_seconds == 240


def test_shipped_config_raises_the_timeout_past_agentware_default():
    assert ResearchConfig.load().llm_timeout_seconds > 60


def test_cli_flag_overrides_llm_timeout():
    cfg = ResearchConfig.load()
    cfg.apply_cli(argparse.Namespace(llm_timeout=95))
    assert cfg.llm_timeout_seconds == 95.0


def test_backend_client_uses_the_configured_timeout():
    backend = make_backend(180)
    try:
        timeout = backend.client.timeout
        assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (180,) * 4
    finally:
        backend.client.close()


def test_backend_rejects_non_positive_timeout():
    with pytest.raises(ValueError):
        make_backend(0)

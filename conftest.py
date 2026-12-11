"""Offline workflow test configuration."""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def configured_agent_catalog(monkeypatch):
    catalog = Path(__file__).resolve().parent / "tests" / "fixtures" / "fabric-agent-catalog.json"
    monkeypatch.setenv("AGENTS_CONFIG_PATH", str(catalog))

"""Planner workflow test defaults."""

import pytest


@pytest.fixture(autouse=True)
def planner_memory(bot_memory):
    return bot_memory

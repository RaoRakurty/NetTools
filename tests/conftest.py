"""Pytest fixtures shared by all tests."""

from __future__ import annotations

from typing import Any

import pytest

from intent_fixtures import fresh_fixture_intent


@pytest.fixture
def fixture_raw_intent() -> dict[str, Any]:
    """A fresh, mutable copy of the valid inline fixture intent (see intent_fixtures.py)."""
    return fresh_fixture_intent()

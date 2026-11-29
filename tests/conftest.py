"""Shared pytest fixtures."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from zig_recipe.i18n import set_language


@pytest.fixture(autouse=True)
def _force_english_locale() -> Iterator[None]:
    """Pin English locale for deterministic test assertions regardless of host LANG."""
    set_language("en")
    yield
    set_language("en")

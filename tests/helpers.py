r"""Helpers for checking rendered Gentoo ebuilds without brittle `\t`/`\n` escapes."""

from __future__ import annotations

import re
from textwrap import dedent

_LEADING_FOUR_SPACES_RE = re.compile(r"^(?:    )+")


def spaces_to_tabs(text: str) -> str:
    """Dedent a multiline string and turn leading 4-space indents into tabs."""
    dedented = dedent(text).strip("\n")
    lines = [
        _LEADING_FOUR_SPACES_RE.sub(lambda m: "\t" * (len(m.group(0)) // 4), line)
        for line in dedented.splitlines()
    ]
    return "\n".join(lines)


def assert_ebuild_block(ebuild: str, expected: str) -> None:
    """Check that a multiline block (written with 4-space indents) appears in `ebuild`.

    Inner tab nesting must match exactly, while the outer base indent (0, 1, 2... tabs)
    is ignored so tests don't break when a surrounding block shifts by one tab.
    """
    expected_lines = spaces_to_tabs(expected).splitlines()
    if not expected_lines:
        raise ValueError("expected block must not be empty")

    actual_lines = ebuild.splitlines()
    window = len(expected_lines)
    for start in range(len(actual_lines) - window + 1):
        chunk = actual_lines[start : start + window]
        # Infer the outer tab prefix from the first non-empty line in the expected block.
        first_idx = next((i for i, line in enumerate(expected_lines) if line), 0)
        first_actual = chunk[first_idx]
        first_expected = expected_lines[first_idx]
        if not first_actual.endswith(first_expected):
            continue
        base_prefix = first_actual[: len(first_actual) - len(first_expected)]
        if base_prefix and set(base_prefix) != {"\t"}:
            continue
        if all(
            (actual == "" if exp == "" else actual == f"{base_prefix}{exp}")
            for actual, exp in zip(chunk, expected_lines, strict=True)
        ):
            return

    rendered_expected = "\n".join(expected_lines)
    raise AssertionError(
        f"Expected ebuild block not found:\n---\n{rendered_expected}\n---\nIn ebuild:\n{ebuild}"
    )


def extract_ebuild_var(ebuild: str, name: str) -> str | None:
    """Return the value inside `NAME="..."`, or None if the variable is missing."""
    match = re.search(rf'^{re.escape(name)}="([^"]*)"', ebuild, flags=re.MULTILINE)
    return match.group(1) if match else None

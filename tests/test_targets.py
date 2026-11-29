"""Tests for Zig target parsing, target rule simplification, and Gentoo flag mapping."""

from __future__ import annotations

import pytest

from zig_recipe.errors import ConfigError
from zig_recipe.gentoo.targets import target_condition_to_gentoo_flags
from zig_recipe.targets import TargetCondition, TargetTriple, simplify_target_conditions


def test_target_triple_parse_and_validation() -> None:
    t3 = TargetTriple.parse("x86_64-linux.6.1.12...6.6.16-gnu.2.38")
    assert (t3.cpu, t3.os, t3.abi) == ("x86_64", "linux", "gnu")

    t2 = TargetTriple.parse("aarch64-macos")
    assert (t2.cpu, t2.os, t2.abi) == ("aarch64", "macos", None)

    for bad in ("", "native", "a-b-c-d", "-linux-gnu", "x86_64--gnu"):
        with pytest.raises(ConfigError):
            TargetTriple.parse(bad)


def test_simplify_target_conditions_axis_merging() -> None:
    grid = tuple(
        TargetTriple.parse(s)
        for s in (
            "x86_64-linux-gnu",
            "aarch64-linux-gnu",
            "x86_64-linux-musl",
            "aarch64-linux-musl",
        )
    )
    # All matched -> None (always)
    assert simplify_target_conditions(grid, frozenset(t.raw for t in grid)) is None
    # None matched -> ()
    assert simplify_target_conditions(grid, frozenset()) == ()
    # Both musl targets -> merges on abi=musl
    assert simplify_target_conditions(
        grid, frozenset({"x86_64-linux-musl", "aarch64-linux-musl"})
    ) == (TargetCondition(abi="musl"),)
    # Both x86_64 targets -> merges on cpu=x86_64
    assert simplify_target_conditions(
        grid, frozenset({"x86_64-linux-gnu", "x86_64-linux-musl"})
    ) == (TargetCondition(cpu="x86_64"),)
    # Single cell -> needs both cpu and abi
    assert simplify_target_conditions(grid, frozenset({"x86_64-linux-musl"})) == (
        TargetCondition(cpu="x86_64", abi="musl"),
    )


def test_simplify_target_conditions_prefers_os_over_cpu() -> None:
    targets = (
        TargetTriple.parse("x86_64-linux-gnu"),
        TargetTriple.parse("aarch64-macos"),
    )
    assert simplify_target_conditions(targets, frozenset({"aarch64-macos"})) == (
        TargetCondition(os="macos"),
    )


def test_target_condition_to_gentoo_flags() -> None:
    assert target_condition_to_gentoo_flags(TargetCondition(os="macos")) == ("kernel_Darwin",)
    assert target_condition_to_gentoo_flags(TargetCondition(abi="musl")) == ("elibc_musl",)
    assert target_condition_to_gentoo_flags(TargetCondition(cpu="x86_64", abi="musl")) == (
        "amd64",
        "elibc_musl",
    )

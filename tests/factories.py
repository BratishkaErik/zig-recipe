"""Small builders for fake packages, inspections, and pass results in tests."""

from __future__ import annotations

from typing import Literal

from zig_recipe.model import PassInfo, PassResult
from zig_recipe.planner import PassKind
from zig_recipe.zig.deps import ResolvedPackage
from zig_recipe.zig.inspector import (
    BuildInspection,
    SystemIntegration,
    SystemLibrary,
    TopLevelStep,
    UsedPackage,
    UserOption,
)


def make_package(
    name: str,
    pkg_hash: str,
    *,
    url: str | None = None,
    kind: Literal["tarball", "git_commit"] = "tarball",
    origin: Literal["native_tarball", "converted_git", "git_commit"] = "native_tarball",
    extension: str = ".tar.gz",
) -> ResolvedPackage:
    """Build a fake ResolvedPackage with sensible defaults."""
    return ResolvedPackage(
        hash=pkg_hash,
        name=name,
        url=url or f"https://example.org/{name}-1.0{extension}",
        kind=kind,
        origin=origin,
        extension=extension,
    )


def make_inspection(
    *hashes: str,
    user_options: tuple[UserOption, ...] = (),
    system_integrations: tuple[SystemIntegration, ...] = (),
    system_libraries: tuple[SystemLibrary, ...] = (),
    top_level_steps: tuple[TopLevelStep, ...] = (),
    find_programs: tuple[tuple[str, ...], ...] = (),
    has_c_sources: bool = False,
) -> BuildInspection:
    """Build a fake BuildInspection that uses the given package hashes."""
    return BuildInspection(
        user_options=user_options,
        system_integrations=system_integrations,
        system_libraries=system_libraries,
        top_level_steps=top_level_steps,
        used_packages=tuple(
            UsedPackage(hash=h, dep_prefix="", root_path=f"/p/{h}") for h in hashes
        ),
        find_programs=find_programs,
        has_c_sources=has_c_sources,
    )


def make_pass(
    name: str,
    *hashes: str,
    kind: PassKind = PassKind.DEFAULT,
    target: str | None = None,
    args: tuple[str, ...] = (),
    steps: tuple[str, ...] = ("install",),
) -> PassResult:
    """Build a PassResult using only the given package hashes."""
    return PassResult(
        info=PassInfo(name=name, args=args, steps=steps, kind=kind, target=target),
        inspection=make_inspection(*hashes),
    )

"""Tests for merging passes: target rules, `!flag?` negations, and `A && B` combos."""

from __future__ import annotations

from factories import make_inspection, make_package, make_pass
from helpers import assert_ebuild_block, extract_ebuild_var

from zig_recipe.aggregation import InteractionCombos
from zig_recipe.config import PassConfig, TargetSpec, VariantSpec
from zig_recipe.gentoo.renderer import CommentStyle, UnusedDepsMode, render_gentoo_ebuild
from zig_recipe.model import RecipeModel, UsageKind
from zig_recipe.pipeline import _narrow_interaction_combo
from zig_recipe.planner import PassKind
from zig_recipe.targets import TargetCondition, TargetFeatureCondition
from zig_recipe.zig.deps import ResolvedDependencies
from zig_recipe.zig.inspector import BuildInspection, ZigVersion


def test_model_and_gentoo_render_targets_and_all_on_interaction() -> None:
    deps = ResolvedDependencies(
        packages=(
            make_package("core", "core-1.0-aaaa"),
            make_package("musl_only", "musl_only-1.0-bbbb"),
            make_package("amd64_musl", "amd64_musl-1.0-cccc"),
            make_package("wayland_dep", "wayland_dep-1.0-dddd"),
            make_package("combo_dep", "combo_dep-1.0-eeee"),
        )
    )
    pass_cfg = PassConfig(
        targets=(
            TargetSpec("x86_64-linux-gnu"),
            TargetSpec("aarch64-linux-gnu"),
            TargetSpec("x86_64-linux-musl"),
            TargetSpec("aarch64-linux-musl"),
        ),
        variants=(
            VariantSpec("X", ("-Dx=true",), ("-Dx=false",)),
            VariantSpec("wayland", ("-Dw=true",), ("-Dw=false",)),
        ),
    )
    passes = (
        make_pass(
            "target:x86_64-linux-gnu",
            "core-1.0-aaaa",
            kind=PassKind.TARGET,
            target="x86_64-linux-gnu",
        ),
        make_pass(
            "target:aarch64-linux-gnu",
            "core-1.0-aaaa",
            kind=PassKind.TARGET,
            target="aarch64-linux-gnu",
        ),
        make_pass(
            "target:x86_64-linux-musl",
            "core-1.0-aaaa",
            "musl_only-1.0-bbbb",
            "amd64_musl-1.0-cccc",
            kind=PassKind.TARGET,
            target="x86_64-linux-musl",
        ),
        make_pass(
            "target:aarch64-linux-musl",
            "core-1.0-aaaa",
            "musl_only-1.0-bbbb",
            kind=PassKind.TARGET,
            target="aarch64-linux-musl",
        ),
        make_pass("X", "core-1.0-aaaa", kind=PassKind.VARIANT, target="x86_64-linux-gnu"),
        make_pass(
            "wayland",
            "core-1.0-aaaa",
            "wayland_dep-1.0-dddd",
            kind=PassKind.VARIANT,
            target="x86_64-linux-gnu",
        ),
        make_pass(
            "__all_on__",
            "core-1.0-aaaa",
            "wayland_dep-1.0-dddd",
            "combo_dep-1.0-eeee",
            kind=PassKind.ALL_ON,
            target="x86_64-linux-gnu",
        ),
    )

    model = RecipeModel.from_passes(
        project_name="demo",
        project_version="1.0.0",
        summary="Demo",
        zig_version=ZigVersion.parse("0.17.1"),
        dependencies=deps,
        pass_results=passes,
        pass_config=pass_cfg,
    )

    by_name = {p.name: p for p in model.packages}
    assert by_name["core"].usage is UsageKind.ALWAYS
    assert by_name["musl_only"].usage is UsageKind.CONDITIONAL
    assert by_name["musl_only"].target_conditions == (TargetCondition(abi="musl"),)
    assert by_name["amd64_musl"].target_conditions == (TargetCondition(cpu="x86_64", abi="musl"),)
    assert by_name["wayland_dep"].used_in == ("wayland",)
    assert by_name["combo_dep"].used_in == ("all_variants",)
    assert len(model.warnings) == 1
    assert "combo_dep" in model.warnings[0]

    ebuild = render_gentoo_ebuild(
        model,
        comments=CommentStyle.COMPACT,
        unused_deps=UnusedDepsMode.DROP,
        use_zbs_packages=True,
        year=2026,
    )
    iuse = extract_ebuild_var(ebuild, "IUSE")
    assert iuse == "X wayland"
    # Platform flags and all_variants must NEVER leak into IUSE.
    for forbidden in ("amd64", "arm64", "elibc_musl", "kernel_Darwin", "all_variants"):
        assert forbidden not in iuse

    assert_ebuild_block(ebuild, "elibc_musl? ( ${ZBS_PACKAGES[musl_only]} )")
    assert_ebuild_block(
        ebuild,
        """
        amd64? (
            elibc_musl? ( ${ZBS_PACKAGES[amd64_musl]} )
        )
        """,
    )
    assert_ebuild_block(ebuild, "wayland? ( ${ZBS_PACKAGES[wayland_dep]} )")
    src_uri = extract_ebuild_var(ebuild, "SRC_URI") or ""
    assert "# TODO:" in src_uri
    assert "${ZBS_PACKAGES[combo_dep]}" in src_uri


def test_negated_feature_conditions_and_double_negation() -> None:
    deps = ResolvedDependencies(
        packages=(
            make_package("core", "core-1.0-aaaa"),
            make_package("bundled_foo", "bundled_foo-1.0-bbbb"),
            make_package("fallback_bar", "fallback_bar-1.0-cccc"),
        )
    )
    pass_cfg = PassConfig(
        variants=(
            VariantSpec("system-foo", ("-fsys=foo",), ("-fno-sys=foo",)),
            VariantSpec("alt-bar", ("-Dalt-bar=true",), ("-Dalt-bar=false",)),
        ),
    )
    passes = (
        make_pass(
            "default",
            "core-1.0-aaaa",
            "bundled_foo-1.0-bbbb",
            "fallback_bar-1.0-cccc",
            kind=PassKind.DEFAULT,
        ),
        make_pass("system-foo", "core-1.0-aaaa", kind=PassKind.VARIANT),
        make_pass("alt-bar", "core-1.0-aaaa", "bundled_foo-1.0-bbbb", kind=PassKind.VARIANT),
    )
    model = RecipeModel.from_passes(
        project_name="negdemo",
        project_version="1.0.0",
        summary="Negation demo",
        zig_version=ZigVersion.parse("0.17.1"),
        dependencies=deps,
        pass_results=passes,
        pass_config=pass_cfg,
    )
    by_name = {p.name: p for p in model.packages}
    assert by_name["core"].usage is UsageKind.ALWAYS
    assert by_name["bundled_foo"].usage is UsageKind.CONDITIONAL
    assert by_name["bundled_foo"].feature_conditions == (("!system-foo",),)
    assert by_name["fallback_bar"].feature_conditions == (("!system-foo", "!alt-bar"),)

    ebuild = render_gentoo_ebuild(
        model,
        comments=CommentStyle.COMPACT,
        unused_deps=UnusedDepsMode.DROP,
        use_zbs_packages=True,
        year=2026,
    )
    assert extract_ebuild_var(ebuild, "IUSE") == "alt-bar system-foo"
    assert_ebuild_block(ebuild, "!system-foo? ( ${ZBS_PACKAGES[bundled_foo]} )")
    assert_ebuild_block(
        ebuild,
        """
        !system-foo? (
            !alt-bar? ( ${ZBS_PACKAGES[fallback_bar]} )
        )
        """,
    )


def test_delta_debugging_narrows_interaction_combo_and_renders_nested() -> None:
    probes: list[frozenset[str]] = []

    def fake_probe(subset: frozenset[str]) -> BuildInspection:
        probes.append(subset)
        if {"wayland", "nls"} <= subset:
            return make_inspection("combo-1.0-eeee")
        return make_inspection()

    narrowed = _narrow_interaction_combo(
        compat_names=("X", "wayland", "nls", "man"),
        predicate=lambda insp: "combo-1.0-eeee" in insp.used_package_hashes,
        probe=fake_probe,
    )
    assert narrowed == ("wayland", "nls")
    assert len(probes) <= 4

    # With the narrowed combo provided, there is no warning and Gentoo renders
    # a nested `wayland? ( nls? ( ... ) )` block.
    deps = ResolvedDependencies(packages=(make_package("combo", "combo-1.0-eeee"),))
    pass_cfg = PassConfig(
        variants=(
            VariantSpec("wayland", ("-Dw=true",), ("-Dw=false",)),
            VariantSpec("nls", ("-Dn=true",), ("-Dn=false",)),
        ),
    )
    passes = (
        make_pass("default", kind=PassKind.DEFAULT),
        make_pass("wayland", kind=PassKind.VARIANT),
        make_pass("nls", kind=PassKind.VARIANT),
        make_pass("__all_on__", "combo-1.0-eeee", kind=PassKind.ALL_ON),
    )
    model = RecipeModel.from_passes(
        project_name="combodemo",
        project_version="1.0.0",
        summary="Combo demo",
        zig_version=ZigVersion.parse("0.17.1"),
        dependencies=deps,
        pass_results=passes,
        pass_config=pass_cfg,
        interactions=InteractionCombos(packages={"combo-1.0-eeee": narrowed}),
    )
    assert model.warnings == ()
    assert model.packages[0].feature_conditions == (("wayland", "nls"),)

    ebuild = render_gentoo_ebuild(
        model,
        comments=CommentStyle.COMPACT,
        unused_deps=UnusedDepsMode.DROP,
        use_zbs_packages=True,
        year=2026,
    )
    assert_ebuild_block(
        ebuild,
        """
        wayland? (
            nls? ( ${ZBS_PACKAGES[combo]} )
        )
        """,
    )
    assert "multiple USE flags" not in (extract_ebuild_var(ebuild, "SRC_URI") or "")


def test_secondary_target_all_on_catches_target_plus_variant_deps() -> None:
    deps = ResolvedDependencies(
        packages=(
            make_package("core", "core-1.0-aaaa"),
            make_package("arm_gpu", "arm_gpu-1.0-bbbb"),
            make_package("arm_fallback", "arm_fallback-1.0-cccc"),
        )
    )
    pass_cfg = PassConfig(
        targets=(TargetSpec("x86_64-linux-gnu"), TargetSpec("aarch64-linux-gnu")),
        variants=(
            VariantSpec("gpu", ("-Dgpu=true",), ("-Dgpu=false",)),
            VariantSpec("man", ("-Dman=true",), ("-Dman=false",)),
        ),
    )
    passes = (
        make_pass(
            "target:x86_64-linux-gnu",
            "core-1.0-aaaa",
            kind=PassKind.TARGET,
            target="x86_64-linux-gnu",
        ),
        make_pass(
            "target:aarch64-linux-gnu",
            "core-1.0-aaaa",
            kind=PassKind.TARGET,
            target="aarch64-linux-gnu",
        ),
        make_pass("gpu", "core-1.0-aaaa", kind=PassKind.VARIANT, target="x86_64-linux-gnu"),
        make_pass("man", "core-1.0-aaaa", kind=PassKind.VARIANT, target="x86_64-linux-gnu"),
        make_pass("__all_on__", "core-1.0-aaaa", kind=PassKind.ALL_ON, target="x86_64-linux-gnu"),
        make_pass(
            "__all_on__:aarch64-linux-gnu",
            "core-1.0-aaaa",
            "arm_gpu-1.0-bbbb",
            "arm_fallback-1.0-cccc",
            kind=PassKind.ALL_ON,
            target="aarch64-linux-gnu",
        ),
    )
    # Narrowing on a secondary target can shrink all the way down to a single variant (min_size=1).
    narrowed = _narrow_interaction_combo(
        compat_names=("gpu", "man"),
        predicate=lambda insp: "arm_gpu-1.0-bbbb" in insp.used_package_hashes,
        probe=lambda subset: (
            make_inspection("arm_gpu-1.0-bbbb") if "gpu" in subset else make_inspection()
        ),
        min_size=1,
    )
    assert narrowed == ("gpu",)

    # `arm_gpu` has a narrowed combo -> arm64? ( gpu? ).
    # `arm_fallback` has no narrowed combo -> safely falls back to wider arm64?.
    model = RecipeModel.from_passes(
        project_name="armdemo",
        project_version="1.0.0",
        summary="ARM demo",
        zig_version=ZigVersion.parse("0.17.1"),
        dependencies=deps,
        pass_results=passes,
        pass_config=pass_cfg,
        interactions=InteractionCombos(packages={"arm_gpu-1.0-bbbb": narrowed}),
    )
    by_name = {p.name: p for p in model.packages}
    assert by_name["arm_gpu"].target_feature_conditions == (
        TargetFeatureCondition(target=TargetCondition(cpu="aarch64"), features=("gpu",)),
    )
    assert by_name["arm_fallback"].target_conditions == (TargetCondition(cpu="aarch64"),)

    ebuild = render_gentoo_ebuild(
        model,
        comments=CommentStyle.COMPACT,
        unused_deps=UnusedDepsMode.DROP,
        use_zbs_packages=True,
        year=2026,
    )
    assert_ebuild_block(
        ebuild,
        """
        arm64? (
            gpu? ( ${ZBS_PACKAGES[arm_gpu]} )
        )
        """,
    )
    assert_ebuild_block(ebuild, "arm64? ( ${ZBS_PACKAGES[arm_fallback]} )")

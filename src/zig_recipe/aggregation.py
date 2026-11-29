"""Merge pass results and classify packages, libraries, and tools as always/conditional/unused."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from zig_recipe.i18n import _
from zig_recipe.planner import PassKind
from zig_recipe.targets import (
    TargetCondition,
    TargetFeatureCondition,
    TargetTriple,
    simplify_target_conditions,
)
from zig_recipe.zig.deps import ResolvedDependencies
from zig_recipe.zig.inspector import LibraryUser, SystemLibrary

if TYPE_CHECKING:
    from zig_recipe.model import (
        AggregatedLibrary,
        AggregatedPackage,
        AggregatedProgram,
        FeatureConjunction,
        PassInfo,
        PassResult,
        UsageKind,
    )


@dataclass(frozen=True, slots=True)
class ItemClassification:
    """Usage classification and conditions for one package, library, or tool."""

    usage: UsageKind
    used_in: tuple[str, ...]
    target_conditions: tuple[TargetCondition, ...] = ()
    feature_conditions: tuple[FeatureConjunction, ...] = ()
    target_feature_conditions: tuple[TargetFeatureCondition, ...] = ()


@dataclass(frozen=True, slots=True)
class InteractionCombos:
    """Items needing multiple variants on at once, narrowed to the smallest variant set."""

    packages: dict[str, FeatureConjunction] = field(default_factory=dict)
    libraries: dict[str, FeatureConjunction] = field(default_factory=dict)
    programs: dict[tuple[str, ...], FeatureConjunction] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PassPartition:
    """Summary of which targets and variant names were inspected."""

    target_triples: tuple[TargetTriple, ...]
    all_on_triples: tuple[TargetTriple, ...]
    primary_target: str | None
    has_targets: bool
    variant_names: tuple[str, ...]


def partition_passes(pass_results: tuple[PassResult, ...]) -> PassPartition:
    """Collect the configured target triples and variant names from completed passes."""
    triples: list[TargetTriple] = []
    seen_targets: set[str] = set()
    all_on_triples: list[TargetTriple] = []
    seen_all_on_targets: set[str] = set()
    variant_names: list[str] = []
    seen_variants: set[str] = set()
    for pr in pass_results:
        if pr.info.kind == PassKind.TARGET or pr.info.name.startswith("target:"):
            raw_target = pr.info.target or pr.info.name.removeprefix("target:")
            if raw_target not in seen_targets:
                seen_targets.add(raw_target)
                triples.append(TargetTriple.parse(raw_target))
        elif pr.info.kind == PassKind.ALL_ON or pr.info.name.startswith("__all_on__"):
            if pr.info.target is not None and pr.info.target not in seen_all_on_targets:
                seen_all_on_targets.add(pr.info.target)
                all_on_triples.append(TargetTriple.parse(pr.info.target))
        elif (
            pr.info.kind not in (PassKind.DEFAULT, PassKind.TEST)
            and pr.info.name not in ("default", "test")
            and pr.info.name not in seen_variants
        ):
            seen_variants.add(pr.info.name)
            variant_names.append(pr.info.name)
    # Variants always run on the primary target, so include it in the all-on target
    # universe whenever secondary targets also ran an all-on pass.
    if (
        triples
        and triples[0].raw not in seen_all_on_targets
        and any(t.raw != triples[0].raw for t in all_on_triples)
    ):
        all_on_triples.insert(0, triples[0])
    return PassPartition(
        target_triples=tuple(triples),
        all_on_triples=tuple(all_on_triples),
        primary_target=triples[0].raw if triples else None,
        has_targets=bool(triples),
        variant_names=tuple(variant_names),
    )


def classify_item_passes(
    matched_passes: list[PassInfo],
    partition: PassPartition,
    *,
    item_label: str,
    warnings: list[str],
    narrowed_combo: FeatureConjunction | None = None,
) -> ItemClassification:
    """Decide whether an item is always needed, unused, or guarded by target/variant flags."""
    from zig_recipe.model import UsageKind

    if not matched_passes:
        return ItemClassification(usage=UsageKind.UNUSED, used_in=())

    all_on_passes = [
        p for p in matched_passes if p.kind == PassKind.ALL_ON or p.name.startswith("__all_on__")
    ]
    in_all_on = bool(all_on_passes)
    non_all_on = [
        p
        for p in matched_passes
        if p.kind != PassKind.ALL_ON and not p.name.startswith("__all_on__")
    ]
    matched_names = {p.name for p in non_all_on}

    if not partition.has_targets:
        names = tuple(dict.fromkeys(p.name for p in non_all_on))
        if "default" in names:
            dropped_by = tuple(f"!{v}" for v in partition.variant_names if v not in matched_names)
            if dropped_by:
                return ItemClassification(
                    usage=UsageKind.CONDITIONAL,
                    used_in=dropped_by,
                    feature_conditions=(dropped_by,),
                )
            return ItemClassification(usage=UsageKind.ALWAYS, used_in=names)
        if names:
            fconds = tuple((name,) for name in names)
            return ItemClassification(
                usage=UsageKind.CONDITIONAL,
                used_in=names,
                feature_conditions=fconds,
            )
        if in_all_on:
            if narrowed_combo:
                return ItemClassification(
                    usage=UsageKind.CONDITIONAL,
                    used_in=narrowed_combo,
                    feature_conditions=(narrowed_combo,),
                )
            warnings.append(
                _(
                    "{item} is only required when multiple variants are enabled together "
                    "(not in baseline or any single-variant pass); verify its USE condition "
                    "manually."
                ).format(item=item_label)
            )
            return ItemClassification(usage=UsageKind.CONDITIONAL, used_in=("all_variants",))
        return ItemClassification(usage=UsageKind.UNUSED, used_in=())

    # Multi-target mode.
    matched_target_raws = frozenset(
        (p.target or p.name.removeprefix("target:"))
        for p in non_all_on
        if p.kind == PassKind.TARGET or p.name.startswith("target:")
    )
    tconds = simplify_target_conditions(partition.target_triples, matched_target_raws)
    if tconds is None:
        dropped_by = tuple(f"!{v}" for v in partition.variant_names if v not in matched_names)
        if dropped_by:
            return ItemClassification(
                usage=UsageKind.CONDITIONAL,
                used_in=dropped_by,
                feature_conditions=(dropped_by,),
            )
        names = tuple(dict.fromkeys(p.name for p in non_all_on))
        return ItemClassification(usage=UsageKind.ALWAYS, used_in=names)

    primary_hit = (
        partition.primary_target is not None and partition.primary_target in matched_target_raws
    )
    extra_features: list[str] = []
    for p in non_all_on:
        if p.kind == PassKind.TARGET or p.name.startswith("target:"):
            continue
        if p.name == "test":
            # Only attribute to `test` if the same target did not already need it in default.
            if (p.target is None or p.target not in matched_target_raws) and (
                "test" not in extra_features
            ):
                extra_features.append("test")
        elif not primary_hit and p.name not in extra_features:
            extra_features.append(p.name)

    if tconds or extra_features:
        fconds = tuple((name,) for name in extra_features)
        return ItemClassification(
            usage=UsageKind.CONDITIONAL,
            used_in=tuple(extra_features),
            target_conditions=tconds,
            feature_conditions=fconds,
        )
    if in_all_on:
        all_on_targets = frozenset(p.target for p in all_on_passes if p.target is not None)
        all_on_tconds = (
            simplify_target_conditions(partition.all_on_triples, all_on_targets)
            if partition.all_on_triples
            else None
        )
        # If it only appeared on a subset of targets in __all_on__, combine target + feature
        # (or fall back to the wider target condition if no feature combo was narrowed).
        if all_on_tconds:
            if narrowed_combo:
                tf_conds = tuple(
                    TargetFeatureCondition(target=tc, features=narrowed_combo)
                    for tc in all_on_tconds
                )
                return ItemClassification(
                    usage=UsageKind.CONDITIONAL,
                    used_in=narrowed_combo,
                    target_feature_conditions=tf_conds,
                )
            return ItemClassification(
                usage=UsageKind.CONDITIONAL,
                used_in=(),
                target_conditions=all_on_tconds,
            )
        if narrowed_combo:
            return ItemClassification(
                usage=UsageKind.CONDITIONAL,
                used_in=narrowed_combo,
                feature_conditions=(narrowed_combo,),
            )
        warnings.append(
            _(
                "{item} is only required when multiple variants are enabled together "
                "(not in baseline or any single-variant pass); verify its USE condition "
                "manually."
            ).format(item=item_label)
        )
        return ItemClassification(usage=UsageKind.CONDITIONAL, used_in=("all_variants",))
    return ItemClassification(usage=UsageKind.UNUSED, used_in=())


def aggregate_packages(
    dependencies: ResolvedDependencies,
    pass_results: tuple[PassResult, ...],
    partition: PassPartition,
    warnings: list[str],
    interactions: InteractionCombos | None = None,
) -> tuple[AggregatedPackage, ...]:
    """Mark each resolved package as always needed, conditional, or unused."""
    from zig_recipe.model import AggregatedPackage

    pkg_passes: dict[str, list[PassInfo]] = defaultdict(list)
    for pr in pass_results:
        for pkg_hash in pr.inspection.used_package_hashes:
            pkg_passes[pkg_hash].append(pr.info)

    result: list[AggregatedPackage] = []
    for pkg in dependencies.packages:
        cls = classify_item_passes(
            pkg_passes.get(pkg.hash, []),
            partition,
            item_label=f"Package {pkg.name or pkg.hash}",
            warnings=warnings,
            narrowed_combo=interactions.packages.get(pkg.hash) if interactions else None,
        )
        result.append(
            AggregatedPackage(
                package=pkg,
                usage=cls.usage,
                used_in=cls.used_in,
                target_conditions=cls.target_conditions,
                feature_conditions=cls.feature_conditions,
                target_feature_conditions=cls.target_feature_conditions,
            )
        )
    return tuple(result)


def aggregate_libraries(
    pass_results: tuple[PassResult, ...],
    partition: PassPartition,
    warnings: list[str],
    interactions: InteractionCombos | None = None,
) -> tuple[AggregatedLibrary, ...]:
    """Merge system libraries across all passes, preserving strongest pkg-config mode."""
    from zig_recipe.model import AggregatedLibrary

    lib_users: dict[str, set[LibraryUser]] = defaultdict(set)
    lib_pkgcfg: dict[str, str] = {}
    lib_passes: dict[str, list[PassInfo]] = defaultdict(list)
    pkgcfg_rank = {"no": 0, "yes": 1, "force": 2}

    for pr in pass_results:
        for sl in pr.inspection.system_libraries:
            lib_users[sl.name].update(sl.used_by)
            prev = lib_pkgcfg.get(sl.name)
            if prev is None or pkgcfg_rank.get(sl.use_pkg_config, 1) > pkgcfg_rank.get(prev, 1):
                lib_pkgcfg[sl.name] = sl.use_pkg_config
            if pr.info not in lib_passes[sl.name]:
                lib_passes[sl.name].append(pr.info)

    result: list[AggregatedLibrary] = []
    for name in sorted(lib_users):
        cls = classify_item_passes(
            lib_passes[name],
            partition,
            item_label=f"System library '{name}'",
            warnings=warnings,
            narrowed_combo=interactions.libraries.get(name) if interactions else None,
        )
        result.append(
            AggregatedLibrary(
                library=SystemLibrary(
                    name=name,
                    used_by=tuple(sorted(lib_users[name], key=lambda u: (u.kind, u.name))),
                    use_pkg_config=lib_pkgcfg[name],
                ),
                usage=cls.usage,
                used_in=cls.used_in,
                target_conditions=cls.target_conditions,
                feature_conditions=cls.feature_conditions,
                target_feature_conditions=cls.target_feature_conditions,
            )
        )
    return tuple(result)


def aggregate_programs(
    pass_results: tuple[PassResult, ...],
    partition: PassPartition,
    warnings: list[str],
    interactions: InteractionCombos | None = None,
) -> tuple[AggregatedProgram, ...]:
    """Merge `findProgramLazy` candidate lists across passes in first-seen order."""
    from zig_recipe.model import AggregatedProgram

    prog_order: list[tuple[str, ...]] = []
    prog_passes: dict[tuple[str, ...], list[PassInfo]] = {}
    for pr in pass_results:
        for names in pr.inspection.find_programs:
            if names not in prog_passes:
                prog_order.append(names)
                prog_passes[names] = []
            if pr.info not in prog_passes[names]:
                prog_passes[names].append(pr.info)

    result: list[AggregatedProgram] = []
    for names in prog_order:
        cls = classify_item_passes(
            prog_passes[names],
            partition,
            item_label=f"Build-time tool '{'|'.join(names)}'",
            warnings=warnings,
            narrowed_combo=interactions.programs.get(names) if interactions else None,
        )
        result.append(
            AggregatedProgram(
                names=names,
                usage=cls.usage,
                used_in=cls.used_in,
                target_conditions=cls.target_conditions,
                feature_conditions=cls.feature_conditions,
                target_feature_conditions=cls.target_feature_conditions,
            )
        )
    return tuple(result)

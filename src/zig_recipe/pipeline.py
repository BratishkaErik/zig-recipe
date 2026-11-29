"""End-to-end single- and multi-pass analysis pipeline."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from zig_recipe.aggregation import InteractionCombos
from zig_recipe.config import GentooOutputConfig, PassConfig, RecipeConfig
from zig_recipe.errors import ZigProcessError
from zig_recipe.model import FeatureConjunction, PassInfo, PassResult, RecipeModel
from zig_recipe.planner import (
    PassKind,
    build_baseline_invocations,
    build_variant_invocations,
    build_variant_subset_args,
    compatible_all_on_variants,
)
from zig_recipe.zig.cache import CacheDirs
from zig_recipe.zig.deps import (
    ResolvedDependencies,
    pack_git_dependencies_tarball,
    resolve_dependencies,
)
from zig_recipe.zig.inspector import BuildInspection, ZigInspector
from zig_recipe.zig.manifest import parse_manifest, resolve_project_paths

if TYPE_CHECKING:
    from zig_recipe.ui.progress import ProgressReporter

logger = logging.getLogger(__name__)


def _narrow_interaction_combo(
    *,
    compat_names: tuple[str, ...],
    predicate: Callable[[BuildInspection], bool],
    probe: Callable[[frozenset[str]], BuildInspection | None],
) -> FeatureConjunction:
    """Drop variants one by one until we find the smallest set where `predicate(insp)` still holds.

    Takes at most `len(compat_names)` probes (and zero probes when there are only 2 variants).
    """
    active = list(compat_names)
    if len(active) <= 2:
        return tuple(active)

    for name in list(active):
        if len(active) <= 2:
            break
        candidate = [n for n in active if n != name]
        insp = probe(frozenset(candidate))
        if insp is not None and predicate(insp):
            active = candidate
    return tuple(active)


def _resolve_all_on_interactions(
    *,
    pass_results: list[PassResult],
    effective_config: PassConfig,
    list_option_keys: frozenset[str],
    inspector: ZigInspector,
    project_dir: Path,
    build_zig: Path,
) -> InteractionCombos:
    """Find the smallest `A && B` variant set for items that only appeared in `__all_on__`."""
    all_on_res = next((pr for pr in pass_results if pr.info.kind is PassKind.ALL_ON), None)
    if all_on_res is None:
        return InteractionCombos()

    compat_names = tuple(
        v.name
        for v in compatible_all_on_variants(effective_config, list_option_keys=list_option_keys)
    )
    if len(compat_names) < 2:
        return InteractionCombos()

    non_all_on = [pr for pr in pass_results if pr.info.kind is not PassKind.ALL_ON]
    seen_pkgs = {h for pr in non_all_on for h in pr.inspection.used_package_hashes}
    seen_libs = {sl.name for pr in non_all_on for sl in pr.inspection.system_libraries}
    seen_progs = {p for pr in non_all_on for p in pr.inspection.find_programs}

    combo_pkgs = sorted(all_on_res.inspection.used_package_hashes - seen_pkgs)
    combo_libs = sorted({sl.name for sl in all_on_res.inspection.system_libraries} - seen_libs)
    combo_progs = [p for p in all_on_res.inspection.find_programs if p not in seen_progs]

    if not (combo_pkgs or combo_libs or combo_progs):
        return InteractionCombos()

    probe_cache: dict[frozenset[str], BuildInspection | None] = {}

    def _probe(subset: frozenset[str]) -> BuildInspection | None:
        if subset in probe_cache:
            return probe_cache[subset]
        args = build_variant_subset_args(
            effective_config, subset, list_option_keys=list_option_keys
        )
        try:
            insp = inspector.inspect(project_dir=project_dir, build_zig=build_zig, extra_args=args)
        except ZigProcessError:
            insp = None
        probe_cache[subset] = insp
        return insp

    return InteractionCombos(
        packages={
            pkg_hash: _narrow_interaction_combo(
                compat_names=compat_names,
                predicate=lambda insp, h=pkg_hash: h in insp.used_package_hashes,
                probe=_probe,
            )
            for pkg_hash in combo_pkgs
        },
        libraries={
            lib_name: _narrow_interaction_combo(
                compat_names=compat_names,
                predicate=lambda insp, n=lib_name: any(
                    sl.name == n for sl in insp.system_libraries
                ),
                probe=_probe,
            )
            for lib_name in combo_libs
        },
        programs={
            prog: _narrow_interaction_combo(
                compat_names=compat_names,
                predicate=lambda insp, p=prog: p in insp.find_programs,
                probe=_probe,
            )
            for prog in combo_progs
        },
    )


def analyze_project(
    *,
    project_path: Path,
    zig_exe: str | Path = "zig",
    cache_dir: Path | None = None,
    fetch: bool = True,
    zig_build_args: tuple[str, ...] = (),
    pass_config: PassConfig | None = None,
    recipe_config: RecipeConfig | None = None,
    tarball_dir: Path | None = None,
    progress: ProgressReporter | None = None,
) -> RecipeModel:
    """Parse manifest, fetch transitive dependencies, and inspect one or more build passes."""
    paths = resolve_project_paths(project_path)
    manifest = parse_manifest(paths.build_zig_zon)
    logger.info("Analyzing %s %s (%s)", manifest.name, manifest.version_raw, paths.root_dir)

    cache = CacheDirs.open(cache_dir)
    inspector = ZigInspector(zig_exe=zig_exe, cache=cache, progress=progress)
    logger.info("Detected Zig %s", inspector.version.raw)

    if fetch and manifest.dependencies:
        if progress is not None:
            progress.set_stage(f"Fetching dependencies for {manifest.name} {manifest.version_raw}")
        inspector.fetch_all(project_dir=paths.root_dir, build_zig=paths.build_zig)

    if progress is not None:
        progress.set_stage("Resolving dependency URLs")
    resolved_deps = resolve_dependencies(
        root_dir=paths.root_dir,
        root_manifest=manifest,
        packages_dir=cache.packages_dir,
    )

    if resolved_deps.git_commits:
        tarball_path = pack_git_dependencies_tarball(
            project_name=manifest.name,
            project_version=manifest.version_raw,
            git_packages=resolved_deps.git_commits,
            packages_dir=cache.packages_dir,
            output_dir=tarball_dir or cache.git_tarballs_dir,
        )
        resolved_deps = ResolvedDependencies(
            packages=resolved_deps.packages,
            tarball_tarball=tarball_path,
        )

    effective_config = (
        pass_config
        if pass_config is not None
        else (
            recipe_config.build
            if recipe_config is not None
            else PassConfig(base_args=zig_build_args)
        )
    )
    baseline_invocations = build_baseline_invocations(effective_config)
    estimated_total = len(baseline_invocations) + len(effective_config.variants)
    if progress is not None:
        progress.set_stage(
            f"Inspecting {manifest.name} ({estimated_total} pass"
            f"{'es' if estimated_total != 1 else ''})",
            total=estimated_total,
        )

    pass_results: list[PassResult] = []
    default_step_names: tuple[str, ...] = ("install",)
    has_explicit_test = any(v.name == "test" for v in effective_config.variants)

    # Run baseline/target passes first so we learn which -D options are lists vs scalars.
    for invocation in baseline_invocations:
        if progress is not None:
            progress.set_stage(f"Inspecting pass '{invocation.name}'", total=estimated_total)
        if invocation.kind is PassKind.TARGET:
            logger.info("Inspecting target '%s'...", invocation.target)
        cfg_path = inspector.inspect_configuration(
            project_dir=paths.root_dir,
            build_zig=paths.build_zig,
            extra_args=invocation.args,
        )
        base_insp = inspector.dump_configuration(cfg_path)
        found_defaults = tuple(s.name for s in base_insp.top_level_steps if s.is_default)
        default_step_names = found_defaults or ("install",)
        pass_results.append(
            PassResult(
                info=PassInfo(
                    name=invocation.name,
                    args=invocation.args,
                    steps=default_step_names,
                    kind=invocation.kind,
                    target=invocation.target,
                ),
                inspection=base_insp,
            )
        )

        # Trace `test` from the same Configuration binary unless disabled or overridden.
        has_separate_test = any(
            s.name == "test" and not s.is_default for s in base_insp.top_level_steps
        )
        if effective_config.check_test and has_separate_test and not has_explicit_test:
            test_insp = inspector.dump_configuration(cfg_path, step_names=("test",))
            pass_results.append(
                PassResult(
                    info=PassInfo(
                        name="test",
                        args=invocation.args,
                        steps=("test",),
                        kind=PassKind.TEST,
                        target=invocation.target,
                    ),
                    inspection=test_insp,
                )
            )
        if progress is not None:
            progress.advance_stage()

    list_option_keys = frozenset(
        opt.name for pr in pass_results for opt in pr.inspection.user_options if opt.is_list
    )
    variant_invocations = build_variant_invocations(
        effective_config, list_option_keys=list_option_keys
    )
    total_passes = len(baseline_invocations) + len(variant_invocations)

    for invocation in variant_invocations:
        if progress is not None:
            progress.set_stage(f"Inspecting pass '{invocation.name}'", total=total_passes)
        if invocation.kind is PassKind.ALL_ON:
            logger.info("Checking multi-variant interaction pass (all variants on)...")
            try:
                all_on_insp = inspector.inspect(
                    project_dir=paths.root_dir,
                    build_zig=paths.build_zig,
                    extra_args=invocation.args,
                )
            except ZigProcessError as exc:
                logger.warning(
                    "Skipping all-variants-on interaction check (options may be mutually "
                    "exclusive): %s",
                    exc,
                )
            else:
                pass_results.append(
                    PassResult(
                        info=PassInfo(
                            name=invocation.name,
                            args=invocation.args,
                            steps=default_step_names,
                            kind=PassKind.ALL_ON,
                            target=invocation.target,
                        ),
                        inspection=all_on_insp,
                    )
                )
        elif invocation.name == "test":
            logger.info("Inspecting variant 'test'...")
            cfg_path = inspector.inspect_configuration(
                project_dir=paths.root_dir,
                build_zig=paths.build_zig,
                extra_args=invocation.args,
            )
            probe = inspector.dump_configuration(cfg_path)
            has_test_step = any(s.name == "test" for s in probe.top_level_steps)
            if has_test_step:
                test_insp = inspector.dump_configuration(cfg_path, step_names=("test",))
                traced_steps: tuple[str, ...] = ("test",)
            else:
                test_insp = probe
                traced_steps = default_step_names
            pass_results.append(
                PassResult(
                    info=PassInfo(
                        name="test",
                        args=invocation.args,
                        steps=traced_steps,
                        kind=PassKind.VARIANT,
                        target=invocation.target,
                    ),
                    inspection=test_insp,
                )
            )
        else:
            logger.info("Inspecting variant '%s'...", invocation.name)
            var_insp = inspector.inspect(
                project_dir=paths.root_dir,
                build_zig=paths.build_zig,
                extra_args=invocation.args,
            )
            pass_results.append(
                PassResult(
                    info=PassInfo(
                        name=invocation.name,
                        args=invocation.args,
                        steps=default_step_names,
                        kind=PassKind.VARIANT,
                        target=invocation.target,
                    ),
                    inspection=var_insp,
                )
            )
        if progress is not None:
            progress.advance_stage()

    interactions = _resolve_all_on_interactions(
        pass_results=pass_results,
        effective_config=effective_config,
        list_option_keys=list_option_keys,
        inspector=inspector,
        project_dir=paths.root_dir,
        build_zig=paths.build_zig,
    )

    pkg_meta = recipe_config.package if recipe_config is not None else None
    effective_summary = (
        pkg_meta.description
        if pkg_meta is not None and pkg_meta.description is not None
        else manifest.summary
    )
    model = RecipeModel.from_passes(
        project_name=manifest.name,
        project_version=manifest.version_raw,
        summary=effective_summary,
        zig_version=inspector.version,
        dependencies=resolved_deps,
        pass_results=tuple(pass_results),
        pass_config=effective_config,
        homepage=pkg_meta.homepage if pkg_meta is not None else (),
        license=pkg_meta.license if pkg_meta is not None else None,
        gentoo_config=recipe_config.gentoo if recipe_config is not None else GentooOutputConfig(),
        interactions=interactions,
    )
    for warning in model.warnings:
        logger.warning("%s", warning)
    return model

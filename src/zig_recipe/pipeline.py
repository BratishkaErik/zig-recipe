"""End-to-end single- and multi-pass analysis pipeline."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from zig_recipe.aggregation import InteractionCombos
from zig_recipe.config import GentooOutputConfig, PassConfig, RecipeConfig, TargetSpec
from zig_recipe.errors import ZigProcessError
from zig_recipe.i18n import _, ngettext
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
    min_size: int = 2,
) -> FeatureConjunction:
    """Drop variants one by one until we find the smallest set where `predicate(insp)` still holds.

    Takes at most `len(compat_names)` probes (and zero when `len(compat_names) <= min_size`).
    """
    active = list(compat_names)
    if len(active) <= min_size:
        return tuple(active)

    for name in list(active):
        if len(active) <= min_size:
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
    """Narrow items that only appeared in `__all_on__` passes to their smallest variant set."""
    all_on_passes = [pr for pr in pass_results if pr.info.kind is PassKind.ALL_ON]
    if not all_on_passes:
        return InteractionCombos()

    compat_names = tuple(
        v.name
        for v in compatible_all_on_variants(effective_config, list_option_keys=list_option_keys)
    )
    if not compat_names:
        return InteractionCombos()

    non_all_on = [pr for pr in pass_results if pr.info.kind is not PassKind.ALL_ON]
    seen_pkgs = {h for pr in non_all_on for h in pr.inspection.used_package_hashes}
    seen_libs = {sl.name for pr in non_all_on for sl in pr.inspection.system_libraries}
    seen_progs = {p for pr in non_all_on for p in pr.inspection.find_programs}

    primary_target = effective_config.targets[0].target if effective_config.targets else None
    specs_by_target = {spec.target: spec for spec in effective_config.targets}

    pkg_combos: dict[str, FeatureConjunction] = {}
    lib_combos: dict[str, FeatureConjunction] = {}
    prog_combos: dict[tuple[str, ...], FeatureConjunction] = {}

    for all_on_res in all_on_passes:
        combo_pkgs = sorted(
            h for h in all_on_res.inspection.used_package_hashes - seen_pkgs if h not in pkg_combos
        )
        combo_libs = sorted(
            n
            for n in {sl.name for sl in all_on_res.inspection.system_libraries} - seen_libs
            if n not in lib_combos
        )
        combo_progs = [
            p
            for p in all_on_res.inspection.find_programs
            if p not in seen_progs and p not in prog_combos
        ]
        if not (combo_pkgs or combo_libs or combo_progs):
            continue

        is_primary = all_on_res.info.target == primary_target
        min_size = 2 if is_primary else 1
        target_spec = (
            specs_by_target.get(all_on_res.info.target)
            if all_on_res.info.target is not None
            else None
        )
        probe_cache: dict[frozenset[str], BuildInspection | None] = {}

        def _probe(
            subset: frozenset[str],
            *,
            _cache: dict[frozenset[str], BuildInspection | None] = probe_cache,
            _spec: TargetSpec | None = target_spec,
        ) -> BuildInspection | None:
            if subset in _cache:
                return _cache[subset]
            args = build_variant_subset_args(
                effective_config,
                subset,
                target_spec=_spec,
                list_option_keys=list_option_keys,
            )
            try:
                insp = inspector.inspect(
                    project_dir=project_dir, build_zig=build_zig, extra_args=args
                )
            except ZigProcessError:
                insp = None
            _cache[subset] = insp
            return insp

        for pkg_hash in combo_pkgs:
            pkg_combos[pkg_hash] = _narrow_interaction_combo(
                compat_names=compat_names,
                predicate=lambda insp, h=pkg_hash: h in insp.used_package_hashes,
                probe=_probe,
                min_size=min_size,
            )
        for lib_name in combo_libs:
            lib_combos[lib_name] = _narrow_interaction_combo(
                compat_names=compat_names,
                predicate=lambda insp, n=lib_name: any(
                    sl.name == n for sl in insp.system_libraries
                ),
                probe=_probe,
                min_size=min_size,
            )
        for prog in combo_progs:
            prog_combos[prog] = _narrow_interaction_combo(
                compat_names=compat_names,
                predicate=lambda insp, p=prog: p in insp.find_programs,
                probe=_probe,
                min_size=min_size,
            )

    return InteractionCombos(packages=pkg_combos, libraries=lib_combos, programs=prog_combos)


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
    logger.info(
        _("Analyzing {name} {version} ({path})").format(
            name=manifest.name, version=manifest.version_raw, path=paths.root_dir
        )
    )

    cache = CacheDirs.open(cache_dir)
    inspector = ZigInspector(zig_exe=zig_exe, cache=cache, progress=progress)
    logger.info(_("Detected Zig {version}").format(version=inspector.version.raw))

    if fetch and manifest.dependencies:
        if progress is not None:
            progress.set_stage(
                _("Fetching dependencies for {name} {version}").format(
                    name=manifest.name, version=manifest.version_raw
                )
            )
        inspector.fetch_all(project_dir=paths.root_dir, build_zig=paths.build_zig)

    if progress is not None:
        progress.set_stage(_("Resolving dependency URLs"))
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
            ngettext(
                "Inspecting {name} ({count} pass)",
                "Inspecting {name} ({count} passes)",
                estimated_total,
            ).format(name=manifest.name, count=estimated_total),
            total=estimated_total,
        )

    pass_results: list[PassResult] = []
    default_step_names: tuple[str, ...] = ("install",)
    has_explicit_test = any(v.name == "test" for v in effective_config.variants)

    # Run baseline/target passes first so we learn which -D options are lists vs scalars.
    for invocation in baseline_invocations:
        if progress is not None:
            progress.set_stage(
                _("Inspecting pass '{name}'").format(name=invocation.name), total=estimated_total
            )
        if invocation.kind is PassKind.TARGET:
            logger.info(_("Inspecting target '{target}'...").format(target=invocation.target))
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
            progress.set_stage(
                _("Inspecting pass '{name}'").format(name=invocation.name), total=total_passes
            )
        if invocation.kind is PassKind.ALL_ON:
            if invocation.target:
                logger.info(
                    _(
                        "Checking multi-variant interaction pass for '{target}' "
                        "(all variants on)..."
                    ).format(target=invocation.target)
                )
            else:
                logger.info(_("Checking multi-variant interaction pass (all variants on)..."))
            try:
                all_on_insp = inspector.inspect(
                    project_dir=paths.root_dir,
                    build_zig=paths.build_zig,
                    extra_args=invocation.args,
                )
            except ZigProcessError as exc:
                if invocation.target:
                    logger.warning(
                        _(
                            "Skipping all-variants-on interaction check for '{target}' "
                            "(options may be mutually exclusive): {exc}"
                        ).format(target=invocation.target, exc=exc)
                    )
                else:
                    logger.warning(
                        _(
                            "Skipping all-variants-on interaction check "
                            "(options may be mutually exclusive): {exc}"
                        ).format(exc=exc)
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
            logger.info(_("Inspecting variant 'test'..."))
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
            logger.info(_("Inspecting variant '{name}'...").format(name=invocation.name))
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

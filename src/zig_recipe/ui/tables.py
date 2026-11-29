"""Rich table rendering for `zig-recipe inspect`."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.table import Table

from zig_recipe.i18n import _
from zig_recipe.model import FeatureConjunction, RecipeModel, UsageKind
from zig_recipe.targets import TargetCondition, TargetFeatureCondition

if TYPE_CHECKING:
    from rich.console import Console


def _format_usage_cell(
    usage: UsageKind,
    used_in: tuple[str, ...],
    target_conditions: tuple[TargetCondition, ...] = (),
    feature_conditions: tuple[FeatureConjunction, ...] = (),
    target_feature_conditions: tuple[TargetFeatureCondition, ...] = (),
) -> str:
    if usage is UsageKind.CONDITIONAL:
        parts = [c.format_short() for c in target_conditions]
        parts.extend(tf.format_short() for tf in target_feature_conditions)
        if feature_conditions:
            parts.extend(" && ".join(conj) for conj in feature_conditions)
        elif not target_feature_conditions:
            parts.extend(used_in)
        return _("conditional ({details})").format(details=", ".join(parts))
    return usage.value


def print_inspect_tables(console: Console, model: RecipeModel) -> None:
    """Print human-readable Rich summary tables for an analyzed project."""
    console.print(
        f"[bold]{model.project_name}[/bold] {model.project_version} (Zig {model.zig_version.raw})"
    )
    if model.summary:
        console.print(_("Summary: {value}").format(value=model.summary))
    if model.homepage:
        console.print(_("Homepage: {value}").format(value=" ".join(model.homepage)))
    if model.license:
        console.print(_("License: {value}").format(value=model.license))
    pass_names = ", ".join(p.name for p in model.passes)
    console.print(_("Passes: {value}").format(value=pass_names))
    c_answer = _("yes") if model.has_c_sources else _("no")
    console.print(_("C/C++ sources detected: {value}").format(value=c_answer))

    if model.packages:
        dep_table = Table(title=_("Dependencies"))
        dep_table.add_column(_("Name / Hash"))
        dep_table.add_column(_("Kind"))
        dep_table.add_column(_("Usage"))
        dep_table.add_column(_("URL"))
        for pkg in model.packages:
            dep_table.add_row(
                pkg.name or pkg.hash[:16],
                pkg.kind,
                _format_usage_cell(
                    pkg.usage,
                    pkg.used_in,
                    pkg.target_conditions,
                    pkg.feature_conditions,
                    pkg.target_feature_conditions,
                ),
                pkg.url,
            )
        console.print(dep_table)

    if model.user_options:
        opt_table = Table(title=_("Build Options"))
        opt_table.add_column(_("Option"))
        opt_table.add_column(_("Type"))
        opt_table.add_column(_("Description"))
        for opt in model.user_options:
            opt_table.add_row(
                f"-D{opt.name}",
                opt.formatted_type,
                opt.description,
            )
        console.print(opt_table)

    if model.system_libraries:
        lib_table = Table(title=_("System Libraries"))
        lib_table.add_column(_("Library"))
        lib_table.add_column(_("Usage"))
        lib_table.add_column(_("pkg-config"))
        lib_table.add_column(_("Used By"))
        for lib in model.system_libraries:
            users = ", ".join(f"{u.kind.replace('_', '-')} {u.name}" for u in lib.used_by)
            lib_table.add_row(
                lib.name,
                _format_usage_cell(
                    lib.usage,
                    lib.used_in,
                    lib.target_conditions,
                    lib.feature_conditions,
                    lib.target_feature_conditions,
                ),
                lib.use_pkg_config,
                users,
            )
        console.print(lib_table)

    if model.system_integrations:
        si_table = Table(title=_("System Integrations"))
        si_table.add_column(_("Name"))
        si_table.add_column(_("Enabled with --system"))
        for si in model.system_integrations:
            si_table.add_row(si.name, _("yes") if si.enabled else _("no"))
        console.print(si_table)

    if model.top_level_steps:
        step_table = Table(title=_("Top-Level Steps"))
        step_table.add_column(_("Step"))
        step_table.add_column(_("Default"))
        step_table.add_column(_("Description"))
        for step in model.top_level_steps:
            step_table.add_row(step.name, "*" if step.is_default else "", step.description)
        console.print(step_table)

    if model.warnings:
        for warning in model.warnings:
            console.print(f"[yellow]{_('Warning:')}[/yellow] {warning}")

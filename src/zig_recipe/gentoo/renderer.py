"""Gentoo EAPI 8 ebuild renderer (`IUSE`, `src_configure()`, and Jinja2 templates)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from textwrap import wrap
from typing import Any

from zig_recipe import __version__
from zig_recipe.gentoo.atoms import GentooAtomResolver
from zig_recipe.gentoo.packages import (
    VALID_USE_FLAG_RE,
    CommentStyle,
    UnusedDepsMode,
    build_zbs_package_plan,
    format_use_condition,
    render_gentoo_deps_only,
    resolve_unused_deps_mode,
)
from zig_recipe.gentoo.targets import format_gentoo_condition_hint
from zig_recipe.jinja import make_jinja_env
from zig_recipe.model import RecipeModel
from zig_recipe.zig.inspector import LibraryUser, UserOption, ZigVersion

__all__ = [
    "CommentStyle",
    "UnusedDepsMode",
    "build_gentoo_context",
    "default_gentoo_filename",
    "gentoo_zig_slot",
    "render_gentoo_deps_only",
    "render_gentoo_ebuild",
    "resolve_unused_deps_mode",
]


def _format_library_users(users: tuple[LibraryUser, ...]) -> str:
    return ", ".join(f"({u.kind.replace('_', '-')}) {u.name}" for u in users)


def _format_item_condition(item: Any) -> str:
    return format_gentoo_condition_hint(
        item.used_in,
        getattr(item, "target_conditions", ()),
        getattr(item, "feature_conditions", ()),
        getattr(item, "target_feature_conditions", ()),
    )


def _atom_suffix(hint: str | None) -> str:
    return f" -> {hint}" if hint else ""


def _format_detected_deps_lines(
    model: RecipeModel,
    *,
    comments: CommentStyle,
    library_atoms: dict[str, str],
    program_atoms: dict[tuple[str, ...], str],
) -> tuple[str, ...]:
    """Format `# Detected system libraries` and `# Detected build-time tools` comment lines."""
    if comments is CommentStyle.NONE or not (model.system_libraries or model.find_programs):
        return ()

    lines: list[str] = []
    if comments is CommentStyle.FULL:
        if model.system_libraries:
            lines.append("# Detected system libraries:")
            for lib in model.always_libraries:
                details = f" ({lib.pkg_config_hint})" if lib.pkg_config_hint else ""
                atom = _atom_suffix(library_atoms.get(lib.name))
                lines.append(
                    f"# * {lib.name}{details}{atom}, used by: {_format_library_users(lib.used_by)}."
                )
            for lib in model.conditional_libraries:
                cond = _format_item_condition(lib)
                details = f"{cond}, {lib.pkg_config_hint}" if lib.pkg_config_hint else cond
                atom = _atom_suffix(library_atoms.get(lib.name))
                users = _format_library_users(lib.used_by)
                lines.append(f"# * {lib.name} ({details}){atom}, used by: {users}.")
        if model.find_programs:
            if lines:
                lines.append("")
            lines.append("# Detected build-time tools:")
            for prog in model.always_programs:
                lines.append(
                    f"# * {' | '.join(prog.names)}{_atom_suffix(program_atoms.get(prog.names))}"
                )
            for prog in model.conditional_programs:
                cond = _format_item_condition(prog)
                atom = _atom_suffix(program_atoms.get(prog.names))
                lines.append(f"# * {' | '.join(prog.names)} ({cond}){atom}")
        return tuple(lines)

    # Compact style: one summary line per category.
    if model.always_libraries:
        items = [
            f"{lib.name}{_atom_suffix(library_atoms.get(lib.name))}"
            for lib in model.always_libraries
        ]
        lines.append(f"# Detected system libraries: {', '.join(items)}")
    if model.conditional_libraries:
        items = [
            f"{lib.name} ({_format_item_condition(lib)}){_atom_suffix(library_atoms.get(lib.name))}"
            for lib in model.conditional_libraries
        ]
        lines.append(f"# Conditional system libraries: {', '.join(items)}")
    if model.always_programs:
        items = [
            f"{'|'.join(prog.names)}{_atom_suffix(program_atoms.get(prog.names))}"
            for prog in model.always_programs
        ]
        lines.append(f"# Detected build-time tools: {', '.join(items)}")
    if model.conditional_programs:
        items = [
            f"{'|'.join(prog.names)} ({_format_item_condition(prog)})"
            f"{_atom_suffix(program_atoms.get(prog.names))}"
            for prog in model.conditional_programs
        ]
        lines.append(f"# Conditional build-time tools: {', '.join(items)}")
    return tuple(lines)


def gentoo_zig_slot(version: ZigVersion) -> str:
    """Map a ZigVersion to Gentoo's ZIG_SLOT value (`9999` for prereleases, else `major.minor`)."""
    return "9999" if version.is_live else version.major_minor


def default_gentoo_filename(model: RecipeModel) -> str:
    """Generate default Gentoo ebuild filename `<name>-<version>.ebuild`."""
    safe_name = model.project_name.replace("_", "-")
    return f"{safe_name}-{model.project_version}.ebuild"


def _parse_d_option(arg: str) -> tuple[str, str | None] | None:
    """Parse `-Dname=val` or `-Dname` into `(name, val)` (None if not a `-D` flag)."""
    if not arg.startswith("-D") or len(arg) <= 2:
        return None
    body = arg[2:]
    if "=" in body:
        name, val = body.split("=", 1)
        return (name, val)
    return (body, None)


@dataclass(frozen=True, slots=True)
class VariantBranch:
    """One `use <flag>` branch inside a `src_configure` conditional."""

    flag: str
    args: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VariantIfBlock:
    """An `if use ...; then ... [elif ...] [else ...] fi` block in `src_configure`."""

    branches: tuple[VariantBranch, ...]
    else_args: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _GentooConfigurePlan:
    iuse: tuple[str, ...]
    required_use: tuple[str, ...]
    restrict_test: bool
    base_zbs_args: tuple[str, ...]
    variant_zbs_args: tuple[str, ...]
    variant_if_blocks: tuple[VariantIfBlock, ...]
    remaining_options: tuple[UserOption, ...]


def _build_gentoo_configure(model: RecipeModel) -> _GentooConfigurePlan:
    integration_names = {si.name for si in model.system_integrations}
    list_option_keys = frozenset(opt.name for opt in model.user_options if opt.is_list)
    configured_options: set[str] = set()

    valid_variants = [v for v in model.pass_config.variants if VALID_USE_FLAG_RE.match(v.name)]

    # Track which variants touch each scalar -D<key> (list options are additive, not conflicting).
    scalar_on_variants: dict[str, list[str]] = {}
    all_scalar_variant_keys: set[str] = set()
    for variant in valid_variants:
        on_scalar_keys: set[str] = set()
        for arg in variant.on_args:
            parsed = _parse_d_option(arg)
            if parsed is not None and parsed[0] not in list_option_keys:
                all_scalar_variant_keys.add(parsed[0])
                on_scalar_keys.add(parsed[0])
        for arg in variant.off_args:
            parsed = _parse_d_option(arg)
            if parsed is not None and parsed[0] not in list_option_keys:
                all_scalar_variant_keys.add(parsed[0])
        for key in sorted(on_scalar_keys):
            scalar_on_variants.setdefault(key, []).append(variant.name)

    base_zbs_args: list[str] = []
    overridden_base_d: dict[str, str] = {}
    overridden_base_arg: dict[str, str] = {}
    for arg in model.pass_config.base_args:
        if arg.startswith("-fsys=") and arg[6:] in integration_names:
            continue
        parsed = _parse_d_option(arg)
        if parsed is not None:
            key, val = parsed
            if key in all_scalar_variant_keys:
                if val is not None:
                    overridden_base_d[key] = val
                overridden_base_arg[key] = arg
                continue
            configured_options.add(key)
        base_zbs_args.append(arg)

    iuse_list: list[str] = []
    required_use: list[str] = []
    variant_zbs_args: list[str] = []
    variant_if_blocks: list[VariantIfBlock] = []
    handled_variants: set[str] = set()
    variants_by_name = {v.name: v for v in valid_variants}

    for variant in valid_variants:
        iuse_list.append(variant.name)
        for arg in (*variant.on_args, *variant.off_args):
            parsed = _parse_d_option(arg)
            if parsed is not None:
                configured_options.add(parsed[0])

    # Group mutually exclusive variants that set the same scalar -D<key> into if/elif/else.
    for key, names in scalar_on_variants.items():
        if len(names) < 2:
            continue
        group = [variants_by_name[n] for n in names if n not in handled_variants]
        if len(group) < 2:
            continue
        for v in group:
            handled_variants.add(v.name)
        required_use.append(f"?? ( {' '.join(v.name for v in group)} )")
        if key in overridden_base_arg:
            else_args: tuple[str, ...] = (overridden_base_arg[key],)
        else:
            unique_offs = {v.off_args for v in group if v.off_args}
            else_args = next(iter(unique_offs)) if len(unique_offs) == 1 else ()
        variant_if_blocks.append(
            VariantIfBlock(
                branches=tuple(VariantBranch(flag=v.name, args=v.on_args) for v in group),
                else_args=else_args,
            )
        )

    for variant in valid_variants:
        if variant.name in handled_variants:
            continue

        if len(variant.on_args) == 1 and len(variant.off_args) == 1:
            on_opt = _parse_d_option(variant.on_args[0])
            off_opt = _parse_d_option(variant.off_args[0])
            if (
                on_opt is not None
                and off_opt is not None
                and on_opt[0] == off_opt[0]
                and on_opt[0] not in list_option_keys
                and on_opt[1] is not None
                and off_opt[1] is not None
            ):
                variant_zbs_args.append(
                    f"-D{on_opt[0]}=$(usex {variant.name} {on_opt[1]} {off_opt[1]})"
                )
                continue
        if len(variant.on_args) == 1 and not variant.off_args:
            on_opt = _parse_d_option(variant.on_args[0])
            if (
                on_opt is not None
                and on_opt[0] not in list_option_keys
                and on_opt[1] is not None
                and on_opt[0] in overridden_base_d
            ):
                off_val = overridden_base_d[on_opt[0]]
                variant_zbs_args.append(
                    f"-D{on_opt[0]}=$(usex {variant.name} {on_opt[1]} {off_val})"
                )
                continue
            variant_zbs_args.append(f"$(usev {variant.name} {variant.on_args[0]})")
            continue

        variant_if_blocks.append(
            VariantIfBlock(
                branches=(VariantBranch(flag=variant.name, args=variant.on_args),),
                else_args=variant.off_args,
            )
        )

    has_test_only_items = (
        any("test" in p.used_in for p in model.conditional_tarballs)
        or any("test" in lib.used_in for lib in model.conditional_libraries)
        or any("test" in prog.used_in for prog in model.conditional_programs)
    )
    if has_test_only_items and "test" not in iuse_list:
        iuse_list.append("test")

    iuse = tuple(sorted(set(iuse_list)))
    restrict_test = "test" in iuse

    remaining_options = tuple(
        opt for opt in model.user_options if opt.name not in configured_options
    )
    return _GentooConfigurePlan(
        iuse=iuse,
        required_use=tuple(required_use),
        restrict_test=restrict_test,
        base_zbs_args=tuple(base_zbs_args),
        variant_zbs_args=tuple(variant_zbs_args),
        variant_if_blocks=tuple(variant_if_blocks),
        remaining_options=remaining_options,
    )


def _format_gentoo_homepage(urls: tuple[str, ...]) -> str:
    if not urls:
        return "TODO"
    if len(urls) == 1:
        return urls[0]
    return "\n" + "".join(f"\t{url}\n" for url in urls)


def build_gentoo_context(
    model: RecipeModel,
    *,
    comments: CommentStyle = CommentStyle.FULL,
    unused_deps: UnusedDepsMode | None = None,
    use_zbs_packages: bool = False,
    year: int | None = None,
    atom_resolver: GentooAtomResolver | None = None,
) -> dict[str, Any]:
    """Build template context for Gentoo EAPI 8 ebuild rendering."""
    effective_unused = resolve_unused_deps_mode(comments, unused_deps)
    current_year = year if year is not None else datetime.now(UTC).year
    explicitly_disabled_sys = {
        arg[len("-fno-sys=") :]
        for arg in model.pass_config.base_args
        if arg.startswith("-fno-sys=")
    }
    enabled_integrations = tuple(
        si
        for si in model.system_integrations
        if si.enabled and si.name not in explicitly_disabled_sys
    )
    disabled_integrations = tuple(
        si
        for si in model.system_integrations
        if not si.enabled and si.name not in explicitly_disabled_sys
    )
    cfg_plan = _build_gentoo_configure(model)
    pkg_plan = build_zbs_package_plan(model, unused_deps=effective_unused, comments=comments)

    library_atoms: dict[str, str] = {}
    program_atoms: dict[tuple[str, ...], str] = {}
    if comments is not CommentStyle.NONE and (model.system_libraries or model.find_programs):
        resolver = atom_resolver if atom_resolver is not None else GentooAtomResolver()
        for lib in model.system_libraries:
            hint = resolver.resolve_library(lib).format_hint()
            if hint is not None:
                library_atoms[lib.name] = hint
        for prog in model.find_programs:
            hint = resolver.resolve_program(prog).format_hint()
            if hint is not None:
                program_atoms[prog.names] = hint

    detected_deps_lines = _format_detected_deps_lines(
        model,
        comments=comments,
        library_atoms=library_atoms,
        program_atoms=program_atoms,
    )

    always_tarballs = model.always_tarballs
    conditional_tarballs = model.conditional_tarballs
    unused_tarballs = model.unused_tarballs
    used_tarballs = model.used_tarballs
    git_commits = model.git_commits

    has_active_tarballs = bool(
        used_tarballs or (unused_tarballs and effective_unused is UnusedDepsMode.KEEP)
    )
    has_zbs_entries = bool(
        used_tarballs
        or (unused_tarballs and effective_unused is not UnusedDepsMode.DROP)
        or git_commits
    )
    has_configure_body = bool(
        cfg_plan.base_zbs_args
        or cfg_plan.variant_zbs_args
        or cfg_plan.variant_if_blocks
        or cfg_plan.remaining_options
        or enabled_integrations
        or disabled_integrations
    )
    has_none_configure_body = bool(
        cfg_plan.base_zbs_args
        or cfg_plan.variant_zbs_args
        or cfg_plan.variant_if_blocks
        or enabled_integrations
        or disabled_integrations
    )

    return {
        "generator_version": __version__,
        "year": current_year,
        "comments": comments.value,
        "unused_deps": effective_unused.value,
        "use_zbs_packages": use_zbs_packages,
        "model": model,
        "project_name": model.project_name,
        "project_version": model.project_version,
        "summary": model.summary,
        "homepage": _format_gentoo_homepage(model.homepage),
        "license": model.gentoo_config.license or model.license or "TODO",
        "keywords": model.gentoo_config.keywords or "~amd64",
        "src_uri_entries": model.gentoo_config.src_uri,
        "zig_slot": gentoo_zig_slot(model.zig_version),
        "needs_llvm": model.has_c_sources,
        "iuse": cfg_plan.iuse,
        "required_use": cfg_plan.required_use,
        "restrict_test": cfg_plan.restrict_test,
        "base_zbs_args": cfg_plan.base_zbs_args,
        "variant_zbs_args": cfg_plan.variant_zbs_args,
        "variant_if_blocks": cfg_plan.variant_if_blocks,
        "remaining_options": cfg_plan.remaining_options,
        "has_configure_body": has_configure_body,
        "has_none_configure_body": has_none_configure_body,
        "used_tarballs": used_tarballs,
        "always_tarballs": always_tarballs,
        "conditional_tarballs": conditional_tarballs,
        "unused_tarballs": unused_tarballs,
        "always_pkg_entries": pkg_plan.always_entries,
        "conditional_pkg_entries": pkg_plan.conditional_entries,
        "unused_pkg_entries": pkg_plan.unused_entries,
        "conditional_src_uri_groups": pkg_plan.conditional_src_uri_groups,
        "conditional_src_uri_lines": pkg_plan.conditional_src_uri_lines,
        "has_zbs_packages": pkg_plan.has_packages,
        "has_active_tarballs": has_active_tarballs,
        "has_zbs_entries": has_zbs_entries,
        "git_commits": git_commits,
        "tarball_tarball": str(model.tarball_tarball) if model.tarball_tarball else None,
        "system_libraries": model.system_libraries,
        "always_libraries": model.always_libraries,
        "conditional_libraries": model.conditional_libraries,
        "library_atoms": library_atoms,
        "find_programs": model.find_programs,
        "always_programs": model.always_programs,
        "conditional_programs": model.conditional_programs,
        "program_atoms": program_atoms,
        "detected_deps_lines": detected_deps_lines,
        "user_options": model.user_options,
        "system_integrations": model.system_integrations,
        "enabled_integrations": enabled_integrations,
        "disabled_integrations": disabled_integrations,
        "top_level_steps": model.top_level_steps,
    }


def render_gentoo_ebuild(
    model: RecipeModel,
    *,
    comments: CommentStyle = CommentStyle.FULL,
    unused_deps: UnusedDepsMode | None = None,
    use_zbs_packages: bool = False,
    template_path: Path | None = None,
    year: int | None = None,
    atom_resolver: GentooAtomResolver | None = None,
) -> str:
    """Render a Gentoo EAPI 8 ebuild using a built-in or custom Jinja2 template."""
    effective_unused = resolve_unused_deps_mode(comments, unused_deps)
    if template_path is not None:
        template_text = template_path.read_text(encoding="utf-8")
    else:
        template_name = f"gentoo_{comments.value}.ebuild.j2"
        template_text = (
            resources.files("zig_recipe.gentoo.templates")
            .joinpath(template_name)
            .read_text(encoding="utf-8")
        )

    env = make_jinja_env()
    env.filters["wrap_lines"] = lambda text, width=70: wrap(str(text), width=width)
    env.filters["option_type"] = lambda opt: opt.formatted_type
    env.filters["library_users"] = _format_library_users
    env.filters["use_condition"] = format_use_condition
    env.filters["item_condition"] = lambda item: format_gentoo_condition_hint(
        item.used_in,
        getattr(item, "target_conditions", ()),
        getattr(item, "feature_conditions", ()),
        getattr(item, "target_feature_conditions", ()),
    )
    template = env.from_string(template_text)
    context = build_gentoo_context(
        model,
        comments=comments,
        unused_deps=effective_unused,
        use_zbs_packages=use_zbs_packages,
        year=year,
        atom_resolver=atom_resolver,
    )
    return template.render(**context)

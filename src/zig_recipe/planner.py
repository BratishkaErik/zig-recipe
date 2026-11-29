"""Turn a PassConfig into the list of `zig build` runs to execute."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from zig_recipe.config import PassConfig, TargetSpec, VariantSpec


class PassKind(StrEnum):
    """What kind of pass this is (baseline, target, variant, test, or all-on probe)."""

    DEFAULT = "default"
    TARGET = "target"
    VARIANT = "variant"
    TEST = "test"
    ALL_ON = "all_on"


@dataclass(frozen=True, slots=True)
class PlannedInvocation:
    """One `zig build --print-configuration-path` run to execute."""

    name: str
    args: tuple[str, ...]
    kind: PassKind = PassKind.DEFAULT
    target: str | None = None


def _d_option_key(arg: str) -> str | None:
    """Extract `name` from `-Dname` or `-Dname=value`, or None for other flags."""
    if not arg.startswith("-D") or len(arg) <= 2:
        return None
    body = arg[2:]
    return body.split("=", 1)[0]


def _merge_zig_args(
    base: tuple[str, ...],
    overlay: tuple[str, ...],
    *,
    list_option_keys: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Merge `overlay` onto `base`, replacing overridden scalar `-D<name>` options.

    Zig's `std.Build` treats repeated scalar `-Dname=a -Dname=b` as a list error,
    so we drop overridden scalar keys from `base`. Options in `list_option_keys`
    (`list`, `enum_list`, `lazy_path_list`) are kept additive instead.
    """
    overlay_scalar_keys = {
        key
        for arg in overlay
        if (key := _d_option_key(arg)) is not None and key not in list_option_keys
    }
    filtered = [arg for arg in base if _d_option_key(arg) not in overlay_scalar_keys]
    return tuple(filtered) + overlay


def compatible_all_on_variants(
    config: PassConfig,
    *,
    list_option_keys: frozenset[str] = frozenset(),
) -> tuple[VariantSpec, ...]:
    """Return variants that don't clash on a scalar `-D` option and can run together."""
    d_key_counts: dict[str, int] = {}
    for variant in config.variants:
        scalar_keys = {
            k
            for arg in variant.on_args
            if (k := _d_option_key(arg)) is not None and k not in list_option_keys
        }
        for key in scalar_keys:
            d_key_counts[key] = d_key_counts.get(key, 0) + 1
    colliding_keys = {k for k, count in d_key_counts.items() if count > 1}
    return tuple(
        v
        for v in config.variants
        if not any(_d_option_key(arg) in colliding_keys for arg in v.on_args)
    )


def _primary_base_and_target(
    config: PassConfig,
    *,
    list_option_keys: frozenset[str] = frozenset(),
) -> tuple[tuple[str, ...], str | None]:
    if config.targets:
        primary_spec = config.targets[0]
        primary_base = _merge_zig_args(
            config.base_args,
            (f"-Dtarget={primary_spec.target}", *primary_spec.args),
            list_option_keys=list_option_keys,
        )
        return (primary_base, primary_spec.target)
    return (config.base_args, None)


def build_variant_subset_args(
    config: PassConfig,
    enabled_names: frozenset[str],
    *,
    target_spec: TargetSpec | None = None,
    list_option_keys: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Build `zig build` args on `target_spec` (or primary target) with `enabled_names` on."""
    if target_spec is not None:
        base = _merge_zig_args(
            config.base_args,
            (f"-Dtarget={target_spec.target}", *target_spec.args),
            list_option_keys=list_option_keys,
        )
    else:
        base, _ = _primary_base_and_target(config, list_option_keys=list_option_keys)
    on_args = tuple(arg for v in config.variants if v.name in enabled_names for arg in v.on_args)
    off_args = tuple(
        arg for v in config.variants if v.name not in enabled_names for arg in v.off_args
    )
    with_off = _merge_zig_args(base, off_args, list_option_keys=list_option_keys)
    return _merge_zig_args(with_off, on_args, list_option_keys=list_option_keys)


def build_baseline_invocations(
    config: PassConfig,
    *,
    list_option_keys: frozenset[str] = frozenset(),
) -> tuple[PlannedInvocation, ...]:
    """Plan only the baseline (`default` or `target:*`) runs."""
    all_off = tuple(arg for v in config.variants for arg in v.off_args)
    if config.targets:
        return tuple(
            PlannedInvocation(
                name=f"target:{spec.target}",
                args=_merge_zig_args(
                    _merge_zig_args(
                        config.base_args,
                        (f"-Dtarget={spec.target}", *spec.args),
                        list_option_keys=list_option_keys,
                    ),
                    all_off,
                    list_option_keys=list_option_keys,
                ),
                kind=PassKind.TARGET,
                target=spec.target,
            )
            for spec in config.targets
        )
    return (
        PlannedInvocation(
            name="default",
            args=_merge_zig_args(config.base_args, all_off, list_option_keys=list_option_keys),
            kind=PassKind.DEFAULT,
        ),
    )


def build_variant_invocations(
    config: PassConfig,
    *,
    list_option_keys: frozenset[str] = frozenset(),
) -> tuple[PlannedInvocation, ...]:
    """Plan the per-variant runs and the `__all_on__` probe (using known list option types)."""
    primary_base, primary_target = _primary_base_and_target(
        config, list_option_keys=list_option_keys
    )
    invocations: list[PlannedInvocation] = []

    for variant in config.variants:
        other_off = tuple(
            arg for other in config.variants if other.name != variant.name for arg in other.off_args
        )
        base_with_off = _merge_zig_args(primary_base, other_off, list_option_keys=list_option_keys)
        invocations.append(
            PlannedInvocation(
                name=variant.name,
                args=_merge_zig_args(
                    base_with_off, variant.on_args, list_option_keys=list_option_keys
                ),
                kind=PassKind.VARIANT,
                target=primary_target,
            )
        )

    compatible_variants = compatible_all_on_variants(config, list_option_keys=list_option_keys)
    compat_names = frozenset(v.name for v in compatible_variants)
    if len(compatible_variants) >= 2:
        invocations.append(
            PlannedInvocation(
                name="__all_on__",
                args=build_variant_subset_args(
                    config, compat_names, list_option_keys=list_option_keys
                ),
                kind=PassKind.ALL_ON,
                target=primary_target,
            )
        )
    # On secondary targets (where individual variants aren't run), one all-on pass catches
    # target+variant dependencies without running the full T x V matrix.
    if compat_names and len(config.targets) > 1:
        for spec in config.targets[1:]:
            invocations.append(
                PlannedInvocation(
                    name=f"__all_on__:{spec.target}",
                    args=build_variant_subset_args(
                        config,
                        compat_names,
                        target_spec=spec,
                        list_option_keys=list_option_keys,
                    ),
                    kind=PassKind.ALL_ON,
                    target=spec.target,
                )
            )

    return tuple(invocations)


def build_zig_invocations(
    config: PassConfig,
    *,
    list_option_keys: frozenset[str] = frozenset(),
) -> tuple[PlannedInvocation, ...]:
    """Plan all `zig build` runs: baseline/targets, each variant, and the all-on probe."""
    return build_baseline_invocations(
        config, list_option_keys=list_option_keys
    ) + build_variant_invocations(config, list_option_keys=list_option_keys)

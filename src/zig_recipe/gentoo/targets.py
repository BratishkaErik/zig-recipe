"""Map Zig target conditions to Gentoo ARCH, kernel_*, and elibc_* flags."""

from __future__ import annotations

from zig_recipe.targets import TargetCondition, TargetFeatureCondition

ZIG_CPU_TO_GENTOO_ARCH: dict[str, str] = {
    "x86_64": "amd64",
    "x86": "x86",
    "aarch64": "arm64",
    "aarch64_be": "arm64",
    "arm": "arm",
    "armeb": "arm",
    "thumb": "arm",
    "thumbeb": "arm",
    "riscv64": "riscv",
    "riscv32": "riscv",
    "powerpc64le": "ppc64",
    "powerpc64": "ppc64",
    "powerpc": "ppc",
    "loongarch64": "loong",
    "s390x": "s390",
    "sparc64": "sparc",
    "mips64": "mips",
    "mips64el": "mips",
    "mips": "mips",
    "mipsel": "mips",
    "hppa": "hppa",
    "m68k": "m68k",
}

ZIG_OS_TO_GENTOO_KERNEL: dict[str, str] = {
    "linux": "kernel_linux",
    "macos": "kernel_Darwin",
    "freebsd": "kernel_FreeBSD",
    "openbsd": "kernel_OpenBSD",
    "netbsd": "kernel_NetBSD",
    "windows": "kernel_Winnt",
}

ZIG_ABI_TO_GENTOO_ELIBC: dict[str, str] = {
    "gnu": "elibc_glibc",
    "gnueabi": "elibc_glibc",
    "gnueabihf": "elibc_glibc",
    "gnuabin32": "elibc_glibc",
    "gnuabi64": "elibc_glibc",
    "musl": "elibc_musl",
    "musleabi": "elibc_musl",
    "musleabihf": "elibc_musl",
    "muslabin32": "elibc_musl",
    "muslabi64": "elibc_musl",
}


def target_condition_to_gentoo_flags(cond: TargetCondition) -> tuple[str, ...]:
    """Turn a Zig target rule into Gentoo USE flags, or `()` if any axis is unmapped."""
    flags: list[str] = []
    if cond.os is not None:
        mapped = ZIG_OS_TO_GENTOO_KERNEL.get(cond.os)
        if mapped is None:
            return ()
        flags.append(mapped)
    if cond.cpu is not None:
        mapped = ZIG_CPU_TO_GENTOO_ARCH.get(cond.cpu)
        if mapped is None:
            return ()
        flags.append(mapped)
    if cond.abi is not None:
        mapped = ZIG_ABI_TO_GENTOO_ELIBC.get(cond.abi)
        if mapped is None:
            return ()
        flags.append(mapped)
    return tuple(flags)


def format_gentoo_condition_hint(
    used_in: tuple[str, ...],
    target_conditions: tuple[TargetCondition, ...] = (),
    feature_conditions: tuple[tuple[str, ...], ...] = (),
    target_feature_conditions: tuple[TargetFeatureCondition, ...] = (),
) -> str:
    """Format target/feature conditions as Gentoo comments like `amd64? + elibc_musl?`."""
    parts: list[str] = []
    for cond in target_conditions:
        flags = target_condition_to_gentoo_flags(cond)
        if flags:
            parts.append(" + ".join(f"{f}?" for f in flags))
        else:
            parts.append(cond.format_short())
    for tf in target_feature_conditions:
        t_flags = target_condition_to_gentoo_flags(tf.target)
        t_part = [f"{f}?" for f in t_flags] if t_flags else [tf.target.format_short()]
        f_part = [f"{f}?" for f in tf.features]
        parts.append(" + ".join([*t_part, *f_part]))
    if feature_conditions:
        for conj in feature_conditions:
            parts.append(" + ".join(f"{f}?" for f in conj))
    elif not target_feature_conditions:
        for name in used_in:
            if name == "all_variants":
                parts.append("combined USE flags")
            else:
                parts.append(f"{name}?")
    return " / ".join(parts)

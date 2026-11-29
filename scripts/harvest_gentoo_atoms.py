#!/usr/bin/env python3
"""Generate `src/zig_recipe/gentoo/binhost_libs.json` from a Gentoo binhost `Packages` index.

Examples:
    python scripts/harvest_gentoo_atoms.py
    python scripts/harvest_gentoo_atoms.py --url https://distfiles.gentoo.org/releases/amd64/binpackages/23.0/x86-64/Packages
"""

from __future__ import annotations

import argparse
import json
import re
import urllib.request
from collections import defaultdict
from pathlib import Path

from zig_recipe.gentoo.atoms import (
    BASE_SYSTEM_LIBS,
    collapse_virtual_atoms,
    format_vdb_atom,
    parse_virtual_providers,
    strip_pf_version,
)

DEFAULT_BINHOST_URL = "https://distfiles.gentoo.org/releases/amd64/binpackages/23.0/x86-64/Packages"
DEFAULT_BINHOST_OUT = (
    Path(__file__).resolve().parent.parent / "src" / "zig_recipe" / "gentoo" / "binhost_libs.json"
)
_SONAME_BASE_RE = re.compile(r"^lib(.+?)\.so(?:\.|$)")
_LIB_CATEGORIES = frozenset(
    {
        "app-arch",
        "dev-db",
        "dev-libs",
        "gui-libs",
        "media-libs",
        "net-libs",
        "sci-libs",
        "sys-libs",
        "x11-libs",
    }
)


def _resolve_candidates(
    atoms: set[str],
    provider_to_virtuals: dict[str, set[str]],
) -> str | None:
    """Resolve a set of binhost provider atoms to a single canonical atom, or None if ambiguous."""
    candidates = collapse_virtual_atoms(tuple(sorted(atoms)), provider_to_virtuals)
    if len(candidates) > 1:
        non_bundled = tuple(
            a for a in candidates if not a.split(":", 1)[0].endswith(("-compat", "-bin"))
        )
        if non_bundled:
            candidates = collapse_virtual_atoms(non_bundled, provider_to_virtuals)
    if len(candidates) > 1:
        lib_only = tuple(a for a in candidates if a.split("/", 1)[0] in _LIB_CATEGORIES)
        if len(lib_only) == 1:
            candidates = lib_only
    return candidates[0] if len(candidates) == 1 else None


def harvest_binhost_libs(url: str) -> dict[str, str]:
    """Download a Gentoo binhost `Packages` index and extract unambiguous `lib*.so` atoms."""
    with urllib.request.urlopen(url) as resp:  # noqa: S310
        text = resp.read().decode("utf-8", errors="replace")

    libs: dict[str, set[str]] = defaultdict(set)
    provider_to_virtuals: dict[str, set[str]] = defaultdict(set)

    for stanza in text.split("\n\n")[1:]:
        fields = dict(line.split(": ", 1) for line in stanza.splitlines() if ": " in line)
        cpv = fields.get("CPV", "")
        if "/" not in cpv:
            continue
        category, pf = cpv.split("/", 1)
        atom = format_vdb_atom(category, strip_pf_version(pf), fields.get("SLOT", "0"))

        if category == "virtual":
            for provider in parse_virtual_providers(fields.get("RDEPEND", "")):
                provider_to_virtuals[provider].add(atom)
            continue

        for token in fields.get("PROVIDES", "").split():
            if not token.endswith(":") and (match := _SONAME_BASE_RE.match(token)):
                libs[match.group(1)].add(atom)

    result: dict[str, str] = {}
    for name, atoms in sorted(libs.items()):
        if name in BASE_SYSTEM_LIBS:
            continue
        if resolved := _resolve_candidates(atoms, provider_to_virtuals):
            result[name] = resolved
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url",
        default=DEFAULT_BINHOST_URL,
        help=f"Gentoo binhost Packages index URL (default: {DEFAULT_BINHOST_URL}).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_BINHOST_OUT,
        help=f"Output JSON file path (default: {DEFAULT_BINHOST_OUT}).",
    )
    args = parser.parse_args()

    binhost_libs = harvest_binhost_libs(args.url)
    args.output.write_text(
        json.dumps(binhost_libs, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(
        f"Wrote {len(binhost_libs)} entries ({args.output.stat().st_size} bytes) to {args.output}"
    )


if __name__ == "__main__":
    main()

"""Gentoo atom resolution for detected system libraries and build-time tools.

Combines three layers in priority order:
1. Base system libraries (`libc` / `libgcc`), marked as `base system` without touching disk.
2. Local Gentoo VDB (`/var/db/pkg/*/*/CONTENTS`, `SLOT`, and `virtual/*/RDEPEND`).
3. Auto-generated `binhost_libs.json` (unambiguous `.so` providers from Gentoo `x86-64/Packages`),
   used when a library is not installed locally or on non-Gentoo hosts.
"""

from __future__ import annotations

import functools
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from importlib import resources
from pathlib import Path

from zig_recipe.model import AggregatedLibrary, AggregatedProgram

DEFAULT_VDB_ROOT = Path("/var/db/pkg")

# Base system libraries provided by libc/libgcc that do not need DEPEND entries.
BASE_SYSTEM_LIBS = frozenset({"c", "dl", "gcc_s", "m", "pthread", "resolv", "rt", "stdc++", "util"})

# Strip Gentoo version suffix from PF (e.g. "wayland-1.23.1-r1" -> "wayland").
_PV_SUFFIX_RE = re.compile(
    r"-[0-9][0-9a-zA-Z._-]*(?:_alpha|_beta|_pre|_rc|_p)?[0-9]*(?:-r[0-9]+)?$"
)
_PC_PATH_RE = re.compile(r"/pkgconfig/([^/]+)\.pc$")
_LIB_PATH_RE = re.compile(
    r"^/(?:usr/)?lib(?:32|64|x32)?(?:/[A-Za-z0-9_.-]+-linux-[A-Za-z0-9_.-]+)?/"
    r"lib([^/]+?)\.so(?:\.[0-9A-Za-z._-]+)?$"
)
_BIN_PATH_RE = re.compile(r"^/(?:usr/)?(?:s?bin)/([^/]+)$")
_ATOM_IN_DEPEND_RE = re.compile(r"(?<![A-Za-z0-9_+-])([a-z0-9]+-[a-z0-9]+/[A-Za-z0-9+_.-]+)")


class AtomStatus(StrEnum):
    """Outcome of resolving a library or program name to Gentoo package atom(s)."""

    RESOLVED = "resolved"
    AMBIGUOUS = "ambiguous"
    SKIPPED = "skipped"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class AtomMatch:
    """Resolved Gentoo package atom(s) and their origin."""

    status: AtomStatus
    atoms: tuple[str, ...] = ()
    source: str = ""

    def format_hint(self) -> str | None:
        """Format a compact ebuild comment hint (`dev-libs/wayland`, `a | b`, or `base system`)."""
        if self.status is AtomStatus.SKIPPED:
            return "base system"
        if self.atoms:
            return " | ".join(self.atoms)
        return None


def strip_pf_version(pf: str) -> str:
    """Strip the trailing Gentoo version/revision from a PF directory name."""
    return _PV_SUFFIX_RE.sub("", pf)


def format_vdb_atom(category: str, pn: str, slot_text: str) -> str:
    """Format `category/pn` with `:slot` appended when the base slot is not `0`."""
    base_slot = slot_text.strip().split("/", 1)[0]
    cat_pn = f"{category}/{pn}"
    return cat_pn if not base_slot or base_slot == "0" else f"{cat_pn}:{base_slot}"


def parse_virtual_providers(rdepend_text: str) -> set[str]:
    """Extract concrete `category/package` provider atoms referenced in a virtual's `RDEPEND`."""
    providers: set[str] = set()
    for match in _ATOM_IN_DEPEND_RE.finditer(rdepend_text):
        token = match.group(1).split(":", 1)[0].split("[", 1)[0]
        cat, pn_maybe_ver = token.split("/", 1)
        if cat != "virtual":
            providers.add(f"{cat}/{strip_pf_version(pn_maybe_ver)}")
    return providers


def collapse_virtual_atoms(
    atoms: tuple[str, ...],
    provider_to_virtuals: Mapping[str, Iterable[str]],
) -> tuple[str, ...]:
    """Collapse 2+ colliding providers into a shared `virtual/*` when unambiguous.

    Single unambiguous providers are kept as-is so packages like `media-video/pipewire`
    are not mis-mapped to unrelated virtuals referencing them (e.g. `virtual/jack`).
    """
    if len(atoms) < 2 or not provider_to_virtuals:
        return atoms
    common: set[str] | None = None
    for atom in atoms:
        virts = provider_to_virtuals.get(atom.split(":", 1)[0])
        if not virts:
            return atoms
        common = set(virts) if common is None else common & set(virts)
        if not common:
            return atoms
    return (next(iter(common)),) if common and len(common) == 1 else atoms


@functools.lru_cache(maxsize=1)
def load_binhost_libs() -> dict[str, str]:
    """Load the bundled `binhost_libs.json` fallback table (generated from Gentoo binhost)."""
    entry = resources.files("zig_recipe.gentoo").joinpath("binhost_libs.json")
    if not entry.is_file():
        return {}
    data = json.loads(entry.read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


@dataclass(frozen=True, slots=True)
class VdbIndex:
    """In-memory index of installed Gentoo packages from `/var/db/pkg`."""

    pkgconfig: dict[str, tuple[str, ...]]
    libs: dict[str, tuple[str, ...]]
    programs: dict[str, tuple[str, ...]]
    provider_to_virtuals: dict[str, tuple[str, ...]]

    @classmethod
    def empty(cls) -> VdbIndex:
        return cls(pkgconfig={}, libs={}, programs={}, provider_to_virtuals={})

    def collapse_virtual(self, atoms: tuple[str, ...]) -> tuple[str, ...]:
        """Collapse colliding providers into a shared installed `virtual/*`."""
        return collapse_virtual_atoms(atoms, self.provider_to_virtuals)


def _is_gentoo_category_name(name: str) -> bool:
    return name == "virtual" or ("-" in name and not name.startswith("."))


def _read_text_if_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _parse_contents_path(line: str) -> str | None:
    """Extract the installed path from a Gentoo VDB `CONTENTS` line (`obj` or `sym`)."""
    if line.startswith("obj "):
        parts = line.rsplit(" ", 2)
        return parts[0][4:] if len(parts) == 3 else None
    if line.startswith("sym "):
        arrow = line.find(" -> ")
        return line[4:arrow] if arrow > 4 else None
    return None


def _index_contents(
    contents_text: str,
    atom: str,
    *,
    pkgconfig: dict[str, set[str]],
    libs: dict[str, set[str]],
    programs: dict[str, set[str]],
) -> None:
    for line in contents_text.splitlines():
        path = _parse_contents_path(line)
        if path is None:
            continue
        if path.endswith(".pc"):
            if m := _PC_PATH_RE.search(path):
                pkgconfig[m.group(1)].add(atom)
        elif ".so" in path:
            if m := _LIB_PATH_RE.match(path):
                libs[m.group(1)].add(atom)
        elif ("/bin/" in path or "/sbin/" in path) and (m := _BIN_PATH_RE.match(path)):
            programs[m.group(1)].add(atom)


def load_vdb_index(vdb_root: Path = DEFAULT_VDB_ROOT) -> VdbIndex:
    """Scan a Gentoo Portage VDB (`/var/db/pkg`) defensively.

    Returns an empty index if `vdb_root` does not exist or uses a non-Gentoo layout
    (such as FreeBSD `local.sqlite` or OpenBSD/NetBSD `+CONTENTS`).
    """
    if not vdb_root.is_dir():
        return VdbIndex.empty()

    pkgconfig: dict[str, set[str]] = defaultdict(set)
    libs: dict[str, set[str]] = defaultdict(set)
    programs: dict[str, set[str]] = defaultdict(set)
    provider_to_virtuals: dict[str, set[str]] = defaultdict(set)

    try:
        cat_dirs = list(vdb_root.iterdir())
    except OSError:
        return VdbIndex.empty()

    for cat_dir in cat_dirs:
        if not cat_dir.is_dir() or not _is_gentoo_category_name(cat_dir.name):
            continue
        category = cat_dir.name
        try:
            pkg_dirs = list(cat_dir.iterdir())
        except OSError:
            continue

        for pkg_dir in pkg_dirs:
            if not pkg_dir.is_dir() or pkg_dir.name.startswith("."):
                continue
            # Require a Gentoo VDB marker (`EAPI` or `PF`) so BSD/pkgsrc layouts are ignored.
            if not ((pkg_dir / "EAPI").is_file() or (pkg_dir / "PF").is_file()):
                continue

            slot_text = _read_text_if_file(pkg_dir / "SLOT") or "0"
            atom = format_vdb_atom(category, strip_pf_version(pkg_dir.name), slot_text)

            if category == "virtual":
                rdepend_text = _read_text_if_file(pkg_dir / "RDEPEND")
                if rdepend_text:
                    for provider in parse_virtual_providers(rdepend_text):
                        provider_to_virtuals[provider].add(atom)
                continue

            contents_text = _read_text_if_file(pkg_dir / "CONTENTS")
            if contents_text:
                _index_contents(
                    contents_text,
                    atom,
                    pkgconfig=pkgconfig,
                    libs=libs,
                    programs=programs,
                )

    return VdbIndex(
        pkgconfig={k: tuple(sorted(v)) for k, v in pkgconfig.items()},
        libs={k: tuple(sorted(v)) for k, v in libs.items()},
        programs={k: tuple(sorted(v)) for k, v in programs.items()},
        provider_to_virtuals={k: tuple(sorted(v)) for k, v in provider_to_virtuals.items()},
    )


class GentooAtomResolver:
    """Resolves system library and build-tool names to Gentoo package atoms."""

    def __init__(
        self,
        *,
        binhost_libs: dict[str, str] | None = None,
        vdb_root: Path | None = DEFAULT_VDB_ROOT,
    ) -> None:
        self._binhost_libs = binhost_libs
        self._vdb_root = vdb_root
        self._vdb: VdbIndex | None = None

    def _get_vdb(self) -> VdbIndex:
        if self._vdb is None:
            self._vdb = (
                load_vdb_index(self._vdb_root) if self._vdb_root is not None else VdbIndex.empty()
            )
        return self._vdb

    def _get_binhost_libs(self) -> dict[str, str]:
        if self._binhost_libs is None:
            self._binhost_libs = load_binhost_libs()
        return self._binhost_libs

    def _from_vdb_atoms(self, atoms: tuple[str, ...]) -> AtomMatch:
        collapsed = self._get_vdb().collapse_virtual(atoms)
        status = AtomStatus.RESOLVED if len(collapsed) == 1 else AtomStatus.AMBIGUOUS
        return AtomMatch(status=status, atoms=collapsed, source="vdb")

    def resolve_library(self, lib: AggregatedLibrary) -> AtomMatch:
        """Resolve a detected system library (`linkSystemLibrary`) to Gentoo atom(s)."""
        name = lib.name
        if name in BASE_SYSTEM_LIBS:
            return AtomMatch(status=AtomStatus.SKIPPED, source="skip")

        vdb = self._get_vdb()
        if lib.use_pkg_config != "no" and name in vdb.pkgconfig:
            return self._from_vdb_atoms(vdb.pkgconfig[name])
        if name in vdb.libs:
            return self._from_vdb_atoms(vdb.libs[name])

        binhost = self._get_binhost_libs()
        if name in binhost:
            return AtomMatch(status=AtomStatus.RESOLVED, atoms=(binhost[name],), source="binhost")
        if name.startswith("lib") and (stripped := name[3:]) in binhost:
            return AtomMatch(
                status=AtomStatus.RESOLVED, atoms=(binhost[stripped],), source="binhost"
            )

        return AtomMatch(status=AtomStatus.UNKNOWN)

    def resolve_program(self, prog: AggregatedProgram) -> AtomMatch:
        """Resolve a `findProgramLazy` candidate list to Gentoo atom(s)."""
        found: list[str] = []
        for name in prog.names:
            match = self.resolve_program_name(name)
            if match.atoms:
                found.extend(match.atoms)
        unique = tuple(dict.fromkeys(found))
        if not unique:
            return AtomMatch(status=AtomStatus.UNKNOWN)
        status = AtomStatus.RESOLVED if len(unique) == 1 else AtomStatus.AMBIGUOUS
        return AtomMatch(status=status, atoms=unique, source="vdb")

    def resolve_program_name(self, name: str) -> AtomMatch:
        """Resolve a single executable name from local Gentoo VDB."""
        vdb = self._get_vdb()
        if name in vdb.programs:
            return self._from_vdb_atoms(vdb.programs[name])
        return AtomMatch(status=AtomStatus.UNKNOWN)

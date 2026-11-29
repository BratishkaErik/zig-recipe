"""Tests for Gentoo atom resolution (local VDB scanner, binhost fallback, and template hints)."""

from __future__ import annotations

from pathlib import Path

from factories import make_inspection, make_package

from zig_recipe.gentoo.atoms import (
    AtomStatus,
    GentooAtomResolver,
    load_binhost_libs,
    load_vdb_index,
)
from zig_recipe.gentoo.renderer import CommentStyle, render_gentoo_ebuild
from zig_recipe.model import (
    AggregatedLibrary,
    AggregatedProgram,
    PassInfo,
    PassResult,
    RecipeModel,
    UsageKind,
)
from zig_recipe.planner import PassKind
from zig_recipe.zig.deps import ResolvedDependencies
from zig_recipe.zig.inspector import LibraryUser, LibraryUserKind, SystemLibrary, ZigVersion


def _make_lib(name: str, use_pkg_config: str = "yes") -> AggregatedLibrary:
    return AggregatedLibrary(
        library=SystemLibrary(
            name=name,
            used_by=(LibraryUser(LibraryUserKind.ARTIFACT, "app"),),
            use_pkg_config=use_pkg_config,
        ),
        usage=UsageKind.ALWAYS,
        used_in=("default",),
    )


def _make_prog(*names: str) -> AggregatedProgram:
    return AggregatedProgram(names=names, usage=UsageKind.ALWAYS, used_in=("default",))


def _write_vdb_pkg(
    vdb_root: Path,
    category: str,
    pf: str,
    *,
    slot: str = "0",
    contents: str = "",
    rdepend: str | None = None,
) -> None:
    pkg_dir = vdb_root / category / pf
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "EAPI").write_text("8\n", encoding="utf-8")
    (pkg_dir / "SLOT").write_text(f"{slot}\n", encoding="utf-8")
    if contents:
        (pkg_dir / "CONTENTS").write_text(contents, encoding="utf-8")
    if rdepend is not None:
        (pkg_dir / "RDEPEND").write_text(rdepend, encoding="utf-8")


def test_bundled_binhost_libs_load() -> None:
    binhost = load_binhost_libs()
    assert len(binhost) > 6000
    assert binhost["wayland-client"] == "dev-libs/wayland"
    assert binhost["xkbcommon"] == "x11-libs/libxkbcommon"
    assert binhost["ssl"] == "dev-libs/openssl"
    assert binhost["vulkan"] == "media-libs/vulkan-loader"
    assert binhost["pipewire-0.3"] == "media-video/pipewire"


def test_vdb_index_parses_pc_libs_programs_slots_and_virtuals(tmp_path: Path) -> None:
    vdb = tmp_path / "pkg"
    _write_vdb_pkg(
        vdb,
        "gui-libs",
        "gtk-4.16.0-r1",
        slot="4/4",
        contents=(
            "obj /usr/lib64/pkgconfig/gtk4.pc abc 123\n"
            "sym /usr/lib64/libgtk-4.so -> libgtk-4.so.1 123\n"
            "obj /usr/bin/gtk4-demo def 123\n"
        ),
    )
    # Private library under /opt should not pollute lib lookup.
    _write_vdb_pkg(
        vdb,
        "app-office",
        "libreoffice-bin-24.8",
        slot="0",
        contents="obj /opt/libreoffice/program/libcustom.so abc 123\n",
    )
    # Two concrete providers collapsed by a single virtual.
    _write_vdb_pkg(
        vdb,
        "sys-apps",
        "systemd-256",
        contents="obj /usr/lib64/libfoo-virt.so.1 abc 123\n",
    )
    _write_vdb_pkg(
        vdb,
        "sys-apps",
        "systemd-utils-256",
        contents="obj /usr/lib64/libfoo-virt.so.1 abc 123\n",
    )
    _write_vdb_pkg(
        vdb,
        "virtual",
        "foo-virt-1",
        rdepend="|| ( >=sys-apps/systemd-250 sys-apps/systemd-utils[udev] )\n",
    )
    # Single unambiguous provider must NOT be collapsed into an unrelated virtual.
    _write_vdb_pkg(
        vdb,
        "media-video",
        "pipewire-1.2.0",
        contents="obj /usr/lib64/libpipewire-0.3.so.0 a 1\n",
    )
    _write_vdb_pkg(
        vdb,
        "virtual",
        "jack-2",
        rdepend="|| ( media-sound/jack2 media-video/pipewire[jack-sdk] )\n",
    )
    # Ambiguous library without a virtual.
    _write_vdb_pkg(vdb, "dev-libs", "alpha-1.0", contents="obj /usr/lib64/libdup.so.1 a 1\n")
    _write_vdb_pkg(vdb, "dev-libs", "beta-2.0", contents="obj /usr/lib64/libdup.so.1 a 1\n")

    index = load_vdb_index(vdb)
    assert index.pkgconfig["gtk4"] == ("gui-libs/gtk:4",)
    assert index.libs["gtk-4"] == ("gui-libs/gtk:4",)
    assert index.programs["gtk4-demo"] == ("gui-libs/gtk:4",)
    assert "custom" not in index.libs
    assert index.collapse_virtual(index.libs["foo-virt"]) == ("virtual/foo-virt",)
    assert index.collapse_virtual(index.libs["pipewire-0.3"]) == ("media-video/pipewire",)
    assert index.collapse_virtual(index.libs["dup"]) == ("dev-libs/alpha", "dev-libs/beta")


def test_vdb_index_ignores_non_gentoo_layouts(tmp_path: Path) -> None:
    # FreeBSD SQLite layout
    freebsd_vdb = tmp_path / "freebsd"
    freebsd_vdb.mkdir()
    (freebsd_vdb / "local.sqlite").write_bytes(b"SQLite format 3\x00")
    assert load_vdb_index(freebsd_vdb).pkgconfig == {}

    # OpenBSD / NetBSD flat-file layout (+CONTENTS, no EAPI/PF)
    bsd_vdb = tmp_path / "openbsd"
    pkg_dir = bsd_vdb / "dev-libs" / "foo-1.0"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "+CONTENTS").write_text("@name foo-1.0\n", encoding="utf-8")
    (pkg_dir / "CONTENTS").write_text("obj /usr/lib64/libfoo.so.1 a 1\n", encoding="utf-8")
    assert load_vdb_index(bsd_vdb).libs == {}


def test_resolver_priority_order(tmp_path: Path) -> None:
    vdb = tmp_path / "pkg"
    _write_vdb_pkg(
        vdb,
        "gui-libs",
        "wlroots-0.18.0",
        slot="0.18/0.18",
        contents="obj /usr/lib64/pkgconfig/wlroots.pc a 1\n",
    )
    _write_vdb_pkg(
        vdb,
        "dev-util",
        "wayland-scanner-1.23.0",
        contents="obj /usr/bin/wayland-scanner a 1\n",
    )

    resolver = GentooAtomResolver(vdb_root=vdb)

    # 1. Base system skip list.
    m_libc = resolver.resolve_library(_make_lib("m"))
    assert m_libc.status is AtomStatus.SKIPPED
    assert m_libc.format_hint() == "base system"

    # 2. Local VDB beats binhost.
    m_wlroots = resolver.resolve_library(_make_lib("wlroots"))
    assert m_wlroots.atoms == ("gui-libs/wlroots:0.18",)
    assert m_wlroots.source == "vdb"

    # 3. Binhost fallback used when not in VDB (exact match and lib-prefix stripped).
    m_binhost = resolver.resolve_library(_make_lib("wayland-client"))
    assert m_binhost.atoms == ("dev-libs/wayland",)
    assert m_binhost.source == "binhost"

    m_stripped = resolver.resolve_library(_make_lib("libdrm"))
    assert m_stripped.atoms == ("x11-libs/libdrm",)
    assert m_stripped.source == "binhost"

    # 4. Unknown library returns UNKNOWN.
    m_unknown = resolver.resolve_library(_make_lib("totally-nonexistent-xyz"))
    assert m_unknown.status is AtomStatus.UNKNOWN
    assert m_unknown.format_hint() is None

    # 5. Program resolved from local VDB.
    m_prog = resolver.resolve_program(_make_prog("wayland-scanner"))
    assert m_prog.atoms == ("dev-util/wayland-scanner",)
    assert m_prog.source == "vdb"


def test_renderer_includes_atom_hints(tmp_path: Path) -> None:
    vdb = tmp_path / "pkg"
    _write_vdb_pkg(
        vdb,
        "dev-util",
        "wayland-scanner-1.23.0",
        contents="obj /usr/bin/wayland-scanner a 1\n",
    )
    deps = ResolvedDependencies(
        packages=(make_package("dep", "dep-1.0.0-1111"),),
    )
    insp = make_inspection(
        "dep-1.0.0-1111",
        system_libraries=(
            SystemLibrary(
                "wayland-client",
                (LibraryUser(LibraryUserKind.ARTIFACT, "app"),),
                "yes",
            ),
            SystemLibrary(
                "m",
                (LibraryUser(LibraryUserKind.ARTIFACT, "app"),),
                "no",
            ),
        ),
        find_programs=(("wayland-scanner",),),
    )
    model = RecipeModel.from_passes(
        project_name="demo",
        project_version="1.0.0",
        summary="Demo",
        zig_version=ZigVersion.parse("0.17.1"),
        dependencies=deps,
        pass_results=(
            PassResult(PassInfo("default", (), ("install",), kind=PassKind.DEFAULT), insp),
        ),
    )
    resolver = GentooAtomResolver(vdb_root=vdb)
    full = render_gentoo_ebuild(
        model, comments=CommentStyle.FULL, year=2026, atom_resolver=resolver
    )
    assert "# * wayland-client -> dev-libs/wayland, used by: (artifact) app." in full
    assert "# * m (no pkg-config) -> base system, used by: (artifact) app." in full
    assert "# * wayland-scanner -> dev-util/wayland-scanner" in full

    compact = render_gentoo_ebuild(
        model, comments=CommentStyle.COMPACT, year=2026, atom_resolver=resolver
    )
    assert "wayland-client -> dev-libs/wayland" in compact
    assert "wayland-scanner -> dev-util/wayland-scanner" in compact

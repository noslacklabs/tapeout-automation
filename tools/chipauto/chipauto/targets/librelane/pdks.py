"""The open processes the LibreLane target knows: what is pinned, how it is signed off, and how it is verified.

IHP SG13G2 is a git checkout. sky130A and gf180mcuD come from the prebuilt open_pdks releases LibreLane 3.0.19
pins: every archive is checked against its SHA-256 before it is unpacked, and the unpacked tree against one pinned
digest, so ``chipauto doctor`` and every build notice any changed, missing or added file.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path

LIBRELANE_PINS = "LibreLane 3.0.19 pdk_hashes.yaml"


@dataclass(frozen=True)
class PdkSource:
    """A git repository pinned by commit. Without its ``.git`` (as in the container image) the digest identifies it."""
    name: str
    url: str
    commit: str
    pinned_by: str
    tree_sha256: str = ""                        # digest of <root>/<name>, see tree_digest

    @property
    def directory(self) -> str:
        return f"{self.name}-{self.commit[:12]}"


@dataclass(frozen=True)
class ReleaseSource(PdkSource):
    """Prebuilt archives. ``commit`` is the open_pdks commit they were built from; ``url`` the release's base URL."""
    archives: tuple[tuple[str, str], ...] = ()   # (file name, SHA-256)


_CIEL = "https://github.com/fossi-foundation/ciel-releases/releases/download"

PDKS: dict[str, PdkSource] = {
    # Newer IHP commits rename variables (CELL_LIBS) that LibreLane 3.0.19 does not read.
    "ihp-sg13g2": PdkSource("ihp-sg13g2", "https://github.com/IHP-GmbH/IHP-Open-PDK.git",
                            "c4b8b4e5e7a05f375cca3815d51b3a37721fbf5c", LIBRELANE_PINS,
                            "5b7d89cf57bf6cabb586018c8d089f948004f54103b5f08df31af873877f59c9"),
    "sky130A": ReleaseSource(
        "sky130A", f"{_CIEL}/sky130-8afc8346a57fe1ab7934ba5a6056ea8b43078e71",
        "8afc8346a57fe1ab7934ba5a6056ea8b43078e71", LIBRELANE_PINS,
        "d8ccba0920f316f1c67fd8f2480434c0d5801827198c1dda204284528a11e981",
        (("common.tar.zst", "be8a548341fd9177af9e461ad7b4fdd89afbe03dba68dc42d155321fdc3f86bf"),
         ("sky130_fd_pr.tar.zst", "0ce4d03701a750ee0d697d03536cb2e3ec89c8c7f4ca37d1a7736d546874fae6"),
         ("sky130_fd_sc_hd.tar.zst", "17047505cfff30841bf53960b8cbf9e7c79b2a3bbb2ebec0bb254eb441e4ce1e"))),
    "gf180mcuD": ReleaseSource(
        "gf180mcuD", f"{_CIEL}/gf180mcu-54435919abffb937387ec956209f9cf5fd2dfbee",
        "54435919abffb937387ec956209f9cf5fd2dfbee", LIBRELANE_PINS,
        "2dff3ad3627db1930c2df78a29c232902e3c6241ab9b8008a2cab8a073932e29",
        (("common.tar.zst", "e1d31855c7de9f5aa73a01b6a288b72f74a3338caad2711b7a8fcd00f5d63162"),
         ("gf180mcu_fd_pr.tar.zst", "86a6ffdaad229aef38f005ddbf2a4672747743d29a518e393081ce96be85f929"),
         ("gf180mcu_fd_sc_mcu7t5v0.tar.zst", "dcacb088f91d71a399a733e0cda749aa5ad3c7ec41d15b2cc32856d39cdbe678"))),
}


def tree_digest(root: Path) -> str:
    """One SHA-256 over every file below ``root``: relative path, size and content hash, in path order."""
    total = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_symlink() or not p.is_dir()):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            total.update(f"link {name} {path.readlink().as_posix()}\n".encode())
            continue
        if not path.is_file():
            total.update(f"special {name}\n".encode())
            continue
        with path.open("rb") as handle:
            content = hashlib.file_digest(handle, "sha256").hexdigest()
        total.update(f"{content} {path.stat().st_size} {name}\n".encode())
    return total.hexdigest()


def by_digest(root: Path, source: PdkSource) -> bool:
    """Whether an installed PDK is identified by its tree digest rather than by git."""
    return isinstance(source, ReleaseSource) or bool(source.tree_sha256 and not (root / ".git").exists())


def config_file(root: Path, pdk: str) -> Path | None:
    """The PDK's LibreLane configuration; open_pdks still uses the older ``openlane`` directory name."""
    for folder in ("librelane", "openlane"):
        path = root / pdk / "libs.tech" / folder / "config.tcl"
        if path.is_file():
            return path
    return None


@dataclass(frozen=True)
class Corner:
    """One signoff timing corner. ``kind`` "extra" adds setup, hold and limit checks but no SDF."""
    name: str      # LibreLane's corner name without the leading "nom_" where the PDK has only one RC corner
    kind: str      # min, typ, max or extra
    library: str   # Liberty file stem below libs.ref/<scl>/lib
    rc: str        # extraction corner: the SPEF directory LibreLane writes


@dataclass(frozen=True)
class Process:
    pdk: str
    scl: str
    title: str
    qualified: bool
    corners: tuple[Corner, ...]
    models: tuple[str, ...]                  # simulation models below libs.ref/<scl>/verilog, in compile order
    drc_categories: int                      # rules the KLayout deck declares when fully switched on
    load_pf: float                           # output load `chipauto init` writes: LibreLane's default for the PDK
    config: dict = field(default_factory=dict)  # LibreLane settings ChipAuto must add for complete checks

    @property
    def primary(self) -> tuple[Corner, ...]:
        """The min, typ and max corner, which also give the SDFs."""
        return tuple(c for c in self.corners if c.kind != "extra")

    @property
    def rc_corners(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(c.rc for c in self.corners))


def _grid(scl: str, fast: str, typical: str, slow: str) -> tuple[Corner, ...]:
    """Every library corner with every extraction corner, as LibreLane signs these PDKs off."""
    kinds = {(fast, "min"): "min", (typical, "nom"): "typ", (slow, "max"): "max"}
    rows = [Corner(f"{rc}_{pvt}", kinds.get((pvt, rc), "extra"), f"{scl}__{pvt}", rc)
            for pvt in (fast, typical, slow) for rc in ("min", "nom", "max")]
    return tuple(sorted(rows, key=lambda c: ("min", "typ", "max", "extra").index(c.kind)))


PROCESSES: dict[str, Process] = {
    "ihp-sg13g2": Process(
        "ihp-sg13g2", "sg13g2_stdcell", "IHP SG13G2, 130 nm", True,
        (Corner("fast_1p32V_m40C", "min", "sg13g2_stdcell_fast_1p32V_m40C", "nom"),
         Corner("typ_1p20V_25C", "typ", "sg13g2_stdcell_typ_1p20V_25C", "nom"),
         Corner("slow_1p08V_125C", "max", "sg13g2_stdcell_slow_1p08V_125C", "nom")),
        ("sg13g2_stdcell.v",), 173, 0.006),
    "sky130A": Process(
        "sky130A", "sky130_fd_sc_hd", "SkyWater SKY130, 130 nm", True,
        _grid("sky130_fd_sc_hd", "ff_n40C_1v95", "tt_025C_1v80", "ss_100C_1v60"),
        ("primitives.v", "sky130_fd_sc_hd.v"), 256, 0.034),
    "gf180mcuD": Process(
        "gf180mcuD", "gf180mcu_fd_sc_mcu7t5v0", "GlobalFoundries GF180MCU, 180 nm, option D", True,
        _grid("gf180mcu_fd_sc_mcu7t5v0", "ff_n40C_5v50", "tt_025C_5v00", "ss_125C_4v50"),
        ("primitives.v", "gf180mcu_fd_sc_mcu7t5v0.v"), 651, 0.073,
        # The PDK's LibreLane configuration names no KLayout deck, so LibreLane would skip KLayout DRC. The deck's
        # rule groups are off unless asked for. These are the switches of the PDK's own run_drc.py for variant D.
        {"KLAYOUT_DRC_RUNSET": "pdk_dir::libs.tech/klayout/tech/drc/gf180mcu.drc",
         "KLAYOUT_DRC_DEFINES": {"metal_top": "11K", "mim_option": "B", "metal_level": "5LM", "feol": "true",
                                 "beol": "true", "offgrid": "true", "conn_drc": "true", "density": "false",
                                 "split_deep": "false", "slow_via": "false", "verbose": "false"}}),
}

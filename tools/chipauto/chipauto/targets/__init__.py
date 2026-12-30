"""Implementation targets: a PDK plus the flow driver that implements it.

A target owns its project schema, toolchain description, build stages and the
minimum set of checks a full build must pass. The engine's result contract,
run directories and exit policy are shared by every target.

* ``scl_c1d``: the original SCL C1D 1.2 um 2x2 mm flow (``chipauto.cli``).
* ``librelane``: LibreLane on an open PDK: IHP SG13G2, sky130A or gf180mcuD.
"""
from __future__ import annotations

from pathlib import Path
import tomllib

SCL_C1D = "scl_c1d"
LIBRELANE = "librelane"
TARGETS = (SCL_C1D, LIBRELANE)


class TargetError(ValueError):
    pass


def _read(path: Path) -> dict:
    try:
        with Path(path).open("rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError as error:
        raise TargetError(f"file not found: {path}") from error
    except tomllib.TOMLDecodeError as error:
        raise TargetError(f"{path}: invalid TOML: {error}") from error


def project_target(path: Path) -> str:
    """Return the target a project selects with ``[technology].id``."""
    technology = _read(path).get("technology")
    target = technology.get("id") if isinstance(technology, dict) else None
    if target not in TARGETS:
        raise TargetError(f"{path}: technology.id must be one of {', '.join(TARGETS)}")
    return target


def toolchain_target(path: Path) -> str:
    """Toolchain files for non-SCL targets declare ``kind``; SCL files predate it."""
    kind = _read(path).get("kind", SCL_C1D)
    if kind not in TARGETS:
        raise TargetError(f"{path}: kind must be one of {', '.join(TARGETS)}")
    return kind

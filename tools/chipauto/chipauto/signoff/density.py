"""Layer density check for the open processes: sky130, gf180mcu and IHP SG13G2.

Foundries polish each metal layer flat, which needs the share of the area covered by metal to stay between
limits, over the whole die and (on some processes) in every window of a given size. This module measures that
share in a finished GDS and compares it with the limits of the process.

Two scopes, because the rules are written for a die and ChipAuto builds a macro:

* ``die``: the layout is the whole chip, fill included. Outside a limit is FAIL.
* ``macro``: the layout will be placed on a larger die, where fill and the neighbours change the numbers.
  Outside a limit is WARN, with the measured value, never PASS and never FAIL.

As in the other checks, NOT RUN means the evidence is missing or inconsistent (no file, wrong top cell, no
shapes on any checked layer, or a die size that differs from the project's). It is never reported as a pass.

Where the limits come from (each was read in the file named; nothing is run from those files):

* ihp-sg13g2: the KLayout deck ``rule_decks/density.drc`` and ``sg13g2_tech_default.json``.
* gf180mcu:   the KLayout deck ``rule_decks/density.drc`` (rules PL.8, M1.4 to M5.4, MT.3).
* sky130:     ``libs.tech/magic/check_density.py`` of open_pdks; layer numbers from ``sky130A.tech``.

Command line:
``python -m chipauto.signoff.density chip.gds --pdk sky130A --top counter [--scope die] [--die-um 120 120] [--json]``
exits 0 (PASS or WARN), 1 (FAIL) or 2 (NOT RUN). Needs the ``klayout`` Python package.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import sys

PASS, FAIL, WARN, NOT_RUN = "PASS", "FAIL", "WARN", "NOT RUN"


@dataclass(frozen=True)
class Layer:
    """Shapes counted for one mask layer: drawing and fill, minus slits where the process subtracts them."""
    add: tuple[tuple[int, int], ...]
    subtract: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class Rule:
    name: str
    layer: str
    minimum: float | None
    maximum: float | None
    window_um: float | None = None   # None: the whole die is one window
    step_um: float | None = None


@dataclass(frozen=True)
class Process:
    layers: dict[str, Layer]
    rules: tuple[Rule, ...]
    source: str


def _ihp() -> Process:
    metals = {"Metal1": 8, "Metal2": 10, "Metal3": 30, "Metal4": 50, "Metal5": 67, "TopMetal1": 126, "TopMetal2": 134}
    layers = {"Activ": Layer(((1, 0), (1, 20), (1, 22))), "GatPoly": Layer(((5, 0), (5, 22))), "LBE": Layer(((157, 0),))}
    layers |= {name: Layer(((n, 0), (n, 22)), ((n, 24),)) for name, n in metals.items()}
    # The deck steps its 800 um windows by 400 um from a corner offset of 200 um. A 200 um step from the corner
    # contains those positions and the ones along the die edge.
    window = {"window_um": 800.0, "step_um": 200.0}
    rules = [Rule("AFil.g/g1", "Activ", 0.35, 0.55), Rule("AFil.g2/g3", "Activ", 0.25, 0.65, **window),
             Rule("GFil.g", "GatPoly", 0.15, None), Rule("LBE.i", "LBE", None, 0.20)]
    for i in range(1, 6):
        rules += [Rule(f"M{i}.j/k", f"Metal{i}", 0.35, 0.60), Rule(f"M{i}Fil.h/k", f"Metal{i}", 0.25, 0.75, **window)]
    rules += [Rule("TM1.c/d", "TopMetal1", 0.25, 0.70), Rule("TM2.c/d", "TopMetal2", 0.25, 0.70)]
    return Process(layers, tuple(rules), "IHP-Open-PDK rule_decks/density.drc, sg13g2_tech_default.json")


def _gf180() -> Process:
    metals = {"Metal1": 34, "Metal2": 36, "Metal3": 42, "Metal4": 46, "Metal5": 81}
    layers = {"Poly2": Layer(((30, 0),))} | {name: Layer(((n, 0), (n, 4))) for name, n in metals.items()}
    rules = [Rule("PL.8", "Poly2", 0.14, None)]
    rules += [Rule(f"M{i}.4", f"Metal{i}", 0.30, None) for i in range(1, 5)]
    rules += [Rule("M5.4/MT.3", "Metal5", 0.30, None)]   # Metal5 is the top metal of the 5-metal options C and D
    return Process(layers, tuple(rules), "gf180mcu rule_decks/density.drc, 5LM options C and D")


def _sky130() -> Process:
    # Fill has two sets of layer numbers in sky130A.tech. generate_fill.py writes the second one, datatype 99.
    layers = {"FOM": Layer(((65, 20), (65, 44), (23, 28), (65, 99))), "li1": Layer(((67, 20), (56, 28), (67, 99)))}
    fill = {"met1": (68, 36), "met2": (69, 41), "met3": (70, 34), "met4": (71, 51), "met5": (72, 59)}
    layers |= {name: Layer(((drawn, 20), (dummy, 28), (drawn, 99))) for name, (drawn, dummy) in fill.items()}
    limits = {"FOM": (0.33, 0.57), "li1": (0.35, 0.60), "met5": (0.45, 0.76)}
    rules = []
    for name in layers:
        low, high = limits.get(name, (0.35, 0.60))
        rules += [Rule(f"{name} whole die", name, low, high), Rule(f"{name} 700 um window", name, low, high, 700.0, 70.0)]
    return Process(layers, tuple(rules), "open_pdks sky130 check_density.py")


PROCESSES = {"ihp-sg13g2": _ihp(), "gf180mcuC": _gf180(), "gf180mcuD": _gf180(), "sky130A": _sky130()}


@dataclass
class Row:
    rule: str
    layer: str
    minimum: float | None
    maximum: float | None
    lowest: float                    # measured share of the area, 0 to 1
    highest: float
    windows: int
    ok: bool
    worst_um: tuple[float, float, float, float] | None = None   # window that breaks the rule, from the die's corner


@dataclass
class Report:
    status: str
    message: str
    pdk: str
    scope: str
    top: str | None = None
    die_um: tuple[float, float] | None = None
    source: str | None = None
    rows: list[Row] = field(default_factory=list)


def _tile_areas(kdb, layout, top, layer: Layer, box, tile: int) -> list[list[int]]:
    """Covered area (dbu^2) in each square tile, indexed [y][x] from the lower left corner of ``box``."""
    def region(pairs, square):
        found = kdb.Region()
        for pair in pairs:
            index = layout.find_layer(*pair)
            if index is not None:
                found.insert(top.begin_shapes_rec_touching(index, square))
        return found

    areas = []
    for bottom in range(box.bottom, box.top, tile):
        row = []
        for left in range(box.left, box.right, tile):
            square = kdb.Box(left, bottom, min(left + tile, box.right), min(bottom + tile, box.top))
            shapes = region(layer.add, square) & kdb.Region(square)     # "&" merges overlaps, so nothing counts twice
            if layer.subtract:
                shapes -= region(layer.subtract, square)
            row.append(shapes.area())
        areas.append(row)
    return areas


def _measure(areas: list[list[int]], box, tile: int, window_tiles: tuple[int, int]):
    """Yield (share, x, y, width, height) in dbu for every window, clipped at the die edge as the decks do."""
    ny, nx = len(areas), len(areas[0])
    total = [[0] * (nx + 1) for _ in range(ny + 1)]
    for y in range(ny):
        for x in range(nx):
            total[y + 1][x + 1] = areas[y][x] + total[y][x + 1] + total[y + 1][x] - total[y][x]
    wx, wy = window_tiles
    for y in range(max(1, ny - wy + 1)):
        for x in range(max(1, nx - wx + 1)):
            x2, y2 = min(nx, x + wx), min(ny, y + wy)
            width = min(x2 * tile, box.width()) - x * tile
            height = min(y2 * tile, box.height()) - y * tile
            covered = total[y2][x2] - total[y][x2] - total[y2][x] + total[y][x]
            yield covered / (width * height), x * tile, y * tile, width, height


def measure(kdb, layout, cell, process: Process, only: str | None = None) -> tuple[list[Row], bool]:
    """Measure the process's rules (or one layer's) on ``cell``; also say whether any checked layer has shapes."""
    box, dbu = cell.bbox(), layout.dbu
    rows, cache, covered = [], {}, False
    for rule in (r for r in process.rules if only in (None, r.layer)):
        step = rule.step_um
        tile = round(step / dbu) if step else max(box.width(), box.height())
        key = (rule.layer, tile)
        if key not in cache:
            cache[key] = _tile_areas(kdb, layout, cell, process.layers[rule.layer], box, tile)
        areas = cache[key]
        covered |= any(map(any, areas))
        n = round(rule.window_um / step) if step else 1
        measured = list(_measure(areas, box, tile, (n, n)))
        lowest, highest = min(measured), max(measured)
        low = rule.minimum is not None and lowest[0] < rule.minimum
        high = rule.maximum is not None and highest[0] > rule.maximum
        worst = lowest if low else highest if high else None
        rows.append(Row(rule.name, rule.layer, rule.minimum, rule.maximum, lowest[0], highest[0], len(measured),
                        not (low or high), tuple(round(v * dbu, 4) for v in worst[1:]) if worst else None))
    return rows, covered


def check_layout(gds: Path | str, pdk: str, top: str, *, scope: str = "macro",
                 die_um: tuple[float, float] | None = None) -> Report:
    """Measure every density rule of ``pdk`` on cell ``top`` of ``gds``. The die is the cell's bounding box."""
    if scope not in ("macro", "die"):
        raise ValueError(f"scope must be 'macro' or 'die', not {scope!r}")

    def stop(message: str) -> Report:
        return Report(NOT_RUN, message, pdk, scope, top)

    process = PROCESSES.get(pdk)
    if process is None:
        return stop(f"no density rules for {pdk}; known: {', '.join(PROCESSES)}")
    try:
        import klayout.db as kdb
    except ImportError:
        return stop("the klayout Python package is not installed")
    gds = Path(gds)
    if not gds.is_file() or gds.stat().st_size == 0:
        return stop("layout is missing or empty")
    layout = kdb.Layout()
    try:
        layout.read(str(gds))
    except RuntimeError as error:
        return stop(f"layout cannot be read: {str(error).splitlines()[0]}")
    if [c.name for c in layout.top_cells()] != [top]:
        return stop(f"layout has top cells {[c.name for c in layout.top_cells()][:3]}, expected only {top!r}")
    cell = layout.top_cell()
    box, dbu = cell.bbox(), layout.dbu
    if box.empty() or box.width() == 0 or box.height() == 0:
        return stop("top cell has no area")
    size = (box.width() * dbu, box.height() * dbu)
    if die_um is not None and any(abs(a - b) > 1.5 * dbu for a, b in zip(size, die_um)):
        return stop(f"layout is {size[0]:g} x {size[1]:g} um, the project's die is {die_um[0]:g} x {die_um[1]:g} um")

    rows, covered = measure(kdb, layout, cell, process)
    if not covered:
        return stop(f"no shapes on any layer checked for {pdk}; wrong process or layer numbers")

    bad = [row for row in rows if not row.ok]
    if not bad:
        status, message = PASS, f"{len(rows)} density rules met"
    else:
        shown = "; ".join(f"{r.rule} {_outside(r)}" for r in bad[:4]) + (f"; {len(bad) - 4} more" if len(bad) > 4 else "")
        status = FAIL if scope == "die" else WARN
        message = f"{len(bad)} of {len(rows)} density rules not met: {shown}"
        if scope == "macro":
            message += ". Die-level rules: settle them with fill on the final die"
    return Report(status, message, pdk, scope, top, size, process.source, rows)


def _outside(row: Row) -> str:
    if row.minimum is not None and row.lowest < row.minimum:
        return f"{row.lowest:.1%} is under {row.minimum:.0%}"
    return f"{row.highest:.1%} is over {row.maximum:.0%}"


def density_check(evidence, gds: Path, out: Path, pdk: str, top: str, *, scope: str = "macro",
                  die_um: tuple[float, float] | None = None):
    """The same check as a ChipAuto ``CheckResult``; writes the full table to ``out`` as evidence."""
    from ..runner.results import CheckResult, CheckStatus
    report = check_layout(gds, pdk, top, scope=scope, die_um=die_um)
    if report.status == NOT_RUN:
        return CheckResult("density", CheckStatus.NOT_RUN, report.message)
    out.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    return CheckResult("density", CheckStatus(report.status), report.message,
                       tuple(evidence.art(f) for f in (gds, out)), dict(evidence.inputs))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check layer density in a GDS against the limits of an open process.")
    parser.add_argument("gds", type=Path)
    parser.add_argument("--pdk", required=True, choices=sorted(PROCESSES))
    parser.add_argument("--top", required=True)
    parser.add_argument("--scope", choices=("macro", "die"), default="macro")
    parser.add_argument("--die-um", type=float, nargs=2, metavar=("W", "H"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = check_layout(args.gds, args.pdk, args.top, scope=args.scope, die_um=args.die_um and tuple(args.die_um))
    if args.json:
        print(json.dumps(asdict(report), indent=2))
    else:
        for r in report.rows:
            limits = f"{'-' if r.minimum is None else f'{r.minimum:.0%}'} to {'-' if r.maximum is None else f'{r.maximum:.0%}'}"
            print(f"{'ok ' if r.ok else 'OUT'}  {r.rule:22} {r.layer:10} {r.lowest:7.1%} {r.highest:7.1%}   {limits:12} {r.windows} window(s)")
        print(f"density: {report.status}: {report.message}")
    return {PASS: 0, WARN: 0, FAIL: 1, NOT_RUN: 2}[report.status]


if __name__ == "__main__":
    sys.exit(main())

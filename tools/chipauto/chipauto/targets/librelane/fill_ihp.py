"""Fill for IHP SG13G2. KLayout runs this file inside LibreLane's KLayout.Filler step, in its own Python.

1. Runs the PDK's own three fill macros, unchanged. They fill only inside a seal ring (EdgeSeal, 39/0), so a layout
   without one gets a temporary frame, a rule distance in from the die edge, that is taken out again.
2. Measures density. A metal layer that is still outside a limit gets ``chipauto.signoff.fill.bars`` instead of the
   PDK's fill, with the widest spacing that meets the limits.

LibreLane passes ``output_file`` and the input layout; PDK_ROOT and PDK come from the environment.
"""
import os
from pathlib import Path
import sys

import pya

sys.path.append(str(Path(__file__).resolve().parents[3]))      # last: KLayout must find its own modules first
from chipauto.signoff import density, fill  # noqa: E402

SEAL, BOUNDARY = (39, 0), (189, 4)
# macro: distance of the temporary frame from the die edge, um. Each is the largest rule between that fill and shapes
# a neighbour may have at its edge (AFil.c and GFil.d, MFil.c, TM1Fil.c).
MACROS = {"ActGatP": 1.1, "Metal": 0.42, "TopMetal": 3.0}
GAPS = {"Metal": (2.0, 1.5, 1.0, 0.7, 0.42), "TopMetal": (8.0, 5.0, 3.0)}
TRIGGER, MARGIN = 0.005, 0.01      # replace fill that is not this far inside a limit; aim this far inside


def run(layout, top, macros: Path, play) -> list[str]:
    """Fill ``top``; ``play(path)`` runs one macro on the open layout. Returns a line per layer."""
    um = lambda value: round(value / layout.dbu)  # noqa: E731
    process, rules = density.PROCESSES["ihp-sg13g2"], fill.RULES["ihp-sg13g2"]
    seal = layout.layer(*SEAL)
    own_seal = not pya.Region(top.begin_shapes_rec(seal)).is_empty()
    outline = pya.Region(top.begin_shapes_rec(layout.layer(*BOUNDARY)))
    die = outline.bbox() if not outline.is_empty() else top.bbox()
    old = {c.cell_index() for c in layout.each_cell()}
    for name, inset in MACROS.items():
        inner = die.enlarged(-um(inset), -um(inset))
        if not own_seal:
            top.shapes(seal).insert(pya.Region(inner.enlarged(um(0.1), um(0.1))) - pya.Region(inner))
        play(macros / f"sg13g2_filler_{name}.lym")
        if not own_seal:
            top.shapes(seal).clear()

    lines = []
    for name, rule in rules.items():
        kind = next((k for k in GAPS if name.rstrip("12345") == k), None)
        rows, _ = density.measure(pya, layout, top, process, name)
        note = "the PDK's fill"
        if kind and _short(rows, TRIGGER):
            index = layout.layer(*rule.fill)
            for cell in [c for c in layout.each_cell() if c.cell_index() not in old and not c.shapes(index).is_empty()]:
                layout.delete_cell(cell.cell_index())
            # With a seal ring, fill only inside it, as the PDK's macros do.
            area = pya.Region(top.begin_shapes_rec(seal)).merged().holes().bbox() if own_seal \
                else die.enlarged(-um(MACROS[kind]), -um(MACROS[kind]))
            cell = layout.create_cell(f"CHIPAUTO_FILL_{name}")
            top.insert(pya.CellInstArray(cell.cell_index(), pya.Trans()))
            shapes = cell.shapes(index)
            best = None
            for gap in GAPS[kind]:
                shapes.clear()
                bars = fill.bars(pya, layout, top, rule, area, gap)
                shapes.insert(bars)
                rows, _ = density.measure(pya, layout, top, process, name)
                score = _short(rows, MARGIN)
                if best is None or score < best[0]:
                    best = (score, bars, gap, rows)
                if score == 0:
                    break
            shapes.clear()
            shapes.insert(best[1])
            rows, note = best[3], f"chipauto's fill, {best[2]:g} um apart"
        if rows:
            shares = f"{min(r.lowest for r in rows):.1%} to {max(r.highest for r in rows):.1%}"
            lines.append(f"{name}: {shares} covered, {note}" + ("" if all(r.ok for r in rows) else ", still outside a limit"))
    return lines


def _short(rows, margin: float) -> float:
    """How far the worst window is outside its limits, in total."""
    total = 0.0
    for r in rows:
        if r.minimum is not None:
            total += max(0.0, r.minimum + margin - r.lowest)
        if r.maximum is not None:
            total += max(0.0, r.highest - (r.maximum - margin))
    return total


def main() -> None:
    view = pya.CellView.active()
    layout = view.layout()
    folder = Path(os.environ["PDK_ROOT"]) / os.environ["PDK"] / "libs.tech" / "klayout" / "tech" / "macros"
    for line in run(layout, view.cell, folder, lambda path: pya.Macro(str(path)).run()):
        print(line)
    layout.write(globals()["output_file"])


if "output_file" in globals():
    main()

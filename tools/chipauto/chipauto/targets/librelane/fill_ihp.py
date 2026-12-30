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

# This checkout's chipauto, not one that a toolchain has installed. Then KLayout finds its own modules first again.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from chipauto.signoff import fill  # noqa: E402
sys.path.pop(0)

SEAL, BOUNDARY = (39, 0), (189, 4)
# macro: distance of the temporary frame from the die edge, um. Each is the largest rule between that fill and shapes
# a neighbour may have at its edge (AFil.c and GFil.d, MFil.c, TM1Fil.c).
MACROS = {"ActGatP": 1.1, "Metal": 0.42, "TopMetal": 3.0}
GAPS = {"Metal": (2.0, 1.5, 1.0, 0.7, 0.42), "TopMetal": (8.0, 5.0, 3.0)}


def run(layout, top, macros: Path, play) -> list[str]:
    """Fill ``top``; ``play(path)`` runs one macro on the open layout. Returns a line per layer."""
    um = lambda value: round(value / layout.dbu)  # noqa: E731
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

    def area(name):
        # With a seal ring, fill only inside it, as the PDK's macros do.
        inset = um(MACROS[name.rstrip("12345")])
        return pya.Region(top.begin_shapes_rec(seal)).merged().holes().bbox() if own_seal else die.enlarged(-inset, -inset)

    gaps = {name: GAPS[name.rstrip("12345")] for name in fill.RULES["ihp-sg13g2"] if name.rstrip("12345") in GAPS}
    return fill.top_up(pya, layout, top, "ihp-sg13g2", gaps, area, old)


def main() -> None:
    view = pya.CellView.active()
    layout = view.layout()
    folder = Path(os.environ["PDK_ROOT"]) / os.environ["PDK"] / "libs.tech" / "klayout" / "tech" / "macros"
    for line in run(layout, view.cell, folder, lambda path: pya.Macro(str(path)).run()):
        print(line)
    layout.write(globals()["output_file"])


if "output_file" in globals():
    main()

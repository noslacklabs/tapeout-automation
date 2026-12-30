"""Fill for sky130A and gf180mcuD. KLayout runs this file inside LibreLane's KLayout.Filler step, in its own Python.

LibreLane's settings name no fill script for either PDK, but both PDKs carry one:

* sky130A: ``libs.tech/magic/generate_fill.py``. Magic writes a separate layout with only fill.
* gf180mcuD: ``libs.tech/klayout/tech/drc/filler_generation/fill_all.rb``, with the foundry's distances to the metals
  above and below. It can leave unused cells behind as extra top cells; those are removed.

A metal layer that is still under a density limit gets ``chipauto.signoff.fill.bars`` where that covers more.
LibreLane passes ``input`` and ``output``; chipauto adds ``pdk``. PDK_ROOT comes from the environment.
"""
import os
from pathlib import Path
import subprocess
import sys

import pya

# This checkout's chipauto, not one that a toolchain has installed. Then KLayout finds its own modules first again.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from chipauto.signoff import fill  # noqa: E402
sys.path.pop(0)

# Layers chipauto may refill, spacings to try, and the distance to the die edge, where a neighbour's wires may start.
# On gf180mcu every second metal starts half a micrometre further in, so squares are not stacked exactly (rule DM.9).
GAPS = {"sky130A": {f"met{i}": (1.0, 0.5, 0.3, 0.2) for i in (1, 2)}, "gf180mcuD": {f"Metal{i}": (1.2,) for i in range(1, 6)}}


def inset(pdk: str, name: str) -> float:
    return 2.0 + 0.5 * (int(name[-1]) % 2 == 0) if pdk == "gf180mcuD" else 1.5


def pdk_fill(pdk: str, folder: Path, source: Path, work: Path):
    """Run the PDK's script. Returns the filled layout and the indices of the cells that came from ``source``."""
    layout = pya.Layout()
    layout.read(str(source))
    top, names = layout.top_cell(), {c.name for c in layout.each_cell()}
    work.mkdir(parents=True, exist_ok=True)
    if pdk == "sky130A":
        # The script wants a file in its working folder that is named after the top cell.
        layout.write(str(work / f"{top.name}.gds"))
        made = work / f"{top.name}_fill_pattern.gds.gz"
        _call(["python3", str(folder / "libs.tech/magic/generate_fill.py"), f"{top.name}.gds"], work, made,
              {**os.environ, "PDK": pdk, "PDK_ROOT": str(folder.parent)})     # without PDK it reads sky130B's rules
        pattern = pya.Layout()
        pattern.read(str(made))
        old = {c.cell_index() for c in layout.each_cell()}
        cell = layout.create_cell(f"{top.name}_fill_pattern")
        cell.copy_tree(pattern.top_cell())
        top.insert(pya.CellInstArray(cell.cell_index(), pya.Trans()))
        return layout, old
    made = work / "filled.gds"
    script = folder / "libs.tech/klayout/tech/drc/filler_generation/fill_all.rb"
    _call(["klayout", "-b", "-zz", "-r", str(script), "-rd", f"input={source}", "-rd", f"output={made}"], work, made)
    name, layout = top.name, pya.Layout()
    layout.read(str(made))
    for index in [c.cell_index() for c in layout.top_cells() if c.name != name]:
        layout.prune_cell(index, -1)
    return layout, {c.cell_index() for c in layout.each_cell() if c.name in names}


def _call(command: list[str], work: Path, made: Path, env: dict[str, str] | None = None) -> None:
    done = subprocess.run(command, cwd=work, stdin=subprocess.DEVNULL, env=env)
    if done.returncode or not made.is_file():
        raise RuntimeError(f"{Path(command[-1] if command[0] == 'python3' else command[4]).name}: "
                           f"exit {done.returncode}, {made.name} {'written' if made.is_file() else 'missing'}")


def run(layout, pdk: str, old: set[int]) -> list[str]:
    top = layout.top_cell()
    um = lambda value: round(value / layout.dbu)  # noqa: E731
    die = top.bbox()                               # both scripts fill inside the die, so this is its outline
    area = lambda name: die.enlarged(-um(inset(pdk, name)), -um(inset(pdk, name)))  # noqa: E731
    return fill.top_up(pya, layout, top, pdk, GAPS[pdk], area, old)


def main() -> None:
    pdk, source, output = globals()["pdk"], Path(globals()["input"]), Path(globals()["output"])
    layout, old = pdk_fill(pdk, Path(os.environ["PDK_ROOT"]) / pdk, source, output.parent / "pdk-fill")
    for line in run(layout, pdk, old):
        print(line)
    layout.write(str(output))


if "output" in globals() and "pdk" in globals():
    main()

"""Layer fill: legal fill rectangles for a layer, and a check that a fill step added fill and nothing else.

Fill is unconnected metal (or active, or poly) that brings a layer's density up to what polishing needs. The
process's own fill script runs first, inside the flow (``targets/librelane/fill_ihp.py`` for IHP). ``bars`` is for
the layers that script leaves outside a density limit.

``check_fill`` compares the layout before and after:

* every layer that is not a fill layer must be unchanged, shape for shape, and existing fill must still be there;
* added fill must keep the process's fill rules (width, spacing, distance to drawn shapes), where they are listed
  here. The IHP deck run by the flow checks only two of them.

It says nothing about timing. Extraction reads the routed DEF, which has no fill, so the added capacitance is in no
report: ``FILL_BLOCKER`` records that in every filled build.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

FILL_BLOCKER = ("fill: extraction reads the DEF, which has no fill, so timing does not include the capacitance that "
                "fill adds to nearby wires")


@dataclass(frozen=True)
class FillRule:
    """Rules for one fill layer, in micrometres. Widths hold in both directions."""
    fill: tuple[int, int]
    drawn: tuple[int, int]
    minimum: float
    maximum: float
    space: float             # fill to fill
    distance: float          # fill to drawn shapes of the same layer
    transistor: float        # fill to bipolar transistors (TRANS)
    block: tuple[tuple[int, int], ...] = ()   # layers that keep fill out


def _ihp() -> dict[str, FillRule]:
    """SG13G2 layout rules, rev. 0.4: sections 5.6, 5.9, 5.18, 5.23 and 5.26."""
    rules = {"Activ": FillRule((1, 22), (1, 0), 1.0, 5.0, 0.42, 0.42, 1.0, ((1, 23),)),
             "GatPoly": FillRule((5, 22), (5, 0), 0.7, 5.0, 0.8, 1.1, 1.1, ((5, 23),))}
    for i, n in enumerate((8, 10, 30, 50, 67), 1):
        rules[f"Metal{i}"] = FillRule((n, 22), (n, 0), 1.0, 5.0, 0.42, 0.42, 1.0, ((n, 23), (n, 24), (160, 0)))
    for i, n in enumerate((126, 134), 1):
        rules[f"TopMetal{i}"] = FillRule((n, 22), (n, 0), 5.0, 10.0, 3.0, 3.0, 4.9, ((n, 23), (n, 24), (160, 0)))
    return rules


RULES = {"ihp-sg13g2": _ihp()}
IHP_TRANS = (26, 0)

# Layers a fill step may add shapes to. sky130 and gf180mcu: numbers from the open_pdks Magic technology files
# (sky130A.tech FOMFILL to MET5FILL; gf180mcu datatype 4 of COMP, Poly2 and the metals).
FILL_LAYERS = {
    "ihp-sg13g2": frozenset(r.fill for r in RULES["ihp-sg13g2"].values()),
    "sky130A": frozenset((n, 28) for n in (23, 28, 56, 36, 41, 34, 51, 59)),
    "gf180mcuD": frozenset((n, 4) for n in (22, 30, 34, 36, 42, 46, 81, 53)),
}


def _region(kdb, layout, cell, pairs):
    found = kdb.Region()
    for pair in pairs:
        index = layout.find_layer(*pair)
        if index is not None:
            found.insert(cell.begin_shapes_rec(index))
    return found.merged()


def bars(kdb, layout, cell, rule: FillRule, box, gap_um: float):
    """Fill rectangles for one layer inside ``box``, at least ``gap_um`` apart, legal by construction.

    Each rectangle is planned with a margin of half the gap on every side, on area that is far enough from drawn
    shapes. Planned rectangles never overlap, so the gap between two of them is at least twice the margin.
    """
    grid = 10                                             # dbu: twice the 5 nm mask grid, so half gaps stay on it
    um = lambda value: round(value / layout.dbu / grid) * grid  # noqa: E731
    gap, low, high = max(um(gap_um), um(rule.space)), um(rule.minimum), um(rule.maximum)
    half = gap // 2
    blocked = kdb.Region()
    for pairs, away in (((rule.drawn, rule.fill), max(um(rule.distance), um(rule.space))), (rule.block, 0),
                        ((IHP_TRANS,), um(rule.transistor))):
        blocked += _region(kdb, layout, cell, pairs).sized(max(away - half, 0), 2)
    left = (kdb.Region(box.enlarged(half, half)) - blocked).merged()
    placed = kdb.Region()
    need, modes = low + gap, (kdb.Polygon.TD_htrapezoids, kdb.Polygon.TD_vtrapezoids)
    for turn in range(8):
        left = left.sized(-(need // 2 - 1), 2).sized(need // 2 - 1, 2)     # drop what is too narrow for a rectangle
        planned = kdb.Region()
        for polygon in left.decompose_trapezoids_to_region(modes[turn % 2]).each():
            if not polygon.is_box():
                continue
            b = polygon.bbox()
            for x1, x2 in _cuts(b.left, b.right, need, high + gap, grid):
                for y1, y2 in _cuts(b.bottom, b.top, need, high + gap, grid):
                    planned.insert(kdb.Box(x1, y1, x2, y2))
        if planned.is_empty():
            break
        for polygon in planned.each():
            b = polygon.bbox().enlarged(-half, -half)
            placed.insert(b)
        left = (left - planned).merged()
        if left.is_empty():
            break
    return placed


def _cuts(start: int, stop: int, need: int, most: int, grid: int) -> list[tuple[int, int]]:
    """Split a side into equal pieces of ``need`` to ``most``, on the grid; nothing when it is too short."""
    start, stop = -(-start // grid) * grid, stop // grid * grid
    length = stop - start
    if length < need:
        return []
    count = -(-length // most)
    edges = [start + length * i // count // grid * grid for i in range(count)] + [stop]
    pieces = [(a, min(b, a + most)) for a, b in zip(edges, edges[1:])]
    return pieces if all(b - a >= need for a, b in pieces) else [(start, start + most // grid * grid)]


def _texts(layout, cell, index) -> list[str]:
    found, shapes = [], cell.begin_shapes_rec(index)
    while not shapes.at_end():
        if shapes.shape().is_text():
            text = shapes.shape().text.transformed(shapes.trans())
            found.append(f"{text.string} {text.x} {text.y}")
        shapes.next()
    return sorted(found)


def compare(before: Path, after: Path, pdk: str, top: str) -> tuple[list[str], str]:
    """Problems found, and one line on what was added. Raises RuntimeError for a file that cannot be read."""
    import klayout.db as kdb
    layouts = []
    for path in (before, after):
        layout = kdb.Layout()
        layout.read(str(path))
        if [c.name for c in layout.top_cells()] != [top]:
            raise RuntimeError(f"{path.name} has top cells {[c.name for c in layout.top_cells()][:3]}, expected only {top!r}")
        layouts.append(layout)
    old, new = layouts
    if old.dbu != new.dbu:
        raise RuntimeError("the two layouts use different database units")
    problems, added = [], {}
    pairs = sorted({(info.layer, info.datatype) for layout in layouts for info in layout.layer_infos()})
    for pair in pairs:
        a, b = (_region(kdb, layout, layout.top_cell(), (pair,)) for layout in layouts)
        if pair in FILL_LAYERS[pdk]:
            if not (a - b).is_empty():
                problems.append(f"fill that was on layer {pair[0]}/{pair[1]} is gone")
            if not (b - a).is_empty():
                added[pair] = b - a
            continue
        if not (a ^ b).is_empty():
            problems.append(f"layer {pair[0]}/{pair[1]} changed in {(a ^ b).count()} places")
        texts = [_texts(layout, layout.top_cell(), index) if (index := layout.find_layer(*pair)) is not None else []
                 for layout in layouts]
        if texts[0] != texts[1]:
            problems.append(f"labels on layer {pair[0]}/{pair[1]} changed")
    for name, rule in RULES.get(pdk, {}).items():
        if rule.fill in added:
            problems += [f"{name}: {p}" for p in _illegal(kdb, new, rule, added[rule.fill])]
    count = sum(region.count() for region in added.values())
    return problems, f"{count} fill shapes on {len(added)} layers"


def _illegal(kdb, layout, rule: FillRule, added) -> list[str]:
    um = lambda value: round(value / layout.dbu)  # noqa: E731
    cell, found = layout.top_cell(), []
    everything = _region(kdb, layout, cell, (rule.fill,))
    narrow = added.width_check(um(rule.minimum)).count()
    wide = sum(1 for p in added.each() if max(p.bbox().width(), p.bbox().height()) > um(rule.maximum))
    close = everything.space_check(um(rule.space)).count()
    near = added.separation_check(_region(kdb, layout, cell, (rule.drawn,)), um(rule.distance)).count()
    touching = added.interacting(_region(kdb, layout, cell, (rule.drawn, *rule.block))).count()
    bipolar = added.separation_check(_region(kdb, layout, cell, (IHP_TRANS,)), um(rule.transistor)).count()
    for number, words in ((narrow, f"narrower than {rule.minimum:g} um"), (wide, f"longer than {rule.maximum:g} um"),
                          (close, f"closer than {rule.space:g} um to other fill"),
                          (near, f"closer than {rule.distance:g} um to drawn shapes"),
                          (touching, "on drawn shapes or in a no-fill area"),
                          (bipolar, f"closer than {rule.transistor:g} um to a bipolar transistor")):
        if number:
            found.append(f"{number} fill edges or shapes {words}")
    return found


def assess(evidence, report: dict | None, files: list[Path]):
    """The ``fill`` and ``density`` checks from the report of ``layout_runner``.

    fill: PASS when fill was added and nothing else changed; FAIL when something else changed or the fill breaks its
    rules. density: as ``density.check_layout`` for a macro, so a missed limit is WARN.
    """
    from ..runner.results import CheckResult, CheckStatus
    if report is None:
        why = "the layout checks did not finish"
        return [CheckResult(i, CheckStatus.NOT_RUN, why) for i in ("fill", "density")]
    inputs, found = tuple(evidence.art(f) for f in files), report["density"]
    if found["status"] == "NOT RUN":
        density = CheckResult("density", CheckStatus.NOT_RUN, found["message"])
    else:
        density = CheckResult("density", CheckStatus(found["status"]), found["message"], inputs, dict(evidence.inputs))
    if report["error"]:
        filled = CheckResult("fill", CheckStatus.NOT_RUN, f"layouts cannot be compared: {report['error']}")
    elif report["problems"]:
        filled = evidence.result("fill", False, "; ".join(report["problems"]), files)
    elif report["summary"].startswith("0 "):
        filled = CheckResult("fill", CheckStatus.NOT_RUN, "the fill step added no fill")
    else:
        filled = evidence.result("fill", True, f"{report['summary']}; every other layer is unchanged", files)
    return [filled, density]

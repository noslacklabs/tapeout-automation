"""Layer fill: legal fill rectangles for a layer, and a check that a fill step added fill and nothing else.

Fill is unconnected metal (or active, or poly) that brings a layer's density up to what polishing needs. The
process's own fill script runs first, inside the flow (``targets/librelane/fill_*.py``). ``top_up`` then uses ``bars``
for the layers that script leaves outside a density limit.

``check_fill`` compares the layout before and after:

* every layer that is not a fill layer must be unchanged, shape for shape, and existing fill must still be there;
* added fill must keep the process's fill rules (width, spacing, distance to drawn shapes) listed here. The decks run
  by the flow check less: IHP's two of them, sky130's only fill against wires, gf180mcu's all but the width.

It says nothing about timing. Extraction reads the routed DEF, which has no fill, so the added capacitance is in no
report: ``FILL_BLOCKER`` records that in every filled build.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

FILL_BLOCKER = ("fill: extraction reads the DEF, which has no fill, so timing does not include the capacitance that "
                "fill adds to nearby wires")
TRIGGER, MARGIN = 0.005, 0.01      # replace fill that is not this far inside a density limit; aim this far inside


Pair = tuple[int, int]


@dataclass(frozen=True)
class FillRule:
    """Rules for one fill layer, in micrometres. Widths hold in both directions."""
    fill: Pair
    drawn: tuple[Pair, ...]
    minimum: float
    maximum: float
    space: float             # fill to fill
    distance: float          # fill to drawn shapes of the same layer
    others: tuple[tuple[Pair, float], ...] = ()   # distance to shapes of other layers, which fill may not touch either
    block: tuple[Pair, ...] = ()                  # layers that keep fill out


def _ihp() -> dict[str, FillRule]:
    """SG13G2 layout rules, rev. 0.4: sections 5.6, 5.9, 5.18, 5.23 and 5.26. 26/0 marks bipolar transistors."""
    def rule(n, low, high, space, distance, trans, block):
        return FillRule((n, 22), ((n, 0),), low, high, space, distance, (((26, 0), trans),), block)
    rules = {"Activ": rule(1, 1.0, 5.0, 0.42, 0.42, 1.0, ((1, 23),)), "GatPoly": rule(5, 0.7, 5.0, 0.8, 1.1, 1.1, ((5, 23),))}
    for i, n in enumerate((8, 10, 30, 50, 67), 1):
        rules[f"Metal{i}"] = rule(n, 1.0, 5.0, 0.42, 0.42, 1.0, ((n, 23), (n, 24), (160, 0)))
    for i, n in enumerate((126, 134), 1):
        rules[f"TopMetal{i}"] = rule(n, 5.0, 10.0, 3.0, 3.0, 4.9, ((n, 23), (n, 24), (160, 0)))
    return rules


def _sky130() -> dict[str, FillRule]:
    """The sizes and distances of the "wafflefill" style in open_pdks' sky130A-GDS.tech, which draws the PDK's fill.

    The widths are 10 nm under the nominal sizes, because the style's shrink steps let such shapes through.
    The PDK has no deck for fill rules, so these say "like the PDK's own fill", not "confirmed by the foundry".
    """
    diff, poly, pad = ((65, 20), (65, 44)), (66, 20), (76, 20)
    rules = {
        "FOM": FillRule((65, 99), diff, 0.49, 4.08, 0.4, 0.5, ((poly, 0.5), ((66, 99), 0.3)), ((65, 98),)),
        "poly": FillRule((66, 99), (poly,), 0.47, 0.72, 0.36, 1.0, tuple((d, 1.0) for d in diff), ((66, 98),)),
        "li1": FillRule((67, 99), ((67, 20),), 0.57, 3.0, 0.3, 0.5, tuple((d, 0.2) for d in (*diff, poly)), ((67, 98),))}
    for name, n, low, high, space, distance, others in (
            ("met1", 68, 0.29, 2.0, 0.2, 0.3, ((pad, 0.3),)), ("met2", 69, 0.29, 2.0, 0.2, 0.3, ((pad, 0.3),)),
            ("met3", 70, 0.49, 2.0, 0.3, 0.4, ((pad, 0.4), ((89, 44), 1.34))),          # 89/44, 97/44: MiM capacitors
            ("met4", 71, 0.49, 2.0, 0.3, 0.4, ((pad, 5.5), ((97, 44), 1.34))), ("met5", 72, 2.99, 5.0, 1.6, 3.0, ((pad, 3.0),))):
        rules[name] = FillRule((n, 99), ((n, 20),), low, high, space, distance, others, ((n, 98),))
    return rules


def _gf180() -> dict[str, FillRule]:
    """GF180MCU design manual 13.1 to 13.3 (DCF, DPF, DM), 5-metal options; spaces are the manual's values for DRC.

    The distance of active and poly fill to well edges and markers is left to the PDK's deck, which filled builds run
    with its fill rules on.
    """
    comp, poly = (22, 0), (30, 0)
    metals = (34, 36, 42, 46, 81)
    rules = {"COMP": FillRule((22, 4), (comp,), 5.0, 5.0, 1.9, 3.5, ((poly, 1.5),)),
             "Poly2": FillRule((30, 4), (poly,), 5.6, 5.6, 1.1, 5.0, ((comp, 3.2),))}
    keep_out = tuple((pair, 6.0) for pair in ((75, 0), (220, 0), (96, 1), (152, 5), (122, 5), (173, 5)))     # DM.8
    for i, n in enumerate(metals):
        beside = (poly if i == 0 else (metals[i - 1], 0), *(((metals[i + 1], 0),) if i < 4 else ()))         # DM.4 to DM.7
        rules[f"Metal{i + 1}"] = FillRule((n, 4), ((n, 0),), 2.0, 2.0, 0.98, 2.0, (*((p, 1.0) for p in beside), *keep_out))
    return rules


RULES = {"ihp-sg13g2": _ihp(), "sky130A": _sky130(), "gf180mcuD": _gf180()}
# Layers a fill step may add shapes to.
FILL_LAYERS = {pdk: frozenset(r.fill for r in rules.values()) for pdk, rules in RULES.items()}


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
    for pairs, away in (((*rule.drawn, rule.fill), max(um(rule.distance), um(rule.space))), (rule.block, 0),
                        *(((pair,), um(away)) for pair, away in rule.others)):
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
    if all(b - a >= need for a, b in pieces):
        return pieces
    # Between two counts: as many of the longest pieces as fit, side by side.
    most = most // grid * grid
    return [(start + most * i, start + most * (i + 1)) for i in range(length // most)]


def shortfall(rows, margin: float) -> float:
    """How far the worst windows are outside their limits, in total, aiming ``margin`` inside each limit."""
    total = 0.0
    for r in rows:
        if r.minimum is not None:
            total += max(0.0, r.minimum + margin - r.lowest)
        if r.maximum is not None:
            total += max(0.0, r.highest - (r.maximum - margin))
    return total


def top_up(kdb, layout, top, pdk: str, gaps: dict[str, tuple[float, ...]], area, old: set[int]) -> list[str]:
    """Replace the PDK's fill on layers that miss a density limit, where ``bars`` comes closer.

    ``gaps``: spacings to try per layer, widest first. ``area(name)``: box to fill. ``old``: indices of the cells that
    were there before the PDK's fill. Returns a line per layer.
    """
    from . import density
    process, lines = density.PROCESSES[pdk], []
    for name, rule in RULES[pdk].items():
        rows, _ = density.measure(kdb, layout, top, process, name)
        note, before = "the PDK's fill", shortfall(rows, MARGIN)
        if name in gaps and shortfall(rows, TRIGGER):
            index = layout.layer(*rule.fill)
            # Plain polygons, not Shapes.dup(): KLayout 0.30.14 often crashes when such a copy is freed.
            kept = [(c, [s.polygon for s in c.shapes(index).each()]) for c in layout.each_cell()
                    if c.cell_index() not in old and not c.shapes(index).is_empty()]
            for cell, _ in kept:
                cell.shapes(index).clear()
            own = layout.create_cell(f"CHIPAUTO_FILL_{name}")
            top.insert(kdb.CellInstArray(own.cell_index(), kdb.Trans()))
            shapes, best = own.shapes(index), None
            for gap in gaps[name]:
                shapes.clear()
                found = bars(kdb, layout, top, rule, area(name), gap)
                shapes.insert(found)
                tried, _ = density.measure(kdb, layout, top, process, name)
                score = shortfall(tried, MARGIN)
                if best is None or score < best[0]:
                    best = (score, found, gap, tried)
                if score == 0:
                    break
            shapes.clear()
            if best[0] < before:
                shapes.insert(best[1])
                rows, note = best[3], f"chipauto's fill, {best[2]:g} um apart"
                for index_ in [c.cell_index() for c, _ in kept if c.is_empty()]:
                    layout.delete_cell(index_)
            else:
                layout.delete_cell(own.cell_index())
                for cell, polygons in kept:
                    for polygon in polygons:
                        cell.shapes(index).insert(polygon)
        if rows:
            shares = f"{min(r.lowest for r in rows):.1%} to {max(r.highest for r in rows):.1%}"
            lines.append(f"{name}: {shares} covered, {note}" + ("" if all(r.ok for r in rows) else ", still outside a limit"))
    return lines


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

    def beside(pair, away):
        shapes = _region(kdb, layout, cell, (pair,))
        return added.separation_check(shapes, um(away)).count() + added.interacting(shapes).count()

    everything = _region(kdb, layout, cell, (rule.fill,))
    narrow = added.width_check(um(rule.minimum)).count()
    wide = sum(1 for p in added.each() if max(p.bbox().width(), p.bbox().height()) > um(rule.maximum))
    close = everything.space_check(um(rule.space)).count()
    near = added.separation_check(_region(kdb, layout, cell, rule.drawn), um(rule.distance)).count()
    touching = added.interacting(_region(kdb, layout, cell, (*rule.drawn, *rule.block))).count()
    for number, words in ((narrow, f"narrower than {rule.minimum:g} um"), (wide, f"longer than {rule.maximum:g} um"),
                          (close, f"closer than {rule.space:g} um to other fill"),
                          (near, f"closer than {rule.distance:g} um to drawn shapes"),
                          (touching, "on drawn shapes or in a no-fill area"),
                          *((beside(pair, away), f"on or closer than {away:g} um to layer {pair[0]}/{pair[1]}")
                            for pair, away in rule.others)):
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

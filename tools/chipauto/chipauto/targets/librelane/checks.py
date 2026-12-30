"""Turn a finished LibreLane run into ChipAuto checks.

Rules, as for the SCL adapters: a complete report that shows a defect is FAIL;
a missing, empty, truncated or inconsistent report is NOT RUN (the build exits
2); only complete evidence with no defect is PASS. LibreLane's own checkers are
set not to stop the flow, so every verdict is made here from the reports.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from chipauto.runner.execution import sha256_file
from chipauto.runner.results import CheckResult, CheckStatus
from chipauto.signoff.evidence import Evidence, not_run
from chipauto.signoff.sta import unannotated_drivers

from .project import LibreLaneProject

REQUIRED_CHECKS = (
    "configuration", "toolchain", "lint", "mapped_netlist", "routing", "layout_xor", "drc", "lvs",
    "antenna", "power_connectivity", "flow_constraints", "parasitic_artifact", "parasitic_units",
    "parasitic_coverage", "timing_coverage", "timing_setup", "timing_hold", "timing_limits",
    "sdf_min", "sdf_typ", "sdf_max", "rtl_tests", "routed_tests", "sdf_annotation_probe",
)
REQUIRED_ARTIFACTS = (
    "artifacts/chip.gds", "artifacts/chip.def", "artifacts/chip.lef", "artifacts/chip.nl.v",
    "artifacts/chip.pnl.v", "artifacts/chip.spice", "artifacts/chip.sdc",
)
SIGNOFF_BLOCKERS = (
    "parasitic_validation: OpenRCX extraction rules are the PDK's; no independent silicon or field-solver correlation",
    "simulation: Icarus ignores SDF timing checks; setup and hold are covered by static timing only",
    "development mode: no submission bundle, final naming or foundry precheck",
)
FLOW_IDS = ("lint", "mapped_netlist", "routing", "layout_xor", "drc", "lvs", "antenna", "power_connectivity",
            "flow_constraints")



def _metric(metrics: dict, key: str) -> float | None:
    value = metrics.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _zero_counts(ev: Evidence, check: str, metrics: dict, keys: tuple[str, ...], files: list[Path]) -> CheckResult:
    values = {k: _metric(metrics, k) for k in keys}
    missing = [k for k, v in values.items() if v is None]
    if missing:
        return not_run(check, f"metrics missing: {', '.join(missing)}")
    bad = {k: v for k, v in values.items() if v != 0}
    if bad:
        return ev.result(check, False, ", ".join(f"{k}={v:g}" for k, v in bad.items()), files)
    return ev.result(check, True, f"{len(keys)} counts are 0", files)


def _corners(metrics: dict) -> list[str]:
    return sorted({k.split("__corner:", 1)[1] for k in metrics if k.startswith("timing__setup__ws__corner:")})


def fill_layouts(flow_dir: Path, top: str) -> tuple[Path, Path] | None:
    """The layouts that went into and came out of the fill step."""
    step = _step(flow_dir, "(?:klayout|magic)-filler")
    if step is None or not (step / "state_in.json").is_file() or not (step / f"{top}.gds").is_file():
        return None
    before = json.loads((step / "state_in.json").read_text(encoding="utf-8")).get("gds")
    return (Path(before), step / f"{top}.gds") if isinstance(before, str) and Path(before).is_file() else None


def _step(flow_dir: Path, suffix: str) -> Path | None:
    hits = sorted(p for p in flow_dir.iterdir() if p.is_dir() and re.fullmatch(rf"\d+-{suffix}", p.name))
    return hits[-1] if hits else None


def check_drc(ev: Evidence, flow_dir: Path, metrics: dict, top: str, metrics_file: Path,
              min_categories: int = 1) -> CheckResult:
    step = _step(flow_dir, "klayout-drc")
    lyrdb = step / "reports" / "drc.klayout.lyrdb" if step else None
    if lyrdb is None or not lyrdb.is_file() or lyrdb.stat().st_size == 0:
        return not_run("drc", "KLayout DRC marker database is missing or empty")
    try:
        root = ET.parse(lyrdb).getroot()
    except ET.ParseError as error:
        return not_run("drc", f"KLayout DRC database is not valid XML: {error}")
    categories = root.find("categories")
    items = root.find("items")
    if root.tag != "report-database" or categories is None or items is None:
        return not_run("drc", "KLayout DRC database lacks categories or items")
    if root.findtext("top-cell") != top:
        return not_run("drc", f"KLayout DRC ran on cell {root.findtext('top-cell')!r}, expected {top!r}")
    if len(categories) == 0:
        return not_run("drc", "KLayout DRC database declares no rule categories")
    if len(categories) < min_categories:  # rule groups switched off, or the deck stopped early
        return not_run("drc", f"KLayout DRC declared {len(categories)} rule categories; the full deck has {min_categories}")
    markers = len(items)
    klayout, magic = _metric(metrics, "klayout__drc_error__count"), _metric(metrics, "magic__drc_error__count")
    if klayout is None or magic is None:
        return not_run("drc", "KLayout or Magic DRC count missing from metrics")
    if klayout != markers:
        return not_run("drc", f"metrics report {klayout:g} KLayout markers, database has {markers}")
    ok = markers == 0 and magic == 0
    return ev.result("drc", ok, f"KLayout {len(categories)} categories, {markers} markers; Magic {magic:g} errors",
                     [lyrdb, metrics_file])


def check_lvs(ev: Evidence, flow_dir: Path, metrics: dict, metrics_file: Path) -> CheckResult:
    step = _step(flow_dir, "netgen-lvs")
    report = step / "reports" / "lvs.netgen.rpt" if step else None
    if report is None or not report.is_file() or report.stat().st_size == 0:
        return not_run("lvs", "Netgen LVS report is missing or empty")
    text = report.read_text(encoding="utf-8", errors="replace")
    finals = re.findall(r"^Final result:\s*(.+)$", text, re.M)
    if len(finals) != 1:
        return not_run("lvs", f"Netgen report has {len(finals)} final results, expected 1")
    keys = tuple(k for k in metrics if k.startswith("design__lvs_") and "__count" in k)
    if "design__lvs_error__count" not in keys:
        return not_run("lvs", "LVS error count missing from metrics")
    bad = {k: metrics[k] for k in keys if _metric(metrics, k) != 0}
    ok = finals[0].strip() == "Circuits match uniquely." and not bad
    detail = finals[0].strip() + ("" if not bad else "; " + ", ".join(f"{k}={v}" for k, v in bad.items()))
    return ev.result("lvs", ok, detail, [report, metrics_file])


_GET_PORTS = r"\[get_ports (?:\{([^}]+)\}|([^\s\]{}]+))\]"


def _sdc_ports(text: str, command: str) -> set[str]:
    found = set()
    for line in re.findall(rf"^{command}\b.*$", text, re.M):
        for braced, bare in re.findall(_GET_PORTS, line):
            found.update((braced or bare).split())
    return found


def check_flow_constraints(ev: Evidence, flow_dir: Path, final: Path, metrics: dict, project: LibreLaneProject,
                           metrics_file: Path) -> CheckResult:
    """The flow ran on ChipAuto's SDC, kept every declared clock and I/O delay, and left no floating nets."""
    corners = _corners(metrics)
    sdc = final / "sdc" / f"{project.top}.sdc"
    header = final / "json_h" / f"{project.top}.h.json"
    sta = _step(flow_dir, "openroad-stapostpnr")
    if not corners or not sdc.is_file() or not header.is_file() or sta is None:
        return not_run("flow_constraints", "signoff STA corners, final SDC, port header or STA step missing")
    files = [sdc, header, metrics_file]
    problems = []
    try:
        ports = json.loads(header.read_text(encoding="utf-8"))["modules"][project.top]["ports"]
    except (KeyError, ValueError) as error:
        return not_run("flow_constraints", f"port header unreadable: {error}")
    bits = {}
    for name, port in ports.items():
        width = len(port["bits"])
        for i in range(width):
            bits[name if width == 1 else f"{name}[{i}]"] = port["direction"]
    text = sdc.read_text(encoding="utf-8")
    clocks = [(float(p), (a or b)) for p, a, b in re.findall(rf"^create_clock\b.*-period\s+([0-9.]+).*{_GET_PORTS}", text, re.M)]
    if len(clocks) != 1 or clocks[0][1] != project.clock.port or not math.isclose(clocks[0][0], project.clock.period_ns, rel_tol=1e-5):
        problems.append(f"final SDC clocks {clocks} differ from project clock {project.clock.port} @ {project.clock.period_ns:g} ns")
    declared_in = {b for row in project.inputs for b in row.bits}
    declared_out = {b for row in project.outputs for b in row.bits}
    for bit in sorted(declared_in | declared_out | {project.clock.port}):
        if bit not in bits:
            problems.append(f"declared port {bit} is not a port of {project.top}")
    for bit, direction in sorted(bits.items()):
        if bit == project.clock.port:
            continue
        if direction == "input" and bit not in declared_in:
            problems.append(f"input {bit} has no declared timing")
        if direction == "output" and bit not in declared_out:
            problems.append(f"output {bit} has no declared timing")
        if direction not in ("input", "output"):
            problems.append(f"port {bit} is {direction}; bidirectional ports are not supported")
    if missing := declared_in - _sdc_ports(text, "set_input_delay"):
        problems.append(f"final SDC lacks input delay on {sorted(missing)[:5]}")
    if missing := declared_out - _sdc_ports(text, "set_output_delay"):
        problems.append(f"final SDC lacks output delay on {sorted(missing)[:5]}")
    resolved = flow_dir / "resolved.json"
    try:
        used = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return not_run("flow_constraints", "LibreLane resolved configuration unreadable")
    files.append(resolved)
    for key in ("PNR_SDC_FILE", "SIGNOFF_SDC_FILE"):
        used_sdc = Path(str(used.get(key, "")))
        if not used_sdc.is_file() or sha256_file(used_sdc) != ev.inputs.get("sdc"):
            problems.append(f"{key} is not the chipauto-generated SDC")
    for corner in corners:
        checks = sta / corner / "checks.rpt"
        if not checks.is_file():
            return not_run("flow_constraints", f"STA checks report missing for {corner}")
        files.append(checks)
        body = checks.read_text(encoding="utf-8", errors="replace")
        marker = body.rfind("check_setup -verbose -unconstrained_endpoints")
        unannotated = unannotated_drivers(body)
        if marker < 0 or unannotated is None:
            return not_run("flow_constraints", f"STA checks report for {corner} is incomplete")
        if unannotated:
            return not_run("flow_constraints", f"{corner}: drivers without parasitics: {', '.join(unannotated[:5])}")
        tail = [l for l in body[marker:].splitlines()[1:] if l.strip() and not set(l.strip()) <= {"="}]
        if tail:
            problems.append(f"{corner} check_setup: {tail[0].strip()}")
    for key in ("timing__drv__floating__nets", "timing__drv__floating__pins"):
        value = _metric(metrics, key)
        if value is None:
            return not_run("flow_constraints", f"metric {key} missing")
        if value:
            problems.append(f"{key}={value:g}")
    return ev.result("flow_constraints", not problems,
                     "; ".join(problems[:6]) if problems else
                     f"{len(bits)} port bits constrained, clock {project.clock.port}, {len(corners)} corners, check_setup clean",
                     files)


def routed_nets(def_file: Path) -> set[str] | None:
    """Names of nets with routing in a DEF; None if the NETS section is missing or miscounted."""
    section = re.search(r"^NETS\s+(\d+)\s*;(.*?)^END NETS", def_file.read_text(encoding="utf-8", errors="replace"), re.M | re.S)
    if not section:
        return None
    blocks = re.findall(r"^\s*-\s+(\S+)(.*?);\s*$", section.group(2), re.M | re.S)
    if len(blocks) != int(section.group(1)):
        return None
    return {name.replace("\\", "") for name, body in blocks if "ROUTED" in body}


def crosscheck(ev: Evidence, metrics_file: Path, sta_checks: list[CheckResult], summaries: dict[str, dict]) -> CheckResult:
    """ChipAuto's STA against LibreLane's own, per corner; disagreement is a WARN, never a PASS override."""
    try:
        metrics = json.loads(metrics_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return not_run("timing_crosscheck", "LibreLane metrics unreadable")
    diffs, compared = [], 0
    for corner, s in summaries.items():
        for kind in ("setup", "hold"):
            theirs = _metric(metrics, f"timing__{kind}__ws__corner:nom_{corner}")
            if theirs is None:  # PDKs with several extraction corners: the name already has its RC corner
                theirs = _metric(metrics, f"timing__{kind}__ws__corner:{corner}")
            ours = s.get(f"{kind}_ws_s")
            if theirs is None or not isinstance(ours, float):
                continue
            compared += 1
            if abs(ours * 1e9 - theirs) > 0.01:
                diffs.append(f"{corner} {kind}: ChipAuto {ours * 1e9:.3f} ns, LibreLane {theirs:.3f} ns")
    if not compared:
        return not_run("timing_crosscheck", "no corner in common with LibreLane's STA")
    if diffs:
        return CheckResult("timing_crosscheck", CheckStatus.WARN, "; ".join(diffs), (ev.art(metrics_file),), dict(ev.inputs))
    return ev.result("timing_crosscheck", True, f"{compared} worst slacks agree with LibreLane within 10 ps", [metrics_file])


def assess(run_dir: Path, flow_dir: Path, project: LibreLaneProject, inputs: dict[str, str]) -> list[CheckResult]:
    ev = Evidence(run_dir, inputs)
    final = flow_dir / "final"
    metrics_file = final / "metrics.json"
    ids = FLOW_IDS
    try:
        metrics = json.loads(metrics_file.read_text(encoding="utf-8"))
        if not isinstance(metrics, dict) or not metrics:
            raise ValueError("empty metrics")
    except (OSError, ValueError) as error:
        return [not_run(i, f"final metrics unreadable: {error}") for i in ids]
    m = [metrics_file]
    checks = [
        _zero_counts(ev, "lint", metrics, ("design__lint_error__count", "design__lint_timing_construct__count"), m),
        _zero_counts(ev, "mapped_netlist", metrics, ("synthesis__check_error__count", "design__instance_unmapped__count",
                                                     "design__inferred_latch__count"), m),
        _zero_counts(ev, "routing", metrics, ("route__drc_errors",), m),
        _zero_counts(ev, "layout_xor", metrics, ("design__xor_difference__count",), m),
        check_drc(ev, flow_dir, metrics, project.top, metrics_file, project.process.drc_categories),
        check_lvs(ev, flow_dir, metrics, metrics_file),
        _zero_counts(ev, "antenna", metrics, ("antenna__violating__nets", "antenna__violating__pins",
                                              "route__antenna_violation__count"), m),
        _zero_counts(ev, "power_connectivity", metrics, ("design__power_grid_violation__count",), m),
        check_flow_constraints(ev, flow_dir, final, metrics, project, metrics_file),
    ]
    return checks

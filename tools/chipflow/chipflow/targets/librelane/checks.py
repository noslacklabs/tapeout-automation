"""Turn a finished LibreLane run into chipflow checks.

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

from chipflow.runner.execution import sha256_file
from chipflow.runner.results import Artifact, CheckResult, CheckStatus

from .project import LibreLaneProject

REQUIRED_CHECKS = (
    "configuration", "toolchain", "lint", "mapped_netlist", "routing", "layout_xor", "drc", "lvs",
    "antenna", "power_connectivity", "parasitic_artifact", "parasitic_units", "parasitic_coverage",
    "timing_coverage", "timing_setup", "timing_hold", "timing_limits", "rtl_tests",
)
REQUIRED_ARTIFACTS = (
    "artifacts/chip.gds", "artifacts/chip.def", "artifacts/chip.lef", "artifacts/chip.nl.v",
    "artifacts/chip.pnl.v", "artifacts/chip.spice", "artifacts/chip.sdc",
)
SIGNOFF_BLOCKERS = (
    "parasitic_validation: OpenRCX extraction rules are the PDK's; no independent silicon or field-solver correlation",
    "routed_tests: gate-level simulation of the routed netlist is not implemented for this target yet",
    "development mode: no submission bundle, final naming or foundry precheck",
)
_SPEF_UNITS = {
    "T_UNIT": {"S", "MS", "US", "NS", "PS", "FS"},
    "C_UNIT": {"F", "MF", "UF", "NF", "PF", "FF"},
    "R_UNIT": {"OHM", "KOHM", "MOHM"},
    "L_UNIT": {"HENRY", "MH", "UH", "NH", "PH"},
}


class Evidence:
    """Collects run-relative artifacts with their hashes."""

    def __init__(self, run_dir: Path, inputs: dict[str, str]):
        self.run_dir = run_dir
        self.inputs = inputs

    def art(self, path: Path) -> Artifact:
        return Artifact(str(path.resolve().relative_to(self.run_dir.resolve())), sha256_file(path))

    def result(self, check: str, ok: bool, message: str, files: list[Path]) -> CheckResult:
        return CheckResult(check, CheckStatus.PASS if ok else CheckStatus.FAIL, message,
                           tuple(self.art(f) for f in files), dict(self.inputs))


def not_run(check: str, message: str) -> CheckResult:
    return CheckResult(check, CheckStatus.NOT_RUN, message)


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


def _step(flow_dir: Path, suffix: str) -> Path | None:
    hits = sorted(p for p in flow_dir.iterdir() if p.is_dir() and re.fullmatch(rf"\d+-{suffix}", p.name))
    return hits[-1] if hits else None


def check_drc(ev: Evidence, flow_dir: Path, metrics: dict, top: str, metrics_file: Path) -> CheckResult:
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


def check_timing(ev: Evidence, flow_dir: Path, metrics: dict, metrics_file: Path) -> list[CheckResult]:
    corners = _corners(metrics)
    if not corners:
        return [not_run(c, "no per-corner timing metrics") for c in ("timing_setup", "timing_hold", "timing_limits")]
    out = []
    for check, kind in (("timing_setup", "setup"), ("timing_hold", "hold")):
        rows, missing, bad = [], [], []
        for corner in corners:
            ws, vio = _metric(metrics, f"timing__{kind}__ws__corner:{corner}"), _metric(metrics, f"timing__{kind}_vio__count__corner:{corner}")
            if ws is None or vio is None:
                missing.append(corner)
                continue
            rows.append(f"{corner} ws {ws:.3f} ns")
            if ws < 0 or vio != 0:
                bad.append(f"{corner}: ws {ws:.3f} ns, {vio:g} violations")
        if missing:
            out.append(not_run(check, f"{kind} metrics missing for {', '.join(missing)}"))
        else:
            out.append(ev.result(check, not bad, "; ".join(bad) if bad else "; ".join(rows), [metrics_file]))
    keys = tuple(f"design__max_{k}_violation__count__corner:{c}" for c in corners for k in ("slew", "cap", "fanout"))
    out.append(_zero_counts(ev, "timing_limits", metrics, keys, [metrics_file]))
    return out


_GET_PORTS = r"\[get_ports (?:\{([^}]+)\}|([^\s\]{}]+))\]"


def _sdc_ports(text: str, command: str) -> set[str]:
    found = set()
    for line in re.findall(rf"^{command}\b.*$", text, re.M):
        for braced, bare in re.findall(_GET_PORTS, line):
            found.update((braced or bare).split())
    return found


def check_timing_coverage(ev: Evidence, flow_dir: Path, final: Path, metrics: dict, project: LibreLaneProject,
                          metrics_file: Path) -> CheckResult:
    corners = _corners(metrics)
    sdc = final / "sdc" / f"{project.top}.sdc"
    header = final / "json_h" / f"{project.top}.h.json"
    sta = _step(flow_dir, "openroad-stapostpnr")
    if not corners or not sdc.is_file() or not header.is_file() or sta is None:
        return not_run("timing_coverage", "signoff STA corners, final SDC, port header or STA step missing")
    files = [sdc, header, metrics_file]
    problems = []
    try:
        ports = json.loads(header.read_text(encoding="utf-8"))["modules"][project.top]["ports"]
    except (KeyError, ValueError) as error:
        return not_run("timing_coverage", f"port header unreadable: {error}")
    bits = {}
    for name, port in ports.items():
        width = len(port["bits"])
        for i in range(width):
            bits[name if width == 1 else f"{name}[{i}]"] = port["direction"]
    text = sdc.read_text(encoding="utf-8")
    clocks = [(float(p), (a or b)) for p, a, b in re.findall(rf"^create_clock\b.*-period\s+([0-9.]+).*{_GET_PORTS}", text, re.M)]
    if clocks != [(project.clock.period_ns, project.clock.port)]:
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
        return not_run("timing_coverage", "LibreLane resolved configuration unreadable")
    files.append(resolved)
    for key in ("PNR_SDC_FILE", "SIGNOFF_SDC_FILE"):
        used_sdc = Path(str(used.get(key, "")))
        if not used_sdc.is_file() or sha256_file(used_sdc) != ev.inputs.get("sdc"):
            problems.append(f"{key} is not the chipflow-generated SDC")
    for corner in corners:
        checks = sta / corner / "checks.rpt"
        if not checks.is_file():
            return not_run("timing_coverage", f"STA checks report missing for {corner}")
        files.append(checks)
        body = checks.read_text(encoding="utf-8", errors="replace")
        marker = body.rfind("check_setup -verbose -unconstrained_endpoints")
        if marker < 0 or "Found 0 unannotated drivers." not in body:
            return not_run("timing_coverage", f"STA checks report for {corner} is incomplete")
        tail = [l for l in body[marker:].splitlines()[1:] if l.strip() and not set(l.strip()) <= {"="}]
        if tail:
            problems.append(f"{corner} check_setup: {tail[0].strip()}")
    for key in ("timing__drv__floating__nets", "timing__drv__floating__pins"):
        value = _metric(metrics, key)
        if value is None:
            return not_run("timing_coverage", f"metric {key} missing")
        if value:
            problems.append(f"{key}={value:g}")
    return ev.result("timing_coverage", not problems,
                     "; ".join(problems[:6]) if problems else
                     f"{len(bits)} port bits constrained, clock {project.clock.port}, {len(corners)} corners, check_setup clean",
                     files)


def _unescape(name: str) -> str:
    return name.replace("\\", "")


def check_parasitics(ev: Evidence, final: Path, flow_dir: Path, top: str) -> list[CheckResult]:
    spefs = sorted((final / "spef").glob("*/*.spef")) if (final / "spef").is_dir() else []
    ids = ("parasitic_artifact", "parasitic_units", "parasitic_coverage")
    if not spefs:
        return [not_run(i, "no SPEF in the final outputs") for i in ids]
    artifact_problems, unit_problems, d_nets = [], [], {}
    for spef in spefs:
        text = spef.read_text(encoding="utf-8", errors="replace")
        if not text.startswith("*SPEF") or f'*DESIGN "{top}"' not in text or "*D_NET" not in text or not text.rstrip().endswith("*END"):
            artifact_problems.append(f"{spef.name}: missing header, design, D_NET records or final *END")
        for unit, allowed in _SPEF_UNITS.items():
            match = re.search(rf"^\*{unit}\s+([0-9.]+)\s+(\S+)", text, re.M)
            if not match or match.group(2).upper() not in allowed or float(match.group(1)) <= 0:
                unit_problems.append(f"{spef.name}: *{unit} missing or invalid")
        names = dict(re.findall(r"^(\*\d+)\s+(\S+)$", text.split("*PORTS", 1)[0], re.M))
        d_nets[spef] = {_unescape(names.get(n, n)) for n in re.findall(r"^\*D_NET\s+(\S+)", text, re.M)}
    if artifact_problems:  # truncated or malformed: no verdict, not a design defect
        return [not_run(i, "; ".join(artifact_problems)) for i in ids]
    out = [ev.result("parasitic_artifact", True, f"{len(spefs)} SPEF corner(s) complete", spefs)]
    out.append(ev.result("parasitic_units", not unit_problems, "; ".join(unit_problems) or "T/C/R/L units declared", spefs))
    def_file = final / "def" / f"{top}.def"
    if not def_file.is_file():
        return out + [not_run("parasitic_coverage", "final DEF missing")]
    section = re.search(r"^NETS\s+(\d+)\s*;(.*?)^END NETS", def_file.read_text(encoding="utf-8", errors="replace"), re.M | re.S)
    if not section:
        return out + [not_run("parasitic_coverage", "final DEF has no NETS section")]
    blocks = re.findall(r"^\s*-\s+(\S+)(.*?);\s*$", section.group(2), re.M | re.S)
    if len(blocks) != int(section.group(1)):
        return out + [not_run("parasitic_coverage", f"DEF declares {section.group(1)} nets, parsed {len(blocks)}")]
    routed = {_unescape(name) for name, body in blocks if "ROUTED" in body}
    problems = [f"{spef.parent.name}: {len(routed - nets)} routed nets without parasitics, e.g. {sorted(routed - nets)[:3]}"
                for spef, nets in d_nets.items() if routed - nets]
    return out + [ev.result("parasitic_coverage", not problems,
                            "; ".join(problems) or f"all {len(routed)} routed nets extracted in every corner", [*spefs, def_file])]


def assess(run_dir: Path, flow_dir: Path, project: LibreLaneProject, inputs: dict[str, str]) -> list[CheckResult]:
    ev = Evidence(run_dir, inputs)
    final = flow_dir / "final"
    metrics_file = final / "metrics.json"
    ids = ("lint", "mapped_netlist", "routing", "layout_xor", "drc", "lvs", "antenna", "power_connectivity",
           "parasitic_artifact", "parasitic_units", "parasitic_coverage", "timing_coverage", "timing_setup",
           "timing_hold", "timing_limits")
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
        check_drc(ev, flow_dir, metrics, project.top, metrics_file),
        check_lvs(ev, flow_dir, metrics, metrics_file),
        _zero_counts(ev, "antenna", metrics, ("antenna__violating__nets", "antenna__violating__pins",
                                              "route__antenna_violation__count"), m),
        _zero_counts(ev, "power_connectivity", metrics, ("design__power_grid_violation__count",), m),
        *check_parasitics(ev, final, flow_dir, project.top),
        check_timing_coverage(ev, flow_dir, final, metrics, project, metrics_file),
        *check_timing(ev, flow_dir, metrics, metrics_file),
    ]
    checks.append(CheckResult("parasitic_validation", CheckStatus.MANUAL,
                              "extraction uses the PDK's OpenRCX rules without independent correlation"))
    return checks

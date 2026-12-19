"""Simulation checks shared by every target: RTL tests, routed-netlist tests with SDF, and a delay probe.

A project testbench prints one ``PASS:`` or ``FAIL:`` line per case. chipflow
runs it on the RTL (``rtl_tests``) and on the routed netlist with the cell
models, once without delays and once per SDF corner (``routed_tests``). An
SDF run that annotates nothing would still pass a functional test, so the
``sdf_annotation_probe`` check watches the DUT outputs: without SDF, outputs
must change exactly at a clock edge; with each SDF, strictly after it.

Simulator: Icarus Verilog. Its own limits are recorded, not hidden: SDF timing
checks are ignored (setup/hold is the STA's job), and edge-sensitive ``ifnone``
paths, which Icarus rejects, are removed from a recorded working copy of the
cell models, and bare ``COND`` expressions in OpenSTA's SDF are parenthesized
in a recorded working copy of each SDF. Icarus takes the min:typ:max choice from ``-T``, not from
``$sdf_annotate``; OpenSTA's per-corner SDFs carry early::late triples with no
typical value, so the fast corner runs with early delays (``-Tmin``) and the
typical and slow corners with late delays (``-Tmax``). Interconnect delays are
annotated (``-ginterconnect``).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from chipflow.runner.execution import run_command, sha256_file
from chipflow.runner.results import CheckResult, CheckStatus

from .evidence import Evidence, not_run

PROBE = "CHIPFLOW_PROBE"
_IFNONE_EDGE = re.compile(r"^\s*ifnone\s*\(\s*(posedge|negedge)\b.*$", re.M)


@dataclass(frozen=True)
class Testbench:
    path: Path
    expected_passes: int
    instance: str | None = None   # hierarchical DUT path, e.g. "counter_tb.dut"; needed for routed runs

    @property
    def top(self) -> str | None:
        return self.instance.split(".", 1)[0] if self.instance else None


@dataclass(frozen=True)
class SdfRun:
    kind: str     # "min", "typ" or "max"
    path: Path


_BARE_COND = re.compile(r"^(\s*\(COND\s+)(?!\()(.*\S)\s*$", re.M)


def _cond_expr(expr: str) -> str:
    return re.sub(r"(?<![&|])([&|])(?![&|])", r"\1\1", expr)


def icarus_sdf(source: Path, destination: Path) -> dict:
    """Copy an SDF for Icarus: wrap bare COND expressions in parentheses and use && and || in them.

    OpenSTA writes ``(COND B1 == 1'b0`` and ``A1 == 1'b0 & A2 == 1'b0``; Icarus accepts only a parenthesized
    expression and stops annotating after a few errors. Delays and paths are copied unchanged.
    """
    text = source.read_text(encoding="utf-8", errors="replace")
    fixed, count = _BARE_COND.subn(lambda m: f"{m.group(1)}({_cond_expr(m.group(2))})", text)
    destination.write_text(fixed, encoding="utf-8")
    return {"source": str(source), "source_sha256": sha256_file(source), "copy": str(destination),
            "copy_sha256": sha256_file(destination), "conditions_rewritten": count}


def icarus_cell_models(source: Path, destination: Path) -> dict:
    """Copy cell models, removing edge-sensitive ifnone paths Icarus rejects; return the record."""
    text = source.read_text(encoding="utf-8", errors="replace")
    removed = len(_IFNONE_EDGE.findall(text))
    destination.write_text(_IFNONE_EDGE.sub("", text), encoding="utf-8")
    return {"source": str(source), "source_sha256": sha256_file(source), "copy": destination.name,
            "copy_sha256": sha256_file(destination), "removed_edge_ifnone_paths": removed}


def _identifier_path(text: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*)+", text))


def helper_module(instance: str, sdf: SdfRun | None, clock: str, outputs: tuple[str, ...],
                  sdf_scope: str | None = None) -> str:
    """SDF annotation plus the delay probe, bound to the DUT by hierarchical names.

    ``sdf_scope`` is the instance the SDF describes when it is not the DUT itself,
    such as the routed core inside a pad stand-in shell.
    """
    scope = sdf_scope or instance
    if not _identifier_path(scope):
        raise ValueError(f"unsupported SDF scope: {scope!r}")
    if not _identifier_path(instance) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", clock):
        raise ValueError(f"unsupported DUT path or clock name: {instance!r} {clock!r}")
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", o) for o in outputs) or not outputs:
        raise ValueError("probe needs plain output port names")
    lines = ["`timescale 1ns/1ps", "module chipflow_helper;"]
    if sdf:
        path = Path(sdf.path).as_posix()  # Verilog strings: forward slashes on every OS
        if '"' in path or "\\" in path:
            raise ValueError(f"SDF path not safe for Verilog: {path}")
        lines.append(f'  initial $sdf_annotate("{path}", {scope});')
    watched = " or ".join(f"{instance}.{o}" for o in outputs)
    lines += [
        "  realtime edge_t = -1.0, min_d = 1.0e9;",
        "  integer changes = 0;",
        f"  always @(posedge {instance}.{clock}) edge_t = $realtime;",
        f"  always @({watched}) if (edge_t >= 0.0) begin changes = changes + 1;",
        "    if ($realtime - edge_t < min_d) min_d = $realtime - edge_t; end",
        f'  final $display("{PROBE} changes=%0d min_delay_ps=%0d", changes, $rtoi(min_d * 1000.0));',
        "endmodule",
    ]
    return "\n".join(lines) + "\n"


DELAY_CHOICE = {"min": "-Tmin", "typ": "-Tmax", "max": "-Tmax"}


def run_case(stage_dir: Path, label: str, iverilog: Path, vvp: Path, files: list[Path], tops: list[str],
             helper: str | None = None, timeout_s: float = 600, sdf_kind: str | None = None) -> dict:
    """Compile and run one simulation; return counts and what went wrong, if anything."""
    folder = stage_dir / label
    folder.mkdir(parents=True)
    sources = [str(f) for f in files]
    if helper:
        (folder / "chipflow_helper.v").write_text(helper, encoding="utf-8")
        sources.append(str(folder / "chipflow_helper.v"))
        tops = [*tops, "chipflow_helper"]
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    timing = ["-gspecify", "-ginterconnect", DELAY_CHOICE[sdf_kind]] if sdf_kind else ["-gspecify"]
    compiled = run_command([str(iverilog), "-g2012", *timing, "-o", str(folder / "sim.vvp"),
                            *(a for t in tops for a in ("-s", t)), *sources], folder, 300, env, log_prefix="compile")
    out: dict = {"label": label, "folder": folder, "log": None}
    if not compiled.succeeded:
        out["error"] = f"compile exit {compiled.returncode}"
        out["log"] = Path(compiled.stderr_log)
        return out
    run = run_command([str(vvp), "-n", str(folder / "sim.vvp")], folder, timeout_s, env, log_prefix="sim")
    log = Path(run.stdout_log)
    out["log"] = log
    text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    if not run.succeeded:
        out["error"] = "timed out" if run.timed_out else f"simulation exit {run.returncode}"
        return out
    out["passes"] = len(re.findall(r"^PASS:", text, re.M))
    out["fails"] = len(re.findall(r"^FAIL:", text, re.M))
    out["sdf_errors"] = re.findall(r"^SDF ERROR:.*$", text, re.M)
    out["sdf_unmatched"] = re.findall(r"^SDF WARNING:.*(?:[Uu]nable to find|not found|[Nn]o such|does not exist).*$", text, re.M)
    out["sdf_timingchecks_ignored"] = len(re.findall(r"^SDF WARNING:.*TIMINGCHECK not supported", text, re.M))
    probe = re.search(rf"^{PROBE} changes=(\d+) min_delay_ps=(-?\d+)$", text, re.M)
    out["probe"] = (int(probe.group(1)), int(probe.group(2))) if probe else None
    if out["passes"] + out["fails"] == 0:
        out["error"] = "printed no PASS/FAIL lines"
    return out


def assess_tests(ev: Evidence, check: str, cases: list[dict], expected: int) -> CheckResult:
    """One check over several runs of the same tests: every run must pass every expected case."""
    if not cases:
        return not_run(check, "no runs")
    logs = [c["log"] for c in cases if c.get("log") and Path(c["log"]).is_file()]
    broken = [f"{c['label']}: {c['error']}" for c in cases if c.get("error")]
    if broken:
        return not_run(check, "; ".join(broken))
    bad = [f"{c['label']}: {c['passes']} PASS, {c['fails']} FAIL of {expected}" for c in cases
           if c["fails"] or c["passes"] != expected]
    return ev.result(check, not bad, "; ".join(bad) or f"{expected} cases pass in {len(cases)} run(s): "
                     + ", ".join(c["label"] for c in cases), logs)


def assess_probe(ev: Evidence, plain: dict, sdf_cases: list[dict]) -> CheckResult:
    """Delays are applied: outputs move at the edge without SDF and strictly after it with each SDF."""
    check = "sdf_annotation_probe"
    for case in (plain, *sdf_cases):
        if case.get("error") or case.get("probe") is None:
            return not_run(check, f"{case['label']}: probe did not report ({case.get('error', 'no probe line')})")
    logs = [c["log"] for c in (plain, *sdf_cases)]
    changes, zero = plain["probe"]
    if changes == 0:
        return not_run(check, "no DUT output changed after a clock edge; the probe cannot tell")
    if zero != 0:
        return not_run(check, f"without SDF the earliest output change is {zero} ps after an edge; the probe cannot tell")
    problems = []
    for case in sdf_cases:
        if case["sdf_errors"] or case["sdf_unmatched"]:
            problems.append(f"{case['label']}: {(case['sdf_errors'] + case['sdf_unmatched'])[0]}")
        elif case["probe"][1] <= 0:
            problems.append(f"{case['label']}: outputs still change at the clock edge, so delays were not applied")
    summary = ", ".join(f"{c['label']} {c['probe'][1]} ps" for c in sdf_cases)
    ignored = sdf_cases[0].get("sdf_timingchecks_ignored", 0) if sdf_cases else 0
    return ev.result(check, not problems, "; ".join(problems) or
                     f"earliest output change after an edge: no SDF 0 ps, {summary}; {ignored} SDF timing checks ignored by Icarus (STA covers them)",
                     logs)


def status_open(checks: list[CheckResult], ids: tuple[str, ...]) -> list[str]:
    return [c.id for c in checks if c.id in ids and c.status not in (CheckStatus.PASS, CheckStatus.FAIL)]

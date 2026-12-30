"""Place and Route stage: floorplanning, OpenROAD placement, CTS and detailed routing with retries."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from typing import Any

from chipauto.config.project import ProjectConfig
from chipauto.runner.execution import (
    Artifact,
    Assessment,
    CommandResult,
    StageSpec,
    sha256_file,
)
from chipauto.runner.results import CheckResult, CheckStatus
from chipauto.stages.envelope import StageEnvelope
from chipauto.stages.evidence import unusable
from chipauto.targets.scl_c1d.stages.constraints import _io_values, _port_name
from chipauto.targets.scl_c1d.stages.fanout_repair import FANOUT_REPAIR_TCL, fanout_table_tcl
from chipauto.targets.scl_c1d.stages.floorplan import build_floorplan
from chipauto.stages.staging import copy_verified_dependency, copy_verified_artifact
from chipauto.targets.scl_c1d.profile import ProcessProfile
from chipauto.toolchain import Toolchain, verify_file


def _validate_nonempty(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"required output {path.name} is missing or empty")


PNR_RUNNER_SCRIPT = r"""#!/usr/bin/env python3
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from chipauto.targets.scl_c1d.stages.wire_overlap import check_wire_vs_cells

config = json.loads(Path("pnr_config.json").read_text(encoding="utf-8"))
openroad = config["openroad_executable"]
threads = str(config["threads"])
attempts = config["route_attempts"]
drt_iters = str(config["detailed_route_iterations"])

# 1. Placement and CTS
env = os.environ.copy()
env.update({
    "T": ".",
    "FP": "floorplan.tcl",
    "NETLIST": "mapped.v",
    "TOP": config["top_core"],
    "OUT": ".",
    "THREADS": threads,
    "REPAIR": "1" if config["buffer_inputs"] else "0",
    "DENSITY": config["density"],
    "SLEW_MARGIN": str(config["slew_margin"]),
    "CAP_MARGIN": str(config["cap_margin"]),
    "CTS_ARGS": f"-distance_between_buffers {config['clock_buffer_distance_um']}",
    "CLOCK_PORT": config["clock_port"],
    "CLOCK_PERIOD": str(config["clock_period"]),
    "INPUT_TRANSITION": str(config["input_transition"]),
    "SDC": "impl.sdc",
    "ISOLATE_CTS_GATES": "1" if config["cts_clock_gate_isolation"] else "0",
})

print("Running placement and CTS...")
with open("pnr.log", "w", encoding="utf-8") as log:
    p = subprocess.run([openroad, "-no_init", "-exit", "pnr.tcl"], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env)

if p.returncode != 0 or not Path("placed.odb").is_file() or Path("placed.odb").stat().st_size == 0:
    summary = {
        "succeeded": False,
        "phase": "placement",
        "returncode": p.returncode,
        "error": "OpenROAD placement failed or placed.odb missing",
        "attempts": 0,
    }
    Path("route_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    sys.exit(1)

print("Placement complete.")

# 2. Detailed routing retry loop
best_violations = None
best_overlaps = None
succeeded = False
successful_try = None

for try_idx in range(attempts):
    print(f"Routing attempt {try_idx} of {attempts}...")
    for f in ("routed.def", "routed.v", "routed.odb", "route_drc.rpt"):
        Path(f).unlink(missing_ok=True)
    env["TRY"] = str(try_idx)
    env["DRT_ITERS"] = drt_iters
    with open(f"route_try{try_idx}.log", "w", encoding="utf-8") as log:
        p = subprocess.run([openroad, "-no_init", "-exit", "route.tcl"], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env)
    shutil.copyfile(f"route_try{try_idx}.log", "route.log")

    log_txt = Path("route.log").read_text(encoding="utf-8", errors="ignore")
    m = re.findall(r"Number of violations\s*[=:]\s*(\d+)", log_txt)
    violations = int(m[-1]) if m else (0 if Path("route_drc.rpt").is_file() and Path("route_drc.rpt").stat().st_size == 0 else 999999)
    best_violations = violations

    overlaps_count = 999999
    overlap_result = {"nets": 0, "cells": 0, "problems": [{"error": "routed.def missing"}]}
    if Path("routed.def").is_file() and Path("routed.def").stat().st_size > 0:
        try:
            overlap_result = check_wire_vs_cells("routed.def", "core.gds", "cells.lef")
            overlaps_count = len(overlap_result.get("problems", []))
        except Exception as e:
            print(f"Overlap check error: {e}")
            overlap_result = {"problems": [{"error": str(e)}]}
            overlaps_count = 1

    Path(f"overlaps_try{try_idx}.json").write_text(json.dumps(overlap_result, indent=2), encoding="utf-8")
    shutil.copyfile(f"overlaps_try{try_idx}.json", "overlaps.json")
    best_overlaps = overlaps_count

    print(f"Attempt {try_idx}: rc={p.returncode}, router violations={violations}, unexpected overlaps={overlaps_count}")
    if p.returncode == 0 and violations == 0 and overlaps_count == 0:
        succeeded = True
        successful_try = try_idx
        break

summary = {
    "succeeded": succeeded,
    "phase": "routing",
    "attempts_run": try_idx + 1,
    "successful_attempt": successful_try,
    "router_violations": best_violations,
    "unexpected_overlaps": best_overlaps,
}
Path("route_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
sys.exit(0 if succeeded else 1)
"""


def _pnr_tcl_script(
    top_cell: str,
    clock_port: str,
    profile: ProcessProfile,
    clock_max_fanout: int | None = None,
    *,
    hold_margin_ns: float = 0.5,
    input_hold_margin_ns: float = 3.0,
    input_delays: tuple[tuple[str, float], ...] = (),
) -> str:
    if clock_max_fanout is not None and (type(clock_max_fanout) is not int or not 2 <= clock_max_fanout <= 100):
        raise ValueError("clock_max_fanout must be an integer from 2 to 100")
    for name, value, upper in (("hold_margin_ns", hold_margin_ns, 10), ("input_hold_margin_ns", input_hold_margin_ns, 20)):
        if type(value) not in (int, float) or not 0 <= value <= upper:
            raise ValueError(f"{name} must be a number from 0 to {upper}")
    input_margin = max(hold_margin_ns, input_hold_margin_ns)
    temporary, restore = [], []
    for port, minimum in input_delays:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*(?:\[\d+\])?", port):
            raise ValueError(f"invalid wrapper port {port!r}")
        command = f"set_input_delay -clock {_port_name(clock_port)} -min"
        target = f"[get_ports {_port_name(port)}]"
        temporary.append(f"{command} [expr {{{minimum:.6f} - {input_margin} + {hold_margin_ns}}}] {target}")
        restore.append(f"{command} {minimum:.6f} {target}")
    hold_repair = "\n".join([*temporary, f"repair_timing -hold -hold_margin {hold_margin_ns}", *restore])
    tg, fg, syn, pnr = profile.technology_geometry, profile.frame_geometry, profile.synthesis, profile.pnr
    if tg is None or fg is None or syn is None or pnr is None or profile.assembly is None:
        raise ValueError("profile lacks technology_geometry, frame_geometry, synthesis, pnr or assembly")
    rail, top_rail = profile.assembly.rail_width_um, round(fg.row_height_um - profile.assembly.rail_width_um, 6)
    rc = f"-resistance {pnr.wire_resistance} -capacitance {pnr.wire_capacitance}"
    max_fanout_line = f"set_max_fanout {clock_max_fanout} [current_design]\n" if clock_max_fanout is not None else ""
    return f"""# Place and route script generated by ChipAuto. PRIVATE.
set T $::env(T)
set OUT $::env(OUT)
set_thread_count $::env(THREADS)
source $::env(FP)
source $T/fanout.tcl

read_lef $T/tech.lef
read_lef $T/cells.lef
define_corners tt ss ff
read_liberty -corner tt $T/core_typ.lib
read_liberty -corner ss $T/core_max.lib
read_liberty -corner ff $T/core_min.lib
read_liberty -corner tt $T/pads_typ.lib
read_liberty -corner ss $T/pads_max.lib
read_liberty -corner ff $T/pads_min.lib
read_verilog $::env(NETLIST)
link_design $::env(TOP)

initialize_floorplan -site {tg.site} -die_area $BLOCK -core_area $BLOCK
set block [ord::get_db_block]
set dbu [$block getDbUnitsPerMicron]
proc to_dbu {{v}} {{ return [expr {{int(round($v * 1000))}}] }}

foreach row [$block getRows] {{ odb::dbRow_destroy $row }}
set site [[ord::get_db] findMaster {pnr.site_master}]
set site [$site getSite]
set i 0
foreach y $ROWS {{
  odb::dbRow_create $block ROW_$i $site [to_dbu $BLOCK_LO] [to_dbu $y] R0 HORIZONTAL $N_SITES [to_dbu {tg.site_width_um}]
  incr i
}}

make_tracks metal1 -x_offset $X_OFF -x_pitch $PITCH -y_offset $Y_OFF -y_pitch $PITCH
make_tracks metal2 -x_offset $X_OFF -x_pitch $PITCH -y_offset $Y_OFF -y_pitch $PITCH

foreach p $PINS {{
  lassign $p name layer x y
  place_pin -pin_name $name -layer $layer -location [list $x $y] -pin_size {{{fg.pin_size_um} {fg.pin_size_um}}}
}}

set tech [ord::get_db_tech]
set m1 [$tech findLayer metal1]
foreach y $ROWS {{
  foreach {{a b}} [list 0 {rail} {top_rail} {fg.row_height_um}] {{
    odb::dbObstruction_create $block $m1 [to_dbu $BLOCK_LO] [to_dbu [expr {{$y + $a}}]] \
      [to_dbu [lindex $BLOCK 2]] [to_dbu [expr {{$y + $b}}]]
  }}
}}

foreach d $DRIVERS {{
  lassign $d name x y
  set inst [$block findInst $name]
  if {{$inst == "NULL"}} {{ error "driver $name not in netlist" }}
  $inst setOrient R0
  $inst setLocation [to_dbu $x] [to_dbu $y]
  $inst setPlacementStatus LOCKED
}}

read_sdc $::env(SDC)
write_sdc $OUT/placement.sdc
set_wire_rc -signal {rc}
set_wire_rc -clock {rc}

set_placement_padding -masters {pnr.padding_master} -left {pnr.padding_left_sites}

global_placement -density $::env(DENSITY)
if {{$::env(REPAIR)}} {{
  estimate_parasitics -placement
  buffer_ports -inputs -buffer_cell {syn.buffer_cell}
  repair_design -slew_margin $::env(SLEW_MARGIN) -cap_margin $::env(CAP_MARGIN)
  repair_fanout_load {syn.buffer_cell} $FO_BUF_IN $FO_BUF_OUT [list $::env(CLOCK_PORT)]
}}
detailed_placement
check_placement

if {{$::env(ISOLATE_CTS_GATES)}} {{
  set clknet [$block findNet $::env(CLOCK_PORT)]
  set gated {{}}
  foreach it [$clknet getITerms] {{
    if {{[$it isInputSignal] && ![string match DFF* [[[$it getInst] getMaster] getName]]}} {{ lappend gated $it }}
  }}
  foreach it $gated {{ puts "clock gate pin kept off tree: [[$it getInst] getName]/[[$it getMTerm] getName]"; $it disconnect }}
}}
{max_fanout_line}clock_tree_synthesis -root_buf {syn.clock_buffer_cell} -buf_list {syn.clock_buffer_cell} -sink_clustering_enable {{*}}$::env(CTS_ARGS)
if {{$::env(ISOLATE_CTS_GATES)}} {{
  foreach it $gated {{ $it connect $clknet }}
}}
set_propagated_clock [all_clocks]
detailed_placement
check_placement
estimate_parasitics -placement
{hold_repair}
report_worst_slack -min
report_worst_slack -max
report_check_types -max_slew -max_capacitance -max_fanout -violators
detailed_placement
check_placement
puts "after CTS:"
report_design_area
write_db $OUT/placed.odb
"""


ROUTE_TCL_SCRIPT = """# Detailed route script generated by ChipAuto. PRIVATE.
set OUT $::env(OUT)
set_thread_count $::env(THREADS)
read_db $OUT/placed.odb
define_corners tt ss ff
read_liberty -corner tt core_typ.lib
read_liberty -corner ss core_max.lib
read_liberty -corner ff core_min.lib
read_liberty -corner tt pads_typ.lib
read_liberty -corner ss pads_max.lib
read_liberty -corner ff pads_min.lib
read_sdc impl.sdc
set_propagated_clock [all_clocks]
write_sdc $OUT/route.sdc
set_routing_layers -signal metal1-metal2 -clock metal1-metal2
if {$::env(TRY) != 0} {
  set_global_routing_layer_adjustment metal1 [expr {0.04 * $::env(TRY)}]
  set_global_routing_layer_adjustment metal2 [expr {0.04 * $::env(TRY)}]
}
global_route -congestion_iterations 30 -allow_congestion
detailed_route -droute_end_iter $::env(DRT_ITERS) -verbose 1 -output_drc $OUT/route_drc.rpt
puts "routing finished"
write_def $OUT/routed.def
write_verilog $OUT/routed.v
write_db $OUT/routed.odb
"""


def pnr_stage(
    project: ProjectConfig,
    profile: ProcessProfile,
    toolchain: Toolchain,
    run_dir: Path | str,
) -> StageSpec:
    run_path = Path(run_dir).resolve()
    openroad_tool = toolchain.tool("openroad")
    verify_file(openroad_tool.executable, openroad_tool.sha256)

    def prepare(stage_dir: Path) -> StageEnvelope:
        inputs = []
        for item in ("tech.lef", "cells.lef", "core_typ.lib", "core_min.lib", "core_max.lib",
                     "pads_typ.lib", "pads_min.lib", "pads_max.lib", "technology.json"):
            inputs.append(copy_verified_dependency(run_path, stage_dir, "technology", item, item))
        inputs.append(copy_verified_dependency(run_path, stage_dir, "technology", "work/core.gds", "core.gds"))
        for item in ("mapped.v", "impl.sdc"):
            inputs.append(copy_verified_dependency(run_path, stage_dir, "synthesis", item, item))
        inputs.append(copy_verified_artifact(run_path, stage_dir, "configuration",
                                            "pad-plan.json", "pad-plan.json"))
        pad_plan_file = stage_dir / "pad-plan.json"
        pad_plan = json.loads(pad_plan_file.read_text(encoding="utf-8"))
        tech_meta = json.loads((stage_dir / "technology.json").read_text(encoding="utf-8"))
        pad_terminals = tech_meta.get("pad_terminals_um", {})

        # 1. Build floorplan
        fp_dict, fp_tcl = build_floorplan(pad_plan, profile, pad_terminals, stage_dir / "cells.lef")
        (stage_dir / "floorplan.json").write_text(json.dumps(fp_dict, indent=2), encoding="utf-8")
        (stage_dir / "floorplan.tcl").write_text(fp_tcl, encoding="utf-8")

        # 2. Write OpenROAD scripts
        if profile.synthesis is None:
            raise ValueError("profile lacks synthesis settings")
        libraries = [stage_dir / f"{kind}_{corner}.lib" for kind in ("core", "pads") for corner in ("typ", "min", "max")]
        table = fanout_table_tcl(libraries, buffer_cell=profile.synthesis.buffer_cell)
        (stage_dir / "fanout.tcl").write_text(table + FANOUT_REPAIR_TCL, encoding="utf-8")
        values = _io_values((stage_dir / "impl.sdc").read_text(encoding="utf-8"))
        input_delays = tuple((port, delay) for (cmd, port, clock, mode, edge), delay in values.items()
                             if (cmd, clock, mode, edge) == ("set_input_delay", project.clock.port, "-min", "-rise"))
        if len(input_delays) != len(project.io.inputs):
            raise ValueError("implementation SDC does not cover all data inputs")
        top_core = f"{project.top}_core"
        (stage_dir / "pnr.tcl").write_text(
            _pnr_tcl_script(top_core, project.clock.port, profile, project.physical.clock_max_fanout,
                            hold_margin_ns=project.physical.hold_margin_ns,
                            input_hold_margin_ns=project.physical.input_hold_margin_ns, input_delays=input_delays),
            encoding="utf-8",
        )
        (stage_dir / "route.tcl").write_text(ROUTE_TCL_SCRIPT, encoding="utf-8")

        # 3. Write PNR runner config and script
        pnr_config = {
            "openroad_executable": str(openroad_tool.executable),
            "threads": project.resources.threads,
            "route_attempts": project.physical.route_attempts,
            "detailed_route_iterations": project.physical.detailed_route_iterations,
            "top_core": top_core,
            "density": project.physical.density,
            "slew_margin": project.physical.slew_margin,
            "cap_margin": project.physical.cap_margin,
            "clock_buffer_distance_um": project.physical.clock_buffer_distance_um,
            "clock_max_fanout": project.physical.clock_max_fanout,
            "hold_margin_ns": project.physical.hold_margin_ns,
            "input_hold_margin_ns": project.physical.input_hold_margin_ns,
            "buffer_inputs": project.physical.buffer_inputs,
            "cts_clock_gate_isolation": project.hooks.cts_clock_gate_isolation,
            "clock_port": project.clock.port,
            "clock_period": project.clock.period_ns,
            "input_transition": project.clock.transition_ns,
        }
        (stage_dir / "pnr_config.json").write_text(json.dumps(pnr_config, indent=2), encoding="utf-8")
        (stage_dir / "pnr_runner.py").write_text(PNR_RUNNER_SCRIPT, encoding="utf-8")

        config_hash = sha256_file(run_path / "resolved-project.json")
        envelope_inputs = inputs + [
            {"id": name, "path": name, "sha256": sha256_file(stage_dir / name),
             "bytes": (stage_dir / name).stat().st_size}
            for name in ("floorplan.json", "floorplan.tcl", "fanout.tcl")
        ]
        return StageEnvelope(
            stage_id="pnr",
            adapter={"id": "chipauto.pnr", "version": "0.1.0"},
            inputs=tuple(envelope_inputs),
            tools=(
                {
                    "id": "openroad",
                    "executable_sha256": openroad_tool.sha256,
                    "version_evidence": "doctor/doctor.json",
                },
            ),
            configuration_sha256=config_hash,
            seed=project.resources.seed,
            threads=project.resources.threads,
            outputs=tuple(
                {"id": name, "path": name, "validator": "pnr-v1"}
                for name in ("floorplan.json", "floorplan.tcl", "placement.sdc", "route.sdc", "placed.odb", "routed.def", "routed.v", "routed.odb", "route_summary.json")
            ),
        )

    def assess(stage_dir: Path, result: CommandResult, artifacts: tuple[Artifact, ...]) -> Assessment:
        ids = ("routing", "routing_overlap")
        summary_path = stage_dir / "route_summary.json"
        if not result.succeeded and not summary_path.is_file():
            return unusable(ids, f"pnr exited {result.returncode}")

        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            return unusable(ids, f"unreadable route_summary.json: {error}")
        if not isinstance(summary, dict):
            return unusable(ids, "route_summary.json must be a JSON object")

        phase = summary.get("phase")
        succeeded = summary.get("succeeded")
        violations = summary.get("router_violations")
        overlaps = summary.get("unexpected_overlaps")
        attempts = summary.get("attempts_run")
        if (phase != "routing" or type(succeeded) is not bool
                or type(violations) is not int or violations < 0
                or type(overlaps) is not int or overlaps < 0
                or type(attempts) is not int or attempts <= 0):
            return unusable(ids, summary.get("error") or f"incomplete routing summary (phase={phase!r})")
        if succeeded and (not result.succeeded or violations != 0 or overlaps != 0):
            return unusable(ids, f"contradictory routing result (exit {result.returncode}, violations={violations}, overlaps={overlaps})")
        if not succeeded and violations == 0 and overlaps == 0:
            return unusable(ids, "routing reported failure without violations or overlaps")

        evidence = tuple(
            Artifact((stage_dir / name).relative_to(run_path).as_posix(), sha256_file(stage_dir / name))
            for name in ("floorplan.json", "placed.odb", "routed.def", "routed.v", "routed.odb", "route_summary.json")
            if (stage_dir / name).is_file()
        )
        input_hashes = {
            "mapped_verilog": sha256_file(stage_dir / "mapped.v"),
            "tech_lef": sha256_file(stage_dir / "tech.lef"),
            "cells_lef": sha256_file(stage_dir / "cells.lef"),
            "floorplan_json": sha256_file(stage_dir / "floorplan.json"),
            "implementation_sdc": sha256_file(stage_dir / "impl.sdc"),
        }

        routing_status = CheckStatus.PASS if violations == 0 else CheckStatus.FAIL
        overlap_status = CheckStatus.PASS if overlaps == 0 else CheckStatus.FAIL
        evidence_artifacts = tuple(artifacts) if artifacts else evidence

        checks = (
            CheckResult(
                "routing",
                routing_status,
                message=f"{violations} router violations after {attempts} attempt(s)",
                evidence=evidence_artifacts,
                input_hashes=input_hashes,
            ),
            CheckResult(
                "routing_overlap",
                overlap_status,
                message=f"{overlaps} unexpected overlaps across routed nets",
                evidence=evidence_artifacts,
                input_hashes=input_hashes,
            ),
        )
        if not succeeded:
            return Assessment(checks=checks, failure_kind="design", extra_artifacts=evidence_artifacts)
        return Assessment(checks=checks, extra_artifacts=evidence_artifacts)

    return StageSpec(
        id="pnr",
        command=(sys.executable, "-I", "pnr_runner.py"),
        dependencies=("technology", "synthesis"),
        timeout_s=float(project.physical.pnr_timeout_seconds),
        required_outputs=("floorplan.json", "floorplan.tcl", "placement.sdc", "route.sdc", "placed.odb", "routed.def", "routed.v", "routed.odb", "route_summary.json"),
        validators={name: _validate_nonempty for name in ("floorplan.json", "floorplan.tcl", "placement.sdc", "route.sdc", "placed.odb", "routed.def", "routed.v", "routed.odb", "route_summary.json")},
        prepare=prepare,
        assess=assess,
    )

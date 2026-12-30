"""Real-OpenROAD test of weighted Liberty fanout_load repair.

Uses a tiny invented library (no PDK/SCL data). Skipped unless
CHIPAUTO_TEST_OPENROAD names an OpenROAD executable.
"""

from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from chipauto.targets.scl_c1d.stages.fanout_repair import FANOUT_REPAIR_TCL, fanout_table_tcl


OPENROAD = os.environ.get("CHIPAUTO_TEST_OPENROAD")

TECH_LEF = """VERSION 5.8 ;
BUSBITCHARS "[]" ;
DIVIDERCHAR "/" ;
UNITS
  DATABASE MICRONS 1000 ;
END UNITS
MANUFACTURINGGRID 0.005 ;
SITE SITE_T
  CLASS CORE ;
  SIZE 1.0 BY 10.0 ;
END SITE_T
LAYER met1
  TYPE ROUTING ;
  DIRECTION HORIZONTAL ;
  PITCH 1.0 ;
  WIDTH 0.2 ;
  SPACING 0.2 ;
END met1
LAYER via1
  TYPE CUT ;
  SPACING 0.2 ;
END via1
LAYER met2
  TYPE ROUTING ;
  DIRECTION VERTICAL ;
  PITCH 1.0 ;
  WIDTH 0.2 ;
  SPACING 0.2 ;
END met2
VIA VIA12 DEFAULT
  LAYER met1 ;
    RECT -0.15 -0.15 0.15 0.15 ;
  LAYER via1 ;
    RECT -0.1 -0.1 0.1 0.1 ;
  LAYER met2 ;
    RECT -0.15 -0.15 0.15 0.15 ;
END VIA12
END LIBRARY
"""


def _macro(name: str, pins: list[tuple[str, str, float]]) -> str:
    body = [f"MACRO {name}", "  CLASS CORE ;", "  ORIGIN 0 0 ;", "  SIZE 2.0 BY 10.0 ;", "  SITE SITE_T ;"]
    for pname, pdir, x in pins:
        body += [
            f"  PIN {pname}",
            f"    DIRECTION {pdir} ;",
            f"    USE {'CLOCK' if pname == 'CLK' else 'SIGNAL'} ;",
            "    PORT",
            "      LAYER met1 ;",
            f"        RECT {x:.2f} 4.00 {x + 0.20:.2f} 4.40 ;",
            "    END",
            f"  END {pname}",
        ]
    body.append(f"END {name}")
    return "\n".join(body)


CELL_LEF = "\n".join([
    "VERSION 5.8 ;",
    'BUSBITCHARS "[]" ;',
    'DIVIDERCHAR "/" ;',
    _macro("BUFT", [("A", "INPUT", 0.3), ("Y", "OUTPUT", 1.3)]),
    _macro("DRV2T", [("A", "INPUT", 0.3), ("Y", "OUTPUT", 1.3)]),
    _macro("HVYT", [("A", "INPUT", 0.3), ("Y", "OUTPUT", 1.3)]),
    _macro("MEDT", [("A", "INPUT", 0.3), ("Y", "OUTPUT", 1.3)]),
    _macro("LGTT", [("A", "INPUT", 0.3), ("Y", "OUTPUT", 1.3)]),
    _macro("GIGAT", [("A", "INPUT", 0.3), ("Y", "OUTPUT", 1.3)]),
    _macro("FFT", [("CLK", "INPUT", 0.3), ("D", "INPUT", 0.8), ("Q", "OUTPUT", 1.5)]),
    "END LIBRARY",
    "",
])


def _buf_cell(name: str, in_load: float, out_max: float) -> str:
    return f"""  cell ({name}) {{
    area : 20.0 ;
    pin (A) {{
      direction : input ;
      capacitance : 0.01 ;
      fanout_load : {in_load} ;
    }}
    pin (Y) {{
      direction : output ;
      function : "A" ;
      max_capacitance : 5.0 ;
      max_fanout : {out_max} ;
      timing () {{
        related_pin : "A" ;
        timing_sense : positive_unate ;
        cell_rise (delay_2x2) {{ values ("0.10, 0.20", "0.15, 0.25") ; }}
        cell_fall (delay_2x2) {{ values ("0.10, 0.20", "0.15, 0.25") ; }}
        rise_transition (delay_2x2) {{ values ("0.05, 0.08", "0.06, 0.09") ; }}
        fall_transition (delay_2x2) {{ values ("0.05, 0.08", "0.06, 0.09") ; }}
      }}
    }}
  }}"""


LIBERTY = f"""library (invented_t) {{
  delay_model : table_lookup ;
  time_unit : "1ns" ;
  voltage_unit : "1V" ;
  current_unit : "1mA" ;
  capacitive_load_unit (1, pf) ;
  pulling_resistance_unit : "1kohm" ;
  nom_process : 1.0 ;
  nom_voltage : 1.2 ;
  nom_temperature : 25.0 ;
  slew_lower_threshold_pct_rise : 20.0 ;
  slew_upper_threshold_pct_rise : 80.0 ;
  slew_lower_threshold_pct_fall : 20.0 ;
  slew_upper_threshold_pct_fall : 80.0 ;
  input_threshold_pct_rise : 50.0 ;
  input_threshold_pct_fall : 50.0 ;
  output_threshold_pct_rise : 50.0 ;
  output_threshold_pct_fall : 50.0 ;
  default_max_transition : 1.0 ;
  default_max_fanout : 10.0 ;
  lu_table_template (delay_2x2) {{
    variable_1 : input_net_transition ;
    variable_2 : total_output_net_capacitance ;
    index_1 ("0.05, 0.50") ;
    index_2 ("0.01, 0.50") ;
  }}
  lu_table_template (chk_2x2) {{
    variable_1 : related_pin_transition ;
    variable_2 : constrained_pin_transition ;
    index_1 ("0.05, 0.50") ;
    index_2 ("0.05, 0.50") ;
  }}
{_buf_cell("BUFT", 0.3, 4.0)}
{_buf_cell("DRV2T", 0.3, 2.0)}
{_buf_cell("HVYT", 1.5, 10.0)}
{_buf_cell("MEDT", 1.0, 10.0)}
{_buf_cell("LGTT", 0.5, 10.0)}
{_buf_cell("GIGAT", 5.0, 10.0)}
  cell (FFT) {{
    area : 40.0 ;
    ff (IQ, IQN) {{
      clocked_on : "CLK" ;
      next_state : "D" ;
    }}
    pin (CLK) {{
      direction : input ;
      clock : true ;
      capacitance : 0.01 ;
      fanout_load : 1.0 ;
    }}
    pin (D) {{
      direction : input ;
      capacitance : 0.01 ;
      fanout_load : 0.3 ;
      timing () {{
        related_pin : "CLK" ;
        timing_type : setup_rising ;
        rise_constraint (chk_2x2) {{ values ("0.1, 0.1", "0.1, 0.1") ; }}
        fall_constraint (chk_2x2) {{ values ("0.1, 0.1", "0.1, 0.1") ; }}
      }}
      timing () {{
        related_pin : "CLK" ;
        timing_type : hold_rising ;
        rise_constraint (chk_2x2) {{ values ("0.05, 0.05", "0.05, 0.05") ; }}
        fall_constraint (chk_2x2) {{ values ("0.05, 0.05", "0.05, 0.05") ; }}
      }}
    }}
    pin (Q) {{
      direction : output ;
      function : "IQ" ;
      max_capacitance : 5.0 ;
      max_fanout : 10.0 ;
      timing () {{
        related_pin : "CLK" ;
        timing_type : rising_edge ;
        cell_rise (delay_2x2) {{ values ("0.20, 0.30", "0.25, 0.35") ; }}
        cell_fall (delay_2x2) {{ values ("0.20, 0.30", "0.25, 0.35") ; }}
        rise_transition (delay_2x2) {{ values ("0.05, 0.08", "0.06, 0.09") ; }}
        fall_transition (delay_2x2) {{ values ("0.05, 0.08", "0.06, 0.09") ; }}
      }}
    }}
  }}
}}
"""

VERILOG = """module fo_top (
  input clk_in,
  input in_a,
  input in_b,
  input in_c,
  input in_d,
  output out_a1, output out_a2,
  output out_b1, output out_b2, output out_b3, output out_b4, output out_b5, output out_b6,
  output out_c1, output out_c2,
  output out_d1,
  output out_e1, output out_e2, output out_e3, output out_e4, output out_e5
);
  wire n_a, n_b, n_c, n_d, clk_tree;

  // (a) over limit by weight (2 * 1.5 = 3.0 > 2.0), not by pin count (2 <= 2)
  DRV2T u_drv_a (.A(in_a), .Y(n_a));
  HVYT  u_a1    (.A(n_a),  .Y(out_a1));
  HVYT  u_a2    (.A(n_a),  .Y(out_a2));

  // (b) needs >= 2 buffers (6 * 1.0 = 6.0 > 2.0; BUFT limit 4.0)
  DRV2T u_drv_b (.A(in_b), .Y(n_b));
  MEDT  u_b1    (.A(n_b),  .Y(out_b1));
  MEDT  u_b2    (.A(n_b),  .Y(out_b2));
  MEDT  u_b3    (.A(n_b),  .Y(out_b3));
  MEDT  u_b4    (.A(n_b),  .Y(out_b4));
  MEDT  u_b5    (.A(n_b),  .Y(out_b5));
  MEDT  u_b6    (.A(n_b),  .Y(out_b6));

  // (c) exactly at limit (1.5 + 0.5 = 2.0), untouched
  DRV2T u_drv_c (.A(in_c), .Y(n_c));
  HVYT  u_c1    (.A(n_c),  .Y(out_c1));
  LGTT  u_c2    (.A(n_c),  .Y(out_c2));

  // (d) single sink heavier than BUFT max_fanout (5.0 > 4.0): unfixable
  DRV2T u_drv_d (.A(in_d), .Y(n_d));
  GIGAT u_d1    (.A(n_d),  .Y(out_d1));

  // (e) driven clock net over limit (5 * 1.0 = 5.0 > 2.0): left alone
  DRV2T u_drv_clk (.A(clk_in),   .Y(clk_tree));
  FFT   u_ff1     (.CLK(clk_tree), .D(in_a), .Q(out_e1));
  FFT   u_ff2     (.CLK(clk_tree), .D(in_b), .Q(out_e2));
  FFT   u_ff3     (.CLK(clk_tree), .D(in_c), .Q(out_e3));
  FFT   u_ff4     (.CLK(clk_tree), .D(in_d), .Q(out_e4));
  FFT   u_ff5     (.CLK(clk_tree), .D(in_a), .Q(out_e5));
endmodule
"""

_ORIGINAL_SINKS = {
    "n_a": {"u_a1", "u_a2"},
    "n_b": {"u_b1", "u_b2", "u_b3", "u_b4", "u_b5", "u_b6"},
    "n_c": {"u_c1", "u_c2"},
    "n_d": {"u_d1"},
    "clk_tree": {"u_ff1", "u_ff2", "u_ff3", "u_ff4", "u_ff5"},
}


def _parse_netlist(text: str) -> dict[str, tuple[str, dict[str, str]]]:
    """Return inst -> (cell, {pin: net}) from OpenROAD write_verilog output."""
    insts: dict[str, tuple[str, dict[str, str]]] = {}
    clean = re.sub(r"//.*", "", text)
    for match in re.finditer(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s+([A-Za-z_\\][A-Za-z0-9_$\[\]\\]*)\s*\(([^;]*)\)\s*;",
                             clean, re.M):
        cell, inst, body = match.group(1), match.group(2), match.group(3)
        if cell in ("module", "input", "output", "inout", "wire", "assign"):
            continue
        pins = {p: n.strip() for p, n in re.findall(r"\.([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*([^)\s]+)\s*\)", body)}
        insts[inst] = (cell, pins)
    return insts


def _trace_origin(inst_name: str, pin_name: str, insts: dict[str, tuple[str, dict[str, str]]]) -> tuple[str, int]:
    """Follow BUFT stages back to the original net; return (origin_net, buffer_hops)."""
    drivers = {pins[p]: (inst, cell) for inst, (cell, pins) in insts.items() for p in ("Y", "Q") if p in pins}
    net = insts[inst_name][1][pin_name]
    hops = 0
    seen: set[str] = set()
    while net in drivers and drivers[net][1] == "BUFT" and net not in seen:
        seen.add(net)
        buf_inst = drivers[net][0]
        net = insts[buf_inst][1]["A"]
        hops += 1
    return net, hops


def _violator_pins(report_text: str) -> set[str]:
    return set(re.findall(r"^([A-Za-z_][A-Za-z0-9_/$]*)\s+.*\(VIOLATED\)", report_text, re.M))


@unittest.skipUnless(OPENROAD, "OpenROAD not found (set CHIPAUTO_TEST_OPENROAD)")
class FanoutRepairOpenRoadTests(unittest.TestCase):
    def test_weighted_fanout_repair_cases(self) -> None:
        with tempfile.TemporaryDirectory(prefix="chipauto-fo-") as tmp:
            root = Path(tmp)
            (root / "tech.lef").write_text(TECH_LEF, encoding="utf-8")
            (root / "cells.lef").write_text(CELL_LEF, encoding="utf-8")
            lib_path = root / "invented_t.lib"
            lib_path.write_text(LIBERTY, encoding="utf-8")
            (root / "top.v").write_text(VERILOG, encoding="utf-8")

            repair_tcl = fanout_table_tcl([lib_path]) + "\n" + FANOUT_REPAIR_TCL
            script = f"""
read_lef tech.lef
read_lef cells.lef
read_liberty invented_t.lib
read_verilog top.v
link_design fo_top
initialize_floorplan -site SITE_T -die_area {{0 0 100 100}} -core_area {{10 10 90 90}}
set block [ord::get_db_block]
set x 10
set y 10
foreach inst [$block getInsts] {{
  $inst setOrient R0
  $inst setLocation [expr {{$x * 1000}}] [expr {{$y * 1000}}]
  $inst setPlacementStatus PLACED
  incr x 4
  if {{$x > 80}} {{ set x 10; incr y 12 }}
}}
create_clock -name clk -period 20.0 [get_ports clk_in]
report_check_types -max_fanout -violators > before.rpt
puts "BEFORE_COUNT=[sta::max_fanout_violation_count]"
{repair_tcl}
repair_fanout_load BUFT A Y [list clk_tree]
report_check_types -max_fanout -violators > after.rpt
puts "AFTER_COUNT=[sta::max_fanout_violation_count]"
write_verilog repaired.v
"""
            (root / "run.tcl").write_text(script, encoding="utf-8")
            proc = subprocess.run(
                [OPENROAD, "-no_init", "-no_splash", "-exit", "run.tcl"],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            before_rpt = (root / "before.rpt").read_text(encoding="utf-8")
            after_rpt = (root / "after.rpt").read_text(encoding="utf-8")
            before_vio = _violator_pins(before_rpt)
            after_vio = _violator_pins(after_rpt)
            insts = _parse_netlist((root / "repaired.v").read_text(encoding="utf-8"))

            before_cnt = int(re.search(r"BEFORE_COUNT=(\d+)", proc.stdout).group(1))
            after_cnt = int(re.search(r"AFTER_COUNT=(\d+)", proc.stdout).group(1))
            # OpenSTA omits max_fanout checks on clock nets, so clk_tree is verified via the netlist.
            self.assertEqual(before_vio, {"u_drv_a/Y", "u_drv_b/Y", "u_drv_d/Y"}, before_rpt)
            self.assertEqual(before_cnt, 3, proc.stdout)

            # (a) fixed; (b) fixed with >= 2 buffers; (c), (d), (e) untouched
            self.assertNotIn("u_drv_a/Y", after_vio, after_rpt)
            self.assertNotIn("u_drv_b/Y", after_vio, after_rpt)
            self.assertNotIn("u_drv_c/Y", after_vio, after_rpt)
            self.assertIn("u_drv_d/Y", after_vio, after_rpt)
            self.assertEqual(after_vio, {"u_drv_d/Y"}, after_rpt)
            self.assertEqual(after_cnt, 1, proc.stdout)
            self.assertIn("fanout repair cannot fix n_d", proc.stdout)

            # Every original sink is still driven by its original net (via buffers for a/b only).
            buffers_by_origin: dict[str, set[str]] = {k: set() for k in _ORIGINAL_SINKS}
            for inst, (cell, pins) in insts.items():
                if cell == "BUFT":
                    origin, _ = _trace_origin(inst, "A", insts)
                    if origin in buffers_by_origin:
                        buffers_by_origin[origin].add(inst)

            for origin, sinks in _ORIGINAL_SINKS.items():
                pin = "CLK" if origin == "clk_tree" else "A"
                hops_list = []
                for sink in sinks:
                    traced, hops = _trace_origin(sink, pin, insts)
                    self.assertEqual(traced, origin, f"{sink}/{pin} drifted to {traced}")
                    hops_list.append(hops)
                if origin == "n_a":
                    self.assertGreaterEqual(len(buffers_by_origin[origin]), 1)
                    self.assertGreaterEqual(max(hops_list), 1)
                elif origin == "n_b":
                    self.assertGreaterEqual(len(buffers_by_origin[origin]), 2)
                    self.assertGreaterEqual(max(hops_list), 1)
                else:
                    self.assertEqual(len(buffers_by_origin[origin]), 0, f"{origin} unexpectedly buffered")
                    self.assertEqual(hops_list, [0] * len(sinks))


if __name__ == "__main__":
    unittest.main()

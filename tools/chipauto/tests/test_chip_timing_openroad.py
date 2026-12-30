"""Real-OpenROAD test of whole-chip timing (pads + routed core).

Uses a tiny invented library and pads (no PDK/SCL data). Skipped unless
CHIPAUTO_TEST_OPENROAD names an OpenROAD executable.
"""

from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import os
from pathlib import Path
import re
import subprocess
import tempfile
import types
import unittest

from chipauto.signoff import sta
from chipauto.stages.library_model import parse_liberty
from chipauto.targets.scl_c1d.stages import chip_timing

OPENROAD = os.environ.get("CHIPAUTO_TEST_OPENROAD")

TECH_LEF = """VERSION 5.8 ;
BUSBITCHARS "[]" ;
DIVIDERCHAR "/" ;
UNITS
  DATABASE MICRONS 1000 ;
END UNITS
MANUFACTURINGGRID 0.005 ;
SITE SITE_C
  CLASS CORE ;
  SIZE 1.0 BY 10.0 ;
END SITE_C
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


def _core_macro(name: str, pins: list[tuple[str, str, float]]) -> str:
    body = [f"MACRO {name}", "  CLASS CORE ;", "  ORIGIN 0 0 ;", "  SIZE 2.0 BY 10.0 ;", "  SITE SITE_C ;"]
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


CORE_LEF = "\n".join([
    "VERSION 5.8 ;",
    'BUSBITCHARS "[]" ;',
    'DIVIDERCHAR "/" ;',
    _core_macro("BUFC", [("A", "INPUT", 0.3), ("Y", "OUTPUT", 1.3)]),
    _core_macro("DRVC", [("A", "INPUT", 0.3), ("Y", "OUTPUT", 1.3)]),
    _core_macro("DRVT", [("A", "INPUT", 0.3), ("Y", "OUTPUT", 1.3)]),
    _core_macro("FFTC", [("CLK", "INPUT", 0.3), ("D", "INPUT", 0.8), ("Q", "OUTPUT", 1.5)]),
    "END LIBRARY",
    "",
])


def _comb_cell(name: str, fn: str, delay_lo: float, delay_hi: float, max_fanout: float) -> str:
    return f"""  cell ({name}) {{
    area : 20.0 ;
    pin (A) {{
      direction : input ;
      capacitance : 0.01 ;
      fanout_load : 0.5 ;
    }}
    pin (Y) {{
      direction : output ;
      function : "{fn}" ;
      max_capacitance : 5.0 ;
      max_fanout : {max_fanout} ;
      max_transition : 1.0 ;
      timing () {{
        related_pin : "A" ;
        timing_sense : {"negative_unate" if fn.startswith("!") else "positive_unate"} ;
        cell_rise (delay_2x2) {{ values ("{delay_lo}, {delay_hi}", "{delay_lo}, {delay_hi}") ; }}
        cell_fall (delay_2x2) {{ values ("{delay_lo}, {delay_hi}", "{delay_lo}, {delay_hi}") ; }}
        rise_transition (delay_2x2) {{ values ("0.05, 0.08", "0.05, 0.08") ; }}
        fall_transition (delay_2x2) {{ values ("0.05, 0.08", "0.05, 0.08") ; }}
      }}
    }}
  }}"""


CORE_LIBERTY = f"""library (invented_core) {{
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
    index_2 ("0.01, 2.00") ;
  }}
  lu_table_template (chk_2x2) {{
    variable_1 : related_pin_transition ;
    variable_2 : constrained_pin_transition ;
    index_1 ("0.05, 0.50") ;
    index_2 ("0.05, 0.50") ;
  }}
{_comb_cell("BUFC", "A", 0.10, 0.50, 10.0)}
{_comb_cell("DRVC", "!A", 0.10, 0.20, 10.0)}
{_comb_cell("DRVT", "!A", 0.10, 0.20, 1.0)}
  cell (FFTC) {{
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
      fanout_load : 0.5 ;
      timing () {{
        related_pin : "CLK" ;
        timing_type : setup_rising ;
        rise_constraint (chk_2x2) {{ values ("0.10, 0.10", "0.10, 0.10") ; }}
        fall_constraint (chk_2x2) {{ values ("0.10, 0.10", "0.10, 0.10") ; }}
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
      max_transition : 1.0 ;
      timing () {{
        related_pin : "CLK" ;
        timing_type : rising_edge ;
        cell_rise (delay_2x2) {{ values ("0.20, 1.20", "0.25, 1.25") ; }}
        cell_fall (delay_2x2) {{ values ("0.20, 1.20", "0.25, 1.25") ; }}
        rise_transition (delay_2x2) {{ values ("0.05, 0.08", "0.05, 0.08") ; }}
        fall_transition (delay_2x2) {{ values ("0.05, 0.08", "0.05, 0.08") ; }}
      }}
    }}
  }}
}}
"""


def _in_pad(name: str, delay: float) -> str:
    return f"""  cell ({name}) {{
    area : 100.0 ;
    pin (P) {{
      direction : input ;
      capacitance : 0.05 ;
    }}
    pin (O) {{
      direction : output ;
      function : "P" ;
      max_capacitance : 5.0 ;
      max_fanout : 10.0 ;
      max_transition : 1.0 ;
      timing () {{
        related_pin : "P" ;
        timing_sense : positive_unate ;
        cell_rise (pad_2x2) {{ values ("{delay}, {delay}", "{delay}, {delay}") ; }}
        cell_fall (pad_2x2) {{ values ("{delay}, {delay}", "{delay}, {delay}") ; }}
        rise_transition (pad_2x2) {{ values ("0.05, 0.08", "0.05, 0.08") ; }}
        fall_transition (pad_2x2) {{ values ("0.05, 0.08", "0.05, 0.08") ; }}
      }}
    }}
  }}"""


def _out_pad(name: str, fanout_load: float) -> str:
    return f"""  cell ({name}) {{
    area : 100.0 ;
    pin (I) {{
      direction : input ;
      capacitance : 0.02 ;
      fanout_load : {fanout_load} ;
    }}
    pin (P) {{
      direction : output ;
      function : "!I" ;
      max_capacitance : 20.0 ;
      max_fanout : 10.0 ;
      max_transition : 1.0 ;
      timing () {{
        related_pin : "I" ;
        timing_sense : negative_unate ;
        cell_rise (pad_2x2) {{ values ("0.50, 1.50", "0.50, 1.50") ; }}
        cell_fall (pad_2x2) {{ values ("0.50, 1.50", "0.50, 1.50") ; }}
        rise_transition (pad_2x2) {{ values ("0.20, 2.00", "0.20, 2.00") ; }}
        fall_transition (pad_2x2) {{ values ("0.20, 2.00", "0.20, 2.00") ; }}
      }}
    }}
  }}"""


PAD_LIBERTY = f"""library (invented_pads) {{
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
  lu_table_template (pad_2x2) {{
    variable_1 : input_net_transition ;
    variable_2 : total_output_net_capacitance ;
    index_1 ("0.05, 0.50") ;
    index_2 ("0.10, 10.0") ;
  }}
{_in_pad("IPADC", 0.40)}
{_in_pad("IPADF", 0.10)}
{_in_pad("CLKPADM", 0.40)}
{_in_pad("CLKPADC", 1.50)}
{_out_pad("OPADC", 0.5)}
{_out_pad("OPADHVY", 2.5)}
}}
"""


def _core_verilog(driver_cell: str = "DRVC") -> str:
    return f"""module demo_core (
  input clk,
  input din,
  output qout_b
);
  wire d_buf, q_net;
  BUFC u_buf (.A(din), .Y(d_buf));
  FFTC u_ff (.CLK(clk), .D(d_buf), .Q(q_net));
  {driver_cell} u_drv (.A(q_net), .Y(qout_b));
endmodule
"""


def _spef(*, q_cap: float = 0.01, include_q: bool = True, clk_cap: float = 0.01) -> str:
    nets = [("clk", clk_cap, "clk", "u_ff:CLK"), ("din", 0.01, "din", "u_buf:A"), ("d_buf", 0.01, "u_buf:Y", "u_ff:D"),
            ("qout_b", 0.01, "u_drv:Y", "qout_b")]
    if include_q:
        nets.append(("q_net", q_cap, "u_ff:Q", "u_drv:A"))
    lines = [
        '*SPEF "IEEE 1481-1999"',
        '*DESIGN "demo_core"',
        '*DATE "Mon Jan 01 00:00:00 2026"',
        '*VENDOR "invented"',
        '*PROGRAM "invented"',
        '*VERSION "1.0"',
        '*DESIGN_FLOW "NETLIST_TYPE_VERILOG"',
        "*DIVIDER /",
        "*DELIMITER :",
        "*BUS_DELIMITER []",
        "*T_UNIT 1 NS",
        "*C_UNIT 1 PF",
        "*R_UNIT 1 OHM",
        "*L_UNIT 1 HENRY",
    ]
    for net, cap, src, dst in nets:
        lines += [
            f"*D_NET {net} {cap}",
            "*CONN",
            f"*P {src} I" if src == net else f"*I {src} O",
            f"*P {dst} O" if dst == net else f"*I {dst} I",
            "*CAP",
            f"1 {src} {cap}",
            "*RES",
            f"1 {src} {dst} 1.0",
            "*END",
        ]
    return "\n".join(lines) + "\n"


def _floorplan(clk_pad: str = "CLKPADM", din_pad: str = "IPADC", out_pad: str = "OPADC") -> dict:
    return {
        "pads": [
            {"pad": 1, "port": "clk", "core_port": "clk", "dir": "in", "cell": clk_pad},
            {"pad": 2, "port": "din", "core_port": "din", "dir": "in", "cell": din_pad},
            {"pad": 3, "port": "qout", "core_port": "qout_b", "dir": "out", "cell": out_pad},
        ]
    }


def _metric(text: str, key: str) -> float:
    return float(re.search(rf"^{key}=([0-9.eE+-]+)$", text, re.M).group(1))


def _run_chip_case(root: Path, name: str, *, clk_pad: str = "CLKPADM", din_pad: str = "IPADC",
                   out_pad: str = "OPADC", driver_cell: str = "DRVC", board_load_pf: float = 1.0,
                   receiver_ns: float | None = None, **spef) -> dict:
    case_dir = root / name
    case_dir.mkdir(parents=True)
    files = {"tech.lef": TECH_LEF, "core.lef": CORE_LEF, "core.lib": CORE_LIBERTY, "pads.lib": PAD_LIBERTY,
             "routed.v": _core_verilog(driver_cell)}
    for file, text in files.items():
        (case_dir / file).write_text(text, encoding="utf-8")
    pads = parse_liberty(case_dir / "pads.lib").cells
    plan = _floorplan(clk_pad, din_pad, out_pad)
    ns = types.SimpleNamespace
    project = ns(
        clock=ns(port="clk", period_ns=20.0, waveform_ns=(0.0, 10.0), uncertainty_ns=0.0, transition_ns=0.1),
        io=ns(inputs=(ns(port="din", min_ns=0.0, max_ns=0.0),),
              outputs=(ns(port="qout", min_ns=0.0, max_ns=0.0, load_pf=board_load_pf,
                          receiver_max_transition_ns=receiver_ns),)),
    )
    files = {"chip.v": chip_timing.chip_netlist(plan, pads, "demo_core"), "pads.lef": chip_timing.pad_outline_lef(pads),
             "chip.sdc": chip_timing.chip_sdc(project, plan),
             "chip.spef": chip_timing.chip_spef(_spef(**spef), plan, pads, "demo_core")}
    for file, text in files.items():
        (case_dir / file).write_text(text, encoding="utf-8")
    corner = sta.StaCorner("typ", "typ", (case_dir / "core.lib", case_dir / "pads.lib"), case_dir / "chip.spef")
    lefs = tuple(case_dir / file for file in ("tech.lef", "core.lef", "pads.lef"))
    (case_dir / "run.tcl").write_text(
        chip_timing.chip_sta_script("chip", case_dir / "chip.v", case_dir / "chip.sdc", corner, lefs), encoding="utf-8")
    proc = subprocess.run([OPENROAD, "-no_init", "-no_splash", "-exit", "run.tcl"],
                          cwd=case_dir, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise AssertionError(proc.stdout + proc.stderr)
    s = sta.read_summary(case_dir)
    rows = chip_timing._violations((case_dir / "limits.rpt").read_text(encoding="utf-8"), s, name)
    annotation = (case_dir / "annotation.rpt").read_text(encoding="utf-8")
    return {**s, "stdout": proc.stdout, "limits": [(r.kind, r.pin) for r in rows], "annotation": annotation,
            "missing": sta.unannotated_drivers(annotation, {"PAD1", "PAD2", "xpad3/P"}),
            "pads": (case_dir / "pads.rpt").read_text(encoding="utf-8").split("\n")}


def _run_core_only_hold(root: Path, name: str) -> tuple[float, int]:
    case_dir = root / name
    case_dir.mkdir(parents=True)
    (case_dir / "tech.lef").write_text(TECH_LEF, encoding="utf-8")
    (case_dir / "core.lef").write_text(CORE_LEF, encoding="utf-8")
    (case_dir / "core.lib").write_text(CORE_LIBERTY, encoding="utf-8")
    (case_dir / "demo_core.v").write_text(_core_verilog(), encoding="utf-8")
    (case_dir / "core.spef").write_text(_spef(), encoding="utf-8")
    (case_dir / "run.tcl").write_text(
        "read_lef tech.lef\nread_lef core.lef\nread_liberty core.lib\n"
        "read_verilog demo_core.v\nlink_design demo_core\n"
        "create_clock -name clk -period 20.0 [get_ports clk]\n"
        "set_propagated_clock [all_clocks]\n"
        "set_input_transition 0.1 [get_ports {clk din}]\n"
        "set_input_delay -clock clk 0.0 [get_ports {din}]\n"
        "set_output_delay -clock clk 0.0 [get_ports {qout_b}]\n"
        "set_load 0.02 [get_ports {qout_b}]\n"
        "read_spef core.spef\n"
        'puts "HOLD_WS=[sta::worst_slack_cmd min]"\n'
        'puts "HOLD_VIO=[sta::endpoint_violation_count min]"\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [OPENROAD, "-no_init", "-no_splash", "-exit", "run.tcl"],
        cwd=case_dir, capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stdout + proc.stderr)
    return _metric(proc.stdout, "HOLD_WS"), int(_metric(proc.stdout, "HOLD_VIO"))


@unittest.skipUnless(OPENROAD, "OpenROAD not found (set CHIPAUTO_TEST_OPENROAD)")
class ChipTimingOpenRoadTests(unittest.TestCase):
    def test_whole_chip_timing_cases(self) -> None:
        with tempfile.TemporaryDirectory(prefix="chipauto-chipsta-") as tmp:
            root = Path(tmp)

            # (a) clean chip: every net but the three board nets carries SPEF, the pad-to-core wires included
            clean = _run_chip_case(root, "clean")
            self.assertEqual([clean[k] for k in ("setup_vio", "hold_vio", "slew_vio", "cap_vio", "fanout_vio")], [0] * 5,
                             clean["stdout"])
            self.assertEqual(clean["missing"], [], clean["annotation"])
            self.assertEqual(clean["undriven"], set())
            self.assertEqual(clean["port"], {"PAD1": "input", "PAD2": "input", "PAD3": "output"})
            self.assertEqual(sorted(clean["pads"][:3]), ["xpad1 CLKPADM", "xpad2 IPADC", "xpad3 OPADC"])

            # (b) fast data pad vs slow clock pad fails hold on chip, passes core-only STA
            fast = _run_chip_case(root, "fast_data_pad", clk_pad="CLKPADC", din_pad="IPADF")
            core_hold_ws, core_hold_vio = _run_core_only_hold(root, "core_only")
            self.assertGreater(core_hold_ws, 0.0)
            self.assertEqual(core_hold_vio, 0)
            self.assertLess(fast["hold_ws_s"], 0.0)
            self.assertGreaterEqual(fast["hold_vio"], 1)

            # (c) oversized board load causes slew violation on output pad board pin only
            slew = _run_chip_case(root, "big_load", board_load_pf=15.0)
            self.assertEqual(slew["limits"], [("slew", "xpad3/P")])

            # a receiver limit tightens the board pin's limit and never relaxes the library's
            strict = _run_chip_case(root, "strict_receiver", receiver_ns=0.05)
            self.assertEqual(strict["slew_vio"], 1)
            self.assertLessEqual({pin for _, pin in strict["limits"]}, {"xpad3/P", "PAD3"})
            loose = _run_chip_case(root, "loose_receiver", board_load_pf=15.0, receiver_ns=50.0)
            self.assertEqual(loose["limits"], [("slew", "xpad3/P")])

            # (d) pad input fanout_load above driver's max_fanout is counted
            fanout = _run_chip_case(root, "heavy_pad", out_pad="OPADHVY", driver_cell="DRVT")
            self.assertEqual(fanout["limits"], [("fanout", "u_core/u_drv/Y")])

            # (e) core net missing from SPEF is listed as unannotated
            self.assertEqual(_run_chip_case(root, "missing_net", include_q=False)["missing"], ["u_core/u_ff/Q"])

            # (f) capacitance inside the core and on a pad-to-core wire both reach the timing paths
            high = _run_chip_case(root, "high_cap", q_cap=1.5)
            self.assertLess(high["setup_ws_s"], clean["setup_ws_s"] - 0.3e-9)
            late = _run_chip_case(root, "heavy_clock_wire", clk_cap=4.0)
            self.assertNotEqual(late["setup_ws_s"], clean["setup_ws_s"])


if __name__ == "__main__":
    unittest.main()

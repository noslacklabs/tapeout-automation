"""Synthetic Liberty and OpenDB objects for weighted fanout and hold repair."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import scl_standin  # noqa: F401
from chipauto.stages.library_model import LibraryParseError, LibertyPin, parse_liberty
from chipauto.targets.scl_c1d.profile import load_profile
from chipauto.targets.scl_c1d.stages.pnr import _pnr_tcl_script


def buffer_library(cell="BUF", load="1.25", limit="8"):
    return f"""library (example) {{
    default_fanout_load : 0.75;
    cell ({cell}) {{
        pin ("DATA") {{ direction : input; fanout_load : {load}; }}
        pin (RESULT) {{ direction : output; max_fanout : {limit}; }}
    }}
    cell (OTHER) {{ pin (D) {{ direction : input; }} }}
}}"""


class FanoutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def library(self, text, name="example.lib"):
        path = self.root / name
        path.write_text(text)
        return path

    def test_explicit_and_default_loads(self):
        text = buffer_library(load="2.5e-1")
        cells = parse_liberty(self.library(text)).cells
        self.assertEqual(cells["BUF"].pins["DATA"].fanout_load, 0.25)
        self.assertEqual(cells["BUF"].pins["RESULT"].max_fanout, 8.0)
        self.assertEqual(cells["OTHER"].pins["D"].fanout_load, 0.75)
        cells = parse_liberty(self.library(text.replace("default_fanout_load : 0.75;", ""))).cells
        self.assertEqual(cells["OTHER"].pins["D"].fanout_load, 1.0)
        self.assertIsNone(LibertyPin("Y", "output", None, None, None, False).max_fanout)

    def test_invalid_fanout_attributes(self):
        for value in ("-1", "1e999", "1oops", "nan", "", "1_0"):
            for text in (buffer_library(load=value), buffer_library(limit=value),
                         buffer_library().replace("0.75", value)):
                with self.subTest(text=text), self.assertRaises(LibraryParseError):
                    parse_liberty(self.library(text))

    def test_conservative_table(self):
        from chipauto.targets.scl_c1d.stages.fanout_repair import fanout_table_tcl
        paths = [self.library(buffer_library()), self.library(buffer_library(load="2", limit="6"), "second.lib")]
        table = fanout_table_tcl(paths)
        self.assertEqual(table, fanout_table_tcl(reversed(paths)))
        self.assertEqual(set(table.splitlines()), {"set FO_LOAD(BUF/DATA) 2.0", "set FO_LOAD(OTHER/D) 0.75",
                                                   "set FO_MAX(BUF/RESULT) 6.0"})
        for bad in (buffer_library("B$unsafe"), buffer_library().replace("DATA", "D$bad")):
            with self.assertRaises(LibraryParseError):
                fanout_table_tcl([self.library(bad)])

    def test_repair_order(self):
        profile = load_profile()
        tcl = _pnr_tcl_script("top", "clk", profile)
        self.assertIn("source $T/fanout.tcl", tcl)
        self.assertIn(f"repair_fanout_load {profile.synthesis.buffer_cell} $FO_BUF_IN $FO_BUF_OUT "
                      "[list $::env(CLOCK_PORT)]\n}\ndetailed_placement", tcl)
        self.assertLess(tcl.index("repair_design"), tcl.index("repair_fanout_load"))
        self.assertIn('''set_propagated_clock [all_clocks]
detailed_placement
check_placement
estimate_parasitics -placement
repair_timing -hold -hold_margin 0.5
report_worst_slack -min
report_worst_slack -max
report_check_types -max_slew -max_capacitance -max_fanout -violators
detailed_placement
check_placement
puts "after CTS:"''', tcl)

    def test_input_hold_clamp_and_wrapper_quoting(self):
        tcl = _pnr_tcl_script("top", "clk", load_profile(), hold_margin_ns=2.0, input_hold_margin_ns=0.5,
                              input_delays=(("din[3]", -1.0),))
        self.assertIn("set_input_delay -clock {clk} -min [expr {-1.000000 - 2.0 + 2.0}] [get_ports {din[3]}]\n"
                      "repair_timing -hold -hold_margin 2.0\n"
                      "set_input_delay -clock {clk} -min -1.000000 [get_ports {din[3]}]\nreport_worst_slack", tcl)
        for args in ({"hold_margin_ns": -1}, {"input_hold_margin_ns": float("nan")},
                     {"input_hold_margin_ns": 21}, {"hold_margin_ns": True}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                _pnr_tcl_script("top", "clk", load_profile(), **args)

    def run_repair(self, nets, clocks):
        if not shutil.which("tclsh"):
            self.skipTest("Tcl interpreter unavailable")
        from chipauto.targets.scl_c1d.stages.fanout_repair import FANOUT_REPAIR_TCL
        path = self.root / "test.tcl"
        inputs = f"set active {{{nets}}}\nset clocks {{{clocks}}}\n"
        path.write_text(FANOUT_REPAIR_TCL + "\n" + inputs + STANDIN)
        result = subprocess.run(["tclsh", str(path)], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_clock_name_does_not_match_bus_pattern(self):
        result = self.run_repair("n[0] n0", "n0")
        self.assertIn("fanout repair inserted 1 buffers", result.stdout)
        self.assertNotIn("cannot fix", result.stdout)

    def test_unknown_sink_has_unit_load(self):
        result = self.run_repair("macro", "")
        self.assertIn("fanout repair inserted 1 buffers", result.stdout)
        self.assertNotIn("cannot fix", result.stdout)

    def test_weighted_groups_and_termination(self):
        result = self.run_repair("clock oversized equal stuck good macro", "clock")
        self.assertIn("fanout repair inserted 3 buffers", result.stdout)
        for net in ("oversized", "stuck", "equal"):
            self.assertIn(f"fanout repair cannot fix {net}", result.stdout)
        self.assertNotIn("cannot fix clock", result.stdout)


STANDIN = r"""
set block db
set FO_LOAD(B/I) 1.0
set FO_MAX(B/Y) 10.0
set FO_MAX(D/Y) 2.0
set FO_LOAD(H/I) 6
set FO_LOAD(L/I) 4
set FO_LOAD(X/I) 11
set FO_MAX(W/Y) 0.5
proc db {op} {return $::active}
proc net {n op} {
    switch $op {
        getName {return $n}
        getSigType {return SIGNAL}
        getFirstOutput {return $::driver($n)}
        getITerms {return $::terms($n)}
    }
}
proc pin {id cell port op} {
    switch $op {
        getName {return $id}
        getInst {return $id}
        getMaster {return $cell}
        getMTerm {return $port}
        isInputSignal {return 1}
    }
}
proc name_of {name op} {return $name}
foreach name {B D W H L X M I Y} {interp alias {} $name {} name_of $name}
proc make_pin {cell port} {
    set id p[incr ::number]
    interp alias {} $id {} pin $id $cell $port
    return $id
}
foreach {n master loads} {
    n0 D {H L} n[0] D {H L} clock D {H H} oversized D X equal W B stuck D {H L} good D {H H L L} macro D {M M M}
} {
    interp alias {} $n {} net $n
    set ::driver($n) [make_pin $master Y]
    set ::terms($n) {}
    foreach cell $loads {lappend ::terms($n) [make_pin $cell I]}
}
proc get_pins {path} {return [lindex [split $path /] 0]}
proc insert_buffer {args} {
    set pins [lindex $args [expr {[lsearch -exact $args -load_pins] + 1}]]
    foreach n [db getNets] {
        if {[lindex $pins 0] ni $::terms($n)} {continue}
        if {$n eq "stuck"} {return}
        if {$n ni {good macro n[0]}} {error "unexpected buffer on $n"}
        set load 0.0
        foreach p $pins {
            set key [fo_key $p]
            set load [expr {$load + ([info exists ::FO_LOAD($key)] ? $::FO_LOAD($key) : 1.0)}]
            set i [lsearch -exact $::terms($n) $p]
            set ::terms($n) [lreplace $::terms($n) $i $i]
        }
        if {$load > 10 || $load <= 1} {error "bad buffer load $load"}
        lappend ::terms($n) [make_pin B I]
        return
    }
    error "unknown group"
}
repair_fanout_load B I Y $clocks
foreach n {good macro n[0]} {
    if {$n ni $active} {continue}
    if {[llength $::terms($n)] > 2} {error "unrepaired net $n"}
}
"""

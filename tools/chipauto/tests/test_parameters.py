"""Unit and real Icarus tests for RTL parameter overrides."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from chipauto.runner.execution import sha256_file
from chipauto.signoff.parameters import (
    IMPL_INSTANCE,
    IMPL_SUFFIX,
    apply_parameter_overrides,
    parameter_override_problems,
    write_parameter_overrides,
)
from chipauto.stages.evidence import EvidenceError

_ICARUS_BIN = os.environ.get("CHIPAUTO_TEST_IVERILOG_BIN")
IVERILOG = str(Path(_ICARUS_BIN) / "iverilog") if _ICARUS_BIN else shutil.which("iverilog")
VVP = str(Path(_ICARUS_BIN) / "vvp") if _ICARUS_BIN else shutil.which("vvp")


def _bus_port(direction: str, name: str, high: int, low: int = 0) -> dict:
    return {
        "direction": direction,
        "width": high - low + 1,
        "canonical_bits": [f"{name}[{bit}]" for bit in range(low, high + 1)],
    }


def _scalar_port(direction: str, name: str) -> dict:
    return {"direction": direction, "width": 1, "canonical_bits": [name]}


class UnitTests(unittest.TestCase):
    def test_empty_parameters_returns_sources_unchanged(self):
        sources = {"work/src/0000_dut.v": "module dut(input a, output y); assign y = a; endmodule\n"}
        plan = apply_parameter_overrides(sources, "dut", {}, {"a": _scalar_port("input", "a")})
        self.assertEqual(plan.sources, tuple(sources))
        self.assertEqual(plan.generated, {})
        self.assertIsNone(plan.wrapper_path)
        self.assertIsNone(plan.renamed_path)
        self.assertEqual(parameter_override_problems("", plan.parameters, plan.port_widths), [])

    def test_renames_only_top_definition_and_keeps_comments_strings_and_other_modules(self):
        original = (
            "// module dut in line comment\r\n"
            "/* module dut in block comment */\r\n"
            "(* keep *) module /* c */ dut #(parameter WIDTH = 4) (\r\n"
            "  input [WIDTH-1:0] a,\r\n"
            "  output [WIDTH-1:0] y\r\n"
            ");\r\n"
            '  localparam MSG = "module dut";\r\n'
            "  wire \\dut = 1'b0;\r\n"
            "  assign y = a;\r\n"
            "endmodule : dut\r\n"
            "module dut_helper(input a, output y); assign y = a; endmodule\r\n"
        )
        sources = {"work/src/0000_dut.v": original}
        ports = {"a": _bus_port("input", "a", 7), "y": _bus_port("output", "y", 7)}
        plan = apply_parameter_overrides(sources, "dut", {"WIDTH": 8}, ports)

        self.assertEqual(plan.renamed_source, "work/src/0000_dut.v")
        self.assertEqual(plan.renamed_path, "work/src/0000_dut.chipauto_impl.v")
        self.assertEqual(plan.impl_module, f"dut{IMPL_SUFFIX}")
        self.assertEqual(plan.impl_instance, IMPL_INSTANCE)
        self.assertEqual(plan.sources, ("work/src/0000_dut.chipauto_impl.v", plan.wrapper_path))
        self.assertEqual(plan.port_widths, {"a": 8, "y": 8})

        renamed = plan.generated[plan.renamed_path]
        self.assertIn("// module dut in line comment\r\n", renamed)
        self.assertIn("/* module dut in block comment */\r\n", renamed)
        self.assertIn('localparam MSG = "module dut";\r\n', renamed)
        self.assertIn("wire \\dut = 1'b0;\r\n", renamed)
        self.assertIn(f"(* keep *) module /* c */ dut{IMPL_SUFFIX} #(parameter WIDTH = 4) (", renamed)
        self.assertIn(f"endmodule : dut{IMPL_SUFFIX}\r\n", renamed)
        self.assertIn("module dut_helper(input a, output y);", renamed)

        wrapper = plan.generated[plan.wrapper_path]
        self.assertIn("module dut(input [7:0] a, output [7:0] y);", wrapper)
        self.assertIn(f"dut{IMPL_SUFFIX} #(", wrapper)
        self.assertIn(".WIDTH(8)", wrapper)
        self.assertIn(f") {IMPL_INSTANCE}(.a(a), .y(y));", wrapper)

    def test_multi_file_design_keeps_other_files_in_compile_order(self):
        sources = {
            "work/src/0000_sub.v": "module sub(input a, output y); assign y = a; endmodule\n",
            "work/src/0001_top.v": "macromodule top(input a, output y); sub u(a, y); endmodule\n",
            "work/src/0002_tail.v": "module tail(input x); endmodule\n",
        }
        ports = {"a": _scalar_port("input", "a"), "y": _scalar_port("output", "y")}
        plan = apply_parameter_overrides(sources, "top", {"W": 2}, ports)
        self.assertEqual(
            plan.sources,
            ("work/src/0000_sub.v", "work/src/0001_top.chipauto_impl.v", "work/src/0002_tail.v", plan.wrapper_path),
        )
        self.assertEqual(set(plan.generated), {"work/src/0001_top.chipauto_impl.v", plan.wrapper_path})

    def test_supports_zero_ports_inout_nonzero_lsb_and_one_bit_bus(self):
        sources = {"work/src/0000_top.v": "module top #(parameter W = 1) (); endmodule\n"}
        plan_empty = apply_parameter_overrides(sources, "top", {"W": 3}, {})
        self.assertIn("module top();", plan_empty.generated[plan_empty.wrapper_path])
        self.assertIn(f"{IMPL_INSTANCE}();", plan_empty.generated[plan_empty.wrapper_path])

        ports = {
            "bus": _bus_port("input", "bus", 5, 2),
            "single": _bus_port("output", "single", 0, 0),
            "pad": _scalar_port("inout", "pad"),
        }
        plan = apply_parameter_overrides(sources, "top", {"W": 4}, ports)
        wrapper = plan.generated[plan.wrapper_path]
        self.assertIn("module top(input [5:2] bus, output [0:0] single, inout pad);", wrapper)
        self.assertEqual(plan.port_widths, {"bus": 4, "single": 1, "pad": 1})

    def test_formats_integers_and_escapes_strings(self):
        sources = {"work/src/0000_top.v": "module top #(parameter A=0, B=0, C=\"\") (); endmodule\n"}
        plan = apply_parameter_overrides(
            sources, "top", {"A": -7, "B": 2**64, "C": '100% "hi" \\end'}, {},
        )
        wrapper = plan.generated[plan.wrapper_path]
        self.assertIn(".A(-7)", wrapper)
        self.assertIn(f".B({2**64})", wrapper)
        self.assertIn('.C("100% \\"hi\\" \\\\end")', wrapper)

    def test_refuses_unsound_sources_and_inputs(self):
        base = {"work/src/0000_top.v": "module top #(parameter W = 4) (input a, output y); assign y = a; endmodule\n"}
        ports = {"a": _scalar_port("input", "a"), "y": _scalar_port("output", "y")}

        bad_cases = {
            "invalid top": (base, "1bad", {"W": 1}, ports, None),
            "invalid param": (base, "top", {"bad-name": 1}, ports, None),
            "bool param": (base, "top", {"W": True}, ports, None),
            "float param": (base, "top", {"W": 1.5}, ports, None),
            "multiline string": (base, "top", {"W": "a\nb"}, ports, None),
            "non-ascii string": (base, "top", {"W": "µ"}, ports, None),
            "param collides with port": (base, "top", {"a": 1}, ports, None),
            "impl instance collision": (base, "top", {IMPL_INSTANCE: 1}, ports, None),
            "impl module collision": (
                {"work/src/0000_top.v": base["work/src/0000_top.v"] + f"module top{IMPL_SUFFIX}; endmodule\n"},
                "top", {"W": 8}, ports, None,
            ),
            "top missing": ({"work/src/0000_other.v": "module other; endmodule\n"}, "top", {"W": 8}, ports, None),
            "duplicate top across files": (
                {**base, "work/src/0001_dup.v": base["work/src/0000_top.v"]}, "top", {"W": 8}, ports, None,
            ),
            "duplicate top in one file": (
                {"work/src/0000_top.v": base["work/src/0000_top.v"] * 2}, "top", {"W": 8}, ports, None,
            ),
            "top under ifdef": (
                {"work/src/0000_top.v": "`ifdef X\n" + base["work/src/0000_top.v"] + "`endif\n"},
                "top", {"W": 8}, ports, None,
            ),
            "top under ifndef": (
                {"work/src/0000_top.v": "`ifndef GUARD\n" + base["work/src/0000_top.v"] + "`endif\n"},
                "top", {"W": 8}, ports, None,
            ),
            "top in include file": (
                {"work/src/0000_top.v": '`include "t.vh"\n'},
                "top", {"W": 8}, ports, {"work/inc/0000/t.vh": base["work/src/0000_top.v"]},
            ),
            "instantiated unparameterized": (
                {**base, "work/src/0001_use.v": "module use(input a, output y); top u(a, y); endmodule\n"},
                "top", {"W": 8}, ports, None,
            ),
            "instantiated parameterized": (
                {**base, "work/src/0001_use.v": "module use(input a, output y); top #(.W(2)) u(a, y); endmodule\n"},
                "top", {"W": 8}, ports, None,
            ),
            "instantiated array": (
                {**base, "work/src/0001_use.v": "module use(input a, output y); top u[1:0](a, y); endmodule\n"},
                "top", {"W": 8}, ports, None,
            ),
            "instantiated in include": (
                base, "top", {"W": 8}, ports, {"work/inc/0000/u.vh": "top u(a, y);\n"},
            ),
            "macro defines top": (
                {"work/src/0000_top.v": "`define DECL module top\n`DECL; endmodule\n"},
                "top", {"W": 8}, ports, None,
            ),
            "bind targeting top": (
                {**base, "work/src/0001_b.v": "bind top chk u();\n"},
                "top", {"W": 8}, ports, None,
            ),
            "extern module top": (
                {"work/src/0000_top.v": "extern module top;\n" + base["work/src/0000_top.v"]},
                "top", {"W": 8}, ports, None,
            ),
            "mismatched endmodule label": (
                {"work/src/0000_top.v": "module top #(parameter W=4) (input a, output y); endmodule : wrong\n"},
                "top", {"W": 8}, ports, None,
            ),
            "missing endmodule": (
                {"work/src/0000_top.v": "module top #(parameter W=4) (input a, output y);\n"},
                "top", {"W": 8}, ports, None,
            ),
            "nested module": (
                {"work/src/0000_top.v": "module top(input a, output y); module inner; endmodule endmodule\n"},
                "top", {"W": 8}, ports, None,
            ),
            "bad port direction": (base, "top", {"W": 8}, {"a": {"direction": "tri", "canonical_bits": ["a"]}}, None),
            "gapped bus port": (
                base, "top", {"W": 8}, {"a": {"direction": "input", "canonical_bits": ["a[0]", "a[2]"]}}, None,
            ),
            "duplicate bus bit": (
                base, "top", {"W": 8}, {"a": {"direction": "input", "canonical_bits": ["a[0]", "a[0]"]}}, None,
            ),
            "sibling path collision": (
                {**base, "work/src/0000_top.chipauto_impl.v": "module x; endmodule\n"},
                "top", {"W": 8}, ports, None,
            ),
        }
        for label, (sources, top, params, port_map, includes) in bad_cases.items():
            with self.subTest(label), self.assertRaises(EvidenceError):
                apply_parameter_overrides(sources, top, params, port_map, include_texts=includes)

    def test_parameter_override_problems(self):
        params = {"W": 8, "MSG": "hi"}
        widths = {"a": 8, "y": 8}
        good = "\n".join([
            "CHIPAUTO_PARAM OK W",
            "CHIPAUTO_PARAM OK MSG",
            "CHIPAUTO_PARAM_PORT OK a",
            "CHIPAUTO_PARAM_PORT OK y",
        ])
        self.assertEqual(parameter_override_problems(good, params, widths), [])
        self.assertEqual(parameter_override_problems(good + "\n" + good, params, widths), [])
        self.assertTrue(parameter_override_problems("", params, widths))
        self.assertIn(
            "parameter 'W' did not take the requested value in simulation",
            parameter_override_problems(good.replace("OK W", "MISMATCH W"), params, widths),
        )
        self.assertIn(
            "simulation reported no verification record for parameter 'MSG'",
            parameter_override_problems(good.replace("CHIPAUTO_PARAM OK MSG\n", ""), params, widths),
        )
        self.assertIn(
            "port 'y' width in simulation differed from elaborated width 8",
            parameter_override_problems(good.replace("PORT OK y", "PORT MISMATCH y"), params, widths),
        )
        self.assertIn(
            "simulation reported unexpected parameter mismatch for 'EXTRA'",
            parameter_override_problems(good + "\nCHIPAUTO_PARAM MISMATCH EXTRA", params, widths),
        )

    def test_write_parameter_overrides_writes_files_and_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            sources = {"work/src/0000_dut.v": "module dut #(parameter W = 4) (input a, output y); assign y = a; endmodule\n"}
            (stage / "work/src").mkdir(parents=True)
            (stage / "work/src/0000_dut.v").write_text(sources["work/src/0000_dut.v"], encoding="utf-8")
            ports = {"a": _scalar_port("input", "a"), "y": _scalar_port("output", "y")}
            plan, hashes = write_parameter_overrides(stage, sources, "dut", {"W": 8}, ports)
            self.assertEqual(set(hashes), set(plan.generated))
            for rel, digest in hashes.items():
                self.assertEqual(sha256_file(stage / rel), digest)


@unittest.skipUnless(IVERILOG and VVP, "iverilog and vvp are required for real simulation tests")
class IcarusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="chipauto params ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def compile_and_run(self, files: dict[str, str], compile_sources: list[str], toplevel: str,
                        include_dirs: list[str] = ()) -> tuple[subprocess.CompletedProcess, str]:
        for rel, text in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="")
        vvp_path = self.root / "sim.vvp"
        compile_cmd = [
            IVERILOG, "-g2012", "-s", toplevel, "-o", str(vvp_path),
            *(f"-I{self.root / inc}" for inc in include_dirs),
            *(str(self.root / src) for src in compile_sources),
        ]
        compiled = subprocess.run(compile_cmd, capture_output=True, text=True)
        if compiled.returncode != 0:
            return compiled, compiled.stdout + compiled.stderr
        ran = subprocess.run([VVP, "-n", str(vvp_path)], capture_output=True, text=True)
        return ran, ran.stdout + ran.stderr

    def run_plan(self, sources: dict[str, str], top: str, params: dict, ports: dict, tb: str,
                 extra_files: dict[str, str] | None = None, include_texts: dict[str, str] | None = None,
                 include_dirs: list[str] = ()) -> tuple[subprocess.CompletedProcess, str, list[str], dict[str, str]]:
        plan = apply_parameter_overrides(sources, top, params, ports, include_texts=include_texts)
        all_files = {**sources, **(extra_files or {}), **(include_texts or {}), **plan.generated, "tb.v": tb}
        before = {}
        for rel, text in sources.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="")
            before[rel] = sha256_file(path)
        proc, log = self.compile_and_run(all_files, [*plan.sources, "tb.v"], "tb", include_dirs=include_dirs)
        for rel, digest in before.items():
            self.assertEqual(sha256_file(self.root / rel), digest, f"original RTL changed: {rel}")
        problems = parameter_override_problems(log, plan.parameters, plan.port_widths)
        return proc, log, problems, before

    def test_ansi_header_body_localparam_include_and_multifile(self):
        inc = {"work/src/defs.vh": "`define DEFAULT_W 4\n"}
        sub = "module helper #(parameter W = 4) (input [W-1:0] a, output [W-1:0] y); assign y = ~a; endmodule\n"
        dut = (
            '`include "defs.vh"\n'
            "// module dut in comment\n"
            "module dut(\n"
            "  a, y, tag_ok\n"
            ");\n"
            "  parameter WIDTH = `DEFAULT_W;\n"
            "  parameter string NOTE = \"def\";\n"
            "  parameter integer OFFSET = 0;\n"
            "  parameter [64:0] BIG = 65'd1;\n"
            "  localparam LP = WIDTH + 1;\n"
            "  input [WIDTH-1:0] a;\n"
            "  output [WIDTH-1:0] y;\n"
            "  output tag_ok;\n"
            "  wire [WIDTH-1:0] inv;\n"
            "  helper #(.W(WIDTH)) u_h(.a(a), .y(inv));\n"
            "  assign y = inv + OFFSET[WIDTH-1:0];\n"
            "  assign tag_ok = (LP == 9) && (BIG === 65'd18446744073709551616);\n"
            "endmodule : dut\n"
        )
        tb = (
            "module tb;\n"
            "  reg [7:0] a = 8'hF0;\n"
            "  wire [7:0] y;\n"
            "  wire tag_ok;\n"
            "  dut u_dut(.a(a), .y(y), .tag_ok(tag_ok));\n"
            "  initial begin\n"
            "    #1;\n"
            '    $display("DATA y=%h tag_ok=%b", y, tag_ok);\n'
            "    $finish;\n"
            "  end\n"
            "endmodule\n"
        )
        ports = {
            "a": _bus_port("input", "a", 7),
            "y": _bus_port("output", "y", 7),
            "tag_ok": _scalar_port("output", "tag_ok"),
        }
        params = {"WIDTH": 8, "NOTE": '100% "ok" \\s', "OFFSET": -1, "BIG": 2**64}
        proc, log, problems, _ = self.run_plan(
            {"work/src/0000_sub.v": sub, "work/src/0001_dut.v": dut},
            "dut", params, ports, tb, include_texts=inc, include_dirs=["work/src"],
        )
        self.assertEqual(proc.returncode, 0, log)
        self.assertEqual(problems, [], log)
        self.assertIn("DATA y=0e tag_ok=1", log)

    def test_multiple_instances_inout_and_nonzero_lsb_bus(self):
        dut = (
            "module dut #(parameter HI = 3, parameter LO = 1) (\n"
            "  input [HI:LO] a, output [HI:LO] y, inout pin\n"
            ");\n"
            "  assign y = a;\n"
            "endmodule\n"
        )
        tb = (
            "module tb;\n"
            "  reg [5:2] a0 = 4'b1010, a1 = 4'b0101;\n"
            "  wire [5:2] y0, y1;\n"
            "  wire p0, p1;\n"
            "  dut u0(.a(a0), .y(y0), .pin(p0));\n"
            "  dut u1(.a(a1), .y(y1), .pin(p1));\n"
            "  initial begin #1; $display(\"OUT y0=%b y1=%b\", y0, y1); $finish; end\n"
            "endmodule\n"
        )
        ports = {"a": _bus_port("input", "a", 5, 2), "y": _bus_port("output", "y", 5, 2),
                 "pin": _scalar_port("inout", "pin")}
        proc, log, problems, _ = self.run_plan(
            {"work/src/0000_dut.v": dut}, "dut", {"HI": 5, "LO": 2}, ports, tb,
        )
        self.assertEqual(proc.returncode, 0, log)
        self.assertEqual(problems, [], log)
        self.assertIn("OUT y0=1010 y1=0101", log)

    def test_missing_parameter_and_localparam_fail_elaboration(self):
        dut = (
            "module dut #(parameter W = 4) (input [W-1:0] a, output [W-1:0] y);\n"
            "  localparam LP = 2;\n"
            "  assign y = a;\n"
            "endmodule\n"
        )
        tb = "module tb; reg [3:0] a; wire [3:0] y; dut u(.a(a), .y(y)); endmodule\n"
        ports = {"a": _bus_port("input", "a", 3), "y": _bus_port("output", "y", 3)}
        for name, msg in (("NOPE", "not found"), ("LP", "localparam")):
            with self.subTest(name):
                proc, log, _, _ = self.run_plan({"work/src/0000_dut.v": dut}, "dut", {name: 8}, ports, tb)
                self.assertNotEqual(proc.returncode, 0, log)
                self.assertIn(msg, log)

    def test_silent_truncation_and_internal_defparam_and_port_mismatch_are_caught(self):
        trunc_dut = "module dut #(parameter [2:0] SMALL = 0) (input a, output y); assign y = a; endmodule\n"
        tb1 = "module tb; dut u(.a(1'b0), .y()); initial begin #1; $finish; end endmodule\n"
        p1 = {"a": _scalar_port("input", "a"), "y": _scalar_port("output", "y")}
        proc, log, problems, _ = self.run_plan({"work/src/0000_dut.v": trunc_dut}, "dut", {"SMALL": 9}, p1, tb1)
        self.assertEqual(proc.returncode, 0, log)
        self.assertIn("parameter 'SMALL' did not take the requested value in simulation", problems)

        defparam_dut = (
            "module dut #(parameter W = 4) (input [W-1:0] a, output [W-1:0] y);\n"
            "  defparam W = 3;\n"
            "  assign y = a;\n"
            "endmodule\n"
        )
        tb2 = "module tb; reg [7:0] a; wire [7:0] y; dut u(.a(a), .y(y)); initial begin #1; $finish; end endmodule\n"
        p2 = {"a": _bus_port("input", "a", 7), "y": _bus_port("output", "y", 7)}
        proc, log, problems, _ = self.run_plan({"work/src/0000_dut.v": defparam_dut}, "dut", {"W": 8}, p2, tb2)
        self.assertEqual(proc.returncode, 0, log)
        self.assertIn("parameter 'W' did not take the requested value in simulation", problems)
        self.assertIn("port 'a' width in simulation differed from elaborated width 8", problems)

        mismatch_dut = "module dut #(parameter W = 4) (input [W-1:0] a, output [W-1:0] y); assign y = a; endmodule\n"
        p3 = {"a": _bus_port("input", "a", 3), "y": _bus_port("output", "y", 3)}
        proc, log, problems, _ = self.run_plan({"work/src/0000_dut.v": mismatch_dut}, "dut", {"W": 8}, p3, tb2)
        self.assertEqual(proc.returncode, 0, log)
        self.assertEqual(problems, [
            "port 'a' width in simulation differed from elaborated width 4",
            "port 'y' width in simulation differed from elaborated width 4",
        ])

    def test_uninstantiated_top_is_caught(self):
        dut = "module dut #(parameter W = 4) (input [W-1:0] a, output [W-1:0] y); assign y = a; endmodule\n"
        tb = "module tb; initial $finish; endmodule\n"
        ports = {"a": _bus_port("input", "a", 7), "y": _bus_port("output", "y", 7)}
        proc, log, problems, _ = self.run_plan({"work/src/0000_dut.v": dut}, "dut", {"W": 8}, ports, tb)
        self.assertEqual(proc.returncode, 0, log)
        self.assertIn("simulation reported no verification record for parameter 'W'", problems)

    def test_zero_port_module_runs_and_checks_parameter(self):
        dut = "module dut #(parameter W = 1) (); endmodule\n"
        tb = "module tb; dut u(); initial begin #1; $finish; end endmodule\n"
        proc, log, problems, _ = self.run_plan({"work/src/0000_dut.v": dut}, "dut", {"W": 5}, {}, tb)
        self.assertEqual(proc.returncode, 0, log)
        self.assertEqual(problems, [], log)


if __name__ == "__main__":
    unittest.main()

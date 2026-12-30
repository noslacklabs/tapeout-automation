"""The larger example projects: their tests pass on the RTL, and catch every planted bug.

Needs Icarus Verilog (CHIPAUTO_TEST_IVERILOG_BIN as for the other simulator tests, or on the PATH).
"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from chipauto.targets.librelane.project import load_project

HERE = Path(__file__).resolve()
ROOT = next((d for d in (HERE.parent, HERE.parents[min(3, len(HERE.parents) - 1)] / "projects") if (d / "uart-fifo").is_dir()), None)
BIN = os.environ.get("CHIPAUTO_TEST_IVERILOG_BIN")
IVERILOG, VVP = (str(Path(BIN) / t) if BIN else shutil.which(t) for t in ("iverilog", "vvp"))
CASES = 10                                    # expected_passes in every chip-*.toml

# project: (testbench, [(file, text, replacement), ...]); each replacement is one bug
PLANTED = {'uart-fifo':('uart_fifo_tb',[
 ('uart_tx.v',"txd   <= shift[0]","txd   <= shift[8]"),('uart_tx.v',"left  <= 4'd10","left  <= 4'd9"),
 ('uart_tx.v',"timer <= clks_per_bit - 12'd1;\n            end","timer <= clks_per_bit;\n            end"),('uart_tx.v',"{1'b1, data}","{1'b0, data}"),
 ('uart_rx.v',"{1'b0, clks_per_bit[11:1]} - 12'd1","12'd0"),('uart_rx.v',"state <= line ? IDLE : BITS","state <= BITS"),
 ('uart_rx.v',"else if (line) begin","else if (1'b1) begin"),('uart_rx.v',"default: if (line) state","default: state"),
 ('uart_rx.v',"{line, data[7:1]}","{data[6:0], line}"),('uart_rx.v',"count != 4'd8","count != 4'd7"),
 ('sync_fifo.v',"push && !full) mem","push) mem"),('sync_fifo.v',"if (push && !full)  wptr","if (push)  wptr"),('sync_fifo.v',"(wptr[ADDR] != rptr[ADDR]) && ",""),
 ('uart_fifo.v',"(rx_done && rx_full)","(rx_done && 1'b0)"),('uart_fifo.v',"(rx_overrun && !clear_errors)","rx_overrun"),('uart_fifo.v',"rx_bad || (rx_frame_error && !clear_errors)","rx_bad"),
 ('uart_fifo.v',".pop(tx_take)",".pop(1'b1)"),('uart_rx.v',"sync <= {sync[0], rxd}","sync <= {sync[0], sync[0]}")]),
'spi-regs':('spi_regs_tb',[
 ('spi_regs.v',"miso      <= out_shift[7]","miso      <= out_shift[0]"),('spi_regs.v',"address + 4'd1","address"),
 ('spi_regs.v',"if (writing && !address[3])","if (writing)"),('spi_regs.v',"writing <= byte_in[7]","writing <= 1'b1"),
 ('spi_regs.v',"(bits == 3'd7)","(bits == 3'd6)"),('spi_regs.v',"8'h5a","8'h5b"),('spi_regs.v',"pwm_count < regs[1]","pwm_count <= regs[1]"),
 ('spi_regs.v',"wire selected = !cs_s[1]","wire selected = 1'b1"),('spi_regs.v',"bits <= 3'd0; have_address <= 1'b0; writing <= 1'b0; out","have_address <= 1'b0; writing <= 1'b0; out"),
 ('spi_regs.v',"bits <= 3'd0; have_address <= 1'b0; writing <= 1'b0; out","bits <= 3'd0; writing <= 1'b0; out"),
 ('spi_regs.v',"assign gpo = regs[0]","assign gpo = regs[1]"),('spi_regs.v',"next_address == 4'd8","next_address == 4'd10"),
 ('spi_regs.v',"rise = selected &&  sclk_s[1] && !sclk_s[2]","rise = selected && !sclk_s[1] &&  sclk_s[2]"),
 ('spi_regs.v',"regs[i] <= 8'h00","regs[i] <= regs[i]"),('spi_regs.v',"miso_oe   <= selected","miso_oe   <= 1'b1"),('spi_regs.v',"out_shift <= 8'h00; miso <= 1'b0;\n            end\n            if (rise)","out_shift <= 8'h00;\n            end\n            if (rise)")])}


def simulate(project, testbench, work, change=None):
    """Build the project with an optional planted bug; return the numbers of PASS and FAIL lines."""
    sources = []
    for path in sorted((ROOT / project / "rtl").glob("*.v")):
        text = path.read_text(encoding="utf-8")
        if change and change[0] == path.name:
            if change[1] not in text:
                raise AssertionError(f"{path.name} no longer contains {change[1]!r}")
            text = text.replace(change[1], change[2], 1)
        copy = work / path.name
        copy.write_text(text, encoding="utf-8")
        sources.append(str(copy))
    image = str(work / "sim.vvp")
    bench = str(ROOT / project / "tb" / f"{testbench}.v")
    subprocess.run([IVERILOG, "-g2005", "-o", image, *sources, bench], check=True, capture_output=True)
    try:
        out = subprocess.run([VVP, "-n", image], capture_output=True, text=True, timeout=30).stdout
    except subprocess.TimeoutExpired:
        return 0, 0                           # a hang is not a pass
    return len(re.findall("^PASS:", out, re.M)), len(re.findall("^FAIL:", out, re.M))


@unittest.skipIf(ROOT is None, "example projects not found")
class ProjectFileTest(unittest.TestCase):
    def test_every_process_has_a_project_file_that_loads(self):
        for name in PLANTED:
            for pdk in ("ihp-sg13g2", "sky130A", "gf180mcuD"):
                with self.subTest(project=name, pdk=pdk):
                    project = load_project(ROOT / name / f"chip-{pdk}.toml")
                    self.assertEqual((project.pdk, [t.expected_passes for t in project.rtl_tests]), (pdk, [CASES]))


@unittest.skipIf(ROOT is None or not IVERILOG or not VVP, "example projects or Icarus Verilog not found")
class ExampleTest(unittest.TestCase):
    def test_examples_pass(self):
        for project, (testbench, _) in PLANTED.items():
            with self.subTest(project), tempfile.TemporaryDirectory() as work:
                self.assertEqual(simulate(project, testbench, Path(work)), (CASES, 0))

    def test_planted_bugs_are_caught(self):
        def run(job):
            with tempfile.TemporaryDirectory() as work:
                return job, simulate(job[0], job[1], Path(work), job[2])
        jobs = [(p, tb, change) for p, (tb, changes) in PLANTED.items() for change in changes]
        with ThreadPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
            for job, (passed, _) in pool.map(run, jobs):
                with self.subTest(project=job[0], bug=f"{job[2][0]}: {job[2][2]!r}"):
                    self.assertLess(passed, CASES)


if __name__ == "__main__":
    unittest.main()

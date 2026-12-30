"""``chipauto init``: start a project for a target, from a template or from existing RTL.

From RTL, Yosys reads the top module's ports; ChipAuto picks the clock and reset by name
(or by ``--clock``/``--reset``), writes I/O constraints for every other port and, for SCL,
a pad map that follows the profile's qualified slots. Every guess is listed as a manual
item in ``chip.toml``, so it shows in each build report until someone reviews it.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Sequence

from chipauto.targets import LIBRELANE, SCL_C1D
from chipauto.targets.librelane.pdks import PROCESSES

CLOCK_NAMES = ("clk", "clock", "clk_i", "i_clk", "clk_in", "sys_clk")
RESET_NAMES = ("rst_n", "rstn", "nrst", "reset_n", "resetn", "rst", "reset", "rst_i", "i_rst", "rst_ni", "i_rst_n")
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")


class ScaffoldError(ValueError):
    pass


@dataclass(frozen=True)
class Port:
    name: str
    direction: str  # input | output | inout
    width: int


def read_ports(sources: Sequence[Path], top: str, yosys: str, defines: Sequence[str] = ()) -> list[Port]:
    """The top module's ports, in declaration order, as Yosys elaborates them."""
    with tempfile.TemporaryDirectory(prefix="chipauto-init-") as tmp:
        out = Path(tmp) / "ports.json"
        defs = " ".join(f"-D{d}" for d in defines)
        reads = "; ".join(f"read_verilog -sv {defs} {json.dumps(str(s))}" for s in sources)
        script = f"{reads}; hierarchy -check -top {top}; proc; write_json {json.dumps(str(out))}"
        done = subprocess.run([yosys, "-q", "-p", script], capture_output=True, text=True)
        if done.returncode != 0 or not out.is_file():
            tail = (done.stderr or done.stdout).strip().splitlines()[-5:]
            raise ScaffoldError("Yosys could not read the top module: " + " | ".join(tail))
        module = json.loads(out.read_text())["modules"].get(top)
    if module is None:
        raise ScaffoldError(f"top module {top!r} not found")
    return [Port(n, p["direction"], len(p["bits"])) for n, p in module["ports"].items()]


def _pick(ports: list[Port], given: str | None, names: Sequence[str], role: str) -> Port:
    inputs = {p.name: p for p in ports if p.direction == "input"}
    if given:
        if given not in inputs:
            raise ScaffoldError(f"--{role} {given!r} is not an input of the top module")
        port = inputs[given]
    else:
        hits = [inputs[n] for n in names if n in inputs] or \
               [p for p in inputs.values() if any(p.name.lower() == n for n in names)]
        if not hits:
            raise ScaffoldError(f"no {role} port found by name; pass --{role} PORT")
        port = hits[0]
    if port.width != 1:
        raise ScaffoldError(f"{role} port {port.name!r} is {port.width} bits wide; it must be one bit")
    return port


def _active_low(name: str) -> bool:
    n = name.lower()
    return n.endswith(("_n", "n", "_ni", "_b")) and not n.endswith("in") or n.startswith("n")


@dataclass(frozen=True)
class Design:
    name: str
    top: str
    clock: str
    reset: str
    reset_active: str
    inputs: tuple[Port, ...]   # without the clock, with the reset
    outputs: tuple[Port, ...]
    guesses: tuple[str, ...]


def classify(name: str, top: str, ports: list[Port], clock: str | None, reset: str | None,
             reset_active: str | None) -> Design:
    bad = [p.name for p in ports if p.direction == "inout"]
    if bad:
        raise ScaffoldError(f"bidirectional ports are not supported by any target yet: {', '.join(bad)}")
    clk = _pick(ports, clock, CLOCK_NAMES, "clock")
    rst = _pick([p for p in ports if p.name != clk.name], reset, RESET_NAMES, "reset")
    guesses = []
    if not clock:
        guesses.append(f"Clock port {clk.name} was chosen by its name.")
    active = reset_active or ("low" if _active_low(rst.name) else "high")
    if not reset:
        guesses.append(f"Reset port {rst.name} was chosen by its name.")
    if not reset_active:
        guesses.append(f"Reset {rst.name} is taken as active {active} from its name.")
    guesses.append(f"Reset {rst.name} is declared synchronous; check the RTL.")
    outputs = tuple(p for p in ports if p.direction == "output")
    if not outputs:
        raise ScaffoldError("the top module has no outputs")
    inputs = tuple(p for p in ports if p.direction == "input" and p.name != clk.name)
    return Design(name, top, clk.name, rst.name, active, inputs, outputs, tuple(guesses))


def _f(value: float) -> str:
    """A TOML float that always has a decimal point."""
    text = f"{value:.6g}"
    return text if any(c in text for c in ".e") else text + ".0"


def _q(text: str) -> str:
    return json.dumps(text)


def _check_target_dir(directory: Path, force: bool) -> None:
    if directory.exists() and any(directory.iterdir()) and not force:
        raise ScaffoldError(f"{directory} is not empty; pass --force to write into it")


# ---------------------------------------------------------------- templates

TEMPLATE_RTL = """// Starter design written by `chipauto init`: a counter with enable and a wrap flag.
// Replace it with your own RTL and update chip.toml (ports, clock, reset, tests).
module {top} (
    input  wire       {clock},
    input  wire       rst_n,
    input  wire       en,
    output reg  [3:0] count,
    output wire       wrap
);
    always @(posedge {clock}) begin
        if (!rst_n) count <= 4'd0;
        else if (en) count <= count + 4'd1;
    end
    assign wrap = en & (&count);
endmodule
"""

TEMPLATE_TB = """// Self-checking test for the starter design. Prints one "PASS:" or "FAIL:" line per case;
// ChipAuto compares the PASS count with verification.rtl_tests.expected_passes. Outputs are
// sampled half a cycle after the edge so the test also holds on the routed netlist with delays.
`timescale 1ns/1ps
module {top}_tb;
    reg {clock} = 1'b0, rst_n = 1'b0, en = 1'b0;
    wire [3:0] count;
    wire wrap;
    integer i;
    {top} dut (.{clock}({clock}), .rst_n(rst_n), .en(en), .count(count), .wrap(wrap));
    always #{half} {clock} = ~{clock};
    task step; begin @(posedge {clock}); @(negedge {clock}); end endtask
    task check(input ok, input [8*24-1:0] name); begin
        if (ok) $display("PASS: %0s", name); else $display("FAIL: %0s (count=%0d wrap=%b)", name, count, wrap);
    end endtask
    initial begin
        step; step;
        check(count == 4'd0, "synchronous reset");
        rst_n = 1'b1; step; step;
        check(count == 4'd0, "hold when disabled");
        en = 1'b1;
        for (i = 0; i < 5; i = i + 1) step;
        check(count == 4'd5, "counts when enabled");
        for (i = 5; i < 15; i = i + 1) step;
        check(count == 4'd15 && wrap == 1'b1, "wrap flag at 15");
        $finish;
    end
endmodule
"""


def template_design(name: str, top: str, clock: str) -> Design:
    return Design(name, top, clock, "rst_n", "low",
                  (Port("rst_n", "input", 1), Port("en", "input", 1)),
                  (Port("count", "output", 4), Port("wrap", "output", 1)), ())


def starter_testbench(d: Design, period_ns: float) -> str:
    """A testbench for imported RTL that checks only that every output is known after reset."""
    decl = [f"    reg {d.clock} = 1'b0;"]
    for p in d.inputs:
        start = ("1'b1" if d.reset_active == "high" else "1'b0") if p.name == d.reset else "0"
        rng = f"[{p.width - 1}:0] " if p.width > 1 else ""
        decl.append(f"    reg {rng}{p.name} = {start};")
    for p in d.outputs:
        decl.append(f"    wire {f'[{p.width - 1}:0] ' if p.width > 1 else ''}{p.name};")
    conns = ", ".join(f".{n}({n})" for n in [d.clock, *(p.name for p in d.inputs), *(p.name for p in d.outputs)])
    release = f"{d.reset} = {'1' if d.reset_active == 'low' else '0'};"
    checks = "\n".join(f'        if (^{p.name} !== 1\'bx) $display("PASS: {p.name} known after reset"); '
                       f'else $display("FAIL: {p.name} is X after reset");' for p in d.outputs)
    return f"""// Starter testbench written by `chipauto init` for imported RTL. It only checks that every
// output is known (not X) after reset; add real checks that print one "PASS:"/"FAIL:" line each
// and update verification.rtl_tests.expected_passes in chip.toml.
`timescale 1ns/1ps
module {d.top}_tb;
{chr(10).join(decl)}
    {d.top} dut ({conns});
    always #{period_ns / 2:g} {d.clock} = ~{d.clock};
    initial begin
        repeat (4) @(posedge {d.clock});
        @(negedge {d.clock}) {release}
        repeat (8) @(posedge {d.clock});
        @(negedge {d.clock});
{checks}
        $finish;
    end
endmodule
"""


# ---------------------------------------------------------------- LibreLane

def librelane_toml(d: Design, sources: Sequence[str], period_ns: float, tests: str | None, pdk: str,
                   die_um: float | None) -> str:
    if pdk not in PROCESSES:
        raise ScaffoldError(f"unknown open PDK {pdk!r}; use {', '.join(PROCESSES)}")
    load = PROCESSES[pdk].load_pf
    io_in = ",\n".join(f"    {{ port = {_q(p.name)},{f' width = {p.width},' if p.width > 1 else ''} min_ns = {_f(period_ns * 0.05)}, max_ns = {_f(period_ns * 0.2)} }}"
                       for p in d.inputs)
    io_out = ",\n".join(f"    {{ port = {_q(p.name)},{f' width = {p.width},' if p.width > 1 else ''} min_ns = {_f(period_ns * 0.05)}, max_ns = {_f(period_ns * 0.2)}, load_pf = {load:g} }}"
                        for p in d.outputs)
    floor = f"die_um = [{die_um}, {die_um}]" if die_um else "core_utilization_pct = 40.0"
    manual = [*d.guesses, f"I/O delays (5% to 20% of the {period_ns:g} ns period) and {load * 1000:g} fF output loads are "
              "placeholders written by chipauto init; set them from the real interface."]
    lines = [
        "# Written by `chipauto init`. Check every value marked as a placeholder or listed under manual_items.",
        "schema_version = 1", "",
        "[project]", f"name = {_q(d.name)}", f"top = {_q(d.top)}",
        "sources = [" + ", ".join(_q(s) for s in sources) + "]", "",
        "[technology]", 'id = "librelane"', f"pdk = {_q(pdk)}", 'mode = "development"', "",
        "[clock]", f"port = {_q(d.clock)}", f"period_ns = {_f(period_ns)}", "transition_ns = 0.15", "uncertainty_ns = 0.25", "",
        "[reset]", f"port = {_q(d.reset)}", 'kind = "synchronous"', f"active = {_q(d.reset_active)}", "",
        "[io]", "input_transition_ns = 0.2", "inputs = [", io_in, "]", "outputs = [", io_out, "]", "",
        "[floorplan]", floor, "target_density_pct = 50.0", "",
        "[verification]",
    ]
    if tests:
        lines.append(tests)
    lines += ["manual_items = [", *(f"    {_q(m)}," for m in manual), "]", "",
              "[build]", 'root = "builds"', "timeout_seconds = 3600.0", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- SCL C1D

# Which qualified input pad a role prefers; slots, drivers and directions come from the profile.
SCL_ROLE_CELLS = {"clock": "IPAD30", "reset": "IPAD3D", "input": "IPAD2D"}
SCL_UNUSED_POLICY = "shipped-input-pad-open"


def _bits(port: Port) -> list[str]:
    return [port.name] if port.width == 1 else [f"{port.name}[{i}]" for i in range(port.width)]


def scl_pad_map(d: Design, profile) -> tuple[dict[int, tuple[str, str, str]], list[int]]:
    """Assign every port bit to a qualified slot: {slot: (port_bit, pad_cell, driver)}, unused slots."""
    cells = profile.pad_cells
    free_in: dict[str, list[int]] = {n: list(c.qualified_slots) for n, c in cells.items() if c.direction == "input"}
    free_out: dict[str, list[int]] = {n: list(c.qualified_slots) for n, c in cells.items() if c.direction == "output"}
    taken: set[int] = set()
    plan: dict[int, tuple[str, str, str]] = {}

    def take(pool: dict[str, list[int]], prefer: str | None, bit: str, driver_of) -> None:
        order = ([prefer] if prefer in pool else []) + [n for n in pool if n != prefer]
        for cell in order:
            slots = [s for s in pool[cell] if s not in taken]
            if slots:
                taken.add(slots[0])
                plan[slots[0]] = (bit, cell, driver_of(cell))
                return
        kind = "output" if pool is free_out else "input"
        raise ScaffoldError(f"no qualified {kind} pad slot left for {bit}; the SCL frame has "
                            f"{sum(len(v) for v in free_in.values())} input and {sum(len(v) for v in free_out.values())} output slots")

    take(free_in, SCL_ROLE_CELLS["clock"], d.clock, lambda c: "none")
    take(free_in, SCL_ROLE_CELLS["reset"], d.reset, lambda c: "none")
    for port in d.inputs:
        for bit in _bits(port):
            if bit != d.reset:
                take(free_in, SCL_ROLE_CELLS["input"], bit, lambda c: "none")
    for port in d.outputs:
        for bit in _bits(port):
            take(free_out, None, bit, lambda c: cells[c].drivers[0])
    unused = [s.slot for s in profile.signal_slots if s.slot not in taken]
    return plan, unused


def scl_files(d: Design, sources: Sequence[str], period_ns: float, tests: str | None, profile) -> tuple[str, str]:
    plan, unused = scl_pad_map(d, profile)
    in_bits = [b for p in d.inputs for b in _bits(p)]
    out_bits = [b for p in d.outputs for b in _bits(p)]
    manual = [*d.guesses,
              f"I/O delays of 0 ns and 30 pF output loads are placeholders written by chipauto init; set them from the board.",
              "Pad slots were assigned by chipauto init from the profile's qualified slots; check them against the package and board."]
    chip = [
        "# Written by `chipauto init` for the SCL C1D 2x2 mm frame. Check placeholders and manual_items.",
        "schema_version = 1", "",
        "[project]", f"name = {_q(d.name)}", f"top = {_q(d.top)}",
        "sources = [" + ", ".join(_q(s) for s in sources) + "]", "",
        "[technology]", 'id = "scl_c1d"', f"frame = {_q(profile.frame)}", f"profile_version = {_q(profile.profile_version)}",
        'top_cell = "OS0000"', 'mode = "development"', "development_identifiers = true", "",
        "[clock]", f"port = {_q(d.clock)}", f"period_ns = {_f(period_ns)}", f"waveform_ns = [0.0, {_f(period_ns / 2)}]",
        "transition_ns = 2.5", "uncertainty_ns = 0.0", "",
        "[reset]", f"port = {_q(d.reset)}", 'kind = "synchronous"', f"active = {_q(d.reset_active)}", "",
        "[io]", 'corners = ["min", "typ", "max"]', "inputs = [",
        ",\n".join(f"    {{ port = {_q(b)}, min_ns = 0.0, max_ns = 0.0 }}" for b in in_bits), "]",
        "outputs = [", ",\n".join(f"    {{ port = {_q(b)}, min_ns = 0.0, max_ns = 0.0, load_pf = 30.0 }}" for b in out_bits), "]", "",
        "[pads]", 'mapping = "pads.toml"', "",
        "[physical]", "route_attempts = 6", 'density = "uniform"', "slew_margin = 10.0", "cap_margin = 5.0",
        "clock_buffer_distance_um = 200.0", "detailed_route_iterations = 40", "buffer_inputs = true",
        "synthesis_timeout_seconds = 900.0", "pnr_timeout_seconds = 3600.0", "",
        "[build]", 'root = "builds"', "seed = 42", "threads = 4", "timeout_seconds = 120", "",
        "[verification]", "required_checks = []",
    ]
    if tests:
        chip.append(tests)
    chip += ["manual_items = [", *(f"    {_q(m)}," for m in manual), "]", ""]
    pads = ["# Written by `chipauto init`; slots follow the profile's qualified slots.", "schema_version = 1",
            f"frame = {_q(profile.frame)}", f"profile_version = {_q(profile.profile_version)}", ""]
    for slot in sorted([*plan, *unused]):
        pads.append("[[slot]]")
        pads.append(f"slot = {slot}")
        if slot in plan:
            bit, cell, driver = plan[slot]
            pads += [f"port = {_q(bit)}", f"pad_cell = {_q(cell)}", f"driver = {_q(driver)}"]
        else:
            pads.append(f"unused = {_q(SCL_UNUSED_POLICY)}")
        pads.append("")
    return "\n".join(chip), "\n".join(pads)


# ---------------------------------------------------------------- entry point

def init_project(directory: Path, target: str, name: str | None = None, top: str | None = None,
                 rtl: Sequence[Path] = (), clock: str | None = None, reset: str | None = None,
                 reset_active: str | None = None, period_ns: float | None = None, pdk: str = "ihp-sg13g2",
                 yosys: str | None = None, force: bool = False) -> list[Path]:
    """Write the project and return the files written."""
    if target not in (LIBRELANE, SCL_C1D):
        raise ScaffoldError(f"--target must be {LIBRELANE} or {SCL_C1D}")
    directory = Path(directory).absolute()
    name = name or directory.name.lower()
    if not _NAME.fullmatch(name):
        raise ScaffoldError(f"project name {name!r}: use lower-case letters, digits, '-' and '_'")
    if target == SCL_C1D:  # before anything is written
        from chipauto.targets.scl_c1d.profile import ProfileError, load_profile
        try:
            profile = load_profile()
        except ProfileError as error:
            raise ScaffoldError(str(error)) from error
    if target == LIBRELANE and pdk not in PROCESSES:
        raise ScaffoldError(f"unknown open PDK {pdk!r}; use {', '.join(PROCESSES)}")
    _check_target_dir(directory, force)
    period = period_ns or (20.0 if target == LIBRELANE else 100.0)
    written: list[Path] = []

    def write(rel: str, text: str) -> None:
        path = directory / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written.append(path)

    tests = None
    if rtl:
        if not top:
            raise ScaffoldError("--top is required with --rtl")
        tool = yosys or shutil.which("yosys")
        if not tool:
            raise ScaffoldError("Yosys is needed to read the RTL ports: put it on PATH or pass --yosys")
        files = [Path(f).absolute() for f in rtl]
        for f in files:
            if not f.is_file():
                raise ScaffoldError(f"RTL file not found: {f}")
        design = classify(name, top, read_ports(files, top, tool), clock, reset, reset_active)
        design = Design(design.name, design.top, design.clock, design.reset, design.reset_active, design.inputs,
                        design.outputs, (*design.guesses, "The starter testbench only checks that outputs are known "
                                         "after reset; add real checks."))
        write(f"tb/{top}_tb.v", starter_testbench(design, period))
        tests = (f'rtl_tests = [{{ testbench = "tb/{top}_tb.v", expected_passes = {len(design.outputs)}, '
                 f'instance = "{top}_tb.dut" }}]')
        sources = []
        for f in files:
            rel = f"rtl/{f.name}"
            if rel in sources:
                raise ScaffoldError(f"two RTL files are named {f.name}")
            directory.joinpath("rtl").mkdir(parents=True, exist_ok=True)
            if f.resolve() != (directory / rel).resolve():
                shutil.copyfile(f, directory / rel)
            written.append(directory / rel)
            sources.append(rel)
    else:
        top = top or re.sub(r"\W", "_", name)
        clk = clock or "clk"
        design = template_design(name, top, clk)
        sources = [f"rtl/{top}.v"]
        write(sources[0], TEMPLATE_RTL.format(top=top, clock=clk))
        write(f"tb/{top}_tb.v", TEMPLATE_TB.format(top=top, clock=clk, half=f"{period / 2:g}"))
        tests = f'rtl_tests = [{{ testbench = "tb/{top}_tb.v", expected_passes = 4, instance = "{top}_tb.dut" }}]'

    if target == LIBRELANE:
        write("chip.toml", librelane_toml(design, sources, period, tests, pdk, None if rtl else 120.0))
    else:
        chip, pads = scl_files(design, sources, period, tests, profile)
        write("chip.toml", chip)
        write("pads.toml", pads)
    write(".gitignore", "builds/\n")
    return written

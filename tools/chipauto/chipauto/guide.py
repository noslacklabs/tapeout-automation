"""The guided flow: describe a chip, answer a few questions, get a buildable project.

Any agent can drive it, through ``chipauto mcp`` (tools ``spec_questions``, ``check_spec``, ``create_project``)
or the CLI (``chipauto spec questions|check|create --json``):

1. ask the person the questions from :func:`questions` (what it does, pins, clock, reset, target, size,
   and the behaviours the tests must prove);
2. write the answers as a spec file (``spec.toml``, format ``chipauto.spec/1``) and check it;
3. create the project: ``chip.toml`` (and ``pads.toml`` for SCL) derived from the spec, an RTL skeleton with
   the exact ports, and a testbench skeleton with one ``PASS:`` line per behaviour;
4. the agent writes the RTL and the checks, builds, reads the report and fixes, as for any project.

The project is a *draft* while ``.chipauto-draft`` exists: ``chipauto mcp`` then lets the agent write
``rtl/`` and ``tb/`` in place. The spec itself (ports, clock, reset, target, behaviours) changes only by
editing ``spec.toml`` and creating the project again, so the agent cannot quietly weaken what was asked.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import tomllib
from typing import Any

from chipauto.scaffold import Design, Port, ScaffoldError, _check_target_dir, _q, librelane_toml, scl_files, scl_pad_map
from chipauto.targets import LIBRELANE, SCL_C1D

FORMAT = "chipauto.spec/1"
DRAFT = ".chipauto-draft"
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
VERILOG_KEYWORDS = {
    "always", "and", "assign", "begin", "buf", "case", "default", "else", "end", "endcase", "endmodule",
    "for", "function", "if", "initial", "inout", "input", "integer", "module", "nand", "negedge", "nor", "not",
    "or", "output", "parameter", "posedge", "reg", "task", "wire", "xor", "logic", "bit", "byte", "int",
}
TARGETS = {
    LIBRELANE: {"label": "an open PDK through LibreLane (anyone can build it): IHP SG13G2 130 nm (ihp-sg13g2, the default), "
                         "SkyWater 130 nm (sky130A) or GlobalFoundries 180 nm (gf180mcuD); pass it as pdk when creating the project",
                "default_period_ns": 20.0, "period_ns": [2.0, 1000.0], "pins": None},
    SCL_C1D: {"label": "SCL 1.2 um C1D on the 2x2 mm frame (needs the SCL kit on the build machine)",
              "default_period_ns": 100.0, "period_ns": [20.0, 10000.0], "pins": "from the pad frame"},
}


class SpecError(ValueError):
    pass


def scl_pin_budget() -> dict:
    """Signal pads on the SCL frame (clock and reset each take one input pad)."""
    from chipauto.targets.scl_c1d.profile import load_profile
    cells = load_profile().pad_cells
    return {"input_bits": sum(len(c.qualified_slots) for c in cells.values() if c.direction == "input"),
            "output_bits": sum(len(c.qualified_slots) for c in cells.values() if c.direction == "output")}


def questions(target: str | None = None) -> dict:
    """What to ask the person, in order, with why each matters and the limits of each target."""
    limits = {LIBRELANE: {"pins": "no fixed limit in ChipAuto (a shuttle such as Tiny Tapeout sets its own)",
                          "clock_period_ns": TARGETS[LIBRELANE]["period_ns"]},
              SCL_C1D: {"pins": None, "clock_period_ns": TARGETS[SCL_C1D]["period_ns"]}}
    try:
        budget = scl_pin_budget()
        limits[SCL_C1D]["pins"] = (f"at most {budget['input_bits']} input bits including clock and reset, "
                                   f"and {budget['output_bits']} output bits")
    except Exception:  # the SCL profile is private, so most machines do not have it
        limits[SCL_C1D]["pins"] = "set by the pad frame profile"
    if target is not None and target not in TARGETS:
        raise SpecError(f"unknown target {target!r}; use {LIBRELANE} or {SCL_C1D}")
    asked = [
        {"id": "summary", "ask": "What should the chip do? One or two sentences.",
         "why": "It goes in the spec and the RTL header, and every later answer is checked against it."},
        {"id": "target", "ask": "Which technology: an open PDK (librelane; IHP SG13G2, sky130A or gf180mcuD) or SCL C1D (scl_c1d)?",
         "choices": {k: v["label"] for k, v in TARGETS.items()}, "default": LIBRELANE,
         "why": "It sets the pad budget, the clock range and which tools build it."},
        {"id": "inputs", "ask": "Which inputs does it need besides clock and reset? Name, width in bits and meaning for each.",
         "why": "These become the top module's ports and the timing constraints."},
        {"id": "outputs", "ask": "Which outputs? Name, width in bits and meaning for each.",
         "why": "At least one output is needed, and the tests check them."},
        {"id": "clock", "ask": "Clock port name and frequency (or period)?", "default": "clk, 50 MHz (20 ns) on librelane",
         "why": "Timing signoff is checked against this period at every corner."},
        {"id": "reset", "ask": "Reset port name, and is it active low or high? (Reset is synchronous.)",
         "default": "rst_n, active low", "why": "The tests and the timing constraints need it."},
        {"id": "behaviour", "ask": "List the behaviours the tests must prove, one short sentence each, "
         "for example 'after reset all outputs are 0'.",
         "why": "Each becomes one PASS line the testbench must print; the build fails if any is missing."},
        {"id": "size", "ask": "Any area limit (die side in micrometres)? If not, ChipAuto sizes it.",
         "default": "no limit", "why": "Too small a die stops the flow; too large wastes area."},
        {"id": "name", "ask": "A short project name (lower case) and the top module name?",
         "default": "derived from the summary", "why": "They name the folder, the files and the module."},
    ]
    return {
        "format": FORMAT,
        "steps": [
            "Ask the person these questions, one or two at a time; use the defaults they accept.",
            "Write the answers as spec.toml in the format of 'example', then call check_spec and fix every problem.",
            "Call create_project with the spec and a new directory; it writes chip.toml, an RTL skeleton and a "
            "testbench skeleton with one check per behaviour.",
            "Write the RTL in rtl/ and complete the checks in tb/ (one 'PASS: <behaviour>' or 'FAIL: ...' line each, "
            "outputs sampled half a cycle after the clock edge).",
            "Build, read the failed checks, fix the RTL (or the tests if they are wrong), and build again until exit 0. "
            "For timing or floorplan failures, agent_loop applies ChipAuto's tuning rules.",
            "Show the person the result and the testbench, then call finish_project.",
        ],
        "questions": asked,
        "limits": limits if target is None else {target: limits[target]},
        "example": render_spec(example_spec(target or LIBRELANE)),
    }


def example_spec(target: str = LIBRELANE) -> dict:
    return {"schema": FORMAT, "name": "pwm", "top": "pwm_top", "target": target,
            "summary": "4-bit PWM: pwm_out is high for duty of every 16 ticks of clk/2; period_done pulses once per period.",
            "behaviour": ["after reset pwm_out and period_done are 0",
                          "duty 0 keeps pwm_out low for a whole period",
                          "duty 8 keeps pwm_out high for 8 of 16 ticks",
                          "period_done pulses once every 16 ticks"],
            "clock": {"port": "clk", "period_ns": TARGETS[target]["default_period_ns"]},
            "reset": {"port": "rst_n", "active": "low"},
            "inputs": [{"name": "duty", "width": 4, "description": "high time in ticks, 0 to 15"}],
            "outputs": [{"name": "pwm_out", "width": 1, "description": "the PWM signal"},
                        {"name": "period_done", "width": 1, "description": "one-cycle pulse at the end of each period"}]}


def render_spec(spec: dict) -> str:
    """spec.toml text: scalars and the behaviour list first, then the tables, as TOML requires."""
    lines = ["# chipauto spec: what the chip must do. Change it here, then create the project again.",
             f"schema = {_q(spec.get('schema', FORMAT))}"]
    for key in ("name", "top", "target", "summary"):
        if spec.get(key) is not None:
            lines.append(f"{key} = {_q(str(spec[key]))}")
    lines.append("behaviour = [")
    lines += [f"    {_q(b)}," for b in spec.get("behaviour", [])]
    lines.append("]")
    for table in ("clock", "reset", "floorplan"):
        if spec.get(table):
            lines += ["", f"[{table}]"] + [f"{k} = {json.dumps(v)}" for k, v in spec[table].items()]
    for kind in ("inputs", "outputs"):
        for port in spec.get(kind, []):
            lines += ["", f"[[{kind}]]"] + [f"{k} = {json.dumps(v)}" for k, v in port.items()]
    return "\n".join(lines) + "\n"


def load_spec(source: str | Path | dict) -> dict:
    if isinstance(source, dict):
        return source
    text = Path(source).read_text(encoding="utf-8") if isinstance(source, Path) else str(source)
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise SpecError(f"spec is not valid TOML: {error}")


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def check_spec(source: str | Path | dict) -> dict:
    """Problems (must fix) and warnings (worth a look) in a spec, and the spec with defaults filled in."""
    spec = dict(load_spec(source))
    problems: list[str] = []
    warnings: list[str] = []
    if spec.get("schema", FORMAT) != FORMAT:
        problems.append(f"schema must be {FORMAT}")
    target = spec.get("target") or LIBRELANE
    spec["target"] = target
    if target not in TARGETS:
        problems.append(f"target must be {LIBRELANE} or {SCL_C1D}")
        target = LIBRELANE
    name, top = spec.get("name"), spec.get("top")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        problems.append("name: lower-case letters, digits, '-' and '_'")
    if not isinstance(top, str) or not _IDENT.fullmatch(top) or top in VERILOG_KEYWORDS:
        problems.append("top: a Verilog identifier that is not a keyword")
    if not str(spec.get("summary") or "").strip():
        warnings.append("summary is empty; say what the chip does")

    clock = dict(spec.get("clock") or {})
    if "frequency_mhz" in clock and "period_ns" not in clock and _num(clock["frequency_mhz"]):
        clock["period_ns"] = round(1000.0 / float(clock.pop("frequency_mhz")), 6)
    clock.setdefault("port", "clk")
    clock.setdefault("period_ns", TARGETS[target]["default_period_ns"])
    period = _num(clock.get("period_ns"))
    lo, hi = TARGETS[target]["period_ns"]
    if period is None or period <= 0:
        problems.append("clock.period_ns must be a positive number")
    elif not lo <= period <= hi:
        warnings.append(f"clock period {period:g} ns is outside the usual {lo:g} to {hi:g} ns for {target}")
    spec["clock"] = {"port": clock["port"], "period_ns": period if period else clock.get("period_ns")}
    reset = dict(spec.get("reset") or {})
    reset.setdefault("port", "rst_n")
    reset.setdefault("active", "low")
    if reset["active"] not in ("low", "high"):
        problems.append("reset.active must be low or high")
    spec["reset"] = {"port": reset["port"], "active": reset["active"]}

    seen: set[str] = set()
    for kind in ("inputs", "outputs"):
        rows = []
        for i, port in enumerate(spec.get(kind) or []):
            pname, width = port.get("name") if isinstance(port, dict) else None, port.get("width", 1) if isinstance(port, dict) else None
            if not isinstance(pname, str) or not _IDENT.fullmatch(pname) or pname in VERILOG_KEYWORDS:
                problems.append(f"{kind}[{i}]: name must be a Verilog identifier that is not a keyword")
                continue
            if not isinstance(width, int) or isinstance(width, bool) or not 1 <= width <= 64:
                problems.append(f"{kind} {pname}: width must be a whole number from 1 to 64")
                continue
            if pname in seen or pname in (clock["port"], reset["port"]):
                problems.append(f"port {pname} is declared twice (clock and reset are declared once, in their tables)")
                continue
            seen.add(pname)
            rows.append({"name": pname, "width": width, **({"description": port["description"]} if port.get("description") else {})})
        spec[kind] = rows
    for role, pname in (("clock", clock["port"]), ("reset", reset["port"])):
        if not isinstance(pname, str) or not _IDENT.fullmatch(pname) or pname in VERILOG_KEYWORDS:
            problems.append(f"{role}.port must be a Verilog identifier")
    if clock["port"] == reset["port"]:
        problems.append("clock and reset must be different ports")
    if not spec["outputs"]:
        problems.append("at least one output is needed")
    behaviour = spec.get("behaviour") or []
    if not isinstance(behaviour, list) or not behaviour or not all(isinstance(b, str) and b.strip() for b in behaviour):
        problems.append("behaviour: list at least one behaviour for the tests to prove, one sentence each")
        behaviour = []
    elif len(set(behaviour)) != len(behaviour):
        problems.append("behaviour: each entry must be different (each is one PASS line)")
    spec["behaviour"] = [b.strip() for b in behaviour]
    floorplan = dict(spec.get("floorplan") or {})
    if floorplan:
        die = _num(floorplan.get("die_um"))
        if die is None or not 20.0 <= die <= 2000.0:
            problems.append("floorplan.die_um: one number, the die side in micrometres, from 20 to 2000")
        elif target == SCL_C1D:
            warnings.append("floorplan.die_um is ignored on scl_c1d: the frame is fixed at 2x2 mm")
        spec["floorplan"] = {"die_um": die}

    if target == SCL_C1D and not problems:
        try:
            from chipauto.targets.scl_c1d.profile import ProfileError, load_profile
            scl_pad_map(_design(spec), load_profile())
        except (ScaffoldError, ProfileError) as error:
            problems.append(f"pins: {error}")
    return {"ok": not problems, "problems": problems, "warnings": warnings, "spec": spec}


def _design(spec: dict) -> Design:
    reset = Port(spec["reset"]["port"], "input", 1)
    ins = (reset, *(Port(p["name"], "input", p["width"]) for p in spec["inputs"]))
    outs = tuple(Port(p["name"], "output", p["width"]) for p in spec["outputs"])
    return Design(spec["name"], spec["top"], spec["clock"]["port"], reset.name, spec["reset"]["active"], ins, outs, ())


def _range(width: int) -> str:
    return f"[{width - 1}:0] " if width > 1 else ""


def rtl_skeleton(spec: dict) -> str:
    d = _design(spec)
    ports = [f"    input  wire       {d.clock}"]
    ports += [f"    input  wire {_range(p.width):<6}{p.name}" for p in d.inputs]
    ports += [f"    output reg  {_range(p.width):<6}{p.name}" for p in d.outputs]
    describe = [f"//   {p['name']}: {p.get('description', '')}".rstrip(": ") for p in spec["inputs"] + spec["outputs"]]
    reset_if = f"!{d.reset}" if d.reset_active == "low" else d.reset
    zeros = "\n".join(f"            {p.name} <= {p.width}'d0;" for p in d.outputs)
    return f"""// {spec['top']}: {spec.get('summary', '')}
// Skeleton written by `chipauto spec create` from spec.toml. The ports match the spec; write the logic.
{chr(10).join(describe)}
module {d.top} (
{(','+chr(10)).join(ports)}
);
    // TODO: replace with the design. Reset is synchronous, active {d.reset_active}.
    always @(posedge {d.clock}) begin
        if ({reset_if}) begin
{zeros}
        end
    end
endmodule
"""


def testbench_skeleton(spec: dict) -> str:
    d = _design(spec)
    period = float(spec["clock"]["period_ns"])
    regs = [f"    reg {d.clock} = 1'b0;"]
    for p in d.inputs:
        start = ("1'b0" if d.reset_active == "low" else "1'b1") if p.name == d.reset else "0"
        regs.append(f"    reg {_range(p.width)}{p.name} = {start};")
    regs += [f"    wire {_range(p.width)}{p.name};" for p in d.outputs]
    conns = ", ".join(f".{n}({n})" for n in [d.clock, *(p.name for p in d.inputs), *(p.name for p in d.outputs)])
    release = f"{d.reset} = 1'b{'1' if d.reset_active == 'low' else '0'};"
    checks = "\n".join(f'        // {i}. {b}\n        check(1\'b0, "{_esc(b)}");  // TODO: replace 1\'b0 with the condition'
                       for i, b in enumerate(spec["behaviour"], 1))
    return f"""// Self-checking test for {d.top}, written by `chipauto spec create` from spec.toml.
// Each behaviour in the spec needs one check that prints "PASS: <behaviour>" or "FAIL: ...";
// ChipAuto requires {len(spec['behaviour'])} PASS lines. Sample outputs half a cycle after the clock edge
// (the step task does this) so the same test holds on the routed netlist with delays.
`timescale 1ns/1ps
module {d.top}_tb;
{chr(10).join(regs)}
    integer i;
    {d.top} dut ({conns});
    always #{period / 2:g} {d.clock} = ~{d.clock};
    task step; begin @(posedge {d.clock}); @(negedge {d.clock}); end endtask
    task check(input ok, input [8*64-1:0] name); begin
        if (ok) $display("PASS: %0s", name); else $display("FAIL: %0s", name);
    end endtask
    initial begin
        step; step;
        {release}
{checks}
        $finish;
    end
endmodule
"""


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', "'")[:64]


def create_project(source: str | Path | dict, directory: Path, force: bool = False, pdk: str = "ihp-sg13g2") -> dict:
    """Write a draft project from a checked spec; return the files written and what is left to do."""
    checked = check_spec(source)
    if not checked["ok"]:
        raise SpecError("the spec has problems: " + "; ".join(checked["problems"]))
    spec = checked["spec"]
    directory = Path(directory).absolute()
    try:
        _check_target_dir(directory, force)
    except ScaffoldError as error:
        raise SpecError(str(error))
    d = _design(spec)
    period = float(spec["clock"]["period_ns"])
    sources = [f"rtl/{d.top}.v"]
    tests = (f'rtl_tests = [{{ testbench = "tb/{d.top}_tb.v", expected_passes = {len(spec["behaviour"])}, '
             f'instance = "{d.top}_tb.dut" }}]')
    written: list[Path] = []

    def write(rel: str, text: str, keep: bool = False) -> None:
        path = directory / rel
        if keep and path.exists():  # recreating from a changed spec keeps the agent's RTL and tests
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written.append(path)

    write("spec.toml", render_spec(spec))
    write(sources[0], rtl_skeleton(spec), keep=force)
    write(f"tb/{d.top}_tb.v", testbench_skeleton(spec), keep=force)
    die = (spec.get("floorplan") or {}).get("die_um")
    if spec["target"] == LIBRELANE:
        write("chip.toml", librelane_toml(d, sources, period, tests, pdk, die))
    else:
        from chipauto.targets.scl_c1d.profile import load_profile
        chip, pads = scl_files(d, sources, period, tests, load_profile())
        write("chip.toml", chip)
        write("pads.toml", pads)
    write(".gitignore", "builds/\n")
    write("AGENTS.md", project_agents_md(spec), keep=force)
    write(DRAFT, "This project is a draft made from spec.toml: agents may write rtl/ and tb/ in place.\n"
                 "Delete this file (or call finish_project) once the build passes and a person has read the tests.\n")
    return {"project": str(directory), "written": [p.relative_to(directory).as_posix() for p in written],
            "warnings": checked["warnings"],
            "next": [f"write the logic in {sources[0]}",
                     f"complete the {len(spec['behaviour'])} checks in tb/{d.top}_tb.v",
                     f"chipauto build {directory / 'chip.toml'}"]}


def project_agents_md(spec: dict) -> str:
    """Instructions for any coding agent opened in the project folder (AGENTS.md is read by most of them)."""
    top = spec["top"]
    return f"""# {spec['name']}: notes for coding agents

{spec.get('summary', '')}

This is a ChipAuto project made from `spec.toml`. The spec is the person's decision: never change the
ports, clock, reset, target or behaviours on your own; ask the person, edit `spec.toml`, then run
`chipauto spec create spec.toml . --replace` (your RTL and tests are kept).

Your work:

1. Write the logic in `rtl/{top}.v` (synthesizable Verilog-2005; reset is synchronous, active {spec['reset']['active']}).
2. Complete `tb/{top}_tb.v`: one check per behaviour, each printing `PASS: <behaviour>` or `FAIL: ...`, with
   outputs sampled half a cycle after the clock edge. The build requires {len(spec['behaviour'])} PASS lines.
3. Build: `chipauto build chip.toml --json` (exit 0 = every required check passed, 1 = design failure,
   2 = a check did not run). Read the failed checks, fix, build again.
4. Timing or floorplan failures: `chipauto agent . --json --allow-floorplan` applies the tuning rules in copies.
5. When it passes, show the person the testbench, then delete `{DRAFT}`.

Full report: `chipauto report . --format json`.
"""


def is_draft(project: Path) -> bool:
    return (Path(project) / DRAFT).is_file()

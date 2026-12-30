"""Project contract for the LibreLane target.

The project states design intent once: sources, clock, reset, I/O timing,
floorplan size and tests. ChipAuto derives the LibreLane configuration and one
SDC from it, so a constraint change reaches synthesis, P&R and signoff STA.
Settings that would silence a check are not accepted from the project.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
from pathlib import Path
import re
import tomllib
from typing import Any

from .pdks import PROCESSES, Process

SCHEMA_VERSION = 1

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*\Z")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_VAR = re.compile(r"[A-Z][A-Z0-9_]*\Z")

# LibreLane variables a project may tune. Anything that sets design identity,
# constraints, or turns a checker or step off is owned by ChipAuto.
_OVERRIDE_PREFIXES = ("SYNTH_", "FP_", "PL_", "GRT_", "DRT_", "CTS_", "RSZ_", "PDN_", "DPL_", "GPL_")
_OVERRIDE_DENY = re.compile(
    r"(ERROR_ON_|QUIT_ON_|RUN_|.*_VIOLATION_CORNERS$|.*_SDC_FILE$|CLOCK_|DESIGN_NAME$|VERILOG_|DIE_AREA$|"
    r"FP_SIZING$|FP_CORE_UTIL$|PL_TARGET_DENSITY_PCT$|SYNTH_PARAMETERS$|SYNTH_DEFINES$|.*_EXCLUDED_CELL|"
    r"SYNTH_ELABORATE_ONLY$|.*_SKIP|.*_DISABLE)"
)


class ProjectError(ValueError):
    """The project cannot be resolved safely and unambiguously."""


def _table(value: Any, label: str, allowed: set[str], required: set[str] = frozenset()) -> dict:
    if not isinstance(value, dict):
        raise ProjectError(f"{label} must be a table")
    if unknown := value.keys() - allowed:
        raise ProjectError(f"{label}: unknown keys: {', '.join(sorted(unknown))}")
    if missing := required - value.keys():
        raise ProjectError(f"{label}: missing keys: {', '.join(sorted(missing))}")
    return value


def _string(value: Any, label: str, pattern: re.Pattern | None = None) -> str:
    if not isinstance(value, str) or not value.strip() or any(c in value for c in "\0\r\n"):
        raise ProjectError(f"{label} must be a nonempty single-line string")
    if pattern is not None and not pattern.fullmatch(value):
        raise ProjectError(f"{label} has unsupported syntax: {value!r}")
    return value


def _number(value: Any, label: str, *, positive: bool = False, maximum: float | None = None) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ProjectError(f"{label} must be finite numeric data")
    if value < 0 or (positive and value == 0):
        raise ProjectError(f"{label} must be {'positive' if positive else 'nonnegative'}")
    if maximum is not None and value > maximum:
        raise ProjectError(f"{label} must be at most {maximum}")
    return float(value)


def _integer(value: Any, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ProjectError(f"{label} must be an integer from {minimum} to {maximum}")
    return value


def _file(root: Path, value: Any, label: str) -> Path:
    relative = Path(_string(value, label))
    if relative.is_absolute() or ".." in relative.parts:
        raise ProjectError(f"{label} must be a project-relative path without '..'")
    path = (root / relative).resolve()
    if not path.is_file():
        raise ProjectError(f"{label}: file not found: {relative}")
    if root not in path.parents:
        raise ProjectError(f"{label} resolves outside the project")
    return path


@dataclass(frozen=True)
class Clock:
    port: str
    period_ns: float
    transition_ns: float
    uncertainty_ns: float


@dataclass(frozen=True)
class Reset:
    port: str
    kind: str
    active: str


@dataclass(frozen=True)
class PortTiming:
    port: str
    width: int
    min_ns: float
    max_ns: float
    load_pf: float | None = None

    @property
    def bits(self) -> tuple[str, ...]:
        if self.width == 1:
            return (self.port,)
        return tuple(f"{self.port}[{i}]" for i in range(self.width))


@dataclass(frozen=True)
class RtlTest:
    testbench: Path
    expected_passes: int
    instance: str | None = None   # DUT path for routed-netlist runs, e.g. "counter_tb.dut"

    @property
    def top(self) -> str | None:
        return self.instance.split(".", 1)[0] if self.instance else None


@dataclass(frozen=True)
class Floorplan:
    die_um: tuple[float, float] | None
    core_utilization_pct: float | None
    target_density_pct: float
    fill: bool = False            # add layer fill to the finished layout


@dataclass(frozen=True)
class LibreLaneProject:
    path: Path
    directory: Path
    name: str
    top: str
    sources: tuple[Path, ...]
    parameters: dict[str, int]
    defines: tuple[str, ...]
    pdk: str
    scl: str
    clock: Clock
    reset: Reset
    input_transition_ns: float
    inputs: tuple[PortTiming, ...]
    outputs: tuple[PortTiming, ...]
    floorplan: Floorplan
    rtl_tests: tuple[RtlTest, ...]
    manual_items: tuple[str, ...]
    overrides: dict[str, Any]
    build_root: Path
    timeout_seconds: float
    target: str = "librelane"
    qualified_pdk: bool = field(default=False)

    @property
    def process(self) -> Process:
        return PROCESSES[self.pdk]

    @property
    def dependencies(self) -> tuple[Path, ...]:
        return (self.path, *self.sources, *(t.testbench for t in self.rtl_tests))

    def to_dict(self) -> dict[str, Any]:
        def convert(value: Any) -> Any:
            if isinstance(value, Path):
                return str(value)
            if isinstance(value, dict):
                return {k: convert(v) for k, v in value.items()}
            if isinstance(value, (list, tuple)):
                return [convert(v) for v in value]
            return value
        return convert(asdict(self))

    # Derived flow inputs -------------------------------------------------

    def sdc(self) -> str:
        """One SDC, used for P&R and for signoff STA."""
        c = self.clock
        clk = f"[get_clocks {{{c.port}}}]"
        lines = [
            f"# Generated by ChipAuto from {self.path.name}; edit the project, not this file.",
            f"create_clock -name {c.port} -period {c.period_ns:g} -waveform {{0 {c.period_ns / 2:g}}} [get_ports {{{c.port}}}]",
            f"set_clock_transition {c.transition_ns:g} {clk}",
            f"set_clock_uncertainty {c.uncertainty_ns:g} {clk}",
            "if { [info exists ::env(OPENLANE_SDC_IDEAL_CLOCKS)] && $::env(OPENLANE_SDC_IDEAL_CLOCKS) } {",
            "    unset_propagated_clock [all_clocks]",
            "} else {",
            "    set_propagated_clock [all_clocks]",
            "}",
        ]
        for row in self.inputs:
            for bit in row.bits:
                lines.append(f"set_input_delay -max {row.max_ns:g} -clock {clk} [get_ports {{{bit}}}]")
                lines.append(f"set_input_delay -min {row.min_ns:g} -clock {clk} [get_ports {{{bit}}}]")
                lines.append(f"set_input_transition {self.input_transition_ns:g} [get_ports {{{bit}}}]")
        for row in self.outputs:
            for bit in row.bits:
                lines.append(f"set_output_delay -max {row.max_ns:g} -clock {clk} [get_ports {{{bit}}}]")
                lines.append(f"set_output_delay -min {row.min_ns:g} -clock {clk} [get_ports {{{bit}}}]")
                lines.append(f"set_load {row.load_pf:g} [get_ports {{{bit}}}]")
        return "\n".join(lines) + "\n"

    def librelane_config(self, source_paths: tuple[str, ...], sdc_path: str) -> dict[str, Any]:
        """LibreLane config. Checkers report; ChipAuto decides pass or fail."""
        config: dict[str, Any] = {
            "DESIGN_NAME": self.top,
            "VERILOG_FILES": list(source_paths),
            "CLOCK_PORT": self.clock.port,
            "CLOCK_PERIOD": self.clock.period_ns,
            "PNR_SDC_FILE": sdc_path,
            "SIGNOFF_SDC_FILE": sdc_path,
            "PL_TARGET_DENSITY_PCT": self.floorplan.target_density_pct,
        }
        if self.parameters:
            config["SYNTH_PARAMETERS"] = [f"{k}={v}" for k, v in self.parameters.items()]
        if self.defines:
            config["VERILOG_DEFINES"] = list(self.defines)
        if self.floorplan.die_um:
            config["FP_SIZING"] = "absolute"
            config["DIE_AREA"] = [0, 0, *self.floorplan.die_um]
        else:
            config["FP_SIZING"] = "relative"
            config["FP_CORE_UTIL"] = self.floorplan.core_utilization_pct
        config.update(self.overrides)
        # Every checker runs and reports into metrics; none stops the flow.
        for name in ("DISCONNECTED_PINS", "ILLEGAL_OVERLAPS", "KLAYOUT_DRC", "LINTER_ERRORS",
                     "LINTER_TIMING_CONSTRUCTS", "LVS_ERROR", "MAGIC_DRC", "PDN_VIOLATIONS", "SYNTH_CHECKS", "TR_DRC",
                     "UNMAPPED_CELLS", "XOR_ERROR"):
            config[f"ERROR_ON_{name}"] = False
        for kind in ("TIMING", "SETUP", "HOLD", "MAX_SLEW", "MAX_CAP"):
            config[f"{kind}_VIOLATION_CORNERS"] = [""]
        config.update(self.process.config)
        if self.floorplan.fill:
            # After the two streamed layouts are compared, before DRC and extraction, so both see the filled layout.
            config["meta"] = {"version": 2, "flow": "Classic", "substituting_steps": {"+Checker.XOR": "KLayout.Filler"}}
            config["MAGIC_EXT_USE_GDS"] = True
            ihp = self.pdk == "ihp-sg13g2"
            config["KLAYOUT_FILLER_SCRIPT"] = str(Path(__file__).resolve().with_name("fill_ihp.py" if ihp else "fill_pdk.py"))
            if not ihp:
                config["KLAYOUT_FILLER_DEFINES"] = {"pdk": self.pdk}
            if self.pdk == "gf180mcuD":            # the deck's fill rules are off unless asked for
                config["KLAYOUT_DRC_DEFINES"] = {**config["KLAYOUT_DRC_DEFINES"], "dummy": "true"}
        return config


def _ports(rows: Any, label: str, outputs: bool) -> tuple[PortTiming, ...]:
    if not isinstance(rows, list) or not rows:
        raise ProjectError(f"{label} must be a nonempty array of tables")
    allowed = {"port", "width", "min_ns", "max_ns", *({"load_pf"} if outputs else ())}
    result = []
    for i, raw in enumerate(rows):
        key = f"{label}[{i}]"
        row = _table(raw, key, allowed, {"port", "min_ns", "max_ns", *({"load_pf"} if outputs else ())})
        timing = PortTiming(
            _string(row["port"], f"{key}.port", _IDENTIFIER),
            _integer(row.get("width", 1), f"{key}.width", 1, 4096),
            _number(row["min_ns"], f"{key}.min_ns"),
            _number(row["max_ns"], f"{key}.max_ns"),
            _number(row["load_pf"], f"{key}.load_pf", maximum=1000.0) if outputs else None,
        )
        if timing.min_ns > timing.max_ns:
            raise ProjectError(f"{key}: min_ns exceeds max_ns")
        result.append(timing)
    return tuple(result)


def load_project(path: Path | str) -> LibreLaneProject:
    path = Path(path).resolve()
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError as error:
        raise ProjectError(f"project file not found: {path}") from error
    except tomllib.TOMLDecodeError as error:
        raise ProjectError(f"invalid TOML: {error}") from error
    root = path.parent
    if isinstance(raw, dict) and isinstance(raw.get("physical"), dict):
        for key in ("clock_max_fanout", "hold_margin_ns", "input_hold_margin_ns"):
            if key in raw["physical"]:
                raise ProjectError(f"physical.{key} is supported only on the scl_c1d target")
    _table(raw, "project file", {"schema_version", "project", "technology", "clock", "reset", "io",
                                 "floorplan", "verification", "build", "librelane"},
           {"schema_version", "project", "technology", "clock", "reset", "io", "floorplan", "build"})
    if raw["schema_version"] != SCHEMA_VERSION:
        raise ProjectError(f"schema_version must be {SCHEMA_VERSION}")

    project = _table(raw["project"], "project", {"name", "top", "sources", "parameters", "defines"},
                     {"name", "top", "sources"})
    name = _string(project["name"], "project.name", _NAME)
    top = _string(project["top"], "project.top", _IDENTIFIER)
    if not isinstance(project["sources"], list) or not project["sources"]:
        raise ProjectError("project.sources must be a nonempty array")
    sources = tuple(_file(root, s, f"project.sources[{i}]") for i, s in enumerate(project["sources"]))
    if len(set(sources)) != len(sources):
        raise ProjectError("project.sources contains duplicates")
    parameters_raw = project.get("parameters", {})
    if not isinstance(parameters_raw, dict):
        raise ProjectError("project.parameters must be a table")
    parameters = {_string(k, "project.parameters name", _IDENTIFIER): _integer(v, f"project.parameters.{k}", -(2**31), 2**31 - 1)
                  for k, v in parameters_raw.items()}
    defines_raw = project.get("defines", [])
    if not isinstance(defines_raw, list):
        raise ProjectError("project.defines must be an array")
    defines = tuple(_string(d, f"project.defines[{i}]") for i, d in enumerate(defines_raw))
    for d in defines:
        _string(d.split("=", 1)[0], "project.defines macro", _IDENTIFIER)

    technology = _table(raw["technology"], "technology", {"id", "pdk", "scl", "mode"}, {"id", "pdk", "mode"})
    if technology["id"] != "librelane":
        raise ProjectError("technology.id must be 'librelane' for this target")
    pdk = _string(technology["pdk"], "technology.pdk")
    if pdk not in PROCESSES:
        raise ProjectError(f"technology.pdk: supported PDKs are {', '.join(PROCESSES)}")
    scl = _string(technology.get("scl", PROCESSES[pdk].scl), "technology.scl", _IDENTIFIER)
    if scl != PROCESSES[pdk].scl:
        raise ProjectError(f"technology.scl: {pdk} is signed off with {PROCESSES[pdk].scl} only")
    if technology["mode"] != "development":
        raise ProjectError("technology.mode: only 'development' builds exist; submission bundles are not produced")

    clock_raw = _table(raw["clock"], "clock", {"port", "period_ns", "transition_ns", "uncertainty_ns"},
                       {"port", "period_ns", "transition_ns", "uncertainty_ns"})
    clock = Clock(_string(clock_raw["port"], "clock.port", _IDENTIFIER),
                  _number(clock_raw["period_ns"], "clock.period_ns", positive=True),
                  _number(clock_raw["transition_ns"], "clock.transition_ns"),
                  _number(clock_raw["uncertainty_ns"], "clock.uncertainty_ns"))

    reset_raw = _table(raw["reset"], "reset", {"port", "kind", "active"}, {"port", "kind", "active"})
    reset = Reset(_string(reset_raw["port"], "reset.port", _IDENTIFIER), reset_raw["kind"], reset_raw["active"])
    if reset.kind not in ("synchronous", "asynchronous"):
        raise ProjectError("reset.kind must be 'synchronous' or 'asynchronous'")
    if reset.active not in ("high", "low"):
        raise ProjectError("reset.active must be 'high' or 'low'")

    io = _table(raw["io"], "io", {"input_transition_ns", "inputs", "outputs"}, {"input_transition_ns", "inputs", "outputs"})
    inputs = _ports(io["inputs"], "io.inputs", outputs=False)
    outputs = _ports(io["outputs"], "io.outputs", outputs=True)
    names = [p.port for p in (*inputs, *outputs)]
    if len(set(names)) != len(names):
        raise ProjectError("io: a port is constrained more than once")
    if clock.port in names:
        raise ProjectError("io: the clock port is constrained by [clock], not [io]")
    if reset.port not in {p.port for p in inputs}:
        raise ProjectError("io.inputs must constrain the reset port")

    fp = _table(raw["floorplan"], "floorplan", {"die_um", "core_utilization_pct", "target_density_pct", "fill"}, {"target_density_pct"})
    if ("die_um" in fp) == ("core_utilization_pct" in fp):
        raise ProjectError("floorplan: give exactly one of die_um or core_utilization_pct")
    die = None
    if "die_um" in fp:
        if not isinstance(fp["die_um"], list) or len(fp["die_um"]) != 2:
            raise ProjectError("floorplan.die_um must be [width, height]")
        die = tuple(_number(v, "floorplan.die_um", positive=True, maximum=20000.0) for v in fp["die_um"])
    util = _number(fp["core_utilization_pct"], "floorplan.core_utilization_pct", positive=True, maximum=90.0) if "core_utilization_pct" in fp else None
    floorplan = Floorplan(die, util, _number(fp["target_density_pct"], "floorplan.target_density_pct", positive=True, maximum=95.0),
                          fp.get("fill", False))
    if not isinstance(floorplan.fill, bool):
        raise ProjectError("floorplan.fill must be true or false")

    verification = _table(raw.get("verification", {}), "verification", {"rtl_tests", "manual_items"})
    tests = []
    for i, raw_test in enumerate(verification.get("rtl_tests", [])):
        t = _table(raw_test, f"verification.rtl_tests[{i}]", {"testbench", "expected_passes", "instance"}, {"testbench", "expected_passes"})
        instance = None
        if "instance" in t:
            instance = _string(t["instance"], f"verification.rtl_tests[{i}].instance",
                               re.compile(r"[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*)+\Z"))
        tests.append(RtlTest(_file(root, t["testbench"], f"verification.rtl_tests[{i}].testbench"),
                             _integer(t["expected_passes"], f"verification.rtl_tests[{i}].expected_passes", 1, 10**6), instance))
    manual = tuple(_string(m, f"verification.manual_items[{i}]") for i, m in enumerate(verification.get("manual_items", [])))

    build = _table(raw["build"], "build", {"root", "timeout_seconds"}, {"root", "timeout_seconds"})
    build_root = Path(_string(build["root"], "build.root"))
    if build_root.is_absolute() or ".." in build_root.parts:
        raise ProjectError("build.root must be project-relative")
    timeout = _number(build["timeout_seconds"], "build.timeout_seconds", positive=True, maximum=7 * 24 * 3600.0)

    overrides = {}
    for key, value in raw.get("librelane", {}).items():
        _string(key, "librelane key", _VAR)
        if not key.startswith(_OVERRIDE_PREFIXES) or _OVERRIDE_DENY.match(key):
            raise ProjectError(f"librelane.{key}: not a tunable setting; ChipAuto owns identity, constraints and checks")
        if not isinstance(value, (bool, int, float, str, list)):
            raise ProjectError(f"librelane.{key}: unsupported value type")
        overrides[key] = value

    return LibreLaneProject(path, root, name, top, sources, parameters, defines, pdk, scl, clock, reset,
                            _number(io["input_transition_ns"], "io.input_transition_ns"), inputs, outputs,
                            floorplan, tuple(tests), manual, overrides, (root / build_root).resolve(), timeout,
                            qualified_pdk=PROCESSES[pdk].qualified)

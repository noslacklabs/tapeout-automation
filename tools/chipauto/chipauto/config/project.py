"""Structural project contract. Elaboration and electrical qualification are separate gates."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
from pathlib import Path
import re
import tomllib
from typing import Any

from chipauto import PROFILE_VERSION, SCHEMA_VERSION
from chipauto.runner.results import MINIMUM_REQUIRED_CHECKS, RELEASE_REQUIRED_CHECKS
from chipauto.signoff.sim import Testbench


class ConfigError(ValueError):
    """A project cannot be resolved safely and unambiguously."""


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*\Z")
_PORT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*(?:\[-?[0-9]+\])?\Z")


def _table(value: Any, field: str, allowed: set[str], required: set[str] = frozenset()) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{field} must be a table")
    unknown = value.keys() - allowed
    missing = required - value.keys()
    if unknown:
        raise ConfigError(f"{field}: unknown keys: {', '.join(sorted(unknown))}")
    if missing:
        raise ConfigError(f"{field}: missing keys: {', '.join(sorted(missing))}")
    return value


def _string(value: Any, field: str, pattern: re.Pattern | None = None) -> str:
    if not isinstance(value, str) or not value.strip() or any(c in value for c in "\x00\r\n"):
        raise ConfigError(f"{field} must be a nonempty single-line string")
    if pattern is not None and not pattern.fullmatch(value):
        raise ConfigError(f"{field} has unsupported syntax: {value!r}")
    return value


def _strings(value: Any, field: str, *, nonempty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or (nonempty and not value):
        raise ConfigError(f"{field} must be {'a nonempty' if nonempty else 'an'} array of strings")
    result = tuple(_string(v, f"{field}[{i}]") for i, v in enumerate(value))
    if len(set(result)) != len(result):
        raise ConfigError(f"{field} contains duplicate entries")
    return result


def _number(value: Any, field: str, *, positive: bool = False) -> float:
    try:
        finite = type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise ConfigError(f"{field} must be finite numeric data")
    if value < 0 or (positive and value == 0):
        raise ConfigError(f"{field} must be {'positive' if positive else 'nonnegative'}")
    return float(value)


def _integer(value: Any, field: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ConfigError(f"{field} must be an integer from {minimum} to {maximum}")
    return value


def _path(value: Any, field: str, root: Path, *, directory: bool = False) -> Path:
    raw = _string(value, field)
    # Reject Windows absolute syntax even when a manifest is loaded on Linux.
    if Path(raw).is_absolute() or re.match(r"^[A-Za-z]:", raw) or raw.startswith(("\\", "/")):
        raise ConfigError(f"{field} must be relative to the project directory")
    path = (root / raw).resolve()
    if not path.is_relative_to(root):
        raise ConfigError(f"{field} escapes the project directory: {raw}")
    if directory and not path.is_dir():
        raise ConfigError(f"{field} is not an existing directory: {raw}")
    if not directory and not path.is_file():
        raise ConfigError(f"{field} is not an existing file: {raw}")
    return path


@dataclass(frozen=True)
class DerivedOutput:
    port: str
    check: str


@dataclass(frozen=True)
class Clock:
    port: str
    period_ns: float
    waveform_ns: tuple[float, float]
    transition_ns: float
    uncertainty_ns: float
    derived_outputs: tuple[DerivedOutput, ...] = ()


@dataclass(frozen=True)
class Reset:
    port: str
    kind: str
    active: str


@dataclass(frozen=True)
class PortDelay:
    port: str
    min_ns: float
    max_ns: float
    load_pf: float | None = None
    receiver_max_transition_ns: float | None = None


@dataclass(frozen=True)
class IOConstraints:
    corners: tuple[str, ...]
    inputs: tuple[PortDelay, ...]
    outputs: tuple[PortDelay, ...]


@dataclass(frozen=True)
class Resources:
    seed: int
    threads: int
    timeout_seconds: float


@dataclass(frozen=True)
class PhysicalOptions:
    route_attempts: int = 6
    density: str = "uniform"
    slew_margin: float = 10.0
    cap_margin: float = 5.0
    clock_buffer_distance_um: float = 200.0
    clock_max_fanout: int | None = None
    hold_margin_ns: float = 0.5
    input_hold_margin_ns: float = 3.0
    detailed_route_iterations: int = 40
    buffer_inputs: bool = True
    synthesis_timeout_seconds: float = 900.0
    pnr_timeout_seconds: float = 3600.0


@dataclass(frozen=True)
class ProjectHooks:
    cts_clock_gate_isolation: bool = False


@dataclass(frozen=True)
class Verification:
    required_checks: tuple[str, ...]
    optional_checks: tuple[str, ...]
    manual_items: tuple[str, ...]
    data: tuple[Path, ...]
    rtl_tests: tuple[Testbench, ...] = ()


@dataclass(frozen=True)
class ProjectCheck:
    """One project-owned script and the exact check rows it must report."""
    id: str
    script: Path
    checks: tuple[str, ...]
    inputs: tuple[str, ...]
    tools: tuple[str, ...]
    external: tuple[str, ...]
    python_path: tuple[Path, ...]
    data: tuple[Path, ...]
    env: dict[str, str]
    timeout_seconds: float
    files: tuple[Path, ...]


@dataclass(frozen=True)
class CheckGroup:
    """A check that passes only when every named member check passed."""
    id: str
    members: tuple[str, ...]


@dataclass(frozen=True)
class ProjectConfig:
    path: Path
    directory: Path
    schema_version: int
    name: str
    top: str
    sources: tuple[Path, ...]
    include_dirs: tuple[Path, ...]
    defines: tuple[str, ...]
    parameters: dict[str, int | str]
    extra_files: tuple[Path, ...]
    technology: str
    frame: str
    profile_version: str
    top_cell: str
    mode: str
    development_identifiers: bool
    clock: Clock
    reset: Reset
    io: IOConstraints
    pads: Path
    build_root: Path
    resources: Resources
    verification: Verification
    dependencies: tuple[Path, ...]
    physical: PhysicalOptions = PhysicalOptions()
    hooks: ProjectHooks = ProjectHooks()
    project_checks: tuple[ProjectCheck, ...] = ()
    check_groups: tuple[CheckGroup, ...] = ()
    remaining_checks: tuple[str, ...] = (
        "RTL elaboration and supported state/clock structure",
        "port, timing and pad-map coverage against elaborated RTL",
        "pad allowlist, complete frame slots and unused-slot policy qualification",
        "technology/model qualification and external fingerprints",
    )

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


def _delays(value: Any, field: str, *, outputs: bool) -> tuple[PortDelay, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"{field} must be an array of tables")
    required = {"port", "min_ns", "max_ns"} | ({"load_pf"} if outputs else set())
    allowed = required | ({"receiver_max_transition_ns"} if outputs else set())
    result = []
    seen = set()
    for i, entry in enumerate(value):
        key = f"{field}[{i}]"
        row = _table(entry, key, allowed, required)
        port = _string(row["port"], key + ".port", _PORT)
        if port in seen:
            raise ConfigError(f"{field}: duplicate port {port}")
        seen.add(port)
        low = _number(row["min_ns"], key + ".min_ns")
        high = _number(row["max_ns"], key + ".max_ns")
        if low > high:
            raise ConfigError(f"{key}: min_ns exceeds max_ns")
        load = _number(row["load_pf"], key + ".load_pf", positive=True) if outputs else None
        receiver = row.get("receiver_max_transition_ns")
        if receiver is not None:
            receiver = _number(receiver, key + ".receiver_max_transition_ns", positive=True)
        result.append(PortDelay(port, low, high, load, receiver))
    return tuple(result)


# Names the adapter sets itself; a suite cannot override them.
_RESERVED_ENV = re.compile(r"(?:COCOTB_.*|TOPLEVEL.*|MODULE|TESTCASE|PYTHON.*|PATH|LD_.*|HOME|GPI_.*|LANG|LC_.*)\Z")
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*\Z")
_ENV_VALUE = re.compile(r"[A-Za-z0-9_.,:+-]*\Z")
_SUITE_ID = re.compile(r"[a-z][a-z0-9_]*\Z")
_CHECK_ID = re.compile(r"[a-z0-9][a-z0-9_.-]*\Z")
_ENGINE_NAMESPACES = {"sim", "simulation_model_limits", "config", "elab", "pads", "netlist", "synthesis", "technology"}


def _environment(value: Any, field: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ConfigError(f"{field} must be a table of strings")
    result = {}
    for name, text in value.items():
        if not _ENV_NAME.fullmatch(name) or _RESERVED_ENV.fullmatch(name):
            raise ConfigError(f"{field}: {name!r} is not a usable test variable name")
        if not isinstance(text, str) or not _ENV_VALUE.fullmatch(text):
            raise ConfigError(f"{field}.{name} must be a string of letters, digits and _ . , : + -")
        result[name] = text
    return result


def _directory_files(directories: tuple[Path, ...], field_name: str, root: Path) -> list[Path]:
    """Every file under the directories, so a run snapshots all a script can import."""
    files = []
    for directory in directories:
        for candidate in sorted(directory.rglob("*")):
            if candidate.is_symlink() and not candidate.resolve().is_relative_to(root):
                raise ConfigError(f"{field_name} escapes the project through a symlink: {candidate}")
            if candidate.is_file() and "__pycache__" not in candidate.parts and candidate.suffix != ".pyc":
                files.append(candidate.resolve())
    return files


# Files of this run a project check may ask for.  RTL is always staged.
PROJECT_CHECK_INPUTS = ("mapped.v", "routed.v", "floorplan.json", "design.json", "chip.gds", "chip.cdl",
                        "sdf_min", "sdf_typ", "sdf_max", "sta_runs.json",
                        "sta_summary_min", "sta_summary_typ", "sta_summary_max",
                        "cells_verilog", "core_min_lib", "core_typ_lib", "core_max_lib",
                        "pads_min_lib", "pads_typ_lib", "pads_max_lib")


def _project_check_id(value: Any, field_name: str, project_name: str,
                      derived_checks: frozenset[str] = frozenset()) -> str:
    """Project rows live under the project's own prefix, so none can pose as an engine check.

    Derived-output checks are produced by the synthesis stage and cannot be
    claimed by a project check or group.
    """
    check_id = _string(value, field_name, _CHECK_ID)
    if check_id in derived_checks:
        raise ConfigError(
            f"{field_name}: check {check_id!r} is produced by the synthesis stage "
            "(clock.derived_outputs) and cannot be claimed by a project check or group"
        )
    project_name = project_name.lower()
    if not check_id.startswith(project_name + ".") or check_id == project_name + ".":
        raise ConfigError(f"{field_name}: project check {check_id!r} must start with {project_name + '.'!r}")
    return check_id


def _project_checks(value: Any, root: Path, project_name: str,
                    derived_checks: frozenset[str] = frozenset()) -> tuple[ProjectCheck, ...]:
    """Project-owned check scripts. Every row a script must report is named here."""
    if not isinstance(value, list):
        raise ConfigError("verification.project_check must be an array of tables")
    allowed = {"id", "script", "checks", "inputs", "tools", "external", "python_path", "data", "env", "timeout_seconds"}
    result: list[ProjectCheck] = []
    claimed: set[str] = set()
    for index, entry in enumerate(value):
        row = _table(entry, f"verification.project_check[{index}]", allowed, {"id", "script", "checks"})
        identifier = _string(row["id"], f"verification.project_check[{index}].id", _SUITE_ID)
        if any(item.id == identifier for item in result):
            raise ConfigError(f"verification.project_check: duplicate id {identifier}")
        key = f"verification.project_check.{identifier}"
        script = _path(row["script"], key + ".script", root)
        if script.suffix != ".py":
            raise ConfigError(f"{key}.script must be a Python file")
        checks = tuple(_project_check_id(v, key + ".checks", project_name, derived_checks)
                       for v in _strings(row["checks"], key + ".checks", nonempty=True))
        if claimed & set(checks):
            raise ConfigError(f"{key}.checks repeats {', '.join(sorted(claimed & set(checks)))}")
        claimed |= set(checks)
        inputs = _strings(row.get("inputs", []), key + ".inputs")
        if set(inputs) - set(PROJECT_CHECK_INPUTS):
            raise ConfigError(f"{key}.inputs must be drawn from {', '.join(PROJECT_CHECK_INPUTS)}")
        names = {}
        for name in ("tools", "external"):
            names[name] = _strings(row.get(name, []), f"{key}.{name}")
            for item in names[name]:
                _string(item, f"{key}.{name}", _SUITE_ID)
        python_path = tuple(_path(v, key + ".python_path", root, directory=True)
                            for v in _strings(row.get("python_path", []), key + ".python_path"))
        data = tuple(_path(v, key + ".data", root) for v in _strings(row.get("data", []), key + ".data"))
        timeout = _number(row.get("timeout_seconds", 1800.0), key + ".timeout_seconds", positive=True)
        files = tuple(dict.fromkeys((script, *data, *_directory_files(python_path, key + ".python_path", root))))
        result.append(ProjectCheck(identifier, script, checks, inputs, names["tools"], names["external"], python_path,
                                   data, _environment(row.get("env", {}), key + ".env"), timeout, files))
    return tuple(result)


def _check_groups(value: Any, project_name: str, taken: set[str],
                  derived_checks: frozenset[str] = frozenset()) -> tuple[CheckGroup, ...]:
    if not isinstance(value, list):
        raise ConfigError("verification.group must be an array of tables")
    groups: list[CheckGroup] = []
    for index, entry in enumerate(value):
        key = f"verification.group[{index}]"
        row = _table(entry, key, {"id", "members"}, {"id", "members"})
        identifier = _project_check_id(row["id"], key + ".id", project_name, derived_checks)
        if identifier in taken or any(group.id == identifier for group in groups):
            raise ConfigError(f"{key}.id: {identifier} is already a check")
        members = _strings(row["members"], key + ".members", nonempty=True)
        for member in members:
            _string(member, key + ".members", _CHECK_ID)
        groups.append(CheckGroup(identifier, members))
    ids = {group.id for group in groups}
    for group in groups:
        if ids & set(group.members):
            raise ConfigError(f"verification.group {group.id} may not contain another group")
    return tuple(groups)


def load_project(path: str | Path) -> ProjectConfig:
    """Resolve schema v1. This does not claim elaboration or pad qualification."""
    path = Path(path).resolve()
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read project {path}: {exc}") from exc
    root = path.parent
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: chip must be a table")
    if "schema_version" in raw and (type(raw["schema_version"]) is not int or raw["schema_version"] != SCHEMA_VERSION):
        raise ConfigError(f"{path}: schema_version must be {SCHEMA_VERSION}")
    allowed_sections = {"schema_version", "project", "technology", "clock", "reset", "io", "pads", "build", "verification", "physical", "hooks"}
    required_sections = {"schema_version", "project", "technology", "clock", "reset", "io", "pads", "build", "verification"}
    raw = _table(raw, "chip", allowed_sections, required_sections)
    if type(raw["schema_version"]) is not int or raw["schema_version"] != SCHEMA_VERSION:
        raise ConfigError(f"{path}: schema_version must be {SCHEMA_VERSION}")

    project = _table(raw["project"], "project", {"name", "top", "sources", "include_dirs", "defines", "parameters", "extra_files"}, {"name", "top", "sources"})
    name = _string(project["name"], "project.name", re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z"))
    if name.lower() in _ENGINE_NAMESPACES:
        raise ConfigError(f"project.name {name!r} collides with an engine check namespace")
    top = _string(project["top"], "project.top", _IDENTIFIER)
    sources = tuple(_path(v, "project.sources", root) for v in _strings(project["sources"], "project.sources", nonempty=True))
    if len(set(sources)) != len(sources):
        raise ConfigError("project.sources resolves to duplicate files")
    if any(p.suffix.lower() not in {".v", ".sv"} for p in sources):
        raise ConfigError("project.sources supports only .v and .sv RTL")
    includes = tuple(_path(v, "project.include_dirs", root, directory=True) for v in _strings(project.get("include_dirs", []), "project.include_dirs"))
    defines = _strings(project.get("defines", []), "project.defines")
    for define in defines:
        _string(define.split("=", 1)[0], "project.defines macro", _IDENTIFIER)
    parameters = project.get("parameters", {})
    if not isinstance(parameters, dict):
        raise ConfigError("project.parameters must be a table")
    for key, value in parameters.items():
        _string(key, "project.parameters name", _IDENTIFIER)
        if type(value) is not int and not isinstance(value, str):
            raise ConfigError(f"project.parameters.{key} must be an integer or single-line string")
        if isinstance(value, str):
            _string(value, f"project.parameters.{key}")
    extras = tuple(_path(v, "project.extra_files", root) for v in _strings(project.get("extra_files", []), "project.extra_files"))

    technology = _table(raw["technology"], "technology", {"id", "frame", "profile_version", "top_cell", "mode", "development_identifiers"}, {"id", "frame", "profile_version", "top_cell", "mode", "development_identifiers"})
    for key, expected in {"id": "scl_c1d", "frame": "scl-c1d-2mm", "profile_version": PROFILE_VERSION, "mode": "development"}.items():
        if technology[key] != expected:
            raise ConfigError(f"technology.{key}: this foundation supports only {expected!r}")
    top_cell = _string(technology["top_cell"], "technology.top_cell", _IDENTIFIER)
    if type(technology["development_identifiers"]) is not bool:
        raise ConfigError("technology.development_identifiers must be a boolean")

    clock_raw = _table(raw["clock"], "clock", {"port", "period_ns", "waveform_ns", "transition_ns", "uncertainty_ns", "derived_outputs"}, {"port", "period_ns", "waveform_ns", "transition_ns", "uncertainty_ns"})
    period = _number(clock_raw["period_ns"], "clock.period_ns", positive=True)
    waveform = clock_raw["waveform_ns"]
    if not isinstance(waveform, list) or len(waveform) != 2:
        raise ConfigError("clock.waveform_ns must contain rising and falling edge times")
    edges = tuple(_number(v, "clock.waveform_ns") for v in waveform)
    if not 0 <= edges[0] < edges[1] < period:
        raise ConfigError("clock.waveform_ns must satisfy 0 <= rising < falling < period_ns")
    transition = _number(clock_raw["transition_ns"], "clock.transition_ns", positive=True)
    uncertainty = _number(clock_raw["uncertainty_ns"], "clock.uncertainty_ns")
    if transition >= period or uncertainty >= period:
        raise ConfigError("clock transition and uncertainty must each be less than the period")
    derived_outputs_raw = clock_raw.get("derived_outputs", [])
    if not isinstance(derived_outputs_raw, list):
        raise ConfigError("clock.derived_outputs must be an array of tables")
    derived_outputs_list = []
    seen_derived_ports = set()
    seen_derived_checks = set()
    for i, entry in enumerate(derived_outputs_raw):
        key = f"clock.derived_outputs[{i}]"
        entry_table = _table(entry, key, {"port", "check"}, {"port", "check"})
        d_port = _string(entry_table["port"], f"{key}.port", _IDENTIFIER)
        if d_port in seen_derived_ports:
            raise ConfigError(f"clock.derived_outputs: duplicate port {d_port}")
        seen_derived_ports.add(d_port)
        d_check = _string(entry_table["check"], f"{key}.check", re.compile(r"[a-z][a-z0-9_.-]*\Z"))
        if d_check in RELEASE_REQUIRED_CHECKS or d_check in {"snapshot", "implementation"} or d_check.startswith(("elab.", "config.", "pads.", "netlist.")):
            raise ConfigError(f"{key}.check must be a separate project check, not reserved check {d_check!r}")
        if d_check in seen_derived_checks:
            raise ConfigError(f"clock.derived_outputs: duplicate check {d_check!r}")
        seen_derived_checks.add(d_check)
        derived_outputs_list.append(DerivedOutput(d_port, d_check))
    derived_outputs = tuple(derived_outputs_list)
    clock = Clock(_string(clock_raw["port"], "clock.port", _IDENTIFIER), period, edges, transition, uncertainty, derived_outputs)

    reset_raw = _table(raw["reset"], "reset", {"port", "kind", "active"}, {"port", "kind", "active"})
    if reset_raw["kind"] != "synchronous":
        raise ConfigError("reset.kind must be synchronous; asynchronous-reset qualification is unsupported")
    if reset_raw["active"] not in ("high", "low"):
        raise ConfigError("reset.active must be high or low")
    reset = Reset(_string(reset_raw["port"], "reset.port", _IDENTIFIER), "synchronous", reset_raw["active"])
    if reset.port == clock.port:
        raise ConfigError("clock and reset must name different ports")

    io_raw = _table(raw["io"], "io", {"corners", "inputs", "outputs"}, {"corners", "inputs", "outputs"})
    corners = _strings(io_raw["corners"], "io.corners", nonempty=True)
    if set(corners) != {"min", "typ", "max"}:
        raise ConfigError("io.corners must cover min, typ and max")
    inputs = _delays(io_raw["inputs"], "io.inputs", outputs=False)
    outputs = _delays(io_raw["outputs"], "io.outputs", outputs=True)
    input_ports, output_ports = {p.port for p in inputs}, {p.port for p in outputs}
    if input_ports & output_ports:
        raise ConfigError("io: a port cannot have both input and output constraints")
    if clock.port in input_ports | output_ports or reset.port in output_ports:
        raise ConfigError("io: clock must not have data delays and reset must not be an output")
    if reset.port not in input_ports:
        raise ConfigError("io.inputs must include the synchronous reset's min/max delay")
    for d in clock.derived_outputs:
        if d.port not in output_ports and not any(p.port == d.port or p.port.startswith(f"{d.port}[") for p in outputs):
            raise ConfigError(f"clock.derived_outputs port {d.port!r} must be declared in io.outputs")

    pads_raw = _table(raw["pads"], "pads", {"mapping"}, {"mapping"})
    pads = _path(pads_raw["mapping"], "pads.mapping", root)
    # This first contract records the mapping bytes. Its cell/pin/frame policy must
    # be qualified against the real kit; parsing a file does not establish that.

    build = _table(raw["build"], "build", {"root", "seed", "threads", "timeout_seconds"}, {"root", "seed", "threads", "timeout_seconds"})
    build_root_raw = _string(build["root"], "build.root")
    build_root = (root / build_root_raw).resolve()
    if not build_root.is_relative_to(root) or build_root == root:
        raise ConfigError("build.root must be a dedicated subdirectory of the project")
    resources = Resources(_integer(build["seed"], "build.seed", 0, 2**32 - 1), _integer(build["threads"], "build.threads", 1, 1024), _number(build["timeout_seconds"], "build.timeout_seconds", positive=True))

    verification_raw = _table(raw["verification"], "verification", {"required_checks", "optional_checks", "manual_items", "data", "rtl_tests", "project_check", "group"})
    required = _strings(verification_raw.get("required_checks", []), "verification.required_checks")
    optional = _strings(verification_raw.get("optional_checks", []), "verification.optional_checks")
    derived_checks = tuple(d.check for d in clock.derived_outputs)
    required = tuple(dict.fromkeys((*MINIMUM_REQUIRED_CHECKS, *derived_checks, *required)))
    for check_id in (*required, *optional):
        _string(check_id, "verification check ID", re.compile(r"[a-z][a-z0-9_.-]*\Z"))
    if set(optional) & set(required):
        raise ConfigError("verification.optional_checks cannot include a required/profile-minimum check")
    manual = _strings(verification_raw.get("manual_items", []), "verification.manual_items")
    data = tuple(_path(v, "verification.data", root) for v in _strings(verification_raw.get("data", []), "verification.data"))
    rtl_tests = []
    raw_tests = verification_raw.get("rtl_tests", [])
    if not isinstance(raw_tests, list):
        raise ConfigError("verification.rtl_tests must be an array of tables")
    for i, row in enumerate(raw_tests):
        key = f"verification.rtl_tests[{i}]"
        t = _table(row, key, {"testbench", "expected_passes", "instance"}, {"testbench", "expected_passes"})
        expected = t["expected_passes"]
        if type(expected) is not int or not 1 <= expected <= 10**6:
            raise ConfigError(f"{key}.expected_passes must be an integer from 1 to 1000000")
        instance = _string(t["instance"], f"{key}.instance", re.compile(r"[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*)+\Z")) if "instance" in t else None
        rtl_tests.append(Testbench(_path(t["testbench"], f"{key}.testbench", root), expected, instance))
    project_checks = _project_checks(verification_raw.get("project_check", []), root, name,
                                     frozenset(seen_derived_checks))
    claimed = {check for item in project_checks for check in item.checks}
    check_groups = _check_groups(verification_raw.get("group", []), name, claimed | seen_derived_checks,
                                 frozenset(seen_derived_checks))

    physical_defaults = {
        "route_attempts": 6,
        "density": "uniform",
        "slew_margin": 10.0,
        "cap_margin": 5.0,
        "clock_buffer_distance_um": 200.0,
        "clock_max_fanout": None,
        "hold_margin_ns": 0.5,
        "input_hold_margin_ns": 3.0,
        "detailed_route_iterations": 40,
        "buffer_inputs": True,
        "synthesis_timeout_seconds": 900.0,
        "pnr_timeout_seconds": 3600.0,
    }
    physical_raw = _table(raw.get("physical", {}), "physical", set(physical_defaults))
    attempts = physical_raw.get("route_attempts", physical_defaults["route_attempts"])
    if type(attempts) is not int or not 1 <= attempts <= 20:
        raise ConfigError("physical.route_attempts must be an integer from 1 to 20")
    density = physical_raw.get("density", physical_defaults["density"])
    if density not in {"uniform", "low", "high"}:
        raise ConfigError("physical.density must be uniform, low or high")
    detailed_iterations = physical_raw.get("detailed_route_iterations", physical_defaults["detailed_route_iterations"])
    if type(detailed_iterations) is not int or not 1 <= detailed_iterations <= 500:
        raise ConfigError("physical.detailed_route_iterations must be an integer from 1 to 500")
    buffer_inputs = physical_raw.get("buffer_inputs", physical_defaults["buffer_inputs"])
    if type(buffer_inputs) is not bool:
        raise ConfigError("physical.buffer_inputs must be a boolean")
    clock_max_fanout = physical_raw.get("clock_max_fanout", physical_defaults["clock_max_fanout"])
    if clock_max_fanout is not None and (type(clock_max_fanout) is not int or not 2 <= clock_max_fanout <= 100):
        raise ConfigError("physical.clock_max_fanout must be an integer from 2 to 100")
    hold_margin_ns = _number(physical_raw.get("hold_margin_ns", physical_defaults["hold_margin_ns"]), "physical.hold_margin_ns")
    if hold_margin_ns > 10.0:
        raise ConfigError("physical.hold_margin_ns must be at most 10")
    input_hold_margin_ns = _number(
        physical_raw.get("input_hold_margin_ns", physical_defaults["input_hold_margin_ns"]),
        "physical.input_hold_margin_ns",
    )
    if input_hold_margin_ns > 20.0:
        raise ConfigError("physical.input_hold_margin_ns must be at most 20")
    physical = PhysicalOptions(
        route_attempts=attempts,
        density=density,
        slew_margin=_number(physical_raw.get("slew_margin", physical_defaults["slew_margin"]), "physical.slew_margin"),
        cap_margin=_number(physical_raw.get("cap_margin", physical_defaults["cap_margin"]), "physical.cap_margin"),
        clock_buffer_distance_um=_number(
            physical_raw.get("clock_buffer_distance_um", physical_defaults["clock_buffer_distance_um"]),
            "physical.clock_buffer_distance_um", positive=True,
        ),
        clock_max_fanout=clock_max_fanout,
        hold_margin_ns=hold_margin_ns,
        input_hold_margin_ns=input_hold_margin_ns,
        detailed_route_iterations=detailed_iterations,
        buffer_inputs=buffer_inputs,
        synthesis_timeout_seconds=_number(
            physical_raw.get("synthesis_timeout_seconds", physical_defaults["synthesis_timeout_seconds"]),
            "physical.synthesis_timeout_seconds", positive=True,
        ),
        pnr_timeout_seconds=_number(
            physical_raw.get("pnr_timeout_seconds", physical_defaults["pnr_timeout_seconds"]),
            "physical.pnr_timeout_seconds", positive=True,
        ),
    )

    hooks_raw = _table(raw.get("hooks", {}), "hooks", {"cts_clock_gate_isolation"})
    cts_hook = hooks_raw.get("cts_clock_gate_isolation", False)
    if type(cts_hook) is not bool:
        raise ConfigError("hooks.cts_clock_gate_isolation must be a boolean")
    hooks = ProjectHooks(cts_clock_gate_isolation=cts_hook)

    dependency_list = [path, *sources, *extras, pads, *data, *(t.path for t in rtl_tests),
                       *(f for item in project_checks for f in item.files)]
    for include in includes:
        for candidate in sorted(include.rglob("*")):
            if candidate.is_symlink() and not candidate.resolve().is_relative_to(root):
                raise ConfigError(f"include dependency escapes project through symlink: {candidate}")
            if candidate.is_file():
                dependency_list.append(candidate.resolve())
    dependencies = tuple(dict.fromkeys(dependency_list))
    for dependency in dependencies:
        if dependency.is_relative_to(build_root) or build_root.is_relative_to(dependency):
            raise ConfigError(f"build.root overlaps an input dependency: {dependency}")
    for include in includes:
        if build_root.is_relative_to(include) or include.is_relative_to(build_root):
            raise ConfigError("build.root overlaps an include directory")

    return ProjectConfig(path, root, SCHEMA_VERSION, name, top, sources, includes, defines, dict(parameters), extras, technology["id"], technology["frame"], PROFILE_VERSION, top_cell, "development", technology["development_identifiers"], clock, reset, IOConstraints(corners, inputs, outputs), pads, build_root, resources, Verification(required, optional, manual, data, tuple(rtl_tests)), dependencies, physical, hooks, project_checks, check_groups)

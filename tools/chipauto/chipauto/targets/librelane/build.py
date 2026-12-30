"""Validate and build a LibreLane-target project into a retained, hashed run."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import re
import shutil
import sys

from chipauto import __version__
from chipauto.runner.execution import atomic_write_json, create_run, run_command, sha256_file
from chipauto.runner.results import Artifact, BuildResult, CheckResult, CheckStatus, StageResult, StageStatus

from chipauto.signoff import fill, sim, spef, sta
from chipauto.signoff.evidence import Evidence, not_run
from chipauto.signoff.parameters import write_parameter_overrides
from chipauto.stages.evidence import EvidenceError

from . import checks as llchecks
from .project import LibreLaneProject, ProjectError, load_project
from .toolchain import LibreLaneToolchain, ToolchainError, fingerprint, load_toolchain

FLOW_IDS = llchecks.FLOW_IDS
SIGNOFF_IDS = (*spef.IDS, *sta.TIMING_IDS, "sdf_min", "sdf_typ", "sdf_max")
_ARTIFACTS = {  # artifacts/<name>: final/<dir>/<file pattern>
    "chip.gds": ("gds", "{top}.gds"), "chip.def": ("def", "{top}.def"), "chip.lef": ("lef", "{top}.lef"),
    "chip.nl.v": ("nl", "{top}.nl.v"), "chip.pnl.v": ("pnl", "{top}.pnl.v"), "chip.spice": ("spice", "{top}.spice"),
    "chip.sdc": ("sdc", "{top}.sdc"),
}


def _art(run_dir: Path, path: Path) -> Artifact:
    return Artifact(str(path.relative_to(run_dir)), sha256_file(path))


def _snapshot(project: LibreLaneProject, run_dir: Path) -> tuple[Artifact, dict[Path, Path]]:
    rows, mapping = [], {}
    for source in project.dependencies:
        target = run_dir / "inputs" / "project" / source.relative_to(project.directory)
        target.parent.mkdir(parents=True, exist_ok=True)
        expected = sha256_file(source)
        shutil.copyfile(source, target)
        if sha256_file(target) != expected or sha256_file(source) != expected:
            raise ProjectError(f"input changed while snapshotting: {source}")
        mapping[source] = target
        rows.append(dict(original=str(source), snapshot=str(target.relative_to(run_dir)), sha256=expected))
    manifest = run_dir / "input-manifest.json"
    atomic_write_json(manifest, rows)
    atomic_write_json(run_dir / "resolved-project.json", project.to_dict())
    return _art(run_dir, manifest), mapping


def _toolchain_stage(run_dir: Path, project: LibreLaneProject, toolchain: LibreLaneToolchain) -> StageResult:
    stage = run_dir / "stages" / "toolchain"
    stage.mkdir(parents=True)
    report = fingerprint(toolchain, project.pdk, need_simulator=bool(project.rtl_tests))
    path = stage / "fingerprint.json"
    atomic_write_json(path, report)
    evidence = (_art(run_dir, path),)
    if report["errors"]:
        return StageResult("toolchain", StageStatus.FAILED, (CheckResult("toolchain", CheckStatus.NOT_RUN, "; ".join(report["errors"])),),
                           evidence, error="; ".join(report["errors"]), failure_kind="infrastructure")
    check = CheckResult("toolchain", CheckStatus.PASS,
                        f"LibreLane {toolchain.version}, PDK {project.pdk} @ {toolchain.pdk_commit[:12]}, {len(report['tools'])} tools fingerprinted",
                        evidence, {"toolchain": sha256_file(toolchain.path)})
    return StageResult("toolchain", StageStatus.SUCCEEDED, (check,), evidence)


def _configuration_stage(run_dir: Path, project: LibreLaneProject, mapping: dict[Path, Path]) -> tuple[StageResult, dict[str, str]]:
    stage = run_dir / "stages" / "configuration"
    stage.mkdir(parents=True)
    sdc = stage / f"{project.top}.sdc"
    sdc.write_text(project.sdc(), encoding="utf-8")
    config = stage / "config.json"
    sources = tuple(str(mapping[s]) for s in project.sources)
    atomic_write_json(config, project.librelane_config(sources, str(sdc)))
    inputs = {"sdc": sha256_file(sdc), "config": sha256_file(config), "project": sha256_file(mapping[project.path])}
    for i, source in enumerate(project.sources):
        inputs[f"source{i}"] = sha256_file(mapping[source])
    evidence = (_art(run_dir, config), _art(run_dir, sdc))
    note = "" if project.qualified_pdk else "; PDK/library pair not yet qualified by a reference build"
    check = CheckResult("configuration", CheckStatus.PASS,
                        f"{len(project.inputs)} input and {len(project.outputs)} output constraints, clock {project.clock.port} @ {project.clock.period_ns:g} ns{note}",
                        evidence, dict(inputs))
    return StageResult("configuration", StageStatus.SUCCEEDED, (check,), evidence), inputs


def _rtl_tests_stage(run_dir: Path, project: LibreLaneProject, toolchain: LibreLaneToolchain,
                     mapping: dict[Path, Path], inputs: dict[str, str]) -> StageResult:
    if not project.rtl_tests:
        return StageResult("rtl_tests", StageStatus.SKIPPED,
                           (CheckResult("rtl_tests", CheckStatus.NOT_RUN, "project declares no verification.rtl_tests"),))
    if project.parameters and not all(t.instance for t in project.rtl_tests):
        why = "every verification.rtl_tests entry needs an instance path when project.parameters is set"
        return StageResult("rtl_tests", StageStatus.FAILED, (not_run("rtl_tests", why),), error=why,
                           failure_kind="infrastructure")
    stage = run_dir / "stages" / "rtl_tests"
    stage.mkdir(parents=True)
    ev = Evidence(run_dir, inputs)
    sources = [mapping[s] for s in project.sources]
    parameter_overrides = None
    extra_evidence: list[Artifact] = []
    if project.parameters:
        source_texts = {
            f"work/src/{i:04d}_{re.sub(r'[^A-Za-z0-9_.-]', '_', s.name)}": mapping[s].read_text(encoding="utf-8")
            for i, s in enumerate(project.sources)
        }
        ports = {
            project.clock.port: {"direction": "input", "width": 1, "canonical_bits": [project.clock.port]},
            **{r.port: {"direction": "input", "width": r.width, "canonical_bits": list(r.bits)} for r in project.inputs},
            **{r.port: {"direction": "output", "width": r.width, "canonical_bits": list(r.bits)} for r in project.outputs},
        }
        try:
            for rel, text in source_texts.items():
                dest = stage / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text, encoding="utf-8", newline="")
            plan, generated_hashes = write_parameter_overrides(
                stage, source_texts, project.top, project.parameters, ports,
            )
        except (EvidenceError, OSError, ValueError) as error:
            return StageResult("rtl_tests", StageStatus.FAILED, (not_run("rtl_tests", str(error)),),
                               error=str(error), failure_kind="infrastructure")
        sources = [stage / rel for rel in plan.sources]
        parameter_overrides = {"parameters": plan.parameters, "port_widths": plan.port_widths}
        record = stage / "parameter-overrides.json"
        atomic_write_json(record, {**parameter_overrides, "generated_sha256": generated_hashes})
        extra_evidence.append(_art(run_dir, record))
    checks = []
    for i, test in enumerate(project.rtl_tests):
        tops = [test.top] if project.parameters else []
        case = sim.run_case(stage, f"test{i}", toolchain.simulators["iverilog"], toolchain.simulators["vvp"],
                            [*sources, mapping[test.testbench]], tops)
        checks.append(sim.assess_tests(ev, "rtl_tests", [case], test.expected_passes,
                                       parameter_overrides=parameter_overrides))
    check = _merge("rtl_tests", checks, ev)
    return _stage_for("rtl_tests", (check,), (*check.evidence, *extra_evidence))


def _merge(check_id: str, checks: list[CheckResult], ev: Evidence) -> CheckResult:
    """Several testbenches give one check: NOT RUN beats FAIL beats PASS."""
    for status in (CheckStatus.NOT_RUN, CheckStatus.FAIL):
        hit = [c for c in checks if c.status == status]
        if hit:
            if status == CheckStatus.NOT_RUN:
                return CheckResult(check_id, status, "; ".join(c.message for c in hit))
            return CheckResult(check_id, status, "; ".join(c.message for c in hit),
                               tuple(a for c in checks for a in c.evidence), dict(ev.inputs))
    return CheckResult(check_id, CheckStatus.PASS, "; ".join(c.message for c in checks),
                       tuple(a for c in checks for a in c.evidence), dict(ev.inputs))


def _stage_for(stage_id: str, checks: tuple[CheckResult, ...], evidence: tuple = (),
               extra: tuple[CheckResult, ...] = ()) -> StageResult:
    """``checks`` decide the stage's status; ``extra`` are only reported."""
    if any(c.status not in (CheckStatus.PASS, CheckStatus.FAIL) for c in checks):
        return StageResult(stage_id, StageStatus.FAILED, (*checks, *extra), evidence,
                           error="; ".join(c.message for c in checks if c.status not in (CheckStatus.PASS, CheckStatus.FAIL)),
                           failure_kind="infrastructure")
    failed = any(c.status == CheckStatus.FAIL for c in checks)
    return StageResult(stage_id, StageStatus.FAILED if failed else StageStatus.SUCCEEDED, (*checks, *extra), evidence,
                       failure_kind="design" if failed else None)


def _routed_tests_stage(run_dir: Path, project: LibreLaneProject, toolchain: LibreLaneToolchain, signoff: StageResult,
                        flow_dir: Path, mapping: dict[Path, Path], inputs: dict[str, str]) -> StageResult:
    """The project's testbenches on the routed netlist: once without delays, once per SDF corner."""
    ids = ("routed_tests", "sdf_annotation_probe")
    if signoff.status == StageStatus.BLOCKED or signoff.failure_kind == "infrastructure":
        return StageResult("routed_tests", StageStatus.BLOCKED, tuple(not_run(i, "signoff did not finish") for i in ids),
                           failed_ancestors=("signoff",))
    if not project.rtl_tests or not all(t.instance for t in project.rtl_tests):
        why = "every verification.rtl_tests entry needs an instance path for routed runs"
        return StageResult("routed_tests", StageStatus.FAILED, tuple(not_run(i, why) for i in ids), error=why,
                           failure_kind="infrastructure")
    stage = run_dir / "stages" / "routed_tests"
    stage.mkdir(parents=True)
    ev = Evidence(run_dir, inputs)
    model_dir = toolchain.pdk_root / project.pdk / "libs.ref" / project.scl / "verilog"
    models = [model_dir / name for name in project.process.models]
    netlist = flow_dir / "final" / "nl" / f"{project.top}.nl.v"
    sdfs = [sim.SdfRun(c.kind, run_dir / "stages" / "signoff" / c.name / "chip.sdf") for c in project.process.primary]
    if not all(m.is_file() for m in models) or not netlist.is_file() or not sdfs or not all(s.path.is_file() for s in sdfs):
        why = "cell models, routed netlist or per-corner SDF missing"
        return StageResult("routed_tests", StageStatus.FAILED, tuple(not_run(i, why) for i in ids), error=why,
                           failure_kind="infrastructure")
    try:
        cells = [stage / ("cells.v" if m.name == f"{project.scl}.v" else f"cells-{m.name}") for m in models]
        record = [sim.icarus_cell_models(m, c) for m, c in zip(models, cells)]
        copies = [sim.icarus_sdf(s.path, stage / f"chip-{s.kind}.icarus.sdf") for s in sdfs]
    except ValueError as error:
        why = f"cell models or SDF cannot be read: {error}"
        return StageResult("routed_tests", StageStatus.FAILED, tuple(not_run(i, why) for i in ids), error=why,
                           failure_kind="infrastructure")
    atomic_write_json(stage / "cell-models.json", record)
    atomic_write_json(stage / "sdf-copies.json", copies)
    sdfs = [sim.SdfRun(s.kind, stage / f"chip-{s.kind}.icarus.sdf") for s in sdfs]
    outputs = tuple(row.port for row in project.outputs)
    iverilog, vvp = toolchain.simulators["iverilog"], toolchain.simulators["vvp"]
    test_checks, probe_checks = [], []
    for i, test in enumerate(project.rtl_tests):
        files = [*cells, netlist, mapping[test.testbench]]
        plain = sim.run_case(stage, f"test{i}-nodelay", iverilog, vvp, files, [test.top],
                             sim.helper_module(test.instance, None, project.clock.port, outputs))
        timed = [sim.run_case(stage, f"test{i}-sdf-{s.kind}", iverilog, vvp, files, [test.top],
                              sim.helper_module(test.instance, s, project.clock.port, outputs), sdf_kind=s.kind) for s in sdfs]
        test_checks.append(sim.assess_tests(ev, "routed_tests", [plain, *timed], test.expected_passes))
        probe_checks.append(sim.assess_probe(ev, plain, timed))
    checks = (_merge("routed_tests", test_checks, ev), _merge("sdf_annotation_probe", probe_checks, ev))
    return _stage_for("routed_tests", checks, (_art(run_dir, stage / "cell-models.json"), _art(run_dir, stage / "sdf-copies.json")))


def _flow_stage(run_dir: Path, project: LibreLaneProject, toolchain: LibreLaneToolchain, inputs: dict[str, str]) -> tuple[StageResult, Path]:
    stage = run_dir / "stages" / "librelane"
    stage.mkdir(parents=True)
    config = run_dir / "stages" / "configuration" / "config.json"
    flow_dir = stage / "runs" / "chipauto"
    result = run_command([str(toolchain.executable), "--manual-pdk", "--pdk-root", str(toolchain.pdk_root),
                          "--pdk", project.pdk, "--scl", project.scl, "--run-tag", "chipauto",
                          "--design-dir", str(stage), str(config)],
                         stage, project.timeout_seconds, toolchain.env, log_prefix="librelane")
    logs = tuple(_art(run_dir, Path(p)) for p in (result.stdout_log, result.stderr_log) if Path(p).is_file())
    if not result.succeeded or not (flow_dir / "final").is_dir():
        why = "timed out" if result.timed_out else f"exit {result.returncode}" if result.returncode is not None else (result.error or "did not start")
        return StageResult("librelane", StageStatus.FAILED, tuple(llchecks.not_run(i, f"LibreLane {why}") for i in FLOW_IDS),
                           logs, error=f"LibreLane {why}; see stages/librelane logs", failure_kind="infrastructure"), flow_dir
    found = llchecks.assess(run_dir, flow_dir, project, inputs)
    open_ = [c.id for c in found if c.id in FLOW_IDS and c.status not in (CheckStatus.PASS, CheckStatus.FAIL)]
    if open_:
        return StageResult("librelane", StageStatus.FAILED, tuple(found), logs,
                           error=f"incomplete evidence for {', '.join(open_)}", failure_kind="infrastructure"), flow_dir
    failed = any(c.status == CheckStatus.FAIL for c in found)
    return StageResult("librelane", StageStatus.FAILED if failed else StageStatus.SUCCEEDED, tuple(found), logs,
                       failure_kind="design" if failed else None), flow_dir


def _fill_stage(run_dir: Path, project: LibreLaneProject, toolchain: LibreLaneToolchain, flow: StageResult,
                flow_dir: Path, inputs: dict[str, str]) -> StageResult:
    """Did the fill step add fill and nothing else, and does the filled layout meet the density limits?"""
    if flow.failure_kind == "infrastructure":
        return StageResult("fill", StageStatus.BLOCKED, tuple(not_run(i, "LibreLane did not finish") for i in ("fill", "density")),
                           failed_ancestors=("librelane",))
    stage = run_dir / "stages" / "fill"
    stage.mkdir(parents=True)
    ev = Evidence(run_dir, inputs)
    layouts = llchecks.fill_layouts(flow_dir, project.top)
    executable = shutil.which("klayout", path=":".join(toolchain.search_path))
    if layouts is None or not executable:
        why = "KLayout not on the toolchain path" if layouts else "the fill step produced no layout"
        return StageResult("fill", StageStatus.FAILED, tuple(not_run(i, why) for i in ("fill", "density")), error=why,
                           failure_kind="infrastructure")
    plan, report = stage / "plan.json", stage / "report.json"
    atomic_write_json(plan, dict(before=str(layouts[0]), after=str(layouts[1]), pdk=project.pdk, top=project.top, report=str(report)))
    result = run_command([executable, "-b", "-zz", "-r", str(Path(fill.__file__).with_name("layout_runner.py")), "-rd", f"plan={plan}"],
                         stage, project.timeout_seconds, toolchain.env, log_prefix="klayout")
    data = json.loads(report.read_text(encoding="utf-8")) if result.succeeded and report.is_file() else None
    checks = fill.assess(ev, data, [*layouts, report])
    return _stage_for("fill", (checks[0],), checks[0].evidence, extra=(checks[1],))


def _signoff_stage(run_dir: Path, project: LibreLaneProject, toolchain: LibreLaneToolchain, flow: StageResult,
                   flow_dir: Path, inputs: dict[str, str]) -> StageResult:
    """ChipAuto's own SPEF and STA checks on the flow's outputs, shared with every target."""
    if flow.failure_kind == "infrastructure":
        return StageResult("signoff", StageStatus.BLOCKED, tuple(not_run(i, "LibreLane did not finish") for i in SIGNOFF_IDS),
                           failed_ancestors=("librelane",))
    stage = run_dir / "stages" / "signoff"
    stage.mkdir(parents=True)
    final = flow_dir / "final"
    ev = Evidence(run_dir, inputs)
    def_file = final / "def" / f"{project.top}.def"
    nets = llchecks.routed_nets(def_file) if def_file.is_file() else None
    spefs = sorted((final / "spef").glob("*/*.spef")) if (final / "spef").is_dir() else []
    checks, parsed = spef.check_spef(ev, spefs, project.top, nets, [def_file] if def_file.is_file() else [])
    process = project.process
    by_rc = {path.parent.name: path for path in spefs}
    executable = shutil.which("sta", path=":".join(toolchain.search_path))
    netlist = final / "nl" / f"{project.top}.nl.v"
    sdc = run_dir / "stages" / "configuration" / f"{project.top}.sdc"
    usable = sorted(rc for rc, path in by_rc.items() if not parsed[path]["problems"])
    if not executable or not netlist.is_file() or len(spefs) != len(by_rc) or usable != sorted(process.rc_corners):
        why = "OpenSTA not on the toolchain path" if not executable else "final netlist missing" if not netlist.is_file() \
            else f"expected a SPEF for {', '.join(process.rc_corners)}; usable: {', '.join(usable) or 'none'} of {len(spefs)}"
        checks += [not_run(i, why) for i in (*sta.TIMING_IDS, "sdf_min", "sdf_typ", "sdf_max")]
        return StageResult("signoff", StageStatus.FAILED, tuple(checks), error=why, failure_kind="infrastructure")
    lib_dir = toolchain.pdk_root / project.pdk / "libs.ref" / project.scl / "lib"
    corners = tuple(sta.StaCorner(c.name, c.kind, (lib_dir / f"{c.library}.lib",), by_rc[c.rc]) for c in process.corners)
    runs = sta.run_sta(stage, Path(executable), toolchain.env, project.top, netlist, sdc, corners,
                       timeout_s=project.timeout_seconds)
    declared_in = {b for row in project.inputs for b in row.bits}
    declared_out = {b for row in project.outputs for b in row.bits}
    checks += sta.assess_sta(ev, runs, project.clock.port, project.clock.period_ns, declared_in, declared_out,
                             f"raw OpenRCX ({', '.join(process.rc_corners)})" + (" for all corners" if len(spefs) == 1 else ""),
                             expected=corners)
    summaries = {c.name: sta.read_summary(folder) for c, _, folder in runs}
    checks.append(llchecks.crosscheck(ev, final / "metrics.json", checks, summaries))
    checks.append(CheckResult("parasitic_validation", CheckStatus.MANUAL,
                              "extraction uses the PDK's OpenRCX rules without independent correlation"))
    evidence = tuple(ev.art(folder / name) for _, _, folder in runs for name in ("sta.tcl", "summary.txt", "chip.sdf")
                     if (folder / name).is_file())
    open_ = [c.id for c in checks if c.id in SIGNOFF_IDS and c.status not in (CheckStatus.PASS, CheckStatus.FAIL)]
    if open_:
        return StageResult("signoff", StageStatus.FAILED, tuple(checks), evidence,
                           error=f"incomplete evidence for {', '.join(open_)}", failure_kind="infrastructure")
    failed = any(c.status == CheckStatus.FAIL for c in checks)
    return StageResult("signoff", StageStatus.FAILED if failed else StageStatus.SUCCEEDED, tuple(checks), evidence,
                       failure_kind="design" if failed else None)


def _artifact_stage(run_dir: Path, project: LibreLaneProject, flow: StageResult, flow_dir: Path) -> StageResult:
    if flow.failure_kind == "infrastructure":
        return StageResult("artifacts", StageStatus.BLOCKED, failed_ancestors=("librelane",))
    out = run_dir / "artifacts"
    out.mkdir()
    final = flow_dir / "final"
    artifacts = []
    for name, (folder, pattern) in _ARTIFACTS.items():
        source = final / folder / pattern.format(top=project.top)
        if source.is_file() and source.stat().st_size:
            shutil.copyfile(source, out / name)
            artifacts.append(_art(run_dir, out / name))
    for spef_file in sorted((final / "spef").glob("*/*.spef")):
        shutil.copyfile(spef_file, out / f"chip.{spef_file.parent.name}.spef")
        artifacts.append(_art(run_dir, out / f"chip.{spef_file.parent.name}.spef"))
    for sdf in sorted((run_dir / "stages" / "signoff").glob("*/chip.sdf")):
        shutil.copyfile(sdf, out / f"chip.{sdf.parent.name}.sdf")
        artifacts.append(_art(run_dir, out / f"chip.{sdf.parent.name}.sdf"))
    missing = [n for n in _ARTIFACTS if not (out / n).is_file()]
    if missing:
        return StageResult("artifacts", StageStatus.FAILED, artifacts=tuple(artifacts),
                           error=f"missing final outputs: {', '.join(missing)}", failure_kind="infrastructure")
    return StageResult("artifacts", StageStatus.SUCCEEDED, artifacts=tuple(artifacts))


def _summary(result: BuildResult, run_dir: Path) -> None:
    print(f"Build: {run_dir}")
    for stage in result.stages:
        for check in stage.checks:
            print(f"  {check.id}: {check.status.value}" + (f"  ({check.message})" if check.message and check.status != CheckStatus.PASS else ""))
        if stage.error:
            print(f"  [{stage.id}] {stage.error}")
    print(f"Exit {result.exit_code}; signoff_ready false")


def build(project_path: Path, toolchain_path: Path, argv: list[str], preflight_only: bool = False) -> int:
    project = load_project(project_path)
    toolchain = load_toolchain(toolchain_path).for_pdk(project.pdk)
    protected = (*project.dependencies, toolchain.path, toolchain.pdk_root, Path(__file__).parents[2])
    kind = "validation" if preflight_only else "build"
    started = datetime.now(timezone.utc).isoformat()
    with create_run(project.build_root, protected) as run:
        result_path = run.path / "result.json"
        atomic_write_json(result_path, dict(kind=kind, exit_code=2, complete=False, error="Run has not completed", signoff_ready=False))
        try:
            manifest, mapping = _snapshot(project, run.path)
            shutil.copyfile(toolchain.path, run.path / "toolchain.toml")
            atomic_write_json(run.path / "resolved-toolchain.json", toolchain.to_dict())
            stages = [StageResult("snapshot", StageStatus.SUCCEEDED, artifacts=(manifest,))]
            tool_stage = _toolchain_stage(run.path, project, toolchain)
            config_stage, inputs = _configuration_stage(run.path, project, mapping)
            stages += [tool_stage, config_stage]
            if preflight_only:
                code = 0 if tool_stage.status == config_stage.status == StageStatus.SUCCEEDED else 2
                atomic_write_json(result_path, dict(schema_version=1, kind=kind, target="librelane", exit_code=code,
                                                    complete=code == 0, chip_build="NOT RUN", signoff_ready=False,
                                                    stages=[_stage_dict(s) for s in stages]))
                print(f"Validation: {run.path}\n  toolchain: {tool_stage.checks[0].status.value}  configuration: {config_stage.checks[0].status.value}")
                if tool_stage.error:
                    print(f"  {tool_stage.error}")
                return code
            stages.append(_rtl_tests_stage(run.path, project, toolchain, mapping, inputs))
            if tool_stage.status == StageStatus.SUCCEEDED:
                flow, flow_dir = _flow_stage(run.path, project, toolchain, inputs)
                signoff = _signoff_stage(run.path, project, toolchain, flow, flow_dir, inputs)
                routed = _routed_tests_stage(run.path, project, toolchain, signoff, flow_dir, mapping, inputs)
                filled = [_fill_stage(run.path, project, toolchain, flow, flow_dir, inputs)] if project.floorplan.fill else []
                stages += [flow, *filled, signoff, routed, _artifact_stage(run.path, project, flow, flow_dir)]
            else:
                stages += [StageResult("librelane", StageStatus.BLOCKED, failed_ancestors=("toolchain",)),
                           StageResult("signoff", StageStatus.BLOCKED, failed_ancestors=("toolchain",)),
                           StageResult("routed_tests", StageStatus.BLOCKED, failed_ancestors=("toolchain",)),
                           StageResult("artifacts", StageStatus.BLOCKED, failed_ancestors=("toolchain",))]
            blockers = list(llchecks.SIGNOFF_BLOCKERS) + list(project.manual_items)
            required = llchecks.REQUIRED_CHECKS
            if project.floorplan.fill:
                blockers.append(fill.FILL_BLOCKER)
                required = (*required, "fill")
            if not project.qualified_pdk:
                blockers.append(f"{project.pdk}/{project.scl}: no qualified reference build for this PDK and library")
            result = BuildResult(tuple(stages), required_checks=required,
                                 required_artifacts=llchecks.REQUIRED_ARTIFACTS, signoff_blockers=tuple(blockers),
                                 minimum_checks=llchecks.REQUIRED_CHECKS, minimum_artifacts=llchecks.REQUIRED_ARTIFACTS)
            data = result.to_dict()
            data.update(kind=kind, target="librelane", pdk=project.pdk, scl=project.scl, chipauto=__version__,
                        started=started, finished=datetime.now(timezone.utc).isoformat(), argv=argv,
                        host=dict(python=sys.version.split()[0], platform=platform.platform()))
            atomic_write_json(result_path, data)
            _summary(result, run.path)
            return result.exit_code
        except BaseException as error:
            atomic_write_json(result_path, dict(kind=kind, exit_code=130 if isinstance(error, KeyboardInterrupt) else 2,
                                                complete=False, error=f"{type(error).__name__}: {error}", signoff_ready=False))
            raise


def _stage_dict(stage: StageResult) -> dict:
    return json.loads(json.dumps(stage, default=lambda o: o.value if hasattr(o, "value") else o.__dict__))


def doctor(toolchain_path: Path, pdk: str) -> int:
    toolchain = load_toolchain(toolchain_path).for_pdk(pdk)
    report = fingerprint(toolchain, pdk)
    print(json.dumps(report, indent=2))
    return 0 if not report["errors"] else 2


__all__ = ["build", "doctor", "ProjectError", "ToolchainError"]
